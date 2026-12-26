"""Profile schema, validation, effective config helpers, and stdlib TOML I/O."""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from .catalog import (
    AGENTS,
    DEFAULT_MASK_PRESET,
    DEFAULT_PROXY_IMAGE,
    FEATURES,
    SERVICES,
    TOOLCHAINS,
)

PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
VALID_APPROVAL_POLICIES = ("on-request", "untrusted", "never")
VALID_GIT_MODES = ("session", "log-only", "host-ro", "host-rw", "none")
VALID_SSH_MODES = ("agent", "mount")
VALID_SSH_HOST_CHECKING = ("yes", "accept-new")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
FORBIDDEN_MOUNT_TARGETS = (
    "/opt/aivory",
    "/etc/aivory",
    "/etc/claude-code",
    "/etc/codex",
    "/etc/antigravity",
    "/home/agent/.aivory",
    "/var/lib/aivory-ssh",
    "/var/lib/aivory-strata",
    "/var/lib/aivory-memory",
    "/var/lib/aivory-clipboard",
    "/var/lib/aivory-browser",
    "/var/log/aivory",
    "/proc",
    "/sys",
    "/dev",
)
PROTECTED_ENV_KEYS = frozenset({
    "HOME",
    "PATH",
    "AGENT",
    "MODEL",
    "EFFORT",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "https_proxy",
    "http_proxy",
    "NO_PROXY",
    "no_proxy",
    "SSH_AUTH_SOCK",
    "DISPLAY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
})


def _norm_posix_target(target: str) -> str:
    stripped = target.strip()
    if stripped == "/":
        return "/"
    return "/" + stripped.strip("/")


def _is_forbidden_target(target: str) -> bool:
    norm = _norm_posix_target(target)
    if norm == "/":
        return True
    for pfx in FORBIDDEN_MOUNT_TARGETS:
        if norm == pfx or norm.startswith(pfx + "/"):
            return True
    return False


class ValidationError(ValueError):
    """Raised when a Profile fails schema or semantic validation."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        joined = "\n  - ".join(self.errors)
        super().__init__(f"Invalid profile configuration:\n  - {joined}")


@dataclass
class RepoConfig:
    path: str
    name: str = ""
    mode: str = "rw"  # "rw" | "ro"
    workdir: str = ""
    mount_path: str = ""
    overlay_dir: str = ""
    mask_extra_dir_names: list[str] = field(default_factory=list)
    mask_extra_dirs: list[str] = field(default_factory=list)
    mask_extra_file_names: list[str] = field(default_factory=list)
    mask_extra_paths: list[str] = field(default_factory=list)
    mask_extra_readonly_paths: list[str] = field(default_factory=list)
    mask_exclude_dir_names: list[str] = field(default_factory=list)
    mask_exclude_file_names: list[str] = field(default_factory=list)
    mask_exclude_readonly_paths: list[str] = field(default_factory=list)

    def resolved_name(self) -> str:
        if self.name:
            return self.name
        stripped = self.path.rstrip("/")
        return Path(stripped).name if stripped else ""

    def resolved_mount_path(self) -> str:
        if self.mount_path.strip():
            return _norm_posix_target(self.mount_path)
        return f"/workspace/{self.resolved_name()}"


@dataclass
class MountConfig:
    source: str
    target: str
    mode: str = "ro"  # "ro" | "rw"
    apply_masks: bool | None = None
    description: str = ""

    def resolved_target(self) -> str:
        return _norm_posix_target(self.target)


@dataclass
class SshConfig:
    enabled: bool = False
    mode: str = "agent"  # "agent" | "mount"
    key_path: str = ""
    config_path: str = ""
    config_d_dir: str = ""
    known_hosts_path: str = ""
    strict_host_key_checking: str = "accept-new"  # "yes" | "accept-new"
    allowed_hosts: list[str] = field(default_factory=list)


@dataclass
class StrataConfig:
    enabled: bool = False
    port: int = 8080
    preset: str = ""
    family: str = ""
    model: str = ""
    context: str = "32k"
    auto_start: bool = True
    extra_args: list[str] = field(default_factory=list)


@dataclass
class AgentConfig:
    enabled: bool = False
    version: str = "latest"
    model: str = ""
    effort: str = ""


@dataclass
class ToolchainConfig:
    enabled: list[str] = field(default_factory=list)
    versions: dict[str, str] = field(default_factory=dict)
    extra_apt: list[str] = field(default_factory=list)
    extra_pip: list[str] = field(default_factory=list)
    extra_npm: list[str] = field(default_factory=list)
    pip_requirements: list[str] = field(default_factory=list)
    pip_extra_args: list[str] = field(default_factory=list)
    dockerfile_snippet: str = ""


def parse_service_mount(spec: str) -> tuple[str, str, str]:
    """Parse 'host_path:container_path[:ro|rw]' into (host_path, container_path, mode)."""
    raw = spec.strip()
    if not raw or "'" in raw or "\n" in raw or "\t" in raw:
        raise ValueError(f"invalid mount '{spec}': must be non-empty without quotes, newlines, or tabs.")
    parts = raw.split(":")
    if len(parts) == 2:
        host_p, cont_p = parts
        mode = "ro"
    elif len(parts) == 3 and parts[2] in ("ro", "rw"):
        host_p, cont_p, mode = parts
    else:
        raise ValueError(
            f"invalid mount '{spec}': expected 'host_path:container_path[:ro|rw]'."
        )
    host_p = host_p.strip()
    cont_p = cont_p.strip()
    if not host_p:
        raise ValueError(f"invalid mount '{spec}': host path cannot be empty.")
    cp = PurePosixPath(cont_p)
    if not cp.is_absolute() or ".." in cp.parts:
        raise ValueError(
            f"invalid mount '{spec}': container target '{cont_p}' must be absolute without '..'."
        )
    return host_p, cont_p, mode


@dataclass
class ServiceConfig:
    enabled: bool = False
    image: str = ""
    local_port: int | None = None
    extra_ports: dict[str, int] = field(default_factory=dict)
    user: str = ""
    password: str = ""
    databases: list[str] = field(default_factory=list)
    init_dir: str = ""
    env: dict[str, str] = field(default_factory=dict)
    ports: list[int] = field(default_factory=list)
    mounts: list[str] = field(default_factory=list)
    command: list[str] = field(default_factory=list)


@dataclass
class MaskConfig:
    use_default_preset: bool = True
    extra_dir_names: list[str] = field(default_factory=list)
    extra_dirs: list[str] = field(default_factory=list)
    extra_file_names: list[str] = field(default_factory=list)
    extra_paths: list[str] = field(default_factory=list)
    extra_readonly_paths: list[str] = field(default_factory=list)
    exclude_dir_names: list[str] = field(default_factory=list)
    exclude_file_names: list[str] = field(default_factory=list)
    exclude_readonly_paths: list[str] = field(default_factory=list)


@dataclass
class ResourcesConfig:
    mem_limit: str = "4g"
    cpus: str = "4"
    pids_limit: int = 512
    tmp_size: str = "1g"


@dataclass
class FeaturesConfig:
    git_mode: str = "session"  # "session" | "log-only" | "host-ro" | "host-rw" | "none"
    session_git: bool = True
    session_git_max_file_mb: int = 10
    git_log_limit: int = 200
    persistent_memory: bool = True
    clipboard_images: bool = True
    browser_live: bool = False
    browser_port: int = 6080
    browser_slowmo: int = 400
    db_cli: bool = True
    service_logs: bool = True

    def __post_init__(self) -> None:
        if self.git_mode == "session" and not self.session_git:
            self.git_mode = "none"
        else:
            self.session_git = self.git_mode == "session"


@dataclass
class NetworkConfig:
    internet_access: bool = False


@dataclass
class SandboxConfig:
    enabled: bool = True
    auto_allow_bash: bool = True
    allow_unsandboxed_commands: bool = True
    approval_policy: str = "on-request"
    use_default_excluded_commands: bool = True
    excluded_commands: list[str] = field(default_factory=list)
    allow_write: list[str] = field(default_factory=list)
    deny_read: list[str] = field(default_factory=list)
    network_access: bool = False
    allowed_domains: list[str] = field(default_factory=list)
    allow_local_binding: bool = False


def _dedupe_extend(target: list[str], items: list[str] | tuple[str, ...], *, ci: bool = False) -> None:
    seen = {x.lower() if ci else x for x in target}
    for item in items:
        key = item.lower() if ci else item
        if item and key not in seen:
            target.append(item)
            seen.add(key)


def _exclude(target: list[str], items: list[str], *, ci: bool = False) -> list[str]:
    if not items:
        return target
    drop = {x.lower() if ci else x for x in items}
    return [x for x in target if (x.lower() if ci else x) not in drop]


def _default_agents() -> dict[str, AgentConfig]:
    return {
        agent_id: AgentConfig(
            enabled=(agent_id == "claude"),
            version=spec.default_version,
            model=spec.default_model,
        )
        for agent_id, spec in AGENTS.items()
    }


@dataclass
class Profile:
    name: str
    default_agent: str = "claude"
    image: str = ""
    proxy_image: str = DEFAULT_PROXY_IMAGE
    repos: list[RepoConfig] = field(default_factory=list)
    agents: dict[str, AgentConfig] = field(default_factory=_default_agents)
    toolchain: ToolchainConfig = field(default_factory=ToolchainConfig)
    services: dict[str, ServiceConfig] = field(default_factory=dict)
    masks: MaskConfig = field(default_factory=MaskConfig)
    resources: ResourcesConfig = field(default_factory=ResourcesConfig)
    features: FeaturesConfig = field(default_factory=FeaturesConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    mounts: list[MountConfig] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    ssh: SshConfig = field(default_factory=SshConfig)
    strata: StrataConfig = field(default_factory=StrataConfig)

    def with_squid_override(self) -> Profile:
        """Return a copy of this profile with egress restricted via Squid."""
        return replace(
            self,
            network=NetworkConfig(internet_access=False),
            sandbox=replace(self.sandbox, network_access=False, allowed_domains=[]),
        )

    def enabled_agents(self) -> list[str]:
        return [aid for aid, cfg in self.agents.items() if cfg.enabled]

    def enabled_services(self) -> list[str]:
        return [sid for sid, cfg in self.services.items() if cfg.enabled]

    def effective_image(self) -> str:
        return self.image or f"localhost/aivory-{self.name}:latest"

    def effective_git_mode(self) -> str:
        if self.features.git_mode != "session":
            return self.features.git_mode
        return "session" if self.features.session_git else "none"

    def effective_toolchains(self) -> list[str]:
        requested: list[str] = []
        for aid in self.enabled_agents():
            spec = AGENTS.get(aid)
            if spec:
                requested.extend(spec.requires_toolchains)
        if self.features.browser_live:
            requested.extend(FEATURES["browser_live"].requires_toolchains)
        requested.extend(self.toolchain.enabled)

        ordered: list[str] = []
        visited: set[str] = set()

        def visit(tc_id: str) -> None:
            if tc_id in visited or tc_id not in TOOLCHAINS:
                return
            visited.add(tc_id)
            for dep in TOOLCHAINS[tc_id].requires_toolchains:
                visit(dep)
            ordered.append(tc_id)

        for tc_id in requested:
            visit(tc_id)
        return ordered

    def effective_masks(self, repo: RepoConfig | None = None) -> dict[str, list[str]]:
        dir_names: list[str] = []
        dirs: list[str] = []
        file_names: list[str] = []
        paths: list[str] = []
        readonly_paths: list[str] = []

        if self.masks.use_default_preset:
            _dedupe_extend(dir_names, DEFAULT_MASK_PRESET.dir_names, ci=True)
            _dedupe_extend(file_names, DEFAULT_MASK_PRESET.file_names, ci=True)
            _dedupe_extend(readonly_paths, DEFAULT_MASK_PRESET.readonly_paths, ci=False)

        _dedupe_extend(dir_names, self.masks.extra_dir_names, ci=True)
        _dedupe_extend(dirs, self.masks.extra_dirs, ci=False)
        _dedupe_extend(file_names, self.masks.extra_file_names, ci=True)
        _dedupe_extend(paths, self.masks.extra_paths, ci=False)
        _dedupe_extend(readonly_paths, self.masks.extra_readonly_paths, ci=False)

        dir_names = _exclude(dir_names, self.masks.exclude_dir_names, ci=True)
        file_names = _exclude(file_names, self.masks.exclude_file_names, ci=True)
        readonly_paths = _exclude(readonly_paths, self.masks.exclude_readonly_paths, ci=False)

        if repo is not None:
            _dedupe_extend(dir_names, repo.mask_extra_dir_names, ci=True)
            _dedupe_extend(dirs, repo.mask_extra_dirs, ci=False)
            _dedupe_extend(file_names, repo.mask_extra_file_names, ci=True)
            _dedupe_extend(paths, repo.mask_extra_paths, ci=False)
            _dedupe_extend(readonly_paths, repo.mask_extra_readonly_paths, ci=False)

            dir_names = _exclude(dir_names, repo.mask_exclude_dir_names, ci=True)
            file_names = _exclude(file_names, repo.mask_exclude_file_names, ci=True)
            readonly_paths = _exclude(readonly_paths, repo.mask_exclude_readonly_paths, ci=False)

        gmode = self.effective_git_mode()
        if gmode in ("session", "log-only", "none"):
            # Safety invariant: real .git directory stays masked when hidden/isolated.
            if not any(d.lower() == ".git" for d in dir_names):
                dir_names.insert(0, ".git")
        elif gmode == "host-ro":
            dir_names = [d for d in dir_names if d.lower() != ".git"]
            if ".git" not in readonly_paths:
                readonly_paths.append(".git")
        elif gmode == "host-rw":
            dir_names = [d for d in dir_names if d.lower() != ".git"]
            readonly_paths = [p for p in readonly_paths if p != ".git"]
            if ".git/hooks" not in readonly_paths:
                readonly_paths.append(".git/hooks")

        return {
            "dir_names": dir_names,
            "dirs": dirs,
            "file_names": file_names,
            "paths": paths,
            "readonly_paths": readonly_paths,
        }

    def service_port_mappings(self, svc_id: str) -> list[tuple[int, int]]:
        """Return list of (local_port, container_port) for a service."""
        spec = SERVICES.get(svc_id)
        cfg = self.services.get(svc_id, ServiceConfig())
        base_ports = list(cfg.ports) if cfg.ports else (list(spec.ports) if spec else [])
        mappings: list[tuple[int, int]] = []
        for idx, cport in enumerate(base_ports):
            if idx == 0 and cfg.local_port is not None:
                lport = cfg.local_port
            elif str(cport) in cfg.extra_ports:
                lport = cfg.extra_ports[str(cport)]
            else:
                lport = cport
            mappings.append((lport, cport))
        return mappings

    def effective_forwards(self) -> list[str]:
        forwards: list[str] = []
        for sid in self.enabled_services():
            for lport, cport in self.service_port_mappings(sid):
                forwards.append(f"{lport}:{sid}:{cport}")
        return forwards

    def validate(self) -> list[str]:
        errors: list[str] = []

        if not PROFILE_NAME_RE.match(self.name):
            errors.append(
                f"Invalid profile name '{self.name}' (expected ^[a-z0-9][a-z0-9_-]{{0,31}}$)."
            )

        for aid in self.agents:
            if aid not in AGENTS:
                errors.append(f"Unknown agent '{aid}'.")
        enabled_agents = self.enabled_agents()
        if not enabled_agents:
            errors.append("At least one agent must be enabled.")
        if self.default_agent not in AGENTS:
            errors.append(f"Unknown default_agent '{self.default_agent}'.")
        elif self.default_agent not in enabled_agents:
            errors.append(f"default_agent '{self.default_agent}' must be enabled.")

        if not self.repos:
            errors.append("At least one repository must be configured.")
        seen_names: set[str] = set()
        seen_repo_targets: set[str] = set()
        for idx, repo in enumerate(self.repos):
            label = f"repos[{idx}]"
            if not repo.path:
                errors.append(f"{label}: path cannot be empty.")
            elif "'" in repo.path or "\n" in repo.path:
                errors.append(f"{label}: path must not contain quotes or newlines.")
            rname = repo.resolved_name()
            if not rname or not REPO_NAME_RE.match(rname):
                errors.append(
                    f"{label}: invalid repository name '{rname}' (expected ^[A-Za-z0-9._-]+$)."
                )
            elif rname in seen_names:
                errors.append(f"{label}: duplicate repository name '{rname}'.")
            else:
                seen_names.add(rname)
            if repo.mode not in ("rw", "ro"):
                errors.append(f"{label}: mode must be 'rw' or 'ro', got '{repo.mode}'.")
            if repo.workdir:
                wp = PurePosixPath(repo.workdir)
                if wp.is_absolute() or ".." in wp.parts:
                    errors.append(
                        f"{label}: workdir '{repo.workdir}' must be relative without '..'."
                    )
            if repo.mount_path:
                mp_raw = repo.mount_path.strip()
                mp = PurePosixPath(mp_raw)
                if "'" in mp_raw or "\n" in mp_raw or "\t" in mp_raw:
                    errors.append(f"{label}: mount_path must not contain quotes, newlines, or tabs.")
                elif not mp.is_absolute() or ".." in mp.parts:
                    errors.append(f"{label}: mount_path '{repo.mount_path}' must be an absolute path without '..'.")
                elif _is_forbidden_target(mp_raw):
                    errors.append(f"{label}: mount_path '{repo.mount_path}' points to a protected sandbox path.")
            if repo.overlay_dir and ("'" in repo.overlay_dir or "\n" in repo.overlay_dir or "\t" in repo.overlay_dir):
                errors.append(f"{label}: overlay_dir must not contain quotes, newlines, or tabs.")
            rmp = repo.resolved_mount_path()
            if rmp in seen_repo_targets:
                errors.append(f"{label}: duplicate repository mount_path '{rmp}'.")
            else:
                seen_repo_targets.add(rmp)

        seen_mount_targets: set[str] = set()
        for idx, m in enumerate(self.mounts):
            mlabel = f"mounts[{idx}]"
            if not m.source.strip():
                errors.append(f"{mlabel}: source cannot be empty.")
            elif "'" in m.source or "\n" in m.source or "\t" in m.source:
                errors.append(f"{mlabel}: source must not contain quotes, newlines, or tabs.")
            t_raw = m.target.strip()
            if not t_raw:
                errors.append(f"{mlabel}: target cannot be empty.")
            elif "'" in t_raw or "\n" in t_raw or "\t" in t_raw:
                errors.append(f"{mlabel}: target must not contain quotes, newlines, or tabs.")
            else:
                tp = PurePosixPath(t_raw)
                if not tp.is_absolute() or ".." in tp.parts:
                    errors.append(f"{mlabel}: target '{m.target}' must be an absolute path without '..'.")
                elif _is_forbidden_target(t_raw):
                    errors.append(f"{mlabel}: target '{m.target}' points to a protected sandbox path.")
                else:
                    rt = m.resolved_target()
                    if rt in seen_mount_targets:
                        errors.append(f"{mlabel}: duplicate mount target '{rt}'.")
                    elif rt in seen_repo_targets:
                        errors.append(f"{mlabel}: target '{rt}' collides with a repository mount_path.")
                    else:
                        seen_mount_targets.add(rt)
            if m.mode not in ("rw", "ro"):
                errors.append(f"{mlabel}: mode must be 'rw' or 'ro', got '{m.mode}'.")
            if "\n" in m.description or "\t" in m.description:
                errors.append(f"{mlabel}: description must not contain newlines or tabs.")

        for k, v in self.env.items():
            if not ENV_KEY_RE.match(k):
                errors.append(f"env.{k}: invalid environment variable name.")
            elif k in PROTECTED_ENV_KEYS or k.startswith("AIVORY_"):
                errors.append(f"env.{k}: protected environment variable cannot be overridden.")
            if "\n" in v or "\x00" in v:
                errors.append(f"env.{k}: value must not contain newlines or null bytes.")

        for tc_id in self.toolchain.enabled:
            if tc_id not in TOOLCHAINS:
                errors.append(f"Unknown toolchain '{tc_id}'.")
        for tc_id in self.toolchain.versions:
            if tc_id not in TOOLCHAINS:
                errors.append(f"Unknown toolchain version key '{tc_id}'.")
        for req_p in self.toolchain.pip_requirements:
            if not req_p.strip() or "'" in req_p or "\n" in req_p or "\t" in req_p:
                errors.append(f"toolchain.pip_requirements: '{req_p}' must be non-empty without quotes, newlines, or tabs.")
        for arg in self.toolchain.pip_extra_args:
            if "\n" in arg or "\t" in arg:
                errors.append(f"toolchain.pip_extra_args: '{arg}' must not contain newlines or tabs.")

        used_ports: dict[int, str] = {}
        for sid, cfg in self.services.items():
            is_builtin = sid in SERVICES
            if not is_builtin:
                if not PROFILE_NAME_RE.match(sid) or sid in AGENTS or sid == "browser-view" or sid.startswith("proxy-"):
                    errors.append(f"services.{sid}: invalid custom service name.")
                    continue
                if not cfg.image.strip():
                    errors.append(
                        f"Unknown service '{sid}' (set 'image' and 'ports' to define a custom sidecar)."
                    )
                    continue
            if cfg.init_dir and ("'" in cfg.init_dir or "\n" in cfg.init_dir):
                errors.append(f"services.{sid}: init_dir must not contain quotes or newlines.")
            for mspec in cfg.mounts:
                try:
                    parse_service_mount(mspec)
                except ValueError as exc:
                    errors.append(f"services.{sid}: {exc}")
            for pnum in cfg.ports:
                if not (1 <= pnum <= 65535):
                    errors.append(f"services.{sid}: invalid port {pnum} (expected 1..65535).")
            for ctok in cfg.command:
                if "'" in ctok or "\n" in ctok:
                    errors.append(f"services.{sid}: command args must not contain quotes or newlines.")
            if not cfg.enabled:
                continue
            if not is_builtin and not cfg.ports:
                errors.append(f"services.{sid}: custom service requires at least one port in 'ports'.")
            for lport, _cport in self.service_port_mappings(sid):
                if not (1 <= lport <= 65535):
                    errors.append(f"services.{sid}: invalid port {lport} (expected 1..65535).")
                elif lport in used_ports:
                    errors.append(
                        f"Port conflict: local port {lport} is used by both '{used_ports[lport]}' and '{sid}'."
                    )
                else:
                    used_ports[lport] = sid

        if self.resources.pids_limit < 0:
            errors.append("resources.pids_limit must be >= 0.")
        if self.features.git_mode not in VALID_GIT_MODES:
            allowed_git = ", ".join(VALID_GIT_MODES)
            errors.append(
                f"features.git_mode '{self.features.git_mode}' must be one of: {allowed_git}."
            )
        if self.features.session_git_max_file_mb < 1:
            errors.append("features.session_git_max_file_mb must be >= 1.")
        if self.features.git_log_limit < 1:
            errors.append("features.git_log_limit must be >= 1.")
        if not (1 <= self.features.browser_port <= 65535):
            errors.append("features.browser_port must be between 1 and 65535.")
        if self.features.browser_slowmo < 0:
            errors.append("features.browser_slowmo must be >= 0.")

        if self.sandbox.approval_policy not in VALID_APPROVAL_POLICIES:
            allowed = ", ".join(VALID_APPROVAL_POLICIES)
            errors.append(
                f"sandbox.approval_policy '{self.sandbox.approval_policy}' must be one of: {allowed}."
            )
        for field_name in ("allow_write", "deny_read"):
            for entry in getattr(self.sandbox, field_name):
                if not entry or not entry.startswith("/") or "\n" in entry or "\t" in entry:
                    errors.append(
                        f"sandbox.{field_name}: '{entry}' must be an absolute path without newlines or tabs."
                    )
        for domain in self.sandbox.allowed_domains:
            if not domain or any(ch.isspace() for ch in domain):
                errors.append(
                    f"sandbox.allowed_domains: '{domain}' must be non-empty without whitespace."
                )
        for cmd in self.sandbox.excluded_commands:
            if "\n" in cmd or "\t" in cmd:
                errors.append(
                    f"sandbox.excluded_commands: '{cmd}' must not contain newlines or tabs."
                )

        if self.ssh.mode not in VALID_SSH_MODES:
            errors.append(f"ssh.mode '{self.ssh.mode}' must be one of: {', '.join(VALID_SSH_MODES)}.")
        if self.ssh.strict_host_key_checking not in VALID_SSH_HOST_CHECKING:
            errors.append(
                f"ssh.strict_host_key_checking '{self.ssh.strict_host_key_checking}' must be one of: {', '.join(VALID_SSH_HOST_CHECKING)}."
            )
        for sfield in ("key_path", "config_path", "config_d_dir", "known_hosts_path"):
            sval = getattr(self.ssh, sfield)
            if sval and ("'" in sval or "\n" in sval or "\t" in sval):
                errors.append(f"ssh.{sfield}: must not contain quotes, newlines, or tabs.")
        if self.ssh.enabled and not self.ssh.key_path.strip():
            errors.append("ssh.key_path is required when ssh.enabled = true.")
        for entry in self.ssh.allowed_hosts:
            if not entry or any(ch.isspace() for ch in entry) or "'" in entry:
                errors.append(f"ssh.allowed_hosts: '{entry}' must be non-empty without whitespace or quotes.")
            elif ":" in entry:
                if entry.startswith("["):
                    if "]:" in entry:
                        port_part = entry.rsplit("]:", 1)[1]
                        if not port_part.isdigit() or not (1 <= int(port_part) <= 65535):
                            errors.append(f"ssh.allowed_hosts: invalid port in '{entry}'.")
                elif entry.count(":") == 1:
                    _h, port_part = entry.split(":", 1)
                    if not port_part.isdigit() or not (1 <= int(port_part) <= 65535):
                        errors.append(f"ssh.allowed_hosts: invalid port in '{entry}'.")

        if not (1 <= self.strata.port <= 65535):
            errors.append(f"strata.port: invalid port {self.strata.port} (expected 1..65535).")
        elif self.strata.enabled and self.strata.port in used_ports:
            errors.append(
                f"Port conflict: local port {self.strata.port} is used by both '{used_ports[self.strata.port]}' and 'strata'."
            )
        for st_field in ("preset", "family", "model", "context"):
            st_val = getattr(self.strata, st_field)
            if st_val and ("'" in st_val or "\n" in st_val or "\t" in st_val):
                errors.append(f"strata.{st_field}: must not contain quotes, newlines, or tabs.")
        for st_arg in self.strata.extra_args:
            if "'" in st_arg or "\n" in st_arg or "\t" in st_arg:
                errors.append("strata.extra_args: args must not contain quotes, newlines, or tabs.")

        return errors

    def check(self) -> None:
        errors = self.validate()
        if errors:
            raise ValidationError(errors)


def default_profile(name: str = "default", repos: list[RepoConfig] | None = None) -> Profile:
    return Profile(
        name=name,
        default_agent="claude",
        repos=list(repos) if repos is not None else [],
        agents=_default_agents(),
    )


# --- TOML serialization (stdlib only) -----------------------------------------

def _toml_key(key: str) -> str:
    if re.match(r"^[A-Za-z0-9_-]+$", key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _toml_str(value: str) -> str:
    if "\n" in value and '"""' not in value and not value.endswith('"'):
        escaped = value.replace("\\", "\\\\")
        return f'"""\n{escaped}"""'
    return json.dumps(value, ensure_ascii=False)


def _toml_val(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _toml_str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_val(v) for v in value) + "]"
    if isinstance(value, dict):
        items = ", ".join(f"{_toml_key(str(k))} = {_toml_val(v)}" for k, v in value.items())
        return "{ " + items + " }" if items else "{}"
    raise TypeError(f"Unsupported TOML value type: {type(value).__name__}")


def _emit_table(lines: list[str], header: str | None, pairs: list[tuple[str, Any]]) -> None:
    if header is not None:
        if lines and lines[-1] != "":
            lines.append("")
        lines.append(f"[{header}]")
    for k, v in pairs:
        if v is None:
            continue
        lines.append(f"{_toml_key(k)} = {_toml_val(v)}")


def profile_to_toml(profile: Profile) -> str:
    """Serialize a Profile to deterministic, human-readable TOML."""
    lines: list[str] = []

    _emit_table(
        lines,
        None,
        [
            ("name", profile.name),
            ("default_agent", profile.default_agent),
            ("image", profile.image),
            ("proxy_image", profile.proxy_image),
        ],
    )

    for repo in profile.repos:
        lines.append("")
        lines.append("[[repos]]")
        pairs: list[tuple[str, Any]] = [
            ("path", repo.path),
            ("name", repo.name),
            ("mode", repo.mode),
            ("workdir", repo.workdir),
        ]
        if repo.mount_path:
            pairs.append(("mount_path", repo.mount_path))
        if repo.overlay_dir:
            pairs.append(("overlay_dir", repo.overlay_dir))
        for attr in (
            "mask_extra_dir_names",
            "mask_extra_dirs",
            "mask_extra_file_names",
            "mask_extra_paths",
            "mask_extra_readonly_paths",
            "mask_exclude_dir_names",
            "mask_exclude_file_names",
            "mask_exclude_readonly_paths",
        ):
            val = getattr(repo, attr)
            if val:
                pairs.append((attr, val))
        for k, v in pairs:
            lines.append(f"{_toml_key(k)} = {_toml_val(v)}")

    for mount in profile.mounts:
        lines.append("")
        lines.append("[[mounts]]")
        mpairs: list[tuple[str, Any]] = [
            ("source", mount.source),
            ("target", mount.target),
            ("mode", mount.mode),
        ]
        if mount.apply_masks is not None:
            mpairs.append(("apply_masks", mount.apply_masks))
        if mount.description:
            mpairs.append(("description", mount.description))
        for k, v in mpairs:
            lines.append(f"{_toml_key(k)} = {_toml_val(v)}")

    for aid in sorted(profile.agents):
        cfg = profile.agents[aid]
        _emit_table(
            lines,
            f"agents.{_toml_key(aid)}",
            [
                ("enabled", cfg.enabled),
                ("version", cfg.version),
                ("model", cfg.model),
                ("effort", cfg.effort),
            ],
        )

    _emit_table(
        lines,
        "toolchain",
        [
            ("enabled", list(profile.toolchain.enabled)),
            ("versions", dict(sorted(profile.toolchain.versions.items()))),
            ("extra_apt", list(profile.toolchain.extra_apt)),
            ("extra_pip", list(profile.toolchain.extra_pip)),
            ("extra_npm", list(profile.toolchain.extra_npm)),
            ("pip_requirements", list(profile.toolchain.pip_requirements)),
            ("pip_extra_args", list(profile.toolchain.pip_extra_args)),
            ("dockerfile_snippet", profile.toolchain.dockerfile_snippet),
        ],
    )

    for sid in sorted(profile.services):
        cfg = profile.services[sid]
        pairs = [
            ("enabled", cfg.enabled),
            ("image", cfg.image),
            ("local_port", cfg.local_port),
            ("extra_ports", dict(sorted(cfg.extra_ports.items()))),
            ("user", cfg.user),
            ("password", cfg.password),
            ("databases", list(cfg.databases)),
            ("init_dir", cfg.init_dir),
            ("env", dict(sorted(cfg.env.items()))),
        ]
        if cfg.ports:
            pairs.append(("ports", list(cfg.ports)))
        if cfg.mounts:
            pairs.append(("mounts", list(cfg.mounts)))
        if cfg.command:
            pairs.append(("command", list(cfg.command)))
        _emit_table(lines, f"services.{_toml_key(sid)}", pairs)

    _emit_table(
        lines,
        "masks",
        [
            ("use_default_preset", profile.masks.use_default_preset),
            ("extra_dir_names", list(profile.masks.extra_dir_names)),
            ("extra_dirs", list(profile.masks.extra_dirs)),
            ("extra_file_names", list(profile.masks.extra_file_names)),
            ("extra_paths", list(profile.masks.extra_paths)),
            ("extra_readonly_paths", list(profile.masks.extra_readonly_paths)),
            ("exclude_dir_names", list(profile.masks.exclude_dir_names)),
            ("exclude_file_names", list(profile.masks.exclude_file_names)),
            ("exclude_readonly_paths", list(profile.masks.exclude_readonly_paths)),
        ],
    )

    _emit_table(
        lines,
        "resources",
        [
            ("mem_limit", profile.resources.mem_limit),
            ("cpus", profile.resources.cpus),
            ("pids_limit", profile.resources.pids_limit),
            ("tmp_size", profile.resources.tmp_size),
        ],
    )

    eff_git_mode = profile.effective_git_mode()
    _emit_table(
        lines,
        "features",
        [
            ("git_mode", eff_git_mode),
            ("session_git", eff_git_mode == "session"),
            ("session_git_max_file_mb", profile.features.session_git_max_file_mb),
            ("git_log_limit", profile.features.git_log_limit),
            ("persistent_memory", profile.features.persistent_memory),
            ("clipboard_images", profile.features.clipboard_images),
            ("browser_live", profile.features.browser_live),
            ("browser_port", profile.features.browser_port),
            ("browser_slowmo", profile.features.browser_slowmo),
            ("db_cli", profile.features.db_cli),
            ("service_logs", profile.features.service_logs),
        ],
    )

    _emit_table(
        lines,
        "network",
        [
            ("internet_access", profile.network.internet_access),
        ],
    )

    _emit_table(
        lines,
        "sandbox",
        [
            ("enabled", profile.sandbox.enabled),
            ("auto_allow_bash", profile.sandbox.auto_allow_bash),
            ("allow_unsandboxed_commands", profile.sandbox.allow_unsandboxed_commands),
            ("approval_policy", profile.sandbox.approval_policy),
            ("use_default_excluded_commands", profile.sandbox.use_default_excluded_commands),
            ("excluded_commands", list(profile.sandbox.excluded_commands)),
            ("allow_write", list(profile.sandbox.allow_write)),
            ("deny_read", list(profile.sandbox.deny_read)),
            ("network_access", profile.sandbox.network_access),
            ("allowed_domains", list(profile.sandbox.allowed_domains)),
            ("allow_local_binding", profile.sandbox.allow_local_binding),
        ],
    )

    if profile.env:
        _emit_table(
            lines,
            "env",
            [(k, profile.env[k]) for k in sorted(profile.env)],
        )

    _emit_table(
        lines,
        "ssh",
        [
            ("enabled", profile.ssh.enabled),
            ("mode", profile.ssh.mode),
            ("key_path", profile.ssh.key_path),
            ("config_path", profile.ssh.config_path),
            ("config_d_dir", profile.ssh.config_d_dir),
            ("known_hosts_path", profile.ssh.known_hosts_path),
            ("strict_host_key_checking", profile.ssh.strict_host_key_checking),
            ("allowed_hosts", list(profile.ssh.allowed_hosts)),
        ],
    )

    _emit_table(
        lines,
        "strata",
        [
            ("enabled", profile.strata.enabled),
            ("port", profile.strata.port),
            ("preset", profile.strata.preset),
            ("family", profile.strata.family),
            ("model", profile.strata.model),
            ("context", profile.strata.context),
            ("auto_start", profile.strata.auto_start),
            ("extra_args", list(profile.strata.extra_args)),
        ],
    )

    return "\n".join(lines) + "\n"


def profile_from_toml(text: str) -> Profile:
    """Parse TOML text into a Profile dataclass."""
    raw = tomllib.loads(text)

    repos = [
        RepoConfig(
            path=str(r.get("path", "")),
            name=str(r.get("name", "")),
            mode=str(r.get("mode", "rw")),
            workdir=str(r.get("workdir", "")),
            mount_path=str(r.get("mount_path", "")),
            overlay_dir=str(r.get("overlay_dir", "")),
            mask_extra_dir_names=list(r.get("mask_extra_dir_names", [])),
            mask_extra_dirs=list(r.get("mask_extra_dirs", [])),
            mask_extra_file_names=list(r.get("mask_extra_file_names", [])),
            mask_extra_paths=list(r.get("mask_extra_paths", [])),
            mask_extra_readonly_paths=list(r.get("mask_extra_readonly_paths", [])),
            mask_exclude_dir_names=list(r.get("mask_exclude_dir_names", [])),
            mask_exclude_file_names=list(r.get("mask_exclude_file_names", [])),
            mask_exclude_readonly_paths=list(r.get("mask_exclude_readonly_paths", [])),
        )
        for r in raw.get("repos", [])
    ]

    mounts = [
        MountConfig(
            source=str(m.get("source", "")),
            target=str(m.get("target", "")),
            mode=str(m.get("mode", "ro")),
            apply_masks=(bool(m["apply_masks"]) if "apply_masks" in m and m["apply_masks"] is not None else None),
            description=str(m.get("description", "")),
        )
        for m in raw.get("mounts", [])
    ]

    raw_agents = raw.get("agents", {})
    agents: dict[str, AgentConfig] = {}
    for aid, acfg in raw_agents.items():
        agents[str(aid)] = AgentConfig(
            enabled=bool(acfg.get("enabled", False)),
            version=str(acfg.get("version", "latest")),
            model=str(acfg.get("model", "")),
            effort=str(acfg.get("effort", "")),
        )
    if not agents:
        agents = _default_agents()

    raw_tc = raw.get("toolchain", {})
    toolchain = ToolchainConfig(
        enabled=list(raw_tc.get("enabled", [])),
        versions={str(k): str(v) for k, v in raw_tc.get("versions", {}).items()},
        extra_apt=list(raw_tc.get("extra_apt", [])),
        extra_pip=list(raw_tc.get("extra_pip", [])),
        extra_npm=list(raw_tc.get("extra_npm", [])),
        pip_requirements=list(raw_tc.get("pip_requirements", [])),
        pip_extra_args=list(raw_tc.get("pip_extra_args", [])),
        dockerfile_snippet=str(raw_tc.get("dockerfile_snippet", "")),
    )

    services: dict[str, ServiceConfig] = {}
    for sid, scfg in raw.get("services", {}).items():
        local_port = scfg.get("local_port")
        services[str(sid)] = ServiceConfig(
            enabled=bool(scfg.get("enabled", False)),
            image=str(scfg.get("image", "")),
            local_port=int(local_port) if local_port is not None else None,
            extra_ports={str(k): int(v) for k, v in scfg.get("extra_ports", {}).items()},
            user=str(scfg.get("user", "")),
            password=str(scfg.get("password", "")),
            databases=list(scfg.get("databases", [])),
            init_dir=str(scfg.get("init_dir", "")),
            env={str(k): str(v) for k, v in scfg.get("env", {}).items()},
            ports=[int(p) for p in scfg.get("ports", [])],
            mounts=[str(m) for m in scfg.get("mounts", [])],
            command=[str(c) for c in scfg.get("command", [])],
        )

    raw_masks = raw.get("masks", {})
    masks = MaskConfig(
        use_default_preset=bool(raw_masks.get("use_default_preset", True)),
        extra_dir_names=list(raw_masks.get("extra_dir_names", [])),
        extra_dirs=list(raw_masks.get("extra_dirs", [])),
        extra_file_names=list(raw_masks.get("extra_file_names", [])),
        extra_paths=list(raw_masks.get("extra_paths", [])),
        extra_readonly_paths=list(raw_masks.get("extra_readonly_paths", [])),
        exclude_dir_names=list(raw_masks.get("exclude_dir_names", [])),
        exclude_file_names=list(raw_masks.get("exclude_file_names", [])),
        exclude_readonly_paths=list(raw_masks.get("exclude_readonly_paths", [])),
    )

    raw_res = raw.get("resources", {})
    resources = ResourcesConfig(
        mem_limit=str(raw_res.get("mem_limit", "4g")),
        cpus=str(raw_res.get("cpus", "4")),
        pids_limit=int(raw_res.get("pids_limit", 512)),
        tmp_size=str(raw_res.get("tmp_size", "1g")),
    )

    raw_feat = raw.get("features", {})
    if "git_mode" in raw_feat:
        parsed_git_mode = str(raw_feat.get("git_mode", "session"))
        parsed_session_git = parsed_git_mode == "session"
    else:
        parsed_session_git = bool(raw_feat.get("session_git", True))
        parsed_git_mode = "session" if parsed_session_git else "none"
    features = FeaturesConfig(
        git_mode=parsed_git_mode,
        session_git=parsed_session_git,
        session_git_max_file_mb=int(raw_feat.get("session_git_max_file_mb", 10)),
        git_log_limit=int(raw_feat.get("git_log_limit", 200)),
        persistent_memory=bool(raw_feat.get("persistent_memory", True)),
        clipboard_images=bool(raw_feat.get("clipboard_images", True)),
        browser_live=bool(raw_feat.get("browser_live", False)),
        browser_port=int(raw_feat.get("browser_port", 6080)),
        browser_slowmo=int(raw_feat.get("browser_slowmo", 400)),
        db_cli=bool(raw_feat.get("db_cli", True)),
        service_logs=bool(raw_feat.get("service_logs", True)),
    )

    raw_net = raw.get("network", {})
    network = NetworkConfig(
        internet_access=bool(raw_net.get("internet_access", False)),
    )

    raw_sbx = raw.get("sandbox", {})
    sandbox = SandboxConfig(
        enabled=bool(raw_sbx.get("enabled", True)),
        auto_allow_bash=bool(raw_sbx.get("auto_allow_bash", True)),
        allow_unsandboxed_commands=bool(raw_sbx.get("allow_unsandboxed_commands", True)),
        approval_policy=str(raw_sbx.get("approval_policy", "on-request")),
        use_default_excluded_commands=bool(raw_sbx.get("use_default_excluded_commands", True)),
        excluded_commands=list(raw_sbx.get("excluded_commands", [])),
        allow_write=list(raw_sbx.get("allow_write", [])),
        deny_read=list(raw_sbx.get("deny_read", [])),
        network_access=bool(raw_sbx.get("network_access", False)),
        allowed_domains=list(raw_sbx.get("allowed_domains", [])),
        allow_local_binding=bool(raw_sbx.get("allow_local_binding", False)),
    )

    raw_env = raw.get("env", {})
    env = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}

    raw_ssh = raw.get("ssh", {})
    ssh = SshConfig(
        enabled=bool(raw_ssh.get("enabled", False)),
        mode=str(raw_ssh.get("mode", "agent")),
        key_path=str(raw_ssh.get("key_path", "")),
        config_path=str(raw_ssh.get("config_path", "")),
        config_d_dir=str(raw_ssh.get("config_d_dir", "")),
        known_hosts_path=str(raw_ssh.get("known_hosts_path", "")),
        strict_host_key_checking=str(raw_ssh.get("strict_host_key_checking", "accept-new")),
        allowed_hosts=list(raw_ssh.get("allowed_hosts", [])),
    )

    raw_strata = raw.get("strata", {})
    strata = StrataConfig(
        enabled=bool(raw_strata.get("enabled", False)),
        port=int(raw_strata.get("port", 8080)),
        preset=str(raw_strata.get("preset", "")),
        family=str(raw_strata.get("family", "")),
        model=str(raw_strata.get("model", "")),
        context=str(raw_strata.get("context", "32k")),
        auto_start=bool(raw_strata.get("auto_start", True)),
        extra_args=[str(a) for a in raw_strata.get("extra_args", [])],
    )

    return Profile(
        name=str(raw.get("name", "")),
        default_agent=str(raw.get("default_agent", "claude")),
        image=str(raw.get("image", "")),
        proxy_image=str(raw.get("proxy_image", DEFAULT_PROXY_IMAGE)),
        repos=repos,
        agents=agents,
        toolchain=toolchain,
        services=services,
        masks=masks,
        resources=resources,
        features=features,
        network=network,
        sandbox=sandbox,
        mounts=mounts,
        env=env,
        ssh=ssh,
        strata=strata,
    )
