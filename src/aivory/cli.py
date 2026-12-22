"""Command-line interface for aivory v2."""

from __future__ import annotations

import sys
from pathlib import Path

from . import __version__
from .catalog import AGENTS
from .profiles import (
    delete_draft,
    delete_profile,
    get_active_profile,
    list_profiles,
    load_draft,
    load_profile,
    profile_exists,
    save_draft,
    save_profile,
    set_active_profile,
    state_dir,
)
from .runtime import (
    AivoryRuntimeError,
    db_reset,
    detect_compose_provider,
    down,
    ensure_image,
    ensure_not_root,
    ensure_podman_socket,
    prepare,
    run_browser,
    run_doctor,
    run_in_container,
    run_update,
    show_logs,
    show_proxy_log,
    show_status,
    sidecar_exec,
    start_services,
)
from .schema import Profile, RepoConfig, ValidationError
from .wizard import available_commands_for_profile, run_wizard

CLI_SERVICE_MAP = {
    "psql": "postgres",
    "mariadb": "mariadb",
    "mysql": "mysql",
    "redis": "redis",
    "valkey": "valkey",
    "mongosh": "mongodb",
}


def _die(msg: str, code: int = 1) -> int:
    print(f"aivory: {msg}", file=sys.stderr)
    return code


def _resolve_profile(explicit: str | None) -> tuple[Profile, Path]:
    name = explicit or get_active_profile()
    if not name:
        profs = list_profiles()
        if len(profs) == 1:
            name = profs[0]
        elif not profs:
            raise AivoryRuntimeError("No profiles configured yet. Run `aivory init` first.")
        else:
            raise AivoryRuntimeError(
                f"Multiple profiles found ({', '.join(profs)}). Select one with `aivory profile use <name>` or `-p <name>`."
            )
    profile = load_profile(name)
    return profile, state_dir(profile.name)


def _ensure_podman_ready(sdir: Path) -> str:
    ensure_not_root()
    provider, _ver = detect_compose_provider()
    ensure_podman_socket(sdir, provider)
    return provider


def _pick_agent(profile: Profile, args: list[str]) -> tuple[str, list[str]]:
    if args and args[0] in AGENTS:
        aid = args[0]
        if aid not in profile.enabled_agents():
            raise AivoryRuntimeError(
                f"Agent '{aid}' is not enabled in profile '{profile.name}'. "
                f"Enabled: {', '.join(profile.enabled_agents())}."
            )
        return aid, args[1:]
    return profile.default_agent, args


def _print_help(explicit_profile: str | None) -> int:
    lines = [
        f"aivory {__version__} — polymorphic rootless Podman sandbox for coding agents",
        "",
        "Usage: aivory [-p <profile>] [-r <repo>] [--squid] <command> [args...]",
        "",
        "Global options:",
        "  -p, --profile <name>           Select profile",
        "  -r, --repo <name>              Select initial repository",
        "  --squid                        Force Squid egress restriction for this session only",
        "",
        "Profile & setup:",
        "  init [name] [--fresh]          Create a profile with the TUI wizard (resumes draft)",
        "  config [name] [--fresh]        Edit an existing profile with the TUI wizard",
        "  profile list                   List configured profiles",
        "  profile use <name>             Set the active profile",
        "  profile show [name]            Show profile summary",
        "  profile delete <name>          Delete a profile",
        "  profile add-repo <path> [--name N] [--ro|--rw] [--workdir W]",
        "  profile rm-repo <name>         Remove a repository from the profile",
        "",
        "Session & tools:",
        "  [claude|codex|agy] [args...]   Start default or selected agent",
        "  login [agent]                  Log in again (API key or account)",
        "  shell|bash [agent]             Interactive bash inside the sandbox",
        "  run [agent] -- <cmd...>        Run one command inside the sandbox",
        "  browser [agent] [opts] [prompt]  Agent with live noVNC browser",
        "  psql|mariadb|mysql|redis|valkey|mongosh [args...]  Sidecar CLI",
        "  logs [target] [tail args...]   Follow logs captured by `make <target>`",
        "  doctor [agent]                 Run sandbox self-tests",
        "  status                         Show profile status and running containers",
        "  build [--force]                (Re)build the sandbox image",
        "  update                         Pull latest images and update agent CLIs",
        "  proxy-log [agent]              Inspect egress proxy logs",
        "  db-reset [service]             Reset sandbox DB volume",
        "  down                           Stop proxies and sidecars",
        "  --version                      Print version",
    ]
    try:
        profile, _ = _resolve_profile(explicit_profile)
        lines.append("")
        lines.append(f"Enabled commands for active profile '{profile.name}':")
        for cmd_str, desc in available_commands_for_profile(profile):
            lines.append(f"  {cmd_str:<32} {desc}")
    except (AivoryRuntimeError, FileNotFoundError, ValidationError):
        pass
    print("\n".join(lines))
    return 0


def _cmd_profile(explicit_profile: str | None, args: list[str]) -> int:
    sub = args[0] if args else "list"
    rest = args[1:]

    if sub == "list":
        profs = list_profiles()
        active = get_active_profile()
        if not profs:
            print("No profiles configured yet. Run `aivory init`.")
            return 0
        for name in profs:
            marker = "*" if name == active else " "
            print(f"{marker} {name}")
        return 0

    if sub == "use":
        if not rest:
            return _die("usage: aivory profile use <name>")
        set_active_profile(rest[0])
        print(f"Active profile: {rest[0]}")
        return 0

    if sub == "delete":
        if not rest:
            return _die("usage: aivory profile delete <name>")
        delete_profile(rest[0])
        print(f"Deleted profile: {rest[0]}")
        return 0

    if sub == "show":
        name = rest[0] if rest else explicit_profile
        profile, sdir = _resolve_profile(name)
        print(show_status(profile, sdir, check_podman=False))
        return 0

    if sub == "add-repo":
        if not rest:
            return _die("usage: aivory profile add-repo <path> [--name N] [--ro|--rw] [--workdir W]")
        profile, _ = _resolve_profile(explicit_profile)
        path = str(Path(rest[0]).expanduser().resolve())
        name = ""
        mode = "rw"
        workdir = ""
        i = 1
        while i < len(rest):
            tok = rest[i]
            if tok == "--name" and i + 1 < len(rest):
                name = rest[i + 1]; i += 2
            elif tok == "--workdir" and i + 1 < len(rest):
                workdir = rest[i + 1]; i += 2
            elif tok == "--ro":
                mode = "ro"; i += 1
            elif tok == "--rw":
                mode = "rw"; i += 1
            else:
                return _die(f"unknown option: {tok}")
        profile.repos.append(RepoConfig(path=path, name=name, mode=mode, workdir=workdir))
        save_profile(profile)
        added = profile.repos[-1].resolved_name()
        print(f"Added repository '{added}' [{mode}] to profile '{profile.name}'.")
        return 0

    if sub == "rm-repo":
        if not rest:
            return _die("usage: aivory profile rm-repo <name>")
        profile, _ = _resolve_profile(explicit_profile)
        target = rest[0]
        before = len(profile.repos)
        profile.repos = [r for r in profile.repos if r.resolved_name() != target]
        if len(profile.repos) == before:
            return _die(f"Repository '{target}' not found in profile '{profile.name}'.")
        save_profile(profile)
        print(f"Removed repository '{target}' from profile '{profile.name}'.")
        return 0

    return _die(f"unknown profile subcommand: {sub}")


def _cmd_browser(
    profile: Profile,
    sdir: Path,
    provider: str,
    args: list[str],
    *,
    repo_name: str | None = None,
    force_squid: bool = False,
) -> int:
    agent, rest = _pick_agent(profile, args)
    print_mode = False
    record = False
    open_viewer = True
    slowmo: int | None = None
    prompt_parts: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in ("-p", "--print"):
            print_mode = True; i += 1
        elif tok == "--record":
            record = True; i += 1
        elif tok == "--no-open":
            open_viewer = False; i += 1
        elif tok == "--slow" and i + 1 < len(rest):
            slowmo = int(rest[i + 1]); i += 2
        elif tok.startswith("--slow="):
            slowmo = int(tok.split("=", 1)[1]); i += 1
        elif tok == "--":
            prompt_parts.extend(rest[i + 1:])
            break
        elif tok.startswith("-"):
            return _die(f"browser: unknown option {tok}")
        else:
            prompt_parts.extend(rest[i:])
            break

    _, artifacts = prepare(profile, sdir, force_squid=force_squid)
    ensure_image(profile, sdir, provider, artifacts)
    start_services(
        profile,
        sdir,
        provider,
        agent,
        force_squid=force_squid,
        compose_file=artifacts.compose_path,
    )
    return run_browser(
        profile,
        sdir,
        provider,
        agent,
        print_mode=print_mode,
        record=record,
        slowmo=slowmo,
        open_viewer=open_viewer,
        prompt=" ".join(prompt_parts),
        repo_name=repo_name,
        compose_file=artifacts.compose_path,
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    explicit_profile: str | None = None
    explicit_repo: str | None = None
    force_squid = False

    while args and args[0] in ("-p", "--profile", "-r", "--repo", "--squid"):
        flag = args[0]
        if flag == "--squid":
            force_squid = True
            args = args[1:]
            continue
        if len(args) < 2:
            return _die(f"{flag} requires a value")
        if flag in ("-p", "--profile"):
            explicit_profile = args[1]
        else:
            explicit_repo = args[1]
        args = args[2:]

    if not args:
        cmd, rest = "", []
    else:
        cmd, rest = args[0], args[1:]

    try:
        if cmd in ("-h", "--help", "help"):
            return _print_help(explicit_profile)
        if cmd in ("-V", "--version", "version"):
            print(f"aivory {__version__}")
            return 0

        if cmd == "init":
            fresh = "--fresh" in rest
            pos = [a for a in rest if a != "--fresh"]
            name = pos[0] if pos else "default"
            cwd = Path.cwd().resolve()
            aivory_root = Path(__file__).resolve().parents[2]
            in_aivory_repo = (aivory_root / "pyproject.toml").is_file() and (
                cwd == aivory_root or aivory_root in cwd.parents
            )
            initial_repo = cwd if (cwd / ".git").exists() and not in_aivory_repo else None
            if fresh:
                delete_draft(name)
                draft = None
            else:
                draft = load_draft(name)
                if draft is not None:
                    print(
                        f"aivory: resuming saved draft for '{name}' (use --fresh to start over).",
                        file=sys.stderr,
                    )
            profile = run_wizard(
                default_name=name,
                initial_repo=initial_repo,
                draft_state=draft,
                on_draft_change=lambda st: save_draft(name, st),
                on_reset_draft=lambda: delete_draft(name),
            )
            if profile is None:
                print(
                    f"Draft saved. Re-run `aivory init"
                    f"{'' if name == 'default' else ' ' + name}` to resume "
                    "(or add `--fresh` to start over)."
                )
                return 1
            path = save_profile(profile)
            delete_draft(name)
            if profile.name != name:
                delete_draft(profile.name)
            if get_active_profile() is None or not profile_exists(get_active_profile() or ""):
                set_active_profile(profile.name)
            print(f"Saved profile '{profile.name}' to {path}")
            print("Next steps:")
            print(f"  aivory -p {profile.name} build")
            print(f"  aivory -p {profile.name} doctor")
            return 0

        if cmd == "config":
            fresh = "--fresh" in rest
            pos = [a for a in rest if a != "--fresh"]
            name = pos[0] if pos else explicit_profile
            existing, _ = _resolve_profile(name)
            draft_key = f"edit-{existing.name}"
            if fresh:
                delete_draft(draft_key)
                draft = None
            else:
                draft = load_draft(draft_key)
                if draft is not None:
                    print(
                        f"aivory: resuming edit draft for '{existing.name}' (use --fresh to start over).",
                        file=sys.stderr,
                    )
            updated = run_wizard(
                existing=existing,
                draft_state=draft,
                on_draft_change=lambda st: save_draft(draft_key, st),
                on_reset_draft=lambda: delete_draft(draft_key),
            )
            if updated is None:
                print(
                    f"Edit draft saved. Re-run `aivory config {existing.name}` to resume "
                    "(or add `--fresh` to start over)."
                )
                return 1
            path = save_profile(updated)
            delete_draft(draft_key)
            print(f"Updated profile '{updated.name}' at {path}")
            return 0

        if cmd == "profile":
            return _cmd_profile(explicit_profile, rest)

        # Commands below operate on a resolved profile.
        profile, sdir = _resolve_profile(explicit_profile)

        if cmd == "logs":
            target = rest[0] if rest else None
            tail_args = rest[1:] if len(rest) > 1 else []
            return show_logs(sdir, target, tail_args)

        if cmd == "status":
            if "--no-podman" in rest:
                print(show_status(profile, sdir, check_podman=False))
                return 0
            provider = _ensure_podman_ready(sdir)
            print(show_status(profile, sdir, provider, check_podman=True))
            return 0

        provider = _ensure_podman_ready(sdir)

        if cmd == "build":
            force = "--force" in rest
            _, artifacts = prepare(profile, sdir, scan_keys=True)
            ensure_image(profile, sdir, provider, artifacts, force=force)
            print(f"Built {profile.effective_image()}")
            return 0

        if cmd == "update":
            run_update(profile, sdir, provider)
            return 0

        def _notice_squid() -> None:
            if force_squid and profile.network.internet_access:
                print(
                    "aivory: --squid active for this session (egress restricted via Squid allowlist).",
                    file=sys.stderr,
                )

        if cmd == "doctor":
            agent_arg = rest[0] if rest else None
            if agent_arg and agent_arg not in profile.enabled_agents():
                return _die(f"Agent '{agent_arg}' is not enabled in profile '{profile.name}'.")
            _notice_squid()
            return run_doctor(profile, sdir, provider, agent=agent_arg, force_squid=force_squid)

        if cmd == "proxy-log":
            agent, _ = _pick_agent(profile, rest)
            prepare(profile, sdir)
            return show_proxy_log(sdir, provider, agent)

        if cmd == "db-reset":
            prepare(profile, sdir)
            svc = rest[0] if rest else None
            done = db_reset(profile, sdir, provider, service_id=svc)
            print(f"Reset sandbox volumes for: {', '.join(done)}")
            return 0

        if cmd == "down":
            prepare(profile, sdir)
            return down(sdir, provider)

        if cmd in CLI_SERVICE_MAP:
            prepare(profile, sdir)
            return sidecar_exec(profile, sdir, provider, CLI_SERVICE_MAP[cmd], rest)

        if cmd == "browser":
            _notice_squid()
            return _cmd_browser(
                profile,
                sdir,
                provider,
                rest,
                repo_name=explicit_repo,
                force_squid=force_squid,
            )

        if cmd in ("shell", "bash"):
            agent, _ = _pick_agent(profile, rest)
            _notice_squid()
            _, artifacts = prepare(profile, sdir, force_squid=force_squid)
            ensure_image(profile, sdir, provider, artifacts)
            start_services(
                profile,
                sdir,
                provider,
                agent,
                force_squid=force_squid,
                compose_file=artifacts.compose_path,
            )
            return run_in_container(
                profile,
                sdir,
                provider,
                agent,
                "shell",
                repo_name=explicit_repo,
                compose_file=artifacts.compose_path,
            )

        if cmd == "login":
            agent, _ = _pick_agent(profile, rest)
            _notice_squid()
            _, artifacts = prepare(profile, sdir, force_squid=force_squid)
            ensure_image(profile, sdir, provider, artifacts)
            start_services(
                profile,
                sdir,
                provider,
                agent,
                force_squid=force_squid,
                compose_file=artifacts.compose_path,
            )
            return run_in_container(
                profile,
                sdir,
                provider,
                agent,
                "login",
                repo_name=explicit_repo,
                compose_file=artifacts.compose_path,
            )

        if cmd == "run":
            agent, r_args = _pick_agent(profile, rest)
            if r_args and r_args[0] == "--":
                r_args = r_args[1:]
            if not r_args:
                return _die("usage: aivory run [agent] -- <command...>")
            _notice_squid()
            _, artifacts = prepare(profile, sdir, force_squid=force_squid)
            ensure_image(profile, sdir, provider, artifacts)
            start_services(
                profile,
                sdir,
                provider,
                agent,
                force_squid=force_squid,
                compose_file=artifacts.compose_path,
            )
            return run_in_container(
                profile,
                sdir,
                provider,
                agent,
                "run",
                r_args,
                repo_name=explicit_repo,
                compose_file=artifacts.compose_path,
            )

        if cmd in AGENTS:
            if cmd not in profile.enabled_agents():
                return _die(f"Agent '{cmd}' is not enabled in profile '{profile.name}'.")
            _notice_squid()
            _, artifacts = prepare(profile, sdir, force_squid=force_squid)
            ensure_image(profile, sdir, provider, artifacts)
            start_services(
                profile,
                sdir,
                provider,
                cmd,
                force_squid=force_squid,
                compose_file=artifacts.compose_path,
            )
            return run_in_container(
                profile,
                sdir,
                provider,
                cmd,
                "agent",
                rest,
                repo_name=explicit_repo,
                compose_file=artifacts.compose_path,
            )

        # Bare `aivory [args...]` runs default agent.
        agent = profile.default_agent
        _notice_squid()
        _, artifacts = prepare(profile, sdir, force_squid=force_squid)
        ensure_image(profile, sdir, provider, artifacts)
        start_services(
            profile,
            sdir,
            provider,
            agent,
            force_squid=force_squid,
            compose_file=artifacts.compose_path,
        )
        return run_in_container(
            profile,
            sdir,
            provider,
            agent,
            "agent",
            args,
            repo_name=explicit_repo,
            compose_file=artifacts.compose_path,
        )

    except (AivoryRuntimeError, ValidationError, FileNotFoundError, RuntimeError, ValueError) as exc:
        return _die(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
