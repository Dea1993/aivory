"""Dedicated SSH identity, config sanitization, and tunnel target helpers for aivory."""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
from pathlib import Path

from .schema import Profile

_STRIP_DIRECTIVES = frozenset({
    "identityfile",
    "identityagent",
    "forwardagent",
    "permitlocalcommand",
    "localcommand",
    "controlpath",
    "controlmaster",
    "controlpersist",
})


def _parse_single_ssh_config(
    text: str,
    aliases: list[str],
    seen_aliases: set[str],
    alias_map: dict[str, tuple[str, int]],
) -> None:
    current_hosts: list[str] = []
    block_hostname: str = ""
    block_port: int = 22

    def flush() -> None:
        for h in current_hosts:
            if any(ch in h for ch in ("*", "?", "!")):
                continue
            low = h.lower()
            if low not in seen_aliases:
                aliases.append(h)
                seen_aliases.add(low)
            target_host = block_hostname or h
            alias_map.setdefault(low, (target_host, block_port))

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Strip inline comment if not inside quotes (best-effort)
        try:
            tokens = shlex.split(line, comments=True)
        except ValueError:
            tokens = line.split()
        if not tokens:
            continue
        key = tokens[0].lower()
        rest = tokens[1:]
        if not rest and "=" in tokens[0]:
            k_part, v_part = tokens[0].split("=", 1)
            key = k_part.lower()
            rest = [v_part]
        if key == "host":
            flush()
            current_hosts = list(rest)
            block_hostname = ""
            block_port = 22
        elif key == "match":
            flush()
            current_hosts = []
            block_hostname = ""
            block_port = 22
        elif key == "hostname" and rest:
            block_hostname = rest[0]
        elif key == "port" and rest and rest[0].isdigit():
            p = int(rest[0])
            if 1 <= p <= 65535:
                block_port = p
    flush()


def parse_ssh_config_hosts(
    config_path: str,
    config_d_dir: str,
) -> tuple[list[str], dict[str, tuple[str, int]]]:
    """Parse concrete Host aliases and (hostname, port) mappings from SSH config files."""
    aliases: list[str] = []
    seen_aliases: set[str] = set()
    alias_map: dict[str, tuple[str, int]] = {}

    if config_path.strip():
        cp = Path(config_path).expanduser()
        if cp.is_file():
            try:
                _parse_single_ssh_config(
                    cp.read_text(encoding="utf-8", errors="replace"),
                    aliases,
                    seen_aliases,
                    alias_map,
                )
            except OSError:
                pass

    if config_d_dir.strip():
        dp = Path(config_d_dir).expanduser()
        if dp.is_dir():
            for child in sorted(dp.iterdir(), key=lambda p: p.name):
                if child.name.startswith("."):
                    continue
                if child.is_symlink() or not child.is_file():
                    continue
                try:
                    _parse_single_ssh_config(
                        child.read_text(encoding="utf-8", errors="replace"),
                        aliases,
                        seen_aliases,
                        alias_map,
                    )
                except OSError:
                    continue

    return sorted(aliases), alias_map


def _parse_host_port(entry: str) -> tuple[str, int]:
    s = entry.strip()
    if s.startswith("[") and "]:" in s:
        host_part, port_part = s.rsplit("]:", 1)
        return host_part[1:], int(port_part)
    if s.startswith("[") and s.endswith("]"):
        return s[1:-1], 22
    if s.count(":") == 1:
        host_part, port_part = s.split(":", 1)
        return host_part, int(port_part)
    return s, 22


def resolve_ssh_allowed_targets(
    allowed_hosts: list[str],
    alias_map: dict[str, tuple[str, int]],
) -> list[tuple[str, int]]:
    """Resolve allowed_hosts entries (including SSH config aliases) into sorted (host, port) pairs."""
    targets: set[tuple[str, int]] = set()
    for raw in allowed_hosts:
        entry = raw.strip()
        if not entry:
            continue
        if ":" in entry:
            host, port = _parse_host_port(entry)
            low = host.lower()
            if low in alias_map:
                resolved_h, _ = alias_map[low]
                targets.add((resolved_h.lower(), port))
            else:
                targets.add((low, port))
        else:
            low = entry.lower()
            if low in alias_map:
                resolved_h, resolved_p = alias_map[low]
                targets.add((resolved_h.lower(), resolved_p))
            else:
                targets.add((low, 22))
    return sorted(targets)


def sanitize_ssh_config_text(
    text: str,
    *,
    config_d_container_dir: str = "/etc/aivory/generated/ssh/config.d",
    strip_proxy_command: bool = False,
) -> tuple[str, bool]:
    """Sanitize an SSH config file for safe use inside the sandbox.

    Strips host identity/agent/local-command directives and rewrites `Include ...config.d/...`
    to point at the staged container `config.d` directory.
    """
    out_lines: list[str] = []
    included_config_d = False
    strip_set = set(_STRIP_DIRECTIVES)
    if strip_proxy_command:
        strip_set.add("proxycommand")

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            out_lines.append(raw_line)
            continue

        m = re.match(r"^([A-Za-z0-9_-]+)\s*(?:=|\s)\s*(.*)$", stripped)
        if not m:
            out_lines.append(raw_line)
            continue

        directive = m.group(1).lower()
        arg = m.group(2).strip()

        if directive in strip_set:
            out_lines.append(f"# aivory stripped: {stripped}")
            continue

        if directive == "include":
            rewritten_parts: list[str] = []
            try:
                inc_tokens = shlex.split(arg)
            except ValueError:
                inc_tokens = arg.split()
            for tok in inc_tokens:
                # Match config.d/foo or ~/.ssh/config.d/* or /abs/path/config.d/*.conf
                cd_match = re.search(r"(?:^|/)config\.d/(.+)$", tok)
                if cd_match:
                    sub = cd_match.group(1).lstrip("/")
                    if ".." not in sub.split("/"):
                        rewritten_parts.append(f"{config_d_container_dir}/{sub}")
                        included_config_d = True
                        continue
            if rewritten_parts:
                indent = raw_line[: len(raw_line) - len(raw_line.lstrip())]
                out_lines.append(f"{indent}Include {' '.join(rewritten_parts)}")
            else:
                out_lines.append(f"# aivory stripped: {stripped}")
            continue

        out_lines.append(raw_line)

    return ("\n".join(out_lines) + "\n") if out_lines else "", included_config_d


def render_ssh_client_config(
    profile: Profile,
    *,
    has_user_config: bool,
    has_config_d: bool,
    user_config_included_d: bool,
    has_known_hosts: bool,
    has_pub_key: bool,
    use_tunnel: bool,
) -> str:
    """Render /etc/aivory/generated/ssh/client_config with Host * invariants at top."""
    lines: list[str] = [
        f"# GENERATED by aivory for profile '{profile.name}' - do not edit.",
        "Host *",
        "    IdentitiesOnly yes",
        "    ForwardAgent no",
        "    PermitLocalCommand no",
        f"    StrictHostKeyChecking {profile.ssh.strict_host_key_checking}",
        "    UserKnownHostsFile /home/agent/.ssh/known_hosts",
    ]
    if has_known_hosts:
        lines.append("    GlobalKnownHostsFile /etc/aivory/generated/ssh/known_hosts")
    if profile.ssh.mode == "mount":
        lines.append("    IdentityFile /etc/aivory/ssh/id_agent")
    elif has_pub_key:
        lines.append("    IdentityFile /etc/aivory/generated/ssh/id_agent.pub")
    if use_tunnel:
        lines.append("    ProxyCommand python3 /opt/aivory/container/tools/ssh_tunnel_client.py %h %p")

    if has_user_config:
        lines.extend(["", "Include /etc/aivory/generated/ssh/user_config"])
    if has_config_d and not user_config_included_d:
        lines.extend(["", "Include /etc/aivory/generated/ssh/config.d/*"])

    return "\n".join(lines) + "\n"


def validate_ssh_key_file(key_path: Path, *, require_strict_perms: bool = True) -> None:
    """Verify the dedicated SSH private key exists, is a regular file, and has 0600-safe perms."""
    if not key_path.exists():
        raise RuntimeError(f"SSH private key not found: {key_path}")
    if not key_path.is_file():
        raise RuntimeError(f"SSH private key must be a regular file: {key_path}")
    if require_strict_perms:
        mode = stat.S_IMODE(os.stat(key_path).st_mode)
        if mode & 0o077:
            raise RuntimeError(
                f"SSH private key '{key_path}' has overly permissive mode {oct(mode)}; "
                f"run `chmod 600 {key_path}`."
            )


def extract_public_key_text(key_path: Path) -> str | None:
    """Return the public key line for key_path, from .pub sibling or ssh-keygen -y."""
    pub_path = Path(str(key_path) + ".pub")
    if pub_path.is_file():
        try:
            text = pub_path.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return text
        except OSError:
            pass
    try:
        proc = subprocess.run(
            ["ssh-keygen", "-y", "-P", "", "-f", str(key_path)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def default_ssh_key_path(profile_name: str, cfg_dir: Path) -> Path:
    """Return the default per-profile dedicated SSH private key path."""
    clean = profile_name.strip() or "default"
    return cfg_dir / "ssh" / f"{clean}_ed25519"


def generate_ssh_keypair(
    dest_path: Path,
    *,
    comment: str,
    passphrase: bool = False,
    force: bool = False,
) -> tuple[Path, Path]:
    """Generate a dedicated ed25519 SSH keypair at dest_path."""
    dest = dest_path.expanduser()
    pub = Path(str(dest) + ".pub")
    if dest.exists() and not force:
        raise FileExistsError(
            f"SSH key already exists at {dest} (pass --force to overwrite)."
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(dest.parent, 0o700)
    if force:
        for p in (dest, pub):
            try:
                p.unlink()
            except FileNotFoundError:
                pass

    cmd = ["ssh-keygen", "-t", "ed25519", "-C", comment, "-f", str(dest)]
    if not passphrase:
        cmd.extend(["-N", ""])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    else:
        proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0 or not dest.is_file() or not pub.is_file():
        err = (getattr(proc, "stderr", "") or "").strip()
        msg = f"ssh-keygen failed for {dest}"
        if err:
            msg += f": {err}"
        raise RuntimeError(msg)
    os.chmod(dest, 0o600)
    os.chmod(pub, 0o644)
    return dest, pub
