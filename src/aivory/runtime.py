"""Host-side Podman & compose orchestration runtime for aivory v2."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Sequence

from .catalog import AGENTS, SERVICES
from .generator import ASSETS_DIR, GeneratedArtifacts, generate_all
from .masks import MaskReport, check_created_readonly_paths, generate_masks
from .schema import Profile
from .ssh import parse_ssh_config_hosts, resolve_ssh_allowed_targets, validate_ssh_key_file

STATEFUL_DB_SERVICES = ("postgres", "mariadb", "mysql", "mongodb", "minio")
ANSI_STRIP_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|\x1b\[[0-9;?]*[A-Za-ln-z]|\x1b[^[]")


class AivoryRuntimeError(RuntimeError):
    """Raised on host runtime or Podman orchestration errors."""


def _compose_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PODMAN_COMPOSE_WARNING_LOGS"] = "false"
    return env


def ensure_not_root() -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        raise AivoryRuntimeError("Run aivory as your own user, not as root (rootless Podman).")


def detect_compose_provider() -> tuple[str, str]:
    if not shutil.which("podman"):
        raise AivoryRuntimeError("podman is not installed (see README.md).")
    proc = subprocess.run(
        ["podman", "compose", "version"],
        env=_compose_env(),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AivoryRuntimeError(
            "podman has no compose provider: install podman-compose (or docker-compose v2)."
        )
    out = (proc.stdout or proc.stderr).strip().splitlines()
    version_line = out[-1] if out else "unknown"
    provider = "podman-compose" if "podman-compose" in (proc.stdout + proc.stderr) else "docker-compose"
    return provider, version_line


def ensure_podman_socket(sdir: Path, provider: str) -> None:
    if provider == "podman-compose":
        return
    uid = os.getuid()
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    sock = Path(xdg_runtime) / "podman" / "podman.sock"
    if sock.exists():
        return
    if shutil.which("systemctl"):
        subprocess.run(
            ["systemctl", "--user", "start", "podman.socket"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    if not sock.exists():
        sock.parent.mkdir(parents=True, exist_ok=True)
        log_path = sdir / "podman-service.log"
        with log_path.open("ab") as logf:
            subprocess.Popen(
                ["podman", "system", "service", "--time=0", f"unix://{sock}"],
                stdout=logf,
                stderr=logf,
                start_new_session=True,
            )
        for _ in range(10):
            if sock.exists():
                break
            time.sleep(0.5)
    if not sock.exists():
        raise AivoryRuntimeError(f"Podman API socket not available: {sock}")


def compose_cmd(
    sdir: Path,
    provider: str,
    *args: str,
    compose_file: Path | None = None,
) -> list[str]:
    cmd = ["podman", "compose"]
    if provider != "podman-compose":
        cmd.extend(["--project-directory", str(sdir)])
    cf = compose_file if compose_file is not None else sdir / "compose.yml"
    cmd.extend([
        "-f", str(cf),
        "-f", str(sdir / "compose.masks.yml"),
        *args,
    ])
    return cmd


def resolve_workdir(
    profile: Profile,
    cwd: Path | None = None,
    *,
    repo_name: str | None = None,
) -> str:
    if repo_name is not None:
        for repo in profile.repos:
            rname = repo.resolved_name()
            if rname == repo_name:
                base = repo.resolved_mount_path()
                return f"{base}/{repo.workdir.strip('/')}" if repo.workdir else base
        avail = ", ".join(r.resolved_name() for r in profile.repos)
        raise AivoryRuntimeError(
            f"Repository '{repo_name}' is not in profile '{profile.name}'. Available: {avail}."
        )
    cur = (cwd if cwd is not None else Path.cwd()).resolve()
    for repo in profile.repos:
        host_root = Path(repo.path).expanduser().resolve()
        try:
            rel = cur.relative_to(host_root)
            base = repo.resolved_mount_path()
            rel_posix = rel.as_posix()
            return base if rel_posix == "." else f"{base}/{rel_posix}"
        except ValueError:
            continue
    if len(profile.repos) == 1:
        r0 = profile.repos[0]
        base = r0.resolved_mount_path()
        return f"{base}/{r0.workdir.strip('/')}" if r0.workdir else base
    return "/workspace"


def read_agents_stamp(sdir: Path) -> str:
    stamp_path = sdir / "agents.stamp"
    if stamp_path.is_file():
        val = stamp_path.read_text(encoding="utf-8").strip()
        if val:
            return val
    return "0"


def prepare(
    profile: Profile,
    sdir: Path,
    *,
    scan_keys: bool = False,
    assets_dir: Path = ASSETS_DIR,
    force_squid: bool = False,
) -> tuple[MaskReport, GeneratedArtifacts]:
    sdir.mkdir(parents=True, exist_ok=True)
    use_squid_override = force_squid and profile.network.internet_access
    eff_profile = profile.with_squid_override() if use_squid_override else profile
    compose_filename = "compose.squid.yml" if use_squid_override else "compose.yml"
    generated_subdir = "generated-squid" if use_squid_override else "generated"
    report = generate_masks(eff_profile, sdir, scan_keys=scan_keys)
    artifacts = generate_all(
        eff_profile,
        sdir,
        assets_dir=assets_dir,
        agents_stamp=read_agents_stamp(sdir),
        compose_filename=compose_filename,
        generated_subdir=generated_subdir,
    )
    for w in report.warnings:
        print(f"aivory: {w}", file=sys.stderr)
    return report, artifacts


def image_is_current(profile: Profile, sdir: Path, artifacts: GeneratedArtifacts) -> bool:
    fp_path = sdir / "image.fingerprint"
    if not fp_path.is_file():
        return False
    if fp_path.read_text(encoding="utf-8").strip() != artifacts.image_fingerprint:
        return False
    proc = subprocess.run(
        ["podman", "image", "exists", profile.effective_image()],
        check=False,
    )
    return proc.returncode == 0


def ensure_image(
    profile: Profile,
    sdir: Path,
    provider: str,
    artifacts: GeneratedArtifacts,
    *,
    force: bool = False,
    pull: bool = False,
) -> None:
    if not force and not pull and image_is_current(profile, sdir, artifacts):
        return
    enabled = profile.enabled_agents()
    if not enabled:
        raise AivoryRuntimeError("No agents enabled in profile.")
    pull_args: list[str] = []
    if pull:
        pull_args = ["--pull=always"] if provider == "podman-compose" else ["--pull"]
    print(
        f"aivory: building sandbox image '{profile.effective_image()}' "
        "(this can take several minutes the first time)...",
        file=sys.stderr,
    )
    cmd = compose_cmd(sdir, provider, "build", *pull_args, enabled[0])
    proc = subprocess.run(cmd, env=_compose_env(), stderr=None, check=False)
    if proc.returncode != 0:
        raise AivoryRuntimeError("Image build failed.")
    (sdir / "image.fingerprint").write_text(artifacts.image_fingerprint + "\n", encoding="utf-8")


def start_services(
    profile: Profile,
    sdir: Path,
    provider: str,
    agent: str,
    *,
    force_squid: bool = False,
    compose_file: Path | None = None,
    use_strata: bool = False,
) -> None:
    use_squid = force_squid or (not profile.network.internet_access and not use_strata)
    targets = ([f"proxy-{agent}"] if use_squid else []) + list(profile.enabled_services())
    if not targets:
        return
    cmd = compose_cmd(sdir, provider, "up", "-d", *targets, compose_file=compose_file)
    proc = subprocess.run(cmd, env=_compose_env(), text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout).strip()
        if output:
            print(output, file=sys.stderr)
        raise AivoryRuntimeError("Could not start proxy / sidecar services.")


class ClipboardBridge:
    """Host-side image-only clipboard bridge lifecycle manager."""

    def __init__(self, profile: Profile, sdir: Path, interactive: bool, mode: str) -> None:
        self.profile = profile
        self.sdir = sdir
        self.enabled = (
            profile.features.clipboard_images
            and interactive
            and mode in ("agent", "shell")
            and bool(shutil.which("python3"))
        )
        self._proc: subprocess.Popen[bytes] | None = None
        self._host_sock: Path | None = None
        self.container_sock: str | None = None

    def __enter__(self) -> str | None:
        if not self.enabled:
            return None
        bridge_script = ASSETS_DIR / "clipboard_bridge.py"
        if not bridge_script.is_file():
            return None
        check = subprocess.run(
            ["python3", "-I", str(bridge_script), "--check"],
            capture_output=True,
            text=True,
            check=False,
        )
        if check.returncode == 2:
            return None
        if check.returncode != 0:
            msg = check.stderr.strip()
            if msg:
                print(f"aivory: {msg}", file=sys.stderr)
            return None

        clip_dir = self.sdir / "clipboard"
        clip_dir.mkdir(parents=True, exist_ok=True)
        sock_name = f"clip-{os.getpid()}.sock"
        self._host_sock = clip_dir / sock_name
        self._proc = subprocess.Popen(
            ["python3", "-I", str(bridge_script), str(self._host_sock)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(20):
            if self._host_sock.exists():
                self.container_sock = f"/var/lib/aivory-clipboard/{sock_name}"
                return self.container_sock
            time.sleep(0.1)
        self.__exit__(None, None, None)
        return None

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
            self._proc = None
        if self._host_sock is not None:
            try:
                self._host_sock.unlink()
            except FileNotFoundError:
                pass
            self._host_sock = None
        self.container_sock = None


class SshBridge:
    """Host-side isolated ssh-agent and allowlisted SSH tunnel lifecycle manager."""

    def __init__(self, profile: Profile, sdir: Path) -> None:
        self.profile = profile
        self.sdir = sdir
        self._agent_proc: subprocess.Popen[bytes] | None = None
        self._agent_sock: Path | None = None
        self._tunnel_proc: subprocess.Popen[bytes] | None = None
        self._tunnel_sock: Path | None = None
        self._allowlist_file: Path | None = None

    def __enter__(self) -> dict[str, str]:
        if not self.profile.ssh.enabled:
            return {}
        ssh_dir = self.sdir / "ssh"
        ssh_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(ssh_dir, 0o700)

        env_out: dict[str, str] = {}
        try:
            if self.profile.ssh.mode == "agent":
                if not shutil.which("ssh-agent") or not shutil.which("ssh-add"):
                    raise AivoryRuntimeError("openssh-client (ssh-agent / ssh-add) is not installed on the host.")
                key_p = Path(self.profile.ssh.key_path).expanduser().resolve()
                try:
                    validate_ssh_key_file(key_p, require_strict_perms=True)
                except RuntimeError as exc:
                    raise AivoryRuntimeError(str(exc)) from exc

                agent_sock = ssh_dir / f"agent-{os.getpid()}.sock"
                try:
                    agent_sock.unlink()
                except FileNotFoundError:
                    pass
                clean_env = dict(os.environ)
                clean_env.pop("SSH_AUTH_SOCK", None)
                clean_env.pop("SSH_AGENT_PID", None)
                self._agent_sock = agent_sock
                self._agent_proc = subprocess.Popen(
                    ["ssh-agent", "-D", "-a", str(agent_sock)],
                    env=clean_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                for _ in range(30):
                    if agent_sock.exists():
                        break
                    time.sleep(0.1)
                if not agent_sock.exists():
                    raise AivoryRuntimeError("Could not start isolated host ssh-agent.")

                add_env = {**clean_env, "SSH_AUTH_SOCK": str(agent_sock)}
                add_proc = subprocess.run(["ssh-add", str(key_p)], env=add_env, check=False)
                if add_proc.returncode != 0:
                    raise AivoryRuntimeError(f"ssh-add failed for {key_p}")
                env_out["SSH_AUTH_SOCK"] = f"/var/lib/aivory-ssh/{agent_sock.name}"

            if not self.profile.network.internet_access and self.profile.ssh.allowed_hosts:
                bridge_script = ASSETS_DIR / "ssh_tunnel_bridge.py"
                if bridge_script.is_file() and shutil.which("python3"):
                    _aliases, alias_map = parse_ssh_config_hosts(
                        self.profile.ssh.config_path,
                        self.profile.ssh.config_d_dir,
                    )
                    targets = resolve_ssh_allowed_targets(self.profile.ssh.allowed_hosts, alias_map)
                    allow_path = ssh_dir / f"allowlist-{os.getpid()}.json"
                    allow_path.write_text(
                        json.dumps([[h, p] for h, p in targets]) + "\n",
                        encoding="utf-8",
                    )
                    os.chmod(allow_path, 0o600)
                    self._allowlist_file = allow_path

                    tunnel_sock = ssh_dir / f"tunnel-{os.getpid()}.sock"
                    try:
                        tunnel_sock.unlink()
                    except FileNotFoundError:
                        pass
                    self._tunnel_sock = tunnel_sock
                    self._tunnel_proc = subprocess.Popen(
                        ["python3", "-I", str(bridge_script), str(tunnel_sock), str(allow_path)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    for _ in range(30):
                        if tunnel_sock.exists():
                            break
                        time.sleep(0.1)
                    if not tunnel_sock.exists():
                        raise AivoryRuntimeError("Could not start host SSH tunnel bridge.")
                    env_out["AIVORY_SSH_TUNNEL_SOCK"] = f"/var/lib/aivory-ssh/{tunnel_sock.name}"
        except Exception:
            self.__exit__(None, None, None)
            raise

        return env_out

    def __exit__(self, exc_type, exc, tb) -> None:
        for proc_attr in ("_agent_proc", "_tunnel_proc"):
            proc = getattr(self, proc_attr)
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                setattr(self, proc_attr, None)
        for path_attr in ("_agent_sock", "_tunnel_sock", "_allowlist_file"):
            p = getattr(self, path_attr)
            if p is not None:
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
                setattr(self, path_attr, None)


class StrataBridge:
    """Host-side Unix-socket bridge forwarding to local host Strata inference."""

    def __init__(self, profile: Profile, sdir: Path, *, enabled: bool = False) -> None:
        self.profile = profile
        self.sdir = sdir
        self.enabled = enabled
        self._proc: subprocess.Popen[bytes] | None = None
        self._host_sock: Path | None = None

    def __enter__(self) -> dict[str, str]:
        if not self.enabled:
            return {}
        from . import strata as strata_mod

        port = self.profile.strata.port
        if not strata_mod.is_strata_reachable(port):
            if self.profile.strata.auto_start:
                strata_mod.ensure_strata_running(self.profile)
            else:
                raise AivoryRuntimeError(
                    f"Strata is not reachable on 127.0.0.1:{port}. "
                    "Start it with `aivory strata up` or set `strata.auto_start = true`."
                )

        models = strata_mod.query_strata_models(port)
        model_id = (
            models[0]
            if models
            else (self.profile.strata.model.strip() or "strata-local")
        )

        bridge_script = ASSETS_DIR / "strata_bridge.py"
        if not bridge_script.is_file():
            raise AivoryRuntimeError(f"Missing Strata bridge script: {bridge_script}")
        if not shutil.which("python3"):
            raise AivoryRuntimeError("python3 is required on the host to run the Strata bridge.")

        strata_dir = self.sdir / "strata"
        strata_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(strata_dir, 0o700)
        sock_name = f"strata-{os.getpid()}.sock"
        sock_path = strata_dir / sock_name
        try:
            sock_path.unlink()
        except FileNotFoundError:
            pass

        self._host_sock = sock_path
        self._proc = subprocess.Popen(
            ["python3", "-I", str(bridge_script), str(sock_path), str(port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(30):
                if sock_path.exists():
                    return {
                        "AIVORY_STRATA": "1",
                        "AIVORY_STRATA_PORT": str(port),
                        "AIVORY_STRATA_SOCK": f"/var/lib/aivory-strata/{sock_name}",
                        "AIVORY_STRATA_MODEL": model_id,
                    }
                if self._proc.poll() is not None:
                    break
                time.sleep(0.1)
            raise AivoryRuntimeError("Could not start host Strata Unix-socket bridge.")
        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._proc is not None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
            self._proc = None
        if self._host_sock is not None:
            try:
                self._host_sock.unlink()
            except FileNotFoundError:
                pass
            self._host_sock = None


def run_in_container(
    profile: Profile,
    sdir: Path,
    provider: str,
    agent: str,
    mode: str,
    args: Sequence[str] = (),
    *,
    extra_env: dict[str, str] | None = None,
    cwd: Path | None = None,
    repo_name: str | None = None,
    compose_file: Path | None = None,
    force_squid: bool = False,
    use_strata: bool = False,
) -> int:
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    tflag = [] if interactive else ["-T"]
    env_flags: list[str] = []
    if extra_env:
        for k, v in extra_env.items():
            env_flags.extend(["-e", f"{k}={v}"])

    eff_profile = profile.with_squid_override() if (force_squid and profile.network.internet_access) else profile
    with (
        ClipboardBridge(profile, sdir, interactive, mode) as clip_sock,
        SshBridge(eff_profile, sdir) as ssh_env,
        StrataBridge(profile, sdir, enabled=use_strata) as strata_env,
    ):
        if clip_sock:
            env_flags.extend(["-e", f"AIVORY_CLIPBOARD_SOCK={clip_sock}"])
        for k, v in ssh_env.items():
            env_flags.extend(["-e", f"{k}={v}"])
        for k, v in strata_env.items():
            env_flags.extend(["-e", f"{k}={v}"])
        wdir = resolve_workdir(profile, cwd=cwd, repo_name=repo_name)
        cmd = compose_cmd(
            sdir,
            provider,
            "run",
            "--rm",
            *tflag,
            *env_flags,
            "-w",
            wdir,
            agent,
            mode,
            *args,
            compose_file=compose_file,
        )
        proc = subprocess.run(cmd, env=_compose_env(), check=False)
        rc = proc.returncode

    for w in check_created_readonly_paths(profile, sdir):
        print(f"aivory: {w}", file=sys.stderr)
    return rc


def run_browser(
    profile: Profile,
    sdir: Path,
    provider: str,
    agent: str,
    *,
    print_mode: bool = False,
    record: bool = False,
    slowmo: int | None = None,
    open_viewer: bool = True,
    prompt: str = "",
    repo_name: str | None = None,
    compose_file: Path | None = None,
    force_squid: bool = False,
    use_strata: bool = False,
) -> int:
    if not profile.features.browser_live:
        raise AivoryRuntimeError(
            "Live browser is disabled in this profile. Enable `browser_live` via `aivory config`."
        )
    if print_mode and not prompt:
        raise AivoryRuntimeError("--print requires a prompt.")

    agent_args: list[str] = []
    if print_mode:
        if agent in ("claude", "agy"):
            agent_args = ["-p", prompt]
        else:
            agent_args = ["exec", prompt]
    elif prompt:
        agent_args = ["-i", prompt] if agent == "agy" else [prompt]

    env = _compose_env()
    env["BROWSER_VIEW_AGENT"] = agent
    up_cmd = compose_cmd(sdir, provider, "up", "-d", "browser-view", compose_file=compose_file)
    up_proc = subprocess.run(up_cmd, env=env, text=True, capture_output=True, check=False)
    if up_proc.returncode != 0:
        raise AivoryRuntimeError(f"Could not start browser viewer: {up_proc.stderr or up_proc.stdout}")

    url = (
        f"http://127.0.0.1:{profile.features.browser_port}/vnc.html"
        "?autoconnect=1&reconnect=1&reconnect_delay=1000&resize=scale&view_only=1"
    )
    print(f"aivory: watch the browser at: {url}", file=sys.stderr)
    print("aivory: (view only: remove view_only=1 from the URL to take over)", file=sys.stderr)
    if open_viewer and shutil.which("xdg-open"):
        subprocess.Popen(
            ["bash", "-c", f"sleep 2; xdg-open {url!r} >/dev/null 2>&1"],
            start_new_session=True,
        )

    extra_env = {
        "AIVORY_BROWSER": "1",
        "AIVORY_BROWSER_RECORD": "1" if record else "0",
    }
    if slowmo is not None:
        extra_env["AIVORY_BROWSER_SLOWMO"] = str(slowmo)
    try:
        return run_in_container(
            profile,
            sdir,
            provider,
            agent,
            "agent",
            agent_args,
            extra_env=extra_env,
            repo_name=repo_name,
            compose_file=compose_file,
            force_squid=force_squid,
            use_strata=use_strata,
        )
    finally:
        subprocess.run(
            compose_cmd(sdir, provider, "stop", "browser-view", compose_file=compose_file),
            env=_compose_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if record:
            print(
                f"aivory: recordings saved under {sdir / 'browser' / agent / 'recordings'}",
                file=sys.stderr,
            )


def sidecar_exec(
    profile: Profile,
    sdir: Path,
    provider: str,
    service_id: str,
    cli_args: Sequence[str] = (),
) -> int:
    if not profile.features.db_cli:
        raise AivoryRuntimeError("db_cli feature is disabled in this profile.")
    if service_id not in profile.enabled_services():
        raise AivoryRuntimeError(f"Service '{service_id}' is not enabled in profile '{profile.name}'.")
    spec = SERVICES[service_id]
    scfg = profile.services[service_id]
    if not spec.cli_cmd:
        raise AivoryRuntimeError(f"Service '{service_id}' has no interactive CLI configured.")

    up_proc = subprocess.run(
        compose_cmd(sdir, provider, "up", "-d", service_id),
        env=_compose_env(),
        text=True,
        capture_output=True,
        check=False,
    )
    if up_proc.returncode != 0:
        raise AivoryRuntimeError(f"Could not start '{service_id}': {up_proc.stderr or up_proc.stdout}")

    # Wait for service readiness.
    user = scfg.user or spec.default_user
    password = scfg.password or spec.default_password
    db = scfg.databases[0] if scfg.databases else spec.default_database
    ready = list(spec.ready_cmd)
    if service_id == "postgres" and user:
        ready.extend(["-U", user])
    if ready:
        for _ in range(30):
            chk = subprocess.run(
                compose_cmd(sdir, provider, "exec", "-T", service_id, *ready),
                env=_compose_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if chk.returncode == 0:
                break
            time.sleep(1)

    cli = list(spec.cli_cmd)
    if service_id == "postgres":
        if user:
            cli.extend(["-U", user])
        if db and not any(a.startswith("-d") or a == "--dbname" for a in cli_args):
            cli.extend(["-d", db])
    elif service_id in ("mariadb", "mysql"):
        if user:
            cli.extend(["-u", user])
        if password:
            cli.append(f"-p{password}")
        if db and not any(not a.startswith("-") for a in cli_args):
            cli.append(db)
    elif service_id == "mongodb":
        if user:
            cli.extend(["-u", user])
        if password:
            cli.extend(["-p", password])
        if db:
            cli.append(db)

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    tflag = [] if interactive else ["-T"]
    cmd = compose_cmd(sdir, provider, "exec", *tflag, service_id, *cli, *cli_args)
    return subprocess.run(cmd, env=_compose_env(), check=False).returncode


def run_doctor(
    profile: Profile,
    sdir: Path,
    provider: str,
    agent: str | None = None,
    *,
    force_squid: bool = False,
    use_strata: bool = False,
) -> int:
    agents = [agent] if agent else profile.enabled_agents()
    _, artifacts = prepare(profile, sdir, scan_keys=True, force_squid=force_squid)
    ensure_image(profile, sdir, provider, artifacts)
    eff_profile = profile.with_squid_override() if (force_squid and profile.network.internet_access) else profile
    rc = 0
    for aid in agents:
        start_services(
            profile,
            sdir,
            provider,
            aid,
            force_squid=force_squid,
            compose_file=artifacts.compose_path,
            use_strata=use_strata,
        )
        with (
            SshBridge(eff_profile, sdir) as ssh_env,
            StrataBridge(profile, sdir, enabled=use_strata) as strata_env,
        ):
            env_flags: list[str] = []
            for k, v in ssh_env.items():
                env_flags.extend(["-e", f"{k}={v}"])
            for k, v in strata_env.items():
                env_flags.extend(["-e", f"{k}={v}"])
            cmd = compose_cmd(
                sdir,
                provider,
                "run",
                "--rm",
                "-T",
                *env_flags,
                aid,
                "doctor",
                compose_file=artifacts.compose_path,
            )
            proc = subprocess.run(cmd, env=_compose_env(), check=False)
            if proc.returncode != 0:
                rc = 1
        print()
    return rc


def run_update(profile: Profile, sdir: Path, provider: str) -> None:
    _, _ = prepare(profile, sdir)
    pull_targets = [f"proxy-{aid}" for aid in profile.enabled_agents()] + profile.enabled_services()
    print("aivory: pulling latest proxy and sidecar images...", file=sys.stderr)
    proc = subprocess.run(
        compose_cmd(sdir, provider, "pull", *pull_targets),
        env=_compose_env(),
        check=False,
    )
    if proc.returncode != 0:
        raise AivoryRuntimeError("Could not pull proxy / sidecar images.")
    stamp = str(int(time.time()))
    (sdir / "agents.stamp").write_text(stamp + "\n", encoding="utf-8")
    _, artifacts = prepare(profile, sdir)
    ensure_image(profile, sdir, provider, artifacts, force=True, pull=True)


def db_reset(profile: Profile, sdir: Path, provider: str, service_id: str | None = None) -> list[str]:
    enabled = profile.enabled_services()
    if service_id:
        if service_id not in enabled:
            raise AivoryRuntimeError(f"Service '{service_id}' is not enabled in profile '{profile.name}'.")
        targets = [service_id]
    else:
        targets = [s for s in enabled if s in STATEFUL_DB_SERVICES]
    if not targets:
        raise AivoryRuntimeError("No stateful database services enabled to reset.")

    reset_done: list[str] = []
    for sid in targets:
        rm_cmd = ["down", sid] if provider == "podman-compose" else ["rm", "-sf", sid]
        subprocess.run(
            compose_cmd(sdir, provider, *rm_cmd),
            env=_compose_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        vol_name = f"aivory-{profile.name}_svc_{sid}"
        subprocess.run(
            ["podman", "volume", "rm", "-f", vol_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        reset_done.append(sid)
    return reset_done


def show_logs(sdir: Path, target: str | None = None, tail_args: Sequence[str] = ()) -> int:
    log_dir = sdir / "logs"
    if not target:
        logs = sorted(log_dir.glob("*.log")) if log_dir.is_dir() else []
        if not logs:
            print("aivory: no logs yet (run `make <target>` inside the sandbox).", file=sys.stderr)
            return 0
        print(f"{'target':<20} {'size':>8}")
        for lf in logs:
            print(f"{lf.stem:<20} {lf.stat().st_size:>8}")
        print("\nfollow one with: aivory logs <target>")
        return 0

    if not re.match(r"^[A-Za-z0-9_.-]+$", target):
        raise AivoryRuntimeError(f"Invalid log target name: {target}")
    log_path = log_dir / f"{target}.log"
    if not log_path.is_file():
        print(f"aivory: no output for '{target}' yet (waiting, Ctrl-C to stop)", file=sys.stderr)
    proc = subprocess.Popen(
        ["tail", "-n", "100", "-F", *tail_args, str(log_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        errors="replace",
    )
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(ANSI_STRIP_RE.sub("", line))
            sys.stdout.flush()
    except KeyboardInterrupt:
        pass
    finally:
        proc.terminate()
        proc.wait()
    return 0


def show_proxy_log(sdir: Path, provider: str, agent: str) -> int:
    cmd = compose_cmd(sdir, provider, "logs", f"proxy-{agent}")
    return subprocess.run(cmd, env=_compose_env(), check=False).returncode


def show_status(
    profile: Profile,
    sdir: Path,
    provider: str | None = None,
    *,
    check_podman: bool = True,
) -> str:
    report, artifacts = prepare(profile, sdir)
    lines = [
        f"profile       : {profile.name}",
        f"default agent : {profile.default_agent}",
        f"agents        : {', '.join(profile.enabled_agents())}",
        "repositories  :",
    ]
    for r in profile.repos:
        wd = f" (workdir: {r.workdir})" if r.workdir else ""
        mp = f" -> container:{r.resolved_mount_path()}" if r.mount_path else ""
        ov = f" (overlay: {r.overlay_dir})" if r.overlay_dir else ""
        lines.append(f"  - {r.resolved_name()} [{r.mode}] -> {r.path}{mp}{wd}{ov}")
    if profile.mounts:
        lines.append("extra mounts  :")
        for m in profile.mounts:
            desc = f" ({m.description})" if m.description else ""
            lines.append(f"  - {m.source} -> {m.resolved_target()} [{m.mode}]{desc}")
    if profile.env:
        lines.append(f"custom env    : {', '.join(sorted(profile.env))}")
    net_desc = (
        "direct internet (--squid to restrict)"
        if profile.network.internet_access
        else "restricted (Squid allowlist)"
    )
    sbx_desc = (
        f"enabled (approval: {profile.sandbox.approval_policy}, "
        f"unsandboxed: {'allow' if profile.sandbox.allow_unsandboxed_commands else 'deny'})"
        if profile.sandbox.enabled
        else "disabled (Podman only)"
    )
    ssh_desc = (
        f"enabled (mode: {profile.ssh.mode}, key: {profile.ssh.key_path or '-'})"
        if profile.ssh.enabled
        else "disabled"
    )
    strata_desc = (
        f"enabled (port: {profile.strata.port}, "
        f"family: {profile.strata.family or '-'}, "
        f"model: {profile.strata.model or '-'}, "
        f"auto_start: {'yes' if profile.strata.auto_start else 'no'})"
        if profile.strata.enabled
        else f"disabled (use --strata with port {profile.strata.port})"
    )
    lines.extend([
        f"toolchains    : {', '.join(profile.effective_toolchains())}",
        f"sidecars      : {', '.join(profile.enabled_services()) or 'none'}",
        f"forwards      : {', '.join(profile.effective_forwards()) or 'none'}",
        f"git mode      : {profile.effective_git_mode()}",
        f"network       : {net_desc}",
        f"inner sandbox : {sbx_desc}",
        f"ssh           : {ssh_desc}",
        f"strata        : {strata_desc}",
        f"browser live  : {'enabled' if profile.features.browser_live else 'disabled'}",
        f"state dir     : {sdir}",
        f"secret masks  : {len(report.dirs_masked)} dirs, {len(report.files_masked)} files, {len(report.readonly_paths)} readonly",
    ])
    if check_podman and provider:
        current = image_is_current(profile, sdir, artifacts)
        lines.append(
            f"image         : {profile.effective_image()} ({'up to date' if current else 'will rebuild'})"
        )
        ps_cmd = (
            [
                "podman", "ps",
                "--filter", f"label=com.docker.compose.project=aivory-{profile.name}",
                "--format", "  {{.Names}}  {{.Status}}",
            ]
            if provider == "podman-compose"
            else compose_cmd(sdir, provider, "ps", "--format", "  {{.Service}}  {{.Status}}")
        )
        ps = subprocess.run(ps_cmd, env=_compose_env(), text=True, capture_output=True, check=False)
        lines.append("running       :")
        if ps.stdout.strip():
            lines.append(ps.stdout.rstrip())
        else:
            lines.append("  (none)")
    return "\n".join(lines)


def down(sdir: Path, provider: str) -> int:
    rc = subprocess.run(
        compose_cmd(sdir, provider, "down"),
        env=_compose_env(),
        check=False,
    ).returncode
    clip_dir = sdir / "clipboard"
    if clip_dir.is_dir():
        for sock in clip_dir.glob("clip-*.sock"):
            try:
                sock.unlink()
            except OSError:
                pass
    ssh_dir = sdir / "ssh"
    if ssh_dir.is_dir():
        for pat in ("agent-*.sock", "tunnel-*.sock", "allowlist-*.json"):
            for f in ssh_dir.glob(pat):
                try:
                    f.unlink()
                except OSError:
                    pass
    strata_dir = sdir / "strata"
    if strata_dir.is_dir():
        for sock in strata_dir.glob("strata-*.sock"):
            try:
                sock.unlink()
            except OSError:
                pass
    return rc
