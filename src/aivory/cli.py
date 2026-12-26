"""Command-line interface for aivory v2."""

from __future__ import annotations

import sys
from pathlib import Path

from . import __version__
from .catalog import AGENTS, SERVICES, STRATA_SUPPORTED_AGENTS
from .profiles import (
    config_dir,
    configs_dir,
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
from .schema import Profile, RepoConfig, ValidationError, parse_service_mount
from .ssh import generate_ssh_keypair
from .uninstall import discover_uninstall_targets, execute_uninstall, format_uninstall_plan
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


def _extract_flag(tokens: list[str], flag: str) -> tuple[bool, list[str]]:
    """Extract a boolean flag before any `--` separator, preserving all other tokens."""
    found = False
    out: list[str] = []
    for idx, tok in enumerate(tokens):
        if tok == "--":
            out.extend(tokens[idx:])
            break
        if tok == flag:
            found = True
        else:
            out.append(tok)
    return found, out


def _check_strata_agent(agent: str, use_strata: bool) -> None:
    if use_strata and agent not in STRATA_SUPPORTED_AGENTS:
        supported = ", ".join(sorted(STRATA_SUPPORTED_AGENTS))
        raise AivoryRuntimeError(
            f"Agent '{agent}' does not support --strata yet. Supported agents: {supported}."
        )


def _cmd_strata(explicit_profile: str | None, rest: list[str]) -> int:
    from . import strata as strata_mod

    sub = rest[0] if rest else "status"
    args = rest[1:]

    if sub in ("-h", "--help", "help"):
        print(
            "Usage: aivory strata <subcommand> [options]\n\n"
            "Subcommands (AMD GPU focus):\n"
            "  setup [--yes] [--dry-run]        Check AMD GPU/drivers and install Strata\n"
            "  doctor                           Show AMD hardware, ROCm/KFD, and Strata report\n"
            "  models [--family F] [--context C] [--refresh] [--no-plan]\n"
            "                                   List candidate models sized for your VRAM/RAM\n"
            "  presets                          List saved Strata presets (`strata launch --list-presets`)\n"
            "  use <model> [--family F] [--context C] [--port P]\n"
            "  use <family> <model> [--context C] [--port P]\n"
            "  use --preset <name> [--port P]\n"
            "                                   Save Strata model/preset settings into the active profile\n"
            "  up                               Start Strata server on the host\n"
            "  down                             Stop Strata server on the host\n"
            "  monitor [--web]                  Open Strata TUI monitor or web dashboard\n"
            "  status                           Show Strata server status and loaded model"
        )
        return 0

    if sub == "doctor":
        hw = strata_mod.detect_amd_hardware()
        port = 8080
        try:
            profile, _ = _resolve_profile(explicit_profile)
            port = profile.strata.port
        except (AivoryRuntimeError, FileNotFoundError, ValidationError):
            pass
        print(strata_mod.format_amd_doctor_report(hw, port=port))
        return 0

    if sub == "setup":
        assume_yes = False
        dry_run = False
        for tok in args:
            if tok in ("-y", "--yes"):
                assume_yes = True
            elif tok == "--dry-run":
                dry_run = True
            else:
                return _die(f"strata setup: unknown option {tok}")
        if not dry_run:
            ensure_not_root()
        return strata_mod.run_strata_setup(assume_yes=assume_yes, dry_run=dry_run)

    if sub == "models":
        family: str | None = None
        context = "32k"
        use_plan = True
        refresh = False
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--family" and i + 1 < len(args):
                family = args[i + 1]; i += 2
            elif tok == "--context" and i + 1 < len(args):
                context = args[i + 1]; i += 2
            elif tok == "--refresh":
                refresh = True; i += 1
            elif tok == "--no-plan":
                use_plan = False; i += 1
            else:
                return _die(f"strata models: unknown option {tok}")
        hw = strata_mod.detect_amd_hardware()
        print(
            strata_mod.format_models_table(
                hw,
                family=family,
                context=context,
                use_plan=use_plan,
                refresh=refresh,
            )
        )
        return 0

    if sub == "presets":
        print(strata_mod.list_strata_presets())
        return 0

    if sub == "use":
        positional: list[str] = []
        preset: str | None = None
        family_opt: str | None = None
        context: str | None = None
        port: int | None = None
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--preset" and i + 1 < len(args):
                preset = args[i + 1]; i += 2
            elif tok == "--family" and i + 1 < len(args):
                family_opt = args[i + 1]; i += 2
            elif tok == "--context" and i + 1 < len(args):
                context = args[i + 1]; i += 2
            elif tok == "--port" and i + 1 < len(args):
                port = int(args[i + 1]); i += 2
            elif tok.startswith("-"):
                return _die(f"strata use: unknown option {tok}")
            else:
                positional.append(tok); i += 1

        profile, _ = _resolve_profile(explicit_profile)
        if preset is not None:
            if positional:
                return _die("usage: aivory strata use --preset <name> [--port P]")
            profile.strata.enabled = True
            profile.strata.preset = preset
            if port is not None:
                profile.strata.port = port
            path = save_profile(profile)
            print(
                f"Saved Strata config to {path}: "
                f"preset={profile.strata.preset} port={profile.strata.port}"
            )
            return 0

        if len(positional) == 1:
            family = family_opt if family_opt is not None else ""
            model = positional[0]
        elif len(positional) == 2 and family_opt is None:
            family = positional[0]
            model = positional[1]
        else:
            return _die(
                "usage: aivory strata use <model> [--family F] [--context C] [--port P] "
                "| <family> <model> [--context C] [--port P] "
                "| --preset <name> [--port P]"
            )

        profile.strata.enabled = True
        profile.strata.preset = ""
        profile.strata.family = family
        profile.strata.model = model
        if context is not None:
            profile.strata.context = context
        if port is not None:
            profile.strata.port = port
        path = save_profile(profile)
        print(
            f"Saved Strata config to {path}: "
            f"family={profile.strata.family or '-'} model={profile.strata.model} "
            f"context={profile.strata.context} port={profile.strata.port}"
        )
        return 0

    if sub == "up":
        profile, _ = _resolve_profile(explicit_profile)
        strata_mod.start_strata(profile)
        return 0

    if sub == "down":
        profile, _ = _resolve_profile(explicit_profile)
        strata_mod.stop_strata(profile)
        return 0

    if sub == "monitor":
        web = False
        for tok in args:
            if tok == "--web":
                web = True
            else:
                return _die(f"strata monitor: unknown option {tok}")
        port = 8080
        try:
            profile, _ = _resolve_profile(explicit_profile)
            port = profile.strata.port
        except (AivoryRuntimeError, FileNotFoundError, ValidationError):
            pass
        return strata_mod.open_strata_monitor(port=port, web=web)

    if sub == "status":
        profile, _ = _resolve_profile(explicit_profile)
        print(strata_mod.format_strata_status(profile))
        return 0

    return _die(f"unknown strata subcommand: {sub}")


def _print_help(explicit_profile: str | None) -> int:
    lines = [
        f"aivory {__version__} — polymorphic rootless Podman sandbox for coding agents",
        "",
        "Usage: aivory [-p <profile>] [-r <repo>] [--squid] [--strata] <command> [args...]",
        "",
        "Global options:",
        "  -p, --profile <name>           Select profile",
        "  -r, --repo <name>              Select initial repository",
        "  --squid                        Force Squid egress restriction for this session only",
        "  --strata                       Connect agent to local host Strata inference server",
        "",
        "Profile & setup:",
        "  init [name] [--fresh]          Create a profile with the TUI wizard (resumes draft)",
        "  config [name] [--fresh]        Edit an existing profile with the TUI wizard",
        "  profile list                   List configured profiles",
        "  profile use <name>             Set the active profile",
        "  profile show [name]            Show profile summary",
        "  profile delete <name>          Delete a profile",
        "  profile add-repo <path> [--name N] [--ro|--rw] [--workdir W] [--mount-path P] [--overlay-dir D]",
        "  profile rm-repo <name>         Remove a repository from the profile",
        "  ssh-keygen [profile] [--out P] [--passphrase] [--force]",
        "                                 Generate a dedicated ed25519 SSH key for the agent",
        "  strata setup|doctor|models|presets|use|up|down|monitor|status",
        "                                 Manage local host Strata inference (AMD GPUs)",
        "",
        "Session & tools:",
        "  [claude|codex|agy|opencode] [--strata] [args...]",
        "                                 Start default or selected agent",
        "  login [agent]                  Log in again (API key or account)",
        "  shell|bash [agent] [--strata]  Interactive bash inside the sandbox",
        "  run [agent] [--strata] -- <cmd...>  Run one command inside the sandbox",
        "  browser [agent] [opts] [prompt]  Agent with live noVNC browser",
        "  psql|mariadb|mysql|redis|valkey|mongosh [args...]  Sidecar CLI",
        "  logs [target] [tail args...]   Follow logs captured by `make <target>`",
        "  doctor [agent] [--strata]      Run sandbox self-tests",
        "  status                         Show profile status and running containers",
        "  build [--force]                (Re)build the sandbox image",
        "  update                         Pull latest images and update agent CLIs",
        "  proxy-log [agent]              Inspect egress proxy logs",
        "  db-reset [service]             Reset sandbox DB volume",
        "  down                           Stop proxies and sidecars",
        "  uninstall [--yes] [--dry-run]  Remove all aivory containers, volumes, images, config, state, and CLI install",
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


def format_post_config_guide(
    profile: Profile,
    profile_path: Path,
    *,
    updated: bool = False,
) -> str:
    """Return a user-friendly summary of where to place external/sidecar config files."""
    action = "Updated" if updated else "Saved"
    lines: list[str] = [f"{action} profile '{profile.name}' to {profile_path}"]

    enabled_svcs = profile.enabled_services()
    has_ssh_missing = bool(
        profile.ssh.enabled
        and profile.ssh.key_path.strip()
        and not Path(profile.ssh.key_path).expanduser().is_file()
    )
    has_overlays = any(r.overlay_dir.strip() for r in profile.repos)
    has_reqs = bool(profile.toolchain.pip_requirements)
    if enabled_svcs or profile.mounts or has_overlays or has_reqs or has_ssh_missing:
        cfg_root = configs_dir(profile.name)
        lines.extend([
            "",
            "Config & files checklist:",
            f"  Recommended host folder for external/sidecar configs: {cfg_root}/",
            "  (Keep outside repositories; use sandbox credentials only, never production secrets.)",
        ])
        for r in profile.repos:
            if not r.overlay_dir.strip():
                continue
            ov_p = Path(r.overlay_dir).expanduser()
            if ov_p.is_dir():
                count = sum(1 for p in ov_p.rglob("*") if p.is_file())
                lines.append(f"  - repo '{r.resolved_name()}' overlay_dir: {r.overlay_dir} ({count} overlay file(s))")
            else:
                lines.append(f"  - repo '{r.resolved_name()}' overlay_dir: {r.overlay_dir} [missing — create before launch]")
        for req_p in profile.toolchain.pip_requirements:
            rp = Path(req_p).expanduser()
            status = "" if rp.is_file() else " [missing — create before build]"
            lines.append(f"  - pip_requirements: {req_p}{status}")
        for m in profile.mounts:
            src_p = Path(m.source).expanduser()
            status = "" if src_p.exists() else " [missing — create before launch]"
            lines.append(f"  - extra mount: {m.source} -> {m.resolved_target()} [{m.mode}]{status}")

        for sid in enabled_svcs:
            scfg = profile.services[sid]
            spec = SERVICES.get(sid)
            if scfg.init_dir.strip():
                ip = Path(scfg.init_dir).expanduser()
                status = "" if ip.exists() else " [missing — create before launch]"
                lines.append(f"  - service '{sid}' init_dir: {scfg.init_dir}{status}")
            for mspec in scfg.mounts:
                host_raw, c_target, m_mode = parse_service_mount(mspec)
                hp = Path(host_raw).expanduser()
                status = "" if hp.exists() else " [missing — create before launch]"
                lines.append(f"  - service '{sid}' mount: {host_raw} -> {c_target} [{m_mode}]{status}")
            if not scfg.mounts and spec and spec.config_hints:
                hints = ", ".join(spec.config_hints)
                lines.append(
                    f"  - service '{sid}' optional config: put files in {cfg_root / sid}/ "
                    f"and mount in {profile_path} (e.g. {hints})"
                )

        if has_ssh_missing:
            lines.append(
                f"  - SSH private key missing ({profile.ssh.key_path}): run `aivory ssh-keygen {profile.name}`"
            )

    lines.extend([
        "",
        "Next steps:",
        *(
            [f"  aivory ssh-keygen {profile.name}"]
            if has_ssh_missing
            else []
        ),
        f"  aivory -p {profile.name} build",
        f"  aivory -p {profile.name} doctor",
    ])
    return "\n".join(lines)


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
            return _die("usage: aivory profile add-repo <path> [--name N] [--ro|--rw] [--workdir W] [--mount-path P] [--overlay-dir D]")
        profile, _ = _resolve_profile(explicit_profile)
        path = str(Path(rest[0]).expanduser().resolve())
        name = ""
        mode = "rw"
        workdir = ""
        mount_path = ""
        overlay_dir = ""
        i = 1
        while i < len(rest):
            tok = rest[i]
            if tok == "--name" and i + 1 < len(rest):
                name = rest[i + 1]; i += 2
            elif tok == "--workdir" and i + 1 < len(rest):
                workdir = rest[i + 1]; i += 2
            elif tok == "--mount-path" and i + 1 < len(rest):
                mount_path = rest[i + 1]; i += 2
            elif tok == "--overlay-dir" and i + 1 < len(rest):
                overlay_dir = rest[i + 1]; i += 2
            elif tok == "--ro":
                mode = "ro"; i += 1
            elif tok == "--rw":
                mode = "rw"; i += 1
            else:
                return _die(f"unknown option: {tok}")
        profile.repos.append(
            RepoConfig(
                path=path,
                name=name,
                mode=mode,
                workdir=workdir,
                mount_path=mount_path,
                overlay_dir=overlay_dir,
            )
        )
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


def _cmd_uninstall(
    rest: list[str],
    *,
    explicit_profile: str | None,
    explicit_repo: str | None,
    force_squid: bool,
    use_strata: bool = False,
) -> int:
    if explicit_profile or explicit_repo or force_squid or use_strata:
        return _die(
            "uninstall removes all aivory data globally; do not pass -p/--profile, -r/--repo, --squid, or --strata "
            "(use `aivory profile delete <name>` to remove one profile)."
        )

    assume_yes = False
    dry_run = False
    for tok in rest:
        if tok in ("-h", "--help"):
            print(
                "Usage: aivory uninstall [--yes|-y] [--dry-run]\n\n"
                "Remove all aivory Podman containers, pods, volumes, networks, built images,\n"
                "state (~/.local/state/aivory), configuration (~/.config/aivory),\n"
                "CLI launcher symlink, and .venv installation.\n\n"
                "Options:\n"
                "  -y, --yes   Skip confirmation prompt\n"
                "  --dry-run   Show what would be removed without deleting anything"
            )
            return 0
        if tok in ("-y", "--yes"):
            assume_yes = True
        elif tok == "--dry-run":
            dry_run = True
        else:
            return _die(f"uninstall: unknown option {tok}")

    ensure_not_root()
    plan = discover_uninstall_targets()
    if plan.is_empty():
        for w in plan.podman_warnings:
            print(f"aivory: {w}", file=sys.stderr)
        print("Nothing to uninstall.")
        return 0

    print(format_uninstall_plan(plan, dry_run=dry_run))
    if dry_run:
        return 0

    if not assume_yes:
        if not sys.stdin.isatty():
            return _die(
                "refusing to uninstall in non-interactive mode without --yes (or pass --dry-run to preview)."
            )
        try:
            answer = input("Remove all of the above? [y/N] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            return 1
        if answer not in ("y", "yes"):
            print("Aborted.")
            return 1

    result = execute_uninstall(plan)
    for item in result.removed:
        print(f"  {item}")
    for err in result.errors:
        print(f"aivory: {err}", file=sys.stderr)

    if plan.source_dir is not None:
        print(
            f"\nSource directory was not removed. To delete it too:\n  rm -rf {plan.source_dir}"
        )
    elif plan.venv_dir is None:
        print(
            "\nNote: if aivory was installed via pip/pipx in an external environment, "
            "remove it with your package manager (e.g. `pip uninstall aivory`)."
        )

    if result.errors:
        print("Uninstall completed with errors.", file=sys.stderr)
        return 1
    print("aivory has been uninstalled.")
    return 0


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
        force_squid=force_squid,
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    explicit_profile: str | None = None
    explicit_repo: str | None = None
    force_squid = False
    use_strata = False

    while args and args[0] in ("-p", "--profile", "-r", "--repo", "--squid", "--strata"):
        flag = args[0]
        if flag == "--squid":
            force_squid = True
            args = args[1:]
            continue
        if flag == "--strata":
            use_strata = True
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
            print(format_post_config_guide(profile, path, updated=False))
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
            print(format_post_config_guide(updated, path, updated=True))
            return 0

        if cmd == "profile":
            return _cmd_profile(explicit_profile, rest)

        if cmd == "uninstall":
            return _cmd_uninstall(
                rest,
                explicit_profile=explicit_profile,
                explicit_repo=explicit_repo,
                force_squid=force_squid,
                use_strata=use_strata,
            )

        if cmd == "strata":
            return _cmd_strata(explicit_profile, rest)

        if cmd == "ssh-keygen":
            out_path: str | None = None
            passphrase = False
            force = False
            prof_arg: str | None = explicit_profile
            i = 0
            while i < len(rest):
                tok = rest[i]
                if tok == "--out" and i + 1 < len(rest):
                    out_path = rest[i + 1]; i += 2
                elif tok == "--passphrase":
                    passphrase = True; i += 1
                elif tok == "--force":
                    force = True; i += 1
                elif tok.startswith("-"):
                    return _die(f"ssh-keygen: unknown option {tok}")
                else:
                    prof_arg = tok; i += 1
            target_name = prof_arg or get_active_profile() or "default"
            dest = (
                Path(out_path).expanduser()
                if out_path
                else config_dir() / "ssh" / f"{target_name}_ed25519"
            )
            priv_p, pub_p = generate_ssh_keypair(
                dest,
                comment=f"aivory-{target_name}",
                passphrase=passphrase,
                force=force,
            )
            pub_text = pub_p.read_text(encoding="utf-8").strip()
            print(f"Generated dedicated SSH keypair:")
            print(f"  private key : {priv_p}")
            print(f"  public key  : {pub_p}")
            print("")
            print("Public key (add to server ~/.ssh/authorized_keys with restricted permissions):")
            print(f"  {pub_text}")
            print("")
            print("Enable in your profile with `aivory config` (Tab 8. SSH Access) or in TOML:")
            print("  [ssh]")
            print("  enabled = true")
            print(f'  key_path = "{priv_p}"')
            return 0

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
            post_strata, d_rest = _extract_flag(rest, "--strata")
            eff_strata = use_strata or post_strata
            agent_arg = d_rest[0] if d_rest else None
            if agent_arg and agent_arg not in profile.enabled_agents():
                return _die(f"Agent '{agent_arg}' is not enabled in profile '{profile.name}'.")
            if eff_strata:
                for aid in ([agent_arg] if agent_arg else profile.enabled_agents()):
                    _check_strata_agent(aid, eff_strata)
            _notice_squid()
            return run_doctor(
                profile,
                sdir,
                provider,
                agent=agent_arg,
                force_squid=force_squid,
                use_strata=eff_strata,
            )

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
            post_strata, s_rest = _extract_flag(rest, "--strata")
            eff_strata = use_strata or post_strata
            agent, _ = _pick_agent(profile, s_rest)
            _check_strata_agent(agent, eff_strata)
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
                use_strata=eff_strata,
            )
            return run_in_container(
                profile,
                sdir,
                provider,
                agent,
                "shell",
                repo_name=explicit_repo,
                compose_file=artifacts.compose_path,
                force_squid=force_squid,
                use_strata=eff_strata,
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
                force_squid=force_squid,
            )

        if cmd == "run":
            post_strata, r_tokens = _extract_flag(rest, "--strata")
            eff_strata = use_strata or post_strata
            agent, r_args = _pick_agent(profile, r_tokens)
            _check_strata_agent(agent, eff_strata)
            if r_args and r_args[0] == "--":
                r_args = r_args[1:]
            if not r_args:
                return _die("usage: aivory run [agent] [--strata] -- <command...>")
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
                use_strata=eff_strata,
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
                force_squid=force_squid,
                use_strata=eff_strata,
            )

        if cmd in AGENTS:
            if cmd not in profile.enabled_agents():
                return _die(f"Agent '{cmd}' is not enabled in profile '{profile.name}'.")
            post_strata, agent_rest = _extract_flag(rest, "--strata")
            eff_strata = use_strata or post_strata
            _check_strata_agent(cmd, eff_strata)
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
                use_strata=eff_strata,
            )
            return run_in_container(
                profile,
                sdir,
                provider,
                cmd,
                "agent",
                agent_rest,
                repo_name=explicit_repo,
                compose_file=artifacts.compose_path,
                force_squid=force_squid,
                use_strata=eff_strata,
            )

        # Bare `aivory [args...]` runs default agent.
        agent = profile.default_agent
        post_strata, bare_args = _extract_flag(args, "--strata")
        eff_strata = use_strata or post_strata
        _check_strata_agent(agent, eff_strata)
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
            use_strata=eff_strata,
        )
        return run_in_container(
            profile,
            sdir,
            provider,
            agent,
            "agent",
            bare_args,
            repo_name=explicit_repo,
            compose_file=artifacts.compose_path,
            force_squid=force_squid,
            use_strata=eff_strata,
        )

    except (AivoryRuntimeError, ValidationError, FileNotFoundError, RuntimeError, ValueError) as exc:
        return _die(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
