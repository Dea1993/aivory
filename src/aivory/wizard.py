"""Configuration helpers, JSON draft state conversion, and Textual TUI wizard."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from .catalog import (
    AGENTS,
    COMMON_EXCLUDED_COMMANDS,
    DEFAULT_MASK_PRESET,
    FEATURES,
    SERVICES,
    TOOLCHAINS,
)
from .profiles import config_dir
from .schema import (
    VALID_APPROVAL_POLICIES,
    VALID_GIT_MODES,
    VALID_SSH_HOST_CHECKING,
    VALID_SSH_MODES,
    AgentConfig,
    FeaturesConfig,
    MaskConfig,
    MountConfig,
    NetworkConfig,
    Profile,
    RepoConfig,
    ResourcesConfig,
    SandboxConfig,
    ServiceConfig,
    SshConfig,
    StrataConfig,
    ToolchainConfig,
    parse_service_mount,
)
from .ssh import default_ssh_key_path, generate_ssh_keypair

TAB_IDS = [
    "tab-repos",
    "tab-mounts",
    "tab-agents",
    "tab-toolchain",
    "tab-services",
    "tab-features",
    "tab-security",
    "tab-ssh",
    "tab-masks",
    "tab-summary",
]

PRESET_MASK_DIRS = [d for d in DEFAULT_MASK_PRESET.dir_names if d.lower() != ".git"]
PRESET_MASK_FILES = list(DEFAULT_MASK_PRESET.file_names)
PRESET_READONLY_PATHS = list(DEFAULT_MASK_PRESET.readonly_paths)
PRESET_EXCLUDED_COMMANDS = [cmd for cmd, _ in COMMON_EXCLUDED_COMMANDS]
PRESET_EXCLUDED_COMMAND_SET = set(PRESET_EXCLUDED_COMMANDS)


def compute_mask_excludes(
    selected_preset_dirs: list[str],
    selected_preset_files: list[str],
    selected_preset_ro: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """Return (exclude_dir_names, exclude_file_names, exclude_readonly_paths) for unchecked presets."""
    d_set = {x.lower() for x in selected_preset_dirs}
    f_set = {x.lower() for x in selected_preset_files}
    r_set = set(selected_preset_ro)
    excl_dirs = [d for d in PRESET_MASK_DIRS if d.lower() not in d_set]
    excl_files = [f for f in PRESET_MASK_FILES if f.lower() not in f_set]
    excl_ro = [r for r in PRESET_READONLY_PATHS if r not in r_set]
    return excl_dirs, excl_files, excl_ro


def parse_csv_or_space(raw: str) -> list[str]:
    """Split a comma- or whitespace-separated user input string into unique tokens."""
    tokens: list[str] = []
    seen: set[str] = set()
    for part in raw.replace(",", " ").split():
        item = part.strip()
        if item and item not in seen:
            tokens.append(item)
            seen.add(item)
    return tokens


def parse_csv_or_lines(raw: str) -> list[str]:
    """Split a comma- or newline-separated string into unique items, preserving spaces inside items."""
    tokens: list[str] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        for part in line.split(","):
            item = part.strip()
            if item and item not in seen:
                tokens.append(item)
                seen.add(item)
    return tokens


def suggested_toolchains_for_services(service_ids: list[str]) -> list[str]:
    """Return deduplicated CLI client toolchains suggested for selected services."""
    out: list[str] = []
    seen: set[str] = set()
    for sid in service_ids:
        spec = SERVICES.get(sid)
        if not spec:
            continue
        for tc_id in spec.suggested_toolchains:
            if tc_id not in seen:
                out.append(tc_id)
                seen.add(tc_id)
    return out


def available_commands_for_profile(profile: Profile) -> list[tuple[str, str]]:
    """Return CLI commands unlocked by a profile's agents, services, and features."""
    cmds: list[tuple[str, str]] = []
    enabled_agents = profile.enabled_agents()
    enabled_svcs = profile.enabled_services()

    for aid in enabled_agents:
        cmds.append((f"aivory {aid}", f"Start {AGENTS[aid].label}"))
    cmds.extend([
        ("aivory shell [agent]", "Interactive bash inside the sandbox"),
        ("aivory run [agent] -- <cmd>", "Run one command inside the sandbox"),
        ("aivory login [agent]", "Authenticate agent (API key or account)"),
    ])
    if profile.features.browser_live:
        cmds.append(("aivory browser [agent]", "Agent with live noVNC browser viewer"))
    if profile.features.db_cli:
        cli_map = {
            "postgres": ("aivory psql", "PostgreSQL client inside sidecar"),
            "mariadb": ("aivory mariadb", "MariaDB client inside sidecar"),
            "mysql": ("aivory mysql", "MySQL client inside sidecar"),
            "redis": ("aivory redis", "Redis CLI inside sidecar"),
            "valkey": ("aivory valkey", "Valkey CLI inside sidecar"),
            "mongodb": ("aivory mongosh", "MongoDB shell inside sidecar"),
        }
        for sid in enabled_svcs:
            if sid in cli_map:
                cmds.append(cli_map[sid])
    if profile.features.service_logs:
        cmds.append(("aivory logs [target]", "Follow output captured by `make <target>`"))
    if any(s in ("postgres", "mariadb", "mysql", "mongodb", "minio") for s in enabled_svcs):
        cmds.append(("aivory db-reset [service]", "Drop and recreate sandbox database volume"))
    if profile.network.internet_access:
        cmds.append(("aivory --squid [cmd]", "Force Squid egress restriction for one session"))
    if profile.strata.enabled or "opencode" in enabled_agents:
        cmds.append(("aivory <agent> --strata", "Run opencode/claude/codex against local host Strata"))
        cmds.append(("aivory strata doctor|models|up|down", "Manage local AMD Strata inference server"))
    cmds.append(("aivory ssh-keygen [profile]", "Generate a dedicated ed25519 SSH keypair for the agent"))
    cmds.extend([
        ("aivory doctor [agent]", "Run sandbox self-tests"),
        ("aivory status", "Show profile configuration and running containers"),
        ("aivory build", "Build or rebuild the sandbox image"),
        ("aivory update", "Pull latest images and update agent CLIs"),
        ("aivory proxy-log [agent]", "Inspect egress proxy logs"),
        ("aivory down", "Stop proxies and sidecars"),
    ])
    return cmds


def default_wizard_state(
    name: str = "default",
    initial_repo: Path | None = None,
) -> dict[str, Any]:
    """Return a clean JSON-serializable wizard state dict with sensible defaults."""
    repos = (
        [{"path": str(initial_repo), "name": "", "mode": "rw", "workdir": "", "mount_path": "", "overlay_dir": ""}]
        if initial_repo
        else []
    )
    return {
        "active_tab": "tab-repos",
        "name": name,
        "repos": repos,
        "mounts": [],
        "env": {},
        "selected_agents": ["claude"],
        "default_agent": "claude",
        "agent_models": {aid: spec.default_model for aid, spec in AGENTS.items()},
        "selected_toolchains": ["python", "node"],
        "toolchain_versions": {
            tid: spec.default_version for tid, spec in TOOLCHAINS.items() if spec.versionable
        },
        "extra_apt": "",
        "extra_pip": "",
        "extra_npm": "",
        "pip_requirements": "",
        "pip_extra_args": "",
        "selected_services": [],
        "service_init_dirs": {
            sid: "" for sid, spec in SERVICES.items() if spec.supports_init_dir
        },
        "service_mounts": [],
        "custom_services": [],
        "selected_features": [fid for fid, spec in FEATURES.items() if spec.default_enabled],
        "git_mode": "session",
        "use_default_preset": True,
        "selected_mask_dirs": list(PRESET_MASK_DIRS),
        "selected_mask_files": list(PRESET_MASK_FILES),
        "selected_readonly_paths": list(PRESET_READONLY_PATHS),
        "extra_dir_names": "",
        "extra_dirs": "",
        "extra_file_names": "",
        "extra_paths": "",
        "exclude_dir_names": "",
        "exclude_file_names": "",
        "exclude_readonly_paths": "",
        "mem_limit": "4g",
        "cpus": "4",
        "pids_limit": "512",
        "tmp_size": "1g",
        "internet_access": False,
        "sandbox_enabled": True,
        "sandbox_auto_allow_bash": True,
        "sandbox_allow_unsandboxed": True,
        "sandbox_approval_policy": "on-request",
        "sandbox_use_default_excluded": True,
        "selected_excluded_commands": [],
        "sandbox_excluded_commands": "",
        "sandbox_allow_write": "",
        "sandbox_deny_read": "",
        "sandbox_network_access": False,
        "sandbox_allowed_domains": "",
        "sandbox_allow_local_binding": False,
        "ssh_enabled": False,
        "ssh_mode": "agent",
        "ssh_key_path": "",
        "ssh_config_path": "",
        "ssh_config_d_dir": "",
        "ssh_known_hosts_path": "",
        "ssh_strict_host_key_checking": "accept-new",
        "ssh_allowed_hosts": "",
        "strata_enabled": False,
        "strata_auto_start": True,
        "strata_port": "8080",
        "strata_family": "",
        "strata_model": "",
        "strata_context": "32k",
    }


def profile_to_wizard_state(profile: Profile, *, active_tab: str = "tab-repos") -> dict[str, Any]:
    """Convert an existing Profile to a JSON-serializable wizard state dict."""
    if profile.masks.use_default_preset:
        ex_d = {x.lower() for x in profile.masks.exclude_dir_names}
        ex_f = {x.lower() for x in profile.masks.exclude_file_names}
        ex_r = set(profile.masks.exclude_readonly_paths)
        sel_mask_dirs = [d for d in PRESET_MASK_DIRS if d.lower() not in ex_d]
        sel_mask_files = [f for f in PRESET_MASK_FILES if f.lower() not in ex_f]
        sel_mask_ro = [r for r in PRESET_READONLY_PATHS if r not in ex_r]
    else:
        sel_mask_dirs = []
        sel_mask_files = []
        sel_mask_ro = []

    return {
        "active_tab": active_tab if active_tab in TAB_IDS else "tab-repos",
        "name": profile.name,
        "repos": [
            {
                "path": r.path,
                "name": r.name,
                "mode": r.mode,
                "workdir": r.workdir,
                "mount_path": r.mount_path,
                "overlay_dir": r.overlay_dir,
            }
            for r in profile.repos
        ],
        "mounts": [
            {
                "source": m.source,
                "target": m.target,
                "mode": m.mode,
                "apply_masks": ("auto" if m.apply_masks is None else ("on" if m.apply_masks else "off")),
                "description": m.description,
            }
            for m in profile.mounts
        ],
        "env": dict(profile.env),
        "selected_agents": profile.enabled_agents(),
        "default_agent": profile.default_agent,
        "agent_models": {
            aid: (profile.agents[aid].model if aid in profile.agents else spec.default_model)
            for aid, spec in AGENTS.items()
        },
        "selected_toolchains": list(profile.toolchain.enabled),
        "toolchain_versions": {
            tid: profile.toolchain.versions[tid]
            for tid in TOOLCHAINS
            if tid in profile.toolchain.versions
        },
        "extra_apt": " ".join(profile.toolchain.extra_apt),
        "extra_pip": " ".join(profile.toolchain.extra_pip),
        "extra_npm": " ".join(profile.toolchain.extra_npm),
        "pip_requirements": " ".join(profile.toolchain.pip_requirements),
        "pip_extra_args": " ".join(profile.toolchain.pip_extra_args),
        "selected_services": [sid for sid in profile.enabled_services() if sid in SERVICES],
        "service_init_dirs": {
            sid: (profile.services[sid].init_dir if sid in profile.services else "")
            for sid, spec in SERVICES.items()
            if spec.supports_init_dir
        },
        "service_mounts": [
            {
                "service": sid,
                "source": parse_service_mount(mspec)[0],
                "target": parse_service_mount(mspec)[1],
                "mode": parse_service_mount(mspec)[2],
            }
            for sid in sorted(profile.services)
            for mspec in profile.services[sid].mounts
        ],
        "custom_services": [
            {
                "id": sid,
                "image": profile.services[sid].image,
                "ports": " ".join(str(p) for p in profile.services[sid].ports),
                "command": " ".join(profile.services[sid].command),
            }
            for sid in sorted(profile.services)
            if sid not in SERVICES
        ],
        "selected_features": [
            fid for fid in FEATURES if getattr(profile.features, fid, False)
        ],
        "git_mode": profile.effective_git_mode(),
        "use_default_preset": profile.masks.use_default_preset,
        "selected_mask_dirs": sel_mask_dirs,
        "selected_mask_files": sel_mask_files,
        "selected_readonly_paths": sel_mask_ro,
        "extra_dir_names": " ".join(profile.masks.extra_dir_names),
        "extra_dirs": " ".join(profile.masks.extra_dirs),
        "extra_file_names": " ".join(profile.masks.extra_file_names),
        "extra_paths": " ".join(profile.masks.extra_paths),
        "exclude_dir_names": " ".join(profile.masks.exclude_dir_names),
        "exclude_file_names": " ".join(profile.masks.exclude_file_names),
        "exclude_readonly_paths": " ".join(profile.masks.exclude_readonly_paths),
        "mem_limit": profile.resources.mem_limit,
        "cpus": profile.resources.cpus,
        "pids_limit": str(profile.resources.pids_limit),
        "tmp_size": profile.resources.tmp_size,
        "internet_access": profile.network.internet_access,
        "sandbox_enabled": profile.sandbox.enabled,
        "sandbox_auto_allow_bash": profile.sandbox.auto_allow_bash,
        "sandbox_allow_unsandboxed": profile.sandbox.allow_unsandboxed_commands,
        "sandbox_approval_policy": profile.sandbox.approval_policy,
        "sandbox_use_default_excluded": profile.sandbox.use_default_excluded_commands,
        "selected_excluded_commands": [
            c for c in profile.sandbox.excluded_commands if c in PRESET_EXCLUDED_COMMAND_SET
        ],
        "sandbox_excluded_commands": ", ".join(
            c for c in profile.sandbox.excluded_commands if c not in PRESET_EXCLUDED_COMMAND_SET
        ),
        "sandbox_allow_write": " ".join(profile.sandbox.allow_write),
        "sandbox_deny_read": " ".join(profile.sandbox.deny_read),
        "sandbox_network_access": profile.sandbox.network_access,
        "sandbox_allowed_domains": " ".join(profile.sandbox.allowed_domains),
        "sandbox_allow_local_binding": profile.sandbox.allow_local_binding,
        "ssh_enabled": profile.ssh.enabled,
        "ssh_mode": profile.ssh.mode,
        "ssh_key_path": profile.ssh.key_path,
        "ssh_config_path": profile.ssh.config_path,
        "ssh_config_d_dir": profile.ssh.config_d_dir,
        "ssh_known_hosts_path": profile.ssh.known_hosts_path,
        "ssh_strict_host_key_checking": profile.ssh.strict_host_key_checking,
        "ssh_allowed_hosts": " ".join(profile.ssh.allowed_hosts),
        "strata_enabled": profile.strata.enabled,
        "strata_auto_start": profile.strata.auto_start,
        "strata_port": str(profile.strata.port),
        "strata_family": profile.strata.family,
        "strata_model": profile.strata.model,
        "strata_context": profile.strata.context,
    }


def build_profile_from_wizard_state(
    *,
    name: str,
    repos: list[RepoConfig],
    selected_agents: list[str],
    default_agent: str,
    agent_models: dict[str, str],
    selected_toolchains: list[str],
    toolchain_versions: dict[str, str],
    extra_apt: str,
    extra_pip: str,
    extra_npm: str,
    pip_requirements: str = "",
    pip_extra_args: str = "",
    selected_services: list[str],
    service_init_dirs: dict[str, str],
    selected_features: list[str],
    use_default_preset: bool,
    extra_dir_names: str,
    extra_file_names: str,
    extra_paths: str,
    exclude_dir_names: str,
    exclude_file_names: str,
    mem_limit: str,
    cpus: str,
    pids_limit: str,
    tmp_size: str,
    extra_dirs: str = "",
    exclude_readonly_paths: str = "",
    selected_mask_dirs: list[str] | None = None,
    selected_mask_files: list[str] | None = None,
    selected_readonly_paths: list[str] | None = None,
    git_mode: str | None = None,
    internet_access: bool = False,
    sandbox_enabled: bool = True,
    sandbox_auto_allow_bash: bool = True,
    sandbox_allow_unsandboxed: bool = True,
    sandbox_approval_policy: str = "on-request",
    sandbox_use_default_excluded: bool = True,
    selected_excluded_commands: list[str] | None = None,
    sandbox_excluded_commands: str = "",
    sandbox_allow_write: str = "",
    sandbox_deny_read: str = "",
    sandbox_network_access: bool = False,
    sandbox_allowed_domains: str = "",
    sandbox_allow_local_binding: bool = False,
    mounts: list[MountConfig] | None = None,
    env: dict[str, str] | None = None,
    ssh_enabled: bool = False,
    ssh_mode: str = "agent",
    ssh_key_path: str = "",
    ssh_config_path: str = "",
    ssh_config_d_dir: str = "",
    ssh_known_hosts_path: str = "",
    ssh_strict_host_key_checking: str = "accept-new",
    ssh_allowed_hosts: str = "",
    strata_enabled: bool = False,
    strata_auto_start: bool = True,
    strata_port: str = "8080",
    strata_family: str = "",
    strata_model: str = "",
    strata_context: str = "32k",
    service_mounts: list[dict[str, str]] | None = None,
    custom_services: list[dict[str, str]] | None = None,
    existing: Profile | None = None,
) -> Profile:
    """Construct a Profile from raw wizard form values."""
    agents: dict[str, AgentConfig] = {}
    for aid, spec in AGENTS.items():
        prev = existing.agents.get(aid) if existing else None
        agents[aid] = AgentConfig(
            enabled=(aid in selected_agents),
            version=(prev.version if prev else spec.default_version),
            model=agent_models.get(aid, spec.default_model).strip(),
            effort=(prev.effort if prev else ""),
        )

    eff_default = (
        default_agent
        if default_agent in selected_agents
        else (selected_agents[0] if selected_agents else "claude")
    )

    svc_mounts_by_id: dict[str, list[str]] = {}
    for sm in (service_mounts or []):
        sid = str(sm.get("service", "")).strip()
        src = str(sm.get("source", "")).strip()
        tgt = str(sm.get("target", "")).strip()
        mode = str(sm.get("mode", "ro")).strip() or "ro"
        if sid and src and tgt:
            svc_mounts_by_id.setdefault(sid, []).append(f"{src}:{tgt}:{mode}")

    services: dict[str, ServiceConfig] = {}
    for sid in SERVICES:
        prev_s = existing.services.get(sid) if existing else None
        is_enabled = sid in selected_services
        mounts_for_sid = svc_mounts_by_id.get(sid, [])
        if is_enabled or prev_s is not None or mounts_for_sid:
            services[sid] = ServiceConfig(
                enabled=is_enabled,
                image=(prev_s.image if prev_s else ""),
                local_port=(prev_s.local_port if prev_s else None),
                extra_ports=(dict(prev_s.extra_ports) if prev_s else {}),
                user=(prev_s.user if prev_s else ""),
                password=(prev_s.password if prev_s else ""),
                databases=(list(prev_s.databases) if prev_s else []),
                init_dir=service_init_dirs.get(sid, prev_s.init_dir if prev_s else "").strip(),
                env=(dict(prev_s.env) if prev_s else {}),
                ports=(list(prev_s.ports) if prev_s else []),
                mounts=mounts_for_sid if service_mounts is not None else (list(prev_s.mounts) if prev_s else []),
                command=(list(prev_s.command) if prev_s else []),
            )
    for cs in (custom_services or []):
        cs_id = str(cs.get("id", "")).strip()
        if not cs_id or cs_id in SERVICES:
            continue
        prev_cs = existing.services.get(cs_id) if existing else None
        raw_ports = parse_csv_or_space(str(cs.get("ports", "")))
        parsed_ports: list[int] = []
        for ptok in raw_ports:
            try:
                parsed_ports.append(int(ptok))
            except ValueError:
                parsed_ports.append(-1)
        raw_cmd = str(cs.get("command", "")).strip()
        cmd_list = raw_cmd.split() if raw_cmd else (list(prev_cs.command) if prev_cs else [])
        services[cs_id] = ServiceConfig(
            enabled=True,
            image=str(cs.get("image", "")).strip(),
            local_port=(prev_cs.local_port if prev_cs else None),
            extra_ports=(dict(prev_cs.extra_ports) if prev_cs else {}),
            user=(prev_cs.user if prev_cs else ""),
            password=(prev_cs.password if prev_cs else ""),
            databases=(list(prev_cs.databases) if prev_cs else []),
            init_dir=(prev_cs.init_dir if prev_cs else ""),
            env=(dict(prev_cs.env) if prev_cs else {}),
            ports=parsed_ports,
            mounts=svc_mounts_by_id.get(cs_id, []),
            command=cmd_list,
        )

    prev_feat = existing.features if existing else FeaturesConfig()
    eff_git_mode = (
        git_mode.strip()
        if git_mode is not None
        else ("session" if "session_git" in selected_features else "none")
    )
    features = FeaturesConfig(
        git_mode=eff_git_mode,
        session_git=(eff_git_mode == "session"),
        session_git_max_file_mb=prev_feat.session_git_max_file_mb,
        git_log_limit=prev_feat.git_log_limit,
        persistent_memory=("persistent_memory" in selected_features),
        clipboard_images=("clipboard_images" in selected_features),
        browser_live=("browser_live" in selected_features),
        browser_port=prev_feat.browser_port,
        browser_slowmo=prev_feat.browser_slowmo,
        db_cli=("db_cli" in selected_features),
        service_logs=("service_logs" in selected_features),
    )

    try:
        pids_int = int(pids_limit.strip()) if pids_limit.strip() else 512
    except ValueError:
        pids_int = -1

    try:
        strata_port_int = int(strata_port.strip()) if strata_port.strip() else 8080
    except ValueError:
        strata_port_int = -1

    cleaned_versions = {
        k: v.strip()
        for k, v in toolchain_versions.items()
        if k in TOOLCHAINS and v.strip()
    }

    if (
        selected_mask_dirs is not None
        or selected_mask_files is not None
        or selected_readonly_paths is not None
    ):
        d_sel = selected_mask_dirs if selected_mask_dirs is not None else PRESET_MASK_DIRS
        f_sel = selected_mask_files if selected_mask_files is not None else PRESET_MASK_FILES
        r_sel = selected_readonly_paths if selected_readonly_paths is not None else PRESET_READONLY_PATHS
        if not d_sel and not f_sel and not r_sel:
            eff_preset = False
            excl_dirs: list[str] = []
            excl_files: list[str] = []
            excl_ro: list[str] = []
        else:
            eff_preset = True
            excl_dirs, excl_files, excl_ro = compute_mask_excludes(d_sel, f_sel, r_sel)
    else:
        eff_preset = use_default_preset
        excl_dirs = parse_csv_or_space(exclude_dir_names)
        excl_files = parse_csv_or_space(exclude_file_names)
        excl_ro = (
            parse_csv_or_space(exclude_readonly_paths)
            if exclude_readonly_paths
            else (list(existing.masks.exclude_readonly_paths) if existing else [])
        )

    eff_extra_dirs = (
        parse_csv_or_space(extra_dirs)
        if extra_dirs
        else (list(existing.masks.extra_dirs) if existing else [])
    )

    merged_excluded: list[str] = []
    seen_excl: set[str] = set()
    for item in [
        *(selected_excluded_commands or []),
        *parse_csv_or_lines(sandbox_excluded_commands),
    ]:
        clean = item.strip()
        if clean and clean not in seen_excl:
            merged_excluded.append(clean)
            seen_excl.add(clean)

    return Profile(
        name=name.strip(),
        default_agent=eff_default,
        image=(existing.image if existing else ""),
        proxy_image=(existing.proxy_image if existing else "docker.io/ubuntu/squid:latest"),
        repos=list(repos),
        agents=agents,
        toolchain=ToolchainConfig(
            enabled=[tc for tc in selected_toolchains if tc in TOOLCHAINS],
            versions=cleaned_versions,
            extra_apt=parse_csv_or_space(extra_apt),
            extra_pip=parse_csv_or_space(extra_pip),
            extra_npm=parse_csv_or_space(extra_npm),
            pip_requirements=parse_csv_or_space(pip_requirements),
            pip_extra_args=parse_csv_or_space(pip_extra_args),
            dockerfile_snippet=(existing.toolchain.dockerfile_snippet if existing else ""),
        ),
        services=services,
        masks=MaskConfig(
            use_default_preset=eff_preset,
            extra_dir_names=parse_csv_or_space(extra_dir_names),
            extra_dirs=eff_extra_dirs,
            extra_file_names=parse_csv_or_space(extra_file_names),
            extra_paths=parse_csv_or_space(extra_paths),
            extra_readonly_paths=(list(existing.masks.extra_readonly_paths) if existing else []),
            exclude_dir_names=excl_dirs,
            exclude_file_names=excl_files,
            exclude_readonly_paths=excl_ro,
        ),
        resources=ResourcesConfig(
            mem_limit=mem_limit.strip() or "4g",
            cpus=cpus.strip() or "4",
            pids_limit=pids_int,
            tmp_size=tmp_size.strip() or "1g",
        ),
        features=features,
        network=NetworkConfig(
            internet_access=bool(internet_access),
        ),
        sandbox=SandboxConfig(
            enabled=bool(sandbox_enabled),
            auto_allow_bash=bool(sandbox_auto_allow_bash),
            allow_unsandboxed_commands=bool(sandbox_allow_unsandboxed),
            approval_policy=(sandbox_approval_policy or "on-request").strip(),
            use_default_excluded_commands=bool(sandbox_use_default_excluded),
            excluded_commands=merged_excluded,
            allow_write=parse_csv_or_space(sandbox_allow_write),
            deny_read=parse_csv_or_space(sandbox_deny_read),
            network_access=bool(sandbox_network_access),
            allowed_domains=parse_csv_or_space(sandbox_allowed_domains),
            allow_local_binding=bool(sandbox_allow_local_binding),
        ),
        mounts=list(mounts) if mounts is not None else [],
        env=dict(env) if env is not None else {},
        ssh=SshConfig(
            enabled=bool(ssh_enabled),
            mode=(ssh_mode or "agent").strip(),
            key_path=ssh_key_path.strip(),
            config_path=ssh_config_path.strip(),
            config_d_dir=ssh_config_d_dir.strip(),
            known_hosts_path=ssh_known_hosts_path.strip(),
            strict_host_key_checking=(ssh_strict_host_key_checking or "accept-new").strip(),
            allowed_hosts=parse_csv_or_space(ssh_allowed_hosts),
        ),
        strata=StrataConfig(
            enabled=bool(strata_enabled),
            port=strata_port_int,
            preset=(existing.strata.preset if existing else ""),
            family=strata_family.strip(),
            model=strata_model.strip(),
            context=strata_context.strip() or "32k",
            auto_start=bool(strata_auto_start),
            extra_args=(list(existing.strata.extra_args) if existing else []),
        ),
    )


def wizard_state_to_profile(
    state: dict[str, Any],
    *,
    existing: Profile | None = None,
) -> Profile:
    """Build a Profile from a JSON wizard state dict (preserving extra repo mask rules)."""
    prev_by_name = (
        {r.resolved_name(): r for r in existing.repos} if existing else {}
    )
    repos: list[RepoConfig] = []
    for raw_r in state.get("repos", []):
        if not isinstance(raw_r, dict):
            continue
        path = str(raw_r.get("path", ""))
        name = str(raw_r.get("name", ""))
        mode = str(raw_r.get("mode", "rw"))
        workdir = str(raw_r.get("workdir", ""))
        mount_path = str(raw_r.get("mount_path", ""))
        overlay_dir = str(raw_r.get("overlay_dir", ""))
        rname = name or (Path(path.rstrip("/")).name if path.rstrip("/") else "")
        prev = prev_by_name.get(rname)
        if prev is not None:
            repos.append(
                RepoConfig(
                    path=path,
                    name=name,
                    mode=mode,
                    workdir=workdir,
                    mount_path=mount_path,
                    overlay_dir=overlay_dir,
                    mask_extra_dir_names=list(prev.mask_extra_dir_names),
                    mask_extra_dirs=list(prev.mask_extra_dirs),
                    mask_extra_file_names=list(prev.mask_extra_file_names),
                    mask_extra_paths=list(prev.mask_extra_paths),
                    mask_extra_readonly_paths=list(prev.mask_extra_readonly_paths),
                    mask_exclude_dir_names=list(prev.mask_exclude_dir_names),
                    mask_exclude_file_names=list(prev.mask_exclude_file_names),
                    mask_exclude_readonly_paths=list(prev.mask_exclude_readonly_paths),
                )
            )
        else:
            repos.append(
                RepoConfig(
                    path=path,
                    name=name,
                    mode=mode,
                    workdir=workdir,
                    mount_path=mount_path,
                    overlay_dir=overlay_dir,
                )
            )

    mounts: list[MountConfig] = []
    for raw_m in state.get("mounts", []):
        if not isinstance(raw_m, dict):
            continue
        am_raw = raw_m.get("apply_masks", "auto")
        if am_raw in (True, "on", "true"):
            am_val: bool | None = True
        elif am_raw in (False, "off", "false"):
            am_val = False
        else:
            am_val = None
        mounts.append(
            MountConfig(
                source=str(raw_m.get("source", "")),
                target=str(raw_m.get("target", "")),
                mode=str(raw_m.get("mode", "ro")),
                apply_masks=am_val,
                description=str(raw_m.get("description", "")),
            )
        )
    raw_env = state.get("env", {})
    env_dict = {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}

    raw_sel_d = state.get("selected_mask_dirs")
    raw_sel_f = state.get("selected_mask_files")
    raw_sel_r = state.get("selected_readonly_paths")
    raw_sel_excl = state.get("selected_excluded_commands")
    return build_profile_from_wizard_state(
        name=str(state.get("name", "default")),
        repos=repos,
        selected_agents=list(state.get("selected_agents", ["claude"])),
        default_agent=str(state.get("default_agent", "claude")),
        agent_models={str(k): str(v) for k, v in dict(state.get("agent_models", {})).items()},
        selected_toolchains=list(state.get("selected_toolchains", [])),
        toolchain_versions={str(k): str(v) for k, v in dict(state.get("toolchain_versions", {})).items()},
        extra_apt=str(state.get("extra_apt", "")),
        extra_pip=str(state.get("extra_pip", "")),
        extra_npm=str(state.get("extra_npm", "")),
        pip_requirements=str(state.get("pip_requirements", "")),
        pip_extra_args=str(state.get("pip_extra_args", "")),
        selected_services=list(state.get("selected_services", [])),
        service_init_dirs={str(k): str(v) for k, v in dict(state.get("service_init_dirs", {})).items()},
        selected_features=list(state.get("selected_features", [])),
        use_default_preset=bool(state.get("use_default_preset", True)),
        extra_dir_names=str(state.get("extra_dir_names", "")),
        extra_dirs=str(state.get("extra_dirs", "")),
        extra_file_names=str(state.get("extra_file_names", "")),
        extra_paths=str(state.get("extra_paths", "")),
        exclude_dir_names=str(state.get("exclude_dir_names", "")),
        exclude_file_names=str(state.get("exclude_file_names", "")),
        exclude_readonly_paths=str(state.get("exclude_readonly_paths", "")),
        selected_mask_dirs=list(raw_sel_d) if isinstance(raw_sel_d, list) else None,
        selected_mask_files=list(raw_sel_f) if isinstance(raw_sel_f, list) else None,
        selected_readonly_paths=list(raw_sel_r) if isinstance(raw_sel_r, list) else None,
        git_mode=str(state["git_mode"]) if "git_mode" in state else None,
        mem_limit=str(state.get("mem_limit", "4g")),
        cpus=str(state.get("cpus", "4")),
        pids_limit=str(state.get("pids_limit", "512")),
        tmp_size=str(state.get("tmp_size", "1g")),
        internet_access=bool(state.get("internet_access", False)),
        sandbox_enabled=bool(state.get("sandbox_enabled", True)),
        sandbox_auto_allow_bash=bool(state.get("sandbox_auto_allow_bash", True)),
        sandbox_allow_unsandboxed=bool(state.get("sandbox_allow_unsandboxed", True)),
        sandbox_approval_policy=str(state.get("sandbox_approval_policy", "on-request")),
        sandbox_use_default_excluded=bool(state.get("sandbox_use_default_excluded", True)),
        selected_excluded_commands=list(raw_sel_excl) if isinstance(raw_sel_excl, list) else None,
        sandbox_excluded_commands=str(state.get("sandbox_excluded_commands", "")),
        sandbox_allow_write=str(state.get("sandbox_allow_write", "")),
        sandbox_deny_read=str(state.get("sandbox_deny_read", "")),
        sandbox_network_access=bool(state.get("sandbox_network_access", False)),
        sandbox_allowed_domains=str(state.get("sandbox_allowed_domains", "")),
        sandbox_allow_local_binding=bool(state.get("sandbox_allow_local_binding", False)),
        mounts=mounts,
        env=env_dict,
        ssh_enabled=bool(state.get("ssh_enabled", False)),
        ssh_mode=str(state.get("ssh_mode", "agent")),
        ssh_key_path=str(state.get("ssh_key_path", "")),
        ssh_config_path=str(state.get("ssh_config_path", "")),
        ssh_config_d_dir=str(state.get("ssh_config_d_dir", "")),
        ssh_known_hosts_path=str(state.get("ssh_known_hosts_path", "")),
        ssh_strict_host_key_checking=str(state.get("ssh_strict_host_key_checking", "accept-new")),
        ssh_allowed_hosts=str(state.get("ssh_allowed_hosts", "")),
        strata_enabled=bool(state.get("strata_enabled", False)),
        strata_auto_start=bool(state.get("strata_auto_start", True)),
        strata_port=str(state.get("strata_port", "8080")),
        strata_family=str(state.get("strata_family", "")),
        strata_model=str(state.get("strata_model", "")),
        strata_context=str(state.get("strata_context", "32k")),
        service_mounts=[dict(x) for x in state.get("service_mounts", []) if isinstance(x, dict)],
        custom_services=[dict(x) for x in state.get("custom_services", []) if isinstance(x, dict)],
        existing=existing,
    )


def create_wizard_app(
    existing: Profile | None = None,
    *,
    default_name: str = "default",
    initial_repo: Path | None = None,
    draft_state: dict[str, Any] | None = None,
    on_draft_change: Callable[[dict[str, Any]], None] | None = None,
    on_reset_draft: Callable[[], None] | None = None,
):
    """Create the Textual wizard App instance without running it."""
    try:
        from textual.app import App, ComposeResult
        from textual.binding import Binding
        from textual.containers import Horizontal, VerticalScroll
        from textual.widgets import (
            Button,
            DataTable,
            Footer,
            Header,
            Input,
            Label,
            Select,
            SelectionList,
            Static,
            Switch,
            TabbedContent,
            TabPane,
        )
    except ImportError as exc:
        raise RuntimeError(
            "textual is not installed. Install dependencies with `./install.sh` (or `pip install -e .`)."
        ) from exc

    if draft_state is not None:
        base_state = {**default_wizard_state(default_name, initial_repo), **draft_state}
    elif existing is not None:
        base_state = profile_to_wizard_state(existing)
    else:
        base_state = default_wizard_state(default_name, initial_repo)

    class AivoryWizardApp(App[Profile | None]):
        TITLE = "aivory — Sandbox Profile Configuration"
        BINDINGS = [
            Binding("ctrl+s", "save_profile", "Save", show=True),
            Binding("ctrl+q", "cancel", "Save draft & quit", show=True),
            Binding("escape", "cancel", "Save draft & quit", show=False),
        ]
        CSS = """
        Screen { layout: vertical; }
        .section-title { text-style: bold; margin: 1 0 0 0; color: $accent; width: 100%; height: auto; }
        .hint { color: $text-muted; margin: 0 0 1 0; width: 100%; height: auto; }
        .row { height: auto; margin: 0 0 1 0; }
        .row Input { width: 1fr; margin-right: 1; }
        .row Select { width: 18; margin-right: 1; }
        .switch-row { height: auto; margin: 0 0 1 0; align-vertical: middle; }
        .switch-row Switch { margin-right: 2; }
        .switch-label { width: 1fr; height: auto; }
        .field-label { width: 24; height: auto; padding-top: 1; }
        #summary-text { width: 100%; height: auto; }
        #repo-msg, #mount-msg, #env-msg, #ssh-msg, #svc-mount-msg, #custom-svc-msg { width: 100%; height: auto; }
        #repo-table, #mount-table, #env-table, #svc-mount-table, #custom-svc-table { height: 7; margin: 1 0; }
        .warn-box { color: $warning; margin: 1 0; }
        .err-box { color: $error; margin: 1 0; }
        .ok-box { color: $success; margin: 1 0; }
        #tabs { height: 1fr; }
        #sel-git-mode { width: 1fr; margin: 0 0 1 0; }
        #nav-bar { height: auto; padding: 0 1; }
        #nav-bar Button { margin-right: 1; }
        SelectionList { height: auto; max-height: 12; margin: 0 0 1 0; }
        """

        def __init__(self) -> None:
            super().__init__()
            self._init_state = base_state
            self._restored_draft = draft_state is not None
            self._wizard_mounted = False
            self._saved = False
            self._suppress_draft = False
            self._repos: list[dict[str, str]] = [
                {
                    "path": str(r.get("path", "")),
                    "name": str(r.get("name", "")),
                    "mode": str(r.get("mode", "rw")),
                    "workdir": str(r.get("workdir", "")),
                    "mount_path": str(r.get("mount_path", "")),
                    "overlay_dir": str(r.get("overlay_dir", "")),
                }
                for r in base_state.get("repos", [])
                if isinstance(r, dict)
            ]
            self._mounts: list[dict[str, str]] = [
                {
                    "source": str(m.get("source", "")),
                    "target": str(m.get("target", "")),
                    "mode": str(m.get("mode", "ro")),
                    "apply_masks": str(m.get("apply_masks", "auto")),
                    "description": str(m.get("description", "")),
                }
                for m in base_state.get("mounts", [])
                if isinstance(m, dict)
            ]
            raw_env = base_state.get("env", {})
            self._env: dict[str, str] = (
                {str(k): str(v) for k, v in raw_env.items()} if isinstance(raw_env, dict) else {}
            )
            self._service_mounts: list[dict[str, str]] = [
                {
                    "service": str(m.get("service", "")),
                    "source": str(m.get("source", "")),
                    "target": str(m.get("target", "")),
                    "mode": str(m.get("mode", "ro")),
                }
                for m in base_state.get("service_mounts", [])
                if isinstance(m, dict)
            ]
            self._custom_services: list[dict[str, str]] = [
                {
                    "id": str(c.get("id", "")),
                    "image": str(c.get("image", "")),
                    "ports": str(c.get("ports", "")),
                    "command": str(c.get("command", "")),
                }
                for c in base_state.get("custom_services", [])
                if isinstance(c, dict)
            ]

        def compose(self) -> ComposeResult:
            st = self._init_state
            sel_agents = set(st.get("selected_agents", ["claude"]))
            agent_models = dict(st.get("agent_models", {}))
            sel_tcs = set(st.get("selected_toolchains", []))
            tc_vers = dict(st.get("toolchain_versions", {}))
            sel_svcs = set(st.get("selected_services", []))
            svc_inits = dict(st.get("service_init_dirs", {}))
            sel_feats = set(st.get("selected_features", []))

            yield Header()
            with TabbedContent(id="tabs"):
                with TabPane("1. Profile & Repos", id="tab-repos"):
                    with VerticalScroll():
                        yield Label("Profile name", classes="section-title")
                        yield Label(
                            "Lowercase letters, digits, underscores, or hyphens (a-z, 0-9, _, -).",
                            classes="hint",
                        )
                        yield Input(
                            value=str(st.get("name", default_name)),
                            placeholder="e.g. my-project",
                            id="inp-name",
                        )
                        yield Label("Mounted repositories (1 or more)", classes="section-title")
                        yield Label(
                            "Mount repos as 'rw' (writable, isolated session-git) or 'ro' (read-only reference).",
                            classes="hint",
                        )
                        yield DataTable(id="repo-table", cursor_type="row")
                        with Horizontal(classes="row"):
                            yield Button("Toggle rw/ro", id="btn-repo-toggle")
                            yield Button("Remove selected", id="btn-repo-rm", variant="error")
                        yield Label("Add repository", classes="section-title")
                        yield Label(
                            "Optional workdir is a relative subfolder inside the repo to start in. "
                            "Optional mount target overrides `/workspace/<name>`. "
                            "Optional overlay_dir is a host folder of read-only dummy/stub files mounted over matching repo paths (host repo stays untouched).",
                            classes="hint",
                        )
                        with Horizontal(classes="row"):
                            yield Input(placeholder="Host path (e.g. ~/Projects/app)", id="inp-repo-path")
                            yield Input(placeholder="Optional name", id="inp-repo-name")
                            yield Select([("rw", "rw"), ("ro", "ro")], value="rw", id="sel-repo-mode")
                        with Horizontal(classes="row"):
                            yield Input(placeholder="Optional mount target", id="inp-repo-mount-path")
                            yield Input(placeholder="Optional workdir", id="inp-repo-workdir")
                            yield Input(placeholder="Optional overlay_dir (dummy files)", id="inp-repo-overlay-dir")
                            yield Button("Add", id="btn-repo-add", variant="primary")
                        yield Static("", id="repo-msg")

                with TabPane("2. Mounts & Env", id="tab-mounts"):
                    with VerticalScroll():
                        yield Label("Extra host mounts (files or directories outside repositories)", classes="section-title")
                        yield Label(
                            "Pass indispensable external configs/assets (e.g. sibling folders above a repo or dev/sandbox substitutes) "
                            "without exposing decryption passwords or unrelated host files. "
                            "Directory mounts are automatically secret-masked unless 'Masks' is set to off.",
                            classes="hint",
                        )
                        yield DataTable(id="mount-table", cursor_type="row")
                        with Horizontal(classes="row"):
                            yield Button("Toggle ro/rw", id="btn-mount-toggle-mode")
                            yield Button("Cycle masks (auto/on/off)", id="btn-mount-toggle-masks")
                            yield Button("Remove selected", id="btn-mount-rm", variant="error")
                        yield Label("Add extra mount", classes="section-title")
                        with Horizontal(classes="row"):
                            yield Input(placeholder="Host path (file or dir)", id="inp-mount-source")
                            yield Input(placeholder="Container target (e.g. /etc/app/cfg)", id="inp-mount-target")
                            yield Select([("ro", "ro"), ("rw", "rw")], value="ro", id="sel-mount-mode")
                            yield Select(
                                [("auto", "auto"), ("on", "on"), ("off", "off")],
                                value="auto",
                                id="sel-mount-masks",
                            )
                            yield Input(placeholder="Optional description", id="inp-mount-desc")
                            yield Button("Add", id="btn-mount-add", variant="primary")
                        yield Static("", id="mount-msg")

                        yield Label("Custom environment variables (non-secret only)", classes="section-title")
                        yield Label(
                            "Injected into the agent container (e.g. APP_CONFIG=/etc/app/sandbox.ini). "
                            "Do NOT put real secrets or API keys here.",
                            classes="hint",
                        )
                        yield DataTable(id="env-table", cursor_type="row")
                        with Horizontal(classes="row"):
                            yield Input(placeholder="KEY (e.g. APP_ENV)", id="inp-env-key")
                            yield Input(placeholder="VALUE", id="inp-env-val")
                            yield Button("Set / Update", id="btn-env-add", variant="primary")
                            yield Button("Remove selected", id="btn-env-rm", variant="error")
                        yield Static("", id="env-msg")

                with TabPane("3. Agents", id="tab-agents"):
                    with VerticalScroll():
                        yield Label("AI agents to install in the image", classes="section-title")
                        yield Label(
                            "Only selected agents are installed so the sandbox image stays minimal.",
                            classes="hint",
                        )
                        yield SelectionList[str](
                            *[
                                (f"{spec.label} — {spec.description}", aid, aid in sel_agents)
                                for aid, spec in AGENTS.items()
                            ],
                            id="list-agents",
                        )
                        yield Label("Default agent", classes="section-title")
                        yield Label(
                            "Launched when running bare `aivory` without specifying an agent.",
                            classes="hint",
                        )
                        def_agent = str(st.get("default_agent", "claude"))
                        yield Select(
                            [(spec.label, aid) for aid, spec in AGENTS.items()],
                            value=(def_agent if def_agent in AGENTS else "claude"),
                            id="sel-default-agent",
                        )
                        yield Label("Models (optional — leave empty for CLI default)", classes="section-title")
                        for aid, spec in AGENTS.items():
                            with Horizontal(classes="row"):
                                yield Label(f"{spec.label}:", classes="field-label")
                                yield Input(
                                    value=str(agent_models.get(aid, spec.default_model)),
                                    placeholder="e.g. opus",
                                    id=f"inp-model-{aid}",
                                )
                        yield Label("Local inference — Strata (AMD)", classes="section-title")
                        yield Label(
                            "Run OpenCode, Claude Code, or Codex offline against a host Strata server "
                            "using `aivory <agent> --strata`. Run `aivory strata setup` on the host first.",
                            classes="hint",
                        )
                        with Horizontal(classes="switch-row"):
                            yield Switch(
                                value=bool(st.get("strata_enabled", False)),
                                id="sw-strata-enabled",
                            )
                            yield Label(
                                "Enable Strata local inference (use `aivory <agent> --strata`)",
                                classes="switch-label",
                            )
                        with Horizontal(classes="switch-row"):
                            yield Switch(
                                value=bool(st.get("strata_auto_start", True)),
                                id="sw-strata-autostart",
                            )
                            yield Label(
                                "Auto-start Strata host server when launching with `--strata`",
                                classes="switch-label",
                            )
                        with Horizontal(classes="row"):
                            yield Input(
                                value=str(st.get("strata_port", "8080")),
                                placeholder="Port (default 8080)",
                                id="inp-strata-port",
                            )
                            yield Input(
                                value=str(st.get("strata_family", "")),
                                placeholder="Family (e.g. qwen, coder)",
                                id="inp-strata-family",
                            )
                            yield Input(
                                value=str(st.get("strata_model", "")),
                                placeholder="Model (e.g. Balanced, Compact, q2_0)",
                                id="inp-strata-model",
                            )
                            yield Input(
                                value=str(st.get("strata_context", "32k")),
                                placeholder="Context (e.g. 32k)",
                                id="inp-strata-context",
                            )

                with TabPane("4. Toolchain", id="tab-toolchain"):
                    with VerticalScroll():
                        yield Label("Toolchain presets and system packages", classes="section-title")
                        yield Label(
                            "Required dependencies (e.g. Node.js for Claude/Codex or Playwright) are added automatically.",
                            classes="hint",
                        )
                        yield SelectionList[str](
                            *[
                                (f"{spec.label} [{spec.category}] — {spec.description}", tid, tid in sel_tcs)
                                for tid, spec in TOOLCHAINS.items()
                            ],
                            id="list-toolchains",
                        )
                        yield Label("Toolchain versions (optional)", classes="section-title")
                        for tid, spec in TOOLCHAINS.items():
                            if not spec.versionable:
                                continue
                            with Horizontal(classes="row"):
                                yield Label(f"{spec.label}:", classes="field-label")
                                yield Input(
                                    value=str(tc_vers.get(tid, spec.default_version)),
                                    placeholder=spec.default_version,
                                    id=f"inp-ver-{tid}",
                                )
                        yield Label("Extra packages (space- or comma-separated)", classes="section-title")
                        yield Input(
                            value=str(st.get("extra_apt", "")),
                            placeholder="extra_apt (e.g. jq sqlite3 libpq-dev)",
                            id="inp-extra-apt",
                        )
                        yield Input(
                            value=str(st.get("extra_pip", "")),
                            placeholder="extra_pip (e.g. httpx black)",
                            id="inp-extra-pip",
                        )
                        yield Input(
                            value=str(st.get("extra_npm", "")),
                            placeholder="extra_npm (e.g. typescript tsx)",
                            id="inp-extra-npm",
                        )
                        yield Input(
                            value=str(st.get("pip_requirements", "")),
                            placeholder="pip_requirements (paths to requirements.txt, e.g. ~/Projects/app/requirements.txt)",
                            id="inp-pip-requirements",
                        )
                        yield Input(
                            value=str(st.get("pip_extra_args", "")),
                            placeholder="pip_extra_args (optional pip flags, e.g. --no-binary lxml,xmlsec)",
                            id="inp-pip-extra-args",
                        )

                with TabPane("5. Services", id="tab-services"):
                    with VerticalScroll():
                        yield Label("Isolated sidecar services", classes="section-title")
                        yield Label(
                            "Run on an internal Podman network and forwarded to localhost inside the agent container.",
                            classes="hint",
                        )
                        yield SelectionList[str](
                            *[
                                (
                                    f"{spec.label} (ports: {', '.join(str(p) for p in spec.ports)}) — {spec.description}",
                                    sid,
                                    sid in sel_svcs,
                                )
                                for sid, spec in SERVICES.items()
                            ],
                            id="list-services",
                        )
                        yield Button("Auto-select recommended DB clients", id="btn-suggest-clients")
                        yield Static("", id="svc-warn", classes="warn-box")
                        yield Label("Optional SQL init (anonymized schema/seed)", classes="section-title")
                        yield Label(
                            "Mount a single .sql file or a directory loaded when the database volume is first created.",
                            classes="hint",
                        )
                        for sid, spec in SERVICES.items():
                            if not spec.supports_init_dir:
                                continue
                            with Horizontal(classes="row"):
                                yield Label(f"{spec.label} init_dir:", classes="field-label")
                                yield Input(
                                    value=str(svc_inits.get(sid, "")),
                                    placeholder="/path/to/schema.sql or folder/",
                                    id=f"inp-init-{sid}",
                                )

                        yield Label("Sidecar config mounts (optional)", classes="section-title")
                        yield Label(
                            "Mount host config files into any sidecar container (e.g. rabbitmq -> /etc/rabbitmq/rabbitmq.conf "
                            "or /etc/rabbitmq/definitions.json; pgbouncer -> /etc/pgbouncer/pgbouncer.ini or /etc/pgbouncer/userlist.txt).",
                            classes="hint",
                        )
                        yield DataTable(id="svc-mount-table", cursor_type="row")
                        with Horizontal(classes="row"):
                            yield Button("Remove selected", id="btn-svc-mount-rm", variant="error")
                        with Horizontal(classes="row"):
                            yield Input(placeholder="Service (e.g. rabbitmq, pgbouncer)", id="inp-svc-mount-service")
                            yield Input(placeholder="Host path", id="inp-svc-mount-source")
                            yield Input(placeholder="Container target (e.g. /etc/rabbitmq/rabbitmq.conf)", id="inp-svc-mount-target")
                            yield Select([("ro", "ro"), ("rw", "rw")], value="ro", id="sel-svc-mount-mode")
                            yield Button("Add", id="btn-svc-mount-add", variant="primary")
                        yield Static("", id="svc-mount-msg")

                        yield Label("Custom sidecar services (optional)", classes="section-title")
                        yield Label(
                            "Add any extra container image on the internal service network (forwarded to localhost inside the agent container).",
                            classes="hint",
                        )
                        yield DataTable(id="custom-svc-table", cursor_type="row")
                        with Horizontal(classes="row"):
                            yield Button("Remove selected", id="btn-custom-svc-rm", variant="error")
                        with Horizontal(classes="row"):
                            yield Input(placeholder="Name (e.g. memcached)", id="inp-custom-svc-name")
                            yield Input(placeholder="Image (e.g. docker.io/library/memcached:1.6)", id="inp-custom-svc-image")
                            yield Input(placeholder="Ports (e.g. 11211)", id="inp-custom-svc-ports")
                            yield Button("Add", id="btn-custom-svc-add", variant="primary")
                        yield Static("", id="custom-svc-msg")

                with TabPane("6. Features & Resources", id="tab-features"):
                    with VerticalScroll():
                        yield Label("Git mode inside container", classes="section-title")
                        yield Label(
                            "Choose whether to isolate git with a fresh empty baseline, mount the real .git "
                            "(read-only or writable), or disable git completely.",
                            classes="hint",
                        )
                        gm_val = str(st.get("git_mode", "session"))
                        yield Select(
                            [
                                ("session — isolated empty baseline git (default, real .git hidden)", "session"),
                                ("log-only — real .git hidden; read-only git log snapshot (no diffs/show)", "log-only"),
                                ("host-ro — real .git read-only (log/diff/blame, no commits/resets)", "host-ro"),
                                ("host-rw — real .git writable on rw repos (.git/hooks read-only)", "host-rw"),
                                ("none — hide .git and disable git completely inside container", "none"),
                            ],
                            value=(gm_val if gm_val in VALID_GIT_MODES else "session"),
                            id="sel-git-mode",
                        )
                        yield Label("aivory features to enable", classes="section-title")
                        yield Label(
                            "Toggle session isolation helpers, persistent memory, clipboard bridge, live browser, and logs.",
                            classes="hint",
                        )
                        yield SelectionList[str](
                            *[
                                (f"{spec.label} — {spec.description}", fid, fid in sel_feats)
                                for fid, spec in FEATURES.items()
                            ],
                            id="list-features",
                        )
                        yield Label("Container resource limits", classes="section-title")
                        yield Label(
                            "Max RAM (MEM), CPU cores (CPUs), processes/threads (PIDs), and /tmp RAM disk (TMP) "
                            "enforced by Podman Linux cgroups (set to 0 to disable a limit).",
                            classes="hint",
                        )
                        with Horizontal(classes="row"):
                            yield Input(value=str(st.get("mem_limit", "4g")), placeholder="MEM (e.g. 4g)", id="inp-mem")
                            yield Input(value=str(st.get("cpus", "4")), placeholder="CPUs (e.g. 4)", id="inp-cpus")
                            yield Input(value=str(st.get("pids_limit", "512")), placeholder="PIDs", id="inp-pids")
                            yield Input(value=str(st.get("tmp_size", "1g")), placeholder="TMP (e.g. 1g)", id="inp-tmp")

                with TabPane("7. Network & Sandbox", id="tab-security"):
                    with VerticalScroll():
                        yield Label("Container network access", classes="section-title")
                        yield Label(
                            "Off (recommended): egress restricted through Squid to the agent provider allowlist only; "
                            "web tools are disabled. On: direct internet egress and web tools enabled. "
                            "You can always force Squid for a single launch with `aivory --squid`.",
                            classes="hint",
                        )
                        with Horizontal(classes="switch-row"):
                            yield Switch(
                                value=bool(st.get("internet_access", False)),
                                id="sw-internet-access",
                            )
                            yield Label(
                                "Enable direct internet access (bypass Squid by default for this profile)",
                                classes="switch-label",
                            )

                        yield Label("Inner bubblewrap sandbox (bwrap / codex sandbox / agy --sandbox)", classes="section-title")
                        yield Label(
                            "Adds a second sandbox layer inside the Podman container. Disable only if nested "
                            "bubblewrap conflicts with your workload; Podman isolation and secret masks remain active.",
                            classes="hint",
                        )
                        with Horizontal(classes="switch-row"):
                            yield Switch(
                                value=bool(st.get("sandbox_enabled", True)),
                                id="sw-sandbox-enabled",
                            )
                            yield Label(
                                "Enable inner bubblewrap sandbox (off = Podman container isolation only)",
                                classes="switch-label",
                            )
                        with Horizontal(classes="switch-row"):
                            yield Switch(
                                value=bool(st.get("sandbox_auto_allow_bash", True)),
                                id="sw-sandbox-auto-bash",
                            )
                            yield Label(
                                "Auto-allow sandboxed shell commands (autoAllowBashIfSandboxed / proceed-in-sandbox)",
                                classes="switch-label",
                            )
                        with Horizontal(classes="switch-row"):
                            yield Switch(
                                value=bool(st.get("sandbox_allow_unsandboxed", True)),
                                id="sw-sandbox-allow-unsandboxed",
                            )
                            yield Label(
                                "Allow requests to bypass the inner sandbox with approval (allowUnsandboxedCommands)",
                                classes="switch-label",
                            )
                        with Horizontal(classes="row"):
                            yield Label("Codex approval policy:", classes="field-label")
                            ap_val = str(st.get("sandbox_approval_policy", "on-request"))
                            yield Select(
                                [(p, p) for p in VALID_APPROVAL_POLICIES],
                                value=(ap_val if ap_val in VALID_APPROVAL_POLICIES else "on-request"),
                                id="sel-sandbox-approval",
                            )
                        yield Label(
                            "on-request: ask when needed; untrusted: ask for untrusted commands; never: no approval prompts.",
                            classes="hint",
                        )

                        yield Label("Commands allowed to run outside bubblewrap (Claude Code only)", classes="section-title")
                        yield Label(
                            "Note: these commands are NOT blocked — they bypass nested bubblewrap and run directly in the "
                            "Podman container (useful for tools that conflict with bwrap or need localhost sidecars). "
                            "Podman isolation, secret masks, and Squid still apply.",
                            classes="hint",
                        )
                        with Horizontal(classes="switch-row"):
                            yield Switch(
                                value=bool(st.get("sandbox_use_default_excluded", True)),
                                id="sw-sandbox-default-excl",
                            )
                            yield Label(
                                "Bypass bubblewrap for default toolchain commands (make, pytest, npm, go, cargo, DB CLIs, ...)",
                                classes="switch-label",
                            )
                        raw_sel_excl = st.get("selected_excluded_commands")
                        sel_excl_cmds = (
                            set(raw_sel_excl) if isinstance(raw_sel_excl, list) else set()
                        )
                        yield SelectionList[str](
                            *[
                                (f"{cmd} — {desc}", cmd, cmd in sel_excl_cmds)
                                for cmd, desc in COMMON_EXCLUDED_COMMANDS
                            ],
                            id="list-sandbox-excluded",
                        )
                        yield Input(
                            value=str(st.get("sandbox_excluded_commands", "")),
                            placeholder="Additional commands to run outside bubblewrap, comma-separated (e.g. mycli *, gradle *)",
                            id="inp-sandbox-excluded",
                        )

                        yield Label("Extra filesystem paths inside bubblewrap", classes="section-title")
                        yield Label(
                            "Absolute paths separated by spaces or commas (e.g. shared caches to allowWrite or sensitive paths to denyRead).",
                            classes="hint",
                        )
                        yield Input(
                            value=str(st.get("sandbox_allow_write", "")),
                            placeholder="Extra allowWrite paths (e.g. /var/cache/pip /opt/shared)",
                            id="inp-sandbox-allow-write",
                        )
                        yield Input(
                            value=str(st.get("sandbox_deny_read", "")),
                            placeholder="Extra denyRead paths (e.g. /etc/shadow /var/lib/custom)",
                            id="inp-sandbox-deny-read",
                        )

                        yield Label("Network inside bubblewrap", classes="section-title")
                        yield Label(
                            "Only takes effect when direct internet access is enabled above. "
                            "Always overridden (blocked) when launching with `aivory --squid`.",
                            classes="hint",
                        )
                        with Horizontal(classes="switch-row"):
                            yield Switch(
                                value=bool(st.get("sandbox_network_access", False)),
                                id="sw-sandbox-net",
                            )
                            yield Label(
                                "Allow network access for commands running inside bubblewrap",
                                classes="switch-label",
                            )
                        with Horizontal(classes="switch-row"):
                            yield Switch(
                                value=bool(st.get("sandbox_allow_local_binding", False)),
                                id="sw-sandbox-local-bind",
                            )
                            yield Label(
                                "Allow binding to local ports inside bubblewrap (allowLocalBinding)",
                                classes="switch-label",
                            )
                        yield Input(
                            value=str(st.get("sandbox_allowed_domains", "")),
                            placeholder="Allowed domains inside bubblewrap (e.g. github.com *.npmjs.org)",
                            id="inp-sandbox-domains",
                        )

                with TabPane("8. SSH Access", id="tab-ssh"):
                    with VerticalScroll():
                        yield Label("Dedicated agent SSH identity", classes="section-title")
                        yield Label(
                            "Assign a dedicated SSH keypair to the agent (never your personal ~/.ssh/id_*), "
                            "so servers can restrict its user and permissions via authorized_keys. "
                            "Generate one with `aivory ssh-keygen [profile]`.",
                            classes="hint",
                        )
                        with Horizontal(classes="switch-row"):
                            yield Switch(
                                value=bool(st.get("ssh_enabled", False)),
                                id="sw-ssh-enabled",
                            )
                            yield Label(
                                "Enable dedicated SSH identity inside the sandbox (installs openssh-client)",
                                classes="switch-label",
                            )
                        with Horizontal(classes="row"):
                            yield Label("Key handling mode:", classes="field-label")
                            sm_val = str(st.get("ssh_mode", "agent"))
                            yield Select(
                                [
                                    ("agent — isolated host ssh-agent (private key never enters container)", "agent"),
                                    ("mount — read-only bind-mount of the dedicated private key", "mount"),
                                ],
                                value=(sm_val if sm_val in VALID_SSH_MODES else "agent"),
                                id="sel-ssh-mode",
                            )
                        with Horizontal(classes="row"):
                            yield Input(
                                value=str(st.get("ssh_key_path", "")),
                                placeholder="Dedicated private key path (e.g. ~/.config/aivory/ssh/default_ed25519)",
                                id="inp-ssh-key-path",
                            )
                            yield Button("Generate ed25519 key", id="btn-ssh-keygen", variant="primary")
                        yield Static("", id="ssh-msg")
                        yield Label("Optional SSH client config & known_hosts", classes="section-title")
                        yield Label(
                            "Sanitized before mounting: IdentityFile/ForwardAgent/LocalCommand are stripped and "
                            "config.d/ Includes are rewritten safely.",
                            classes="hint",
                        )
                        yield Input(
                            value=str(st.get("ssh_config_path", "")),
                            placeholder="Optional ssh_config file (e.g. ~/.ssh/config)",
                            id="inp-ssh-config-path",
                        )
                        yield Input(
                            value=str(st.get("ssh_config_d_dir", "")),
                            placeholder="Optional ssh config.d directory (e.g. ~/.ssh/config.d)",
                            id="inp-ssh-config-d",
                        )
                        yield Input(
                            value=str(st.get("ssh_known_hosts_path", "")),
                            placeholder="Optional known_hosts file (e.g. ~/.ssh/known_hosts)",
                            id="inp-ssh-known-hosts",
                        )
                        with Horizontal(classes="row"):
                            yield Label("StrictHostKeyChecking:", classes="field-label")
                            shc_val = str(st.get("ssh_strict_host_key_checking", "accept-new"))
                            yield Select(
                                [("accept-new", "accept-new"), ("yes", "yes")],
                                value=(shc_val if shc_val in VALID_SSH_HOST_CHECKING else "accept-new"),
                                id="sel-ssh-host-checking",
                            )
                        yield Label("Allowed SSH hosts for restricted/Squid mode (optional)", classes="section-title")
                        yield Label(
                            "When direct internet access is OFF (or `--squid` is used), only hosts/aliases listed here "
                            "(space- or comma-separated, e.g. `staging prod-ro 10.0.0.5:2222`) are reachable via an allowlisted host tunnel.",
                            classes="hint",
                        )
                        yield Input(
                            value=str(st.get("ssh_allowed_hosts", "")),
                            placeholder="Allowed SSH hosts/aliases (e.g. staging deploy-host:2222)",
                            id="inp-ssh-allowed-hosts",
                        )
                        yield Static("", id="ssh-warn", classes="warn-box")

                with TabPane("9. Secret Masks", id="tab-masks"):
                    with VerticalScroll():
                        raw_d = st.get("selected_mask_dirs")
                        raw_f = st.get("selected_mask_files")
                        raw_r = st.get("selected_readonly_paths")
                        if isinstance(raw_d, list):
                            sel_mask_dirs = {x.lower() for x in raw_d}
                        elif st.get("use_default_preset", True):
                            ex_d = {x.lower() for x in parse_csv_or_space(str(st.get("exclude_dir_names", "")))}
                            sel_mask_dirs = {d.lower() for d in PRESET_MASK_DIRS if d.lower() not in ex_d}
                        else:
                            sel_mask_dirs = set()
                        if isinstance(raw_f, list):
                            sel_mask_files = {x.lower() for x in raw_f}
                        elif st.get("use_default_preset", True):
                            ex_f = {x.lower() for x in parse_csv_or_space(str(st.get("exclude_file_names", "")))}
                            sel_mask_files = {f.lower() for f in PRESET_MASK_FILES if f.lower() not in ex_f}
                        else:
                            sel_mask_files = set()
                        if isinstance(raw_r, list):
                            sel_mask_ro = set(raw_r)
                        elif st.get("use_default_preset", True):
                            ex_r = set(parse_csv_or_space(str(st.get("exclude_readonly_paths", ""))))
                            sel_mask_ro = {r for r in PRESET_READONLY_PATHS if r not in ex_r}
                        else:
                            sel_mask_ro = set()

                        yield Label("Default secret masking presets", classes="section-title")
                        yield Label(
                            ".git handling is controlled by Git mode in Tab 5 (Features & Resources). "
                            "Masked paths appear as empty read-only files/directories.",
                            classes="hint",
                        )
                        with Horizontal(classes="row"):
                            yield Button("Select all presets", id="btn-masks-all")
                            yield Button("Deselect all", id="btn-masks-none")
                        yield Label("Secret directories (anywhere, case-insensitive)", classes="section-title")
                        yield SelectionList[str](
                            *[(d, d, d.lower() in sel_mask_dirs) for d in PRESET_MASK_DIRS],
                            id="list-mask-dirs",
                        )
                        yield Label("Secret file patterns (.env, keys, certificates, dumps, credentials)", classes="section-title")
                        yield SelectionList[str](
                            *[(f, f, f.lower() in sel_mask_files) for f in PRESET_MASK_FILES],
                            id="list-mask-files",
                        )
                        yield Label("Read-only protected agent/editor config paths (rw repos)", classes="section-title")
                        yield SelectionList[str](
                            *[(r, r, r in sel_mask_ro) for r in PRESET_READONLY_PATHS],
                            id="list-mask-ro",
                        )
                        yield Label("Custom extra masks (space- or comma-separated)", classes="section-title")
                        yield Input(
                            value=str(st.get("extra_dir_names", "")),
                            placeholder="Extra directory names (e.g. vault certs)",
                            id="inp-mask-extra-dirs",
                        )
                        yield Input(
                            value=str(st.get("extra_dirs", "")),
                            placeholder="Extra repo-relative directory paths (e.g. config/keys)",
                            id="inp-mask-extra-dir-paths",
                        )
                        yield Input(
                            value=str(st.get("extra_file_names", "")),
                            placeholder="Extra file patterns (e.g. *.local.json *.secret)",
                            id="inp-mask-extra-files",
                        )
                        yield Input(
                            value=str(st.get("extra_paths", "")),
                            placeholder="Extra repo-relative files (e.g. src/tokens.py)",
                            id="inp-mask-extra-paths",
                        )

                with TabPane("10. Summary", id="tab-summary"):
                    with VerticalScroll():
                        yield Static("", id="summary-text")
                        yield Static("", id="summary-status")
                        yield Button("Save profile (Ctrl+S)", id="btn-save", variant="success")

            with Horizontal(id="nav-bar"):
                yield Button("← Back", id="btn-prev")
                yield Button("Next →", id="btn-next", variant="primary")
                yield Button("Save profile", id="btn-save-bar", variant="success")
                yield Button("Reset to defaults", id="btn-reset", variant="warning")
                yield Button("Quit (save draft)", id="btn-cancel")
            yield Footer()

        def on_mount(self) -> None:
            table = self.query_one("#repo-table", DataTable)
            table.add_columns("Name", "Path", "Mode", "Workdir", "Mount target", "Overlay dir")
            self._refresh_repo_table()
            mtable = self.query_one("#mount-table", DataTable)
            mtable.add_columns("Source", "Target", "Mode", "Masks", "Description")
            self._refresh_mount_table()
            etable = self.query_one("#env-table", DataTable)
            etable.add_columns("Key", "Value")
            self._refresh_env_table()
            smtable = self.query_one("#svc-mount-table", DataTable)
            smtable.add_columns("Service", "Host path", "Container target", "Mode")
            self._refresh_svc_mount_table()
            cstable = self.query_one("#custom-svc-table", DataTable)
            cstable.add_columns("Name", "Image", "Ports")
            self._refresh_custom_svc_table()
            target_tab = str(self._init_state.get("active_tab", "tab-repos"))
            if target_tab in TAB_IDS:
                self.query_one("#tabs", TabbedContent).active = target_tab
            if self._restored_draft:
                self.query_one("#repo-msg", Static).update(
                    "Draft restored from previous session (use 'Reset to defaults' to start over)."
                )
            self._refresh_summary()
            self._wizard_mounted = True

        def _refresh_repo_table(self) -> None:
            table = self.query_one("#repo-table", DataTable)
            table.clear()
            for idx, r in enumerate(self._repos):
                p = r.get("path", "")
                rname = r.get("name", "") or (Path(p.rstrip("/")).name if p.rstrip("/") else "")
                mtarget = r.get("mount_path", "") or (f"/workspace/{rname}" if rname else "-")
                ovdir = r.get("overlay_dir", "") or "-"
                table.add_row(rname, p, r.get("mode", "rw"), r.get("workdir", "") or "-", mtarget, ovdir, key=str(idx))

        def _refresh_mount_table(self) -> None:
            table = self.query_one("#mount-table", DataTable)
            table.clear()
            for idx, m in enumerate(self._mounts):
                table.add_row(
                    m.get("source", ""),
                    m.get("target", ""),
                    m.get("mode", "ro"),
                    m.get("apply_masks", "auto"),
                    m.get("description", "") or "-",
                    key=str(idx),
                )

        def _refresh_env_table(self) -> None:
            table = self.query_one("#env-table", DataTable)
            table.clear()
            for k in sorted(self._env):
                table.add_row(k, self._env[k], key=k)

        def _refresh_svc_mount_table(self) -> None:
            table = self.query_one("#svc-mount-table", DataTable)
            table.clear()
            for idx, m in enumerate(self._service_mounts):
                table.add_row(
                    m.get("service", ""),
                    m.get("source", ""),
                    m.get("target", ""),
                    m.get("mode", "ro"),
                    key=str(idx),
                )

        def _refresh_custom_svc_table(self) -> None:
            table = self.query_one("#custom-svc-table", DataTable)
            table.clear()
            for idx, c in enumerate(self._custom_services):
                table.add_row(
                    c.get("id", ""),
                    c.get("image", ""),
                    c.get("ports", ""),
                    key=str(idx),
                )

        def _collect_state(self) -> dict[str, Any]:
            tabs = self.query_one("#tabs", TabbedContent)
            sel_def = self.query_one("#sel-default-agent", Select).value
            return {
                "active_tab": tabs.active if tabs.active in TAB_IDS else "tab-repos",
                "name": self.query_one("#inp-name", Input).value,
                "repos": [dict(r) for r in self._repos],
                "mounts": [dict(m) for m in self._mounts],
                "env": dict(self._env),
                "selected_agents": list(self.query_one("#list-agents", SelectionList).selected),
                "default_agent": str(sel_def) if sel_def is not None else "claude",
                "agent_models": {
                    aid: self.query_one(f"#inp-model-{aid}", Input).value
                    for aid in AGENTS
                },
                "selected_toolchains": list(self.query_one("#list-toolchains", SelectionList).selected),
                "toolchain_versions": {
                    tid: self.query_one(f"#inp-ver-{tid}", Input).value
                    for tid, spec in TOOLCHAINS.items()
                    if spec.versionable
                },
                "extra_apt": self.query_one("#inp-extra-apt", Input).value,
                "extra_pip": self.query_one("#inp-extra-pip", Input).value,
                "extra_npm": self.query_one("#inp-extra-npm", Input).value,
                "pip_requirements": self.query_one("#inp-pip-requirements", Input).value,
                "pip_extra_args": self.query_one("#inp-pip-extra-args", Input).value,
                "selected_services": list(self.query_one("#list-services", SelectionList).selected),
                "service_init_dirs": {
                    sid: self.query_one(f"#inp-init-{sid}", Input).value
                    for sid, spec in SERVICES.items()
                    if spec.supports_init_dir
                },
                "service_mounts": [dict(m) for m in self._service_mounts],
                "custom_services": [dict(c) for c in self._custom_services],
                "selected_features": list(self.query_one("#list-features", SelectionList).selected),
                "git_mode": (
                    str(self.query_one("#sel-git-mode", Select).value)
                    if self.query_one("#sel-git-mode", Select).value is not None
                    else "session"
                ),
                "selected_mask_dirs": list(self.query_one("#list-mask-dirs", SelectionList).selected),
                "selected_mask_files": list(self.query_one("#list-mask-files", SelectionList).selected),
                "selected_readonly_paths": list(self.query_one("#list-mask-ro", SelectionList).selected),
                "use_default_preset": bool(
                    self.query_one("#list-mask-dirs", SelectionList).selected
                    or self.query_one("#list-mask-files", SelectionList).selected
                    or self.query_one("#list-mask-ro", SelectionList).selected
                ),
                "extra_dir_names": self.query_one("#inp-mask-extra-dirs", Input).value,
                "extra_dirs": self.query_one("#inp-mask-extra-dir-paths", Input).value,
                "extra_file_names": self.query_one("#inp-mask-extra-files", Input).value,
                "extra_paths": self.query_one("#inp-mask-extra-paths", Input).value,
                "mem_limit": self.query_one("#inp-mem", Input).value,
                "cpus": self.query_one("#inp-cpus", Input).value,
                "pids_limit": self.query_one("#inp-pids", Input).value,
                "tmp_size": self.query_one("#inp-tmp", Input).value,
                "internet_access": self.query_one("#sw-internet-access", Switch).value,
                "sandbox_enabled": self.query_one("#sw-sandbox-enabled", Switch).value,
                "sandbox_auto_allow_bash": self.query_one("#sw-sandbox-auto-bash", Switch).value,
                "sandbox_allow_unsandboxed": self.query_one("#sw-sandbox-allow-unsandboxed", Switch).value,
                "sandbox_approval_policy": (
                    str(self.query_one("#sel-sandbox-approval", Select).value)
                    if self.query_one("#sel-sandbox-approval", Select).value is not None
                    else "on-request"
                ),
                "sandbox_use_default_excluded": self.query_one("#sw-sandbox-default-excl", Switch).value,
                "selected_excluded_commands": list(
                    self.query_one("#list-sandbox-excluded", SelectionList).selected
                ),
                "sandbox_excluded_commands": self.query_one("#inp-sandbox-excluded", Input).value,
                "sandbox_allow_write": self.query_one("#inp-sandbox-allow-write", Input).value,
                "sandbox_deny_read": self.query_one("#inp-sandbox-deny-read", Input).value,
                "sandbox_network_access": self.query_one("#sw-sandbox-net", Switch).value,
                "sandbox_allowed_domains": self.query_one("#inp-sandbox-domains", Input).value,
                "sandbox_allow_local_binding": self.query_one("#sw-sandbox-local-bind", Switch).value,
                "ssh_enabled": self.query_one("#sw-ssh-enabled", Switch).value,
                "ssh_mode": (
                    str(self.query_one("#sel-ssh-mode", Select).value)
                    if self.query_one("#sel-ssh-mode", Select).value is not None
                    else "agent"
                ),
                "ssh_key_path": self.query_one("#inp-ssh-key-path", Input).value,
                "ssh_config_path": self.query_one("#inp-ssh-config-path", Input).value,
                "ssh_config_d_dir": self.query_one("#inp-ssh-config-d", Input).value,
                "ssh_known_hosts_path": self.query_one("#inp-ssh-known-hosts", Input).value,
                "ssh_strict_host_key_checking": (
                    str(self.query_one("#sel-ssh-host-checking", Select).value)
                    if self.query_one("#sel-ssh-host-checking", Select).value is not None
                    else "accept-new"
                ),
                "ssh_allowed_hosts": self.query_one("#inp-ssh-allowed-hosts", Input).value,
                "strata_enabled": self.query_one("#sw-strata-enabled", Switch).value,
                "strata_auto_start": self.query_one("#sw-strata-autostart", Switch).value,
                "strata_port": self.query_one("#inp-strata-port", Input).value,
                "strata_family": self.query_one("#inp-strata-family", Input).value,
                "strata_model": self.query_one("#inp-strata-model", Input).value,
                "strata_context": self.query_one("#inp-strata-context", Input).value,
            }

        def _collect_profile(self) -> Profile:
            return wizard_state_to_profile(self._collect_state(), existing=existing)

        def _save_draft_now(self) -> None:
            if not self._wizard_mounted or self._saved or self._suppress_draft or on_draft_change is None:
                return
            try:
                on_draft_change(self._collect_state())
            except Exception:
                pass

        def _reset_to_defaults(self) -> None:
            fresh = default_wizard_state(default_name, initial_repo)
            self._suppress_draft = True
            try:
                if on_reset_draft is not None:
                    on_reset_draft()
                self._repos = [dict(r) for r in fresh["repos"]]
                self._mounts = [dict(m) for m in fresh["mounts"]]
                self._env = dict(fresh["env"])
                self._service_mounts = []
                self._custom_services = []
                self.query_one("#inp-name", Input).value = fresh["name"]
                self.query_one("#repo-msg", Static).update("Draft reset to defaults.")
                self.query_one("#mount-msg", Static).update("")
                self.query_one("#env-msg", Static).update("")
                self.query_one("#ssh-msg", Static).update("")
                self.query_one("#svc-mount-msg", Static).update("")
                self.query_one("#custom-svc-msg", Static).update("")
                self._refresh_repo_table()
                self._refresh_mount_table()
                self._refresh_env_table()
                self._refresh_svc_mount_table()
                self._refresh_custom_svc_table()

                def _reset_list(widget_id: str, selected: list[str]) -> None:
                    w = self.query_one(widget_id, SelectionList)
                    sel_set = set(selected)
                    for opt in w.options:
                        val = opt.value
                        if val in sel_set:
                            w.select(val)
                        else:
                            w.deselect(val)

                _reset_list("#list-agents", fresh["selected_agents"])
                self.query_one("#sel-default-agent", Select).value = fresh["default_agent"]
                for aid, model in fresh["agent_models"].items():
                    self.query_one(f"#inp-model-{aid}", Input).value = model

                _reset_list("#list-toolchains", fresh["selected_toolchains"])
                for tid, ver in fresh["toolchain_versions"].items():
                    self.query_one(f"#inp-ver-{tid}", Input).value = ver
                self.query_one("#inp-extra-apt", Input).value = ""
                self.query_one("#inp-extra-pip", Input).value = ""
                self.query_one("#inp-extra-npm", Input).value = ""
                self.query_one("#inp-pip-requirements", Input).value = ""
                self.query_one("#inp-pip-extra-args", Input).value = ""

                _reset_list("#list-services", fresh["selected_services"])
                for sid in fresh["service_init_dirs"]:
                    self.query_one(f"#inp-init-{sid}", Input).value = ""

                _reset_list("#list-features", fresh["selected_features"])
                self.query_one("#sel-git-mode", Select).value = fresh["git_mode"]
                _reset_list("#list-mask-dirs", fresh["selected_mask_dirs"])
                _reset_list("#list-mask-files", fresh["selected_mask_files"])
                _reset_list("#list-mask-ro", fresh["selected_readonly_paths"])
                for inp_id in (
                    "#inp-mask-extra-dirs",
                    "#inp-mask-extra-dir-paths",
                    "#inp-mask-extra-files",
                    "#inp-mask-extra-paths",
                ):
                    self.query_one(inp_id, Input).value = ""
                self.query_one("#inp-mem", Input).value = fresh["mem_limit"]
                self.query_one("#inp-cpus", Input).value = fresh["cpus"]
                self.query_one("#inp-pids", Input).value = fresh["pids_limit"]
                self.query_one("#inp-tmp", Input).value = fresh["tmp_size"]

                self.query_one("#sw-internet-access", Switch).value = fresh["internet_access"]
                self.query_one("#sw-sandbox-enabled", Switch).value = fresh["sandbox_enabled"]
                self.query_one("#sw-sandbox-auto-bash", Switch).value = fresh["sandbox_auto_allow_bash"]
                self.query_one("#sw-sandbox-allow-unsandboxed", Switch).value = fresh["sandbox_allow_unsandboxed"]
                self.query_one("#sel-sandbox-approval", Select).value = fresh["sandbox_approval_policy"]
                self.query_one("#sw-sandbox-default-excl", Switch).value = fresh["sandbox_use_default_excluded"]
                _reset_list("#list-sandbox-excluded", fresh["selected_excluded_commands"])
                self.query_one("#inp-sandbox-excluded", Input).value = fresh["sandbox_excluded_commands"]
                self.query_one("#inp-sandbox-allow-write", Input).value = fresh["sandbox_allow_write"]
                self.query_one("#inp-sandbox-deny-read", Input).value = fresh["sandbox_deny_read"]
                self.query_one("#sw-sandbox-net", Switch).value = fresh["sandbox_network_access"]
                self.query_one("#inp-sandbox-domains", Input).value = fresh["sandbox_allowed_domains"]
                self.query_one("#sw-sandbox-local-bind", Switch).value = fresh["sandbox_allow_local_binding"]
                self.query_one("#sw-ssh-enabled", Switch).value = fresh["ssh_enabled"]
                self.query_one("#sel-ssh-mode", Select).value = fresh["ssh_mode"]
                self.query_one("#inp-ssh-key-path", Input).value = fresh["ssh_key_path"]
                self.query_one("#inp-ssh-config-path", Input).value = fresh["ssh_config_path"]
                self.query_one("#inp-ssh-config-d", Input).value = fresh["ssh_config_d_dir"]
                self.query_one("#inp-ssh-known-hosts", Input).value = fresh["ssh_known_hosts_path"]
                self.query_one("#sel-ssh-host-checking", Select).value = fresh["ssh_strict_host_key_checking"]
                self.query_one("#inp-ssh-allowed-hosts", Input).value = fresh["ssh_allowed_hosts"]
                self.query_one("#sw-strata-enabled", Switch).value = fresh["strata_enabled"]
                self.query_one("#sw-strata-autostart", Switch).value = fresh["strata_auto_start"]
                self.query_one("#inp-strata-port", Input).value = fresh["strata_port"]
                self.query_one("#inp-strata-family", Input).value = fresh["strata_family"]
                self.query_one("#inp-strata-model", Input).value = fresh["strata_model"]
                self.query_one("#inp-strata-context", Input).value = fresh["strata_context"]

                self.query_one("#tabs", TabbedContent).active = "tab-repos"
                self._refresh_summary()
            finally:
                self._suppress_draft = False

        def _refresh_summary(self) -> None:
            p = self._collect_profile()
            errs = p.validate()
            port_errs = [e for e in errs if "Port conflict" in e]
            self.query_one("#svc-warn", Static).update("\n".join(port_errs))

            ssh_warns: list[str] = []
            if p.ssh.enabled and not p.network.internet_access and not p.ssh.allowed_hosts:
                ssh_warns.append(
                    "Warning: direct internet access is OFF and ssh.allowed_hosts is empty — "
                    "outbound SSH will be blocked unless you list allowed hosts/aliases above or enable direct internet."
                )
            if p.ssh.enabled and not p.ssh.key_path.strip():
                ssh_warns.append(
                    "SSH private key path is required (enter a path or click 'Generate ed25519 key')."
                )
            elif p.ssh.enabled and p.ssh.key_path.strip():
                kp = Path(p.ssh.key_path).expanduser()
                if not kp.is_file():
                    ssh_warns.append(
                        f"Warning: SSH private key '{kp}' does not exist yet "
                        f"(click 'Generate ed25519 key' above or run `aivory ssh-keygen {p.name}`)."
                    )
            self.query_one("#ssh-warn", Static).update("\n".join(ssh_warns))

            lines = [
                f"Profile: {p.name}",
                f"Agents: {', '.join(p.enabled_agents()) or 'none'} (default: {p.default_agent})",
                f"Effective toolchains: {', '.join(p.effective_toolchains())}",
                f"Services: {', '.join(p.enabled_services()) or 'none'}",
                f"Forwards: {', '.join(p.effective_forwards()) or 'none'}",
                f"Git mode: {p.effective_git_mode()}",
                (
                    "Network: direct internet access (use `aivory --squid` to restrict one session)"
                    if p.network.internet_access
                    else "Network: restricted (Squid provider allowlist)"
                ),
                (
                    f"Inner sandbox (bubblewrap): enabled (approval: {p.sandbox.approval_policy}, "
                    f"bypass: {'yes' if p.sandbox.allow_unsandboxed_commands else 'no'}, "
                    f"bwrap bypass cmds: {len(p.sandbox.excluded_commands)} custom, "
                    f"bwrap net: {'yes' if (p.network.internet_access and (p.sandbox.network_access or p.sandbox.allowed_domains)) else 'no'})"
                    if p.sandbox.enabled
                    else "Inner sandbox (bubblewrap): disabled (Podman container isolation only)"
                ),
                (
                    f"Active masks: {len(p.effective_masks()['dir_names'])} dirs, "
                    f"{len(p.effective_masks()['file_names'])} files, "
                    f"{len(p.effective_masks()['readonly_paths'])} readonly"
                    + (
                        f" (+{len(p.masks.extra_dirs) + len(p.masks.extra_paths)} extra paths)"
                        if (p.masks.extra_dirs or p.masks.extra_paths)
                        else ""
                    )
                ),
                f"SSH: {'enabled (' + p.ssh.mode + ')' if p.ssh.enabled else 'disabled'}",
                (
                    f"Strata (AMD local): enabled (port: {p.strata.port}, "
                    f"family: {p.strata.family or '-'}, model: {p.strata.model or '-'}, "
                    f"context: {p.strata.context}, auto_start: {'yes' if p.strata.auto_start else 'no'})"
                    if p.strata.enabled
                    else f"Strata (AMD local): disabled (use `--strata` on port {p.strata.port})"
                ),
                f"Repositories ({len(p.repos)}):",
            ]
            for r in p.repos:
                lines.append(f"  - {r.resolved_name()} [{r.mode}] {r.path} -> {r.resolved_mount_path()}")
            if p.mounts:
                lines.append(f"Extra mounts ({len(p.mounts)}):")
                for m in p.mounts:
                    lines.append(f"  - {m.source} -> {m.resolved_target()} [{m.mode}]")
            if p.env:
                lines.append(f"Custom env keys: {', '.join(sorted(p.env))}")
            lines.append("\nEnabled commands:")
            for cmd_str, desc in available_commands_for_profile(p):
                lines.append(f"  - {cmd_str}: {desc}")
            self.query_one("#summary-text", Static).update("\n".join(lines))

            status = self.query_one("#summary-status", Static)
            if errs:
                status.update("Errors to fix:\n" + "\n".join(f"  - {e}" for e in errs))
                status.set_classes("err-box")
            else:
                status.update("Configuration is valid: ready to save.")
                status.set_classes("ok-box")

        def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
            self._refresh_summary()
            self._save_draft_now()

        def on_selection_list_selected_changed(self, event: SelectionList.SelectedChanged) -> None:
            self._refresh_summary()
            self._save_draft_now()

        def on_input_changed(self, event: Input.Changed) -> None:
            transient_inputs = {
                "inp-repo-path",
                "inp-repo-name",
                "inp-repo-workdir",
                "inp-repo-mount-path",
                "inp-repo-overlay-dir",
                "inp-mount-source",
                "inp-mount-target",
                "inp-mount-desc",
                "inp-env-key",
                "inp-env-val",
                "inp-svc-mount-service",
                "inp-svc-mount-source",
                "inp-svc-mount-target",
                "inp-custom-svc-name",
                "inp-custom-svc-image",
                "inp-custom-svc-ports",
            }
            if self._wizard_mounted and event.input.id not in transient_inputs:
                self._save_draft_now()

        def on_switch_changed(self, event: Switch.Changed) -> None:
            if self._wizard_mounted and not self._suppress_draft:
                if event.switch.id == "sw-ssh-enabled" and event.value:
                    kp_inp = self.query_one("#inp-ssh-key-path", Input)
                    if not kp_inp.value.strip():
                        pname = self.query_one("#inp-name", Input).value.strip() or default_name
                        kp_inp.value = str(default_ssh_key_path(pname, config_dir()))
                self._refresh_summary()
                self._save_draft_now()

        def on_select_changed(self, event: Select.Changed) -> None:
            transient_selects = {"sel-repo-mode", "sel-mount-mode", "sel-mount-masks", "sel-svc-mount-mode"}
            if self._wizard_mounted and not self._suppress_draft and event.select.id not in transient_selects:
                self._refresh_summary()
                self._save_draft_now()

        def on_button_pressed(self, event: Button.Pressed) -> None:
            bid = event.button.id
            if bid == "btn-repo-add":
                raw_path = self.query_one("#inp-repo-path", Input).value.strip()
                msg = self.query_one("#repo-msg", Static)
                if not raw_path:
                    msg.update("Please enter the repository path.")
                    return
                resolved = Path(raw_path).expanduser()
                if not resolved.is_dir():
                    msg.update(f"Warning: directory '{resolved}' does not exist yet.")
                else:
                    msg.update("")
                name = self.query_one("#inp-repo-name", Input).value.strip()
                mode_val = self.query_one("#sel-repo-mode", Select).value
                workdir = self.query_one("#inp-repo-workdir", Input).value.strip()
                mount_path = self.query_one("#inp-repo-mount-path", Input).value.strip()
                raw_overlay = self.query_one("#inp-repo-overlay-dir", Input).value.strip()
                overlay_dir = str(Path(raw_overlay).expanduser()) if raw_overlay else ""
                self._repos.append(
                    {
                        "path": str(resolved),
                        "name": name,
                        "mode": str(mode_val) if mode_val else "rw",
                        "workdir": workdir,
                        "mount_path": mount_path,
                        "overlay_dir": overlay_dir,
                    }
                )
                self.query_one("#inp-repo-path", Input).value = ""
                self.query_one("#inp-repo-name", Input).value = ""
                self.query_one("#inp-repo-workdir", Input).value = ""
                self.query_one("#inp-repo-mount-path", Input).value = ""
                self.query_one("#inp-repo-overlay-dir", Input).value = ""
                self._refresh_repo_table()
                self._refresh_summary()
                self._save_draft_now()
            elif bid == "btn-mount-add":
                raw_src = self.query_one("#inp-mount-source", Input).value.strip()
                raw_tgt = self.query_one("#inp-mount-target", Input).value.strip()
                msg = self.query_one("#mount-msg", Static)
                if not raw_src or not raw_tgt:
                    msg.update("Please enter both host source path and container target path.")
                    return
                resolved_src = Path(raw_src).expanduser()
                if not resolved_src.exists():
                    msg.update(f"Warning: source '{resolved_src}' does not exist yet.")
                else:
                    msg.update("")
                m_mode = self.query_one("#sel-mount-mode", Select).value
                m_masks = self.query_one("#sel-mount-masks", Select).value
                m_desc = self.query_one("#inp-mount-desc", Input).value.strip()
                self._mounts.append(
                    {
                        "source": str(resolved_src),
                        "target": raw_tgt,
                        "mode": str(m_mode) if m_mode else "ro",
                        "apply_masks": str(m_masks) if m_masks else "auto",
                        "description": m_desc,
                    }
                )
                self.query_one("#inp-mount-source", Input).value = ""
                self.query_one("#inp-mount-target", Input).value = ""
                self.query_one("#inp-mount-desc", Input).value = ""
                self._refresh_mount_table()
                self._refresh_summary()
                self._save_draft_now()
            elif bid == "btn-mount-rm":
                table = self.query_one("#mount-table", DataTable)
                if self._mounts and table.cursor_row < len(self._mounts):
                    self._mounts.pop(table.cursor_row)
                    self._refresh_mount_table()
                    self._refresh_summary()
                    self._save_draft_now()
            elif bid == "btn-mount-toggle-mode":
                table = self.query_one("#mount-table", DataTable)
                if self._mounts and table.cursor_row < len(self._mounts):
                    m = self._mounts[table.cursor_row]
                    m["mode"] = "rw" if m.get("mode") == "ro" else "ro"
                    self._refresh_mount_table()
                    self._refresh_summary()
                    self._save_draft_now()
            elif bid == "btn-mount-toggle-masks":
                table = self.query_one("#mount-table", DataTable)
                if self._mounts and table.cursor_row < len(self._mounts):
                    m = self._mounts[table.cursor_row]
                    cycle = {"auto": "on", "on": "off", "off": "auto"}
                    m["apply_masks"] = cycle.get(m.get("apply_masks", "auto"), "auto")
                    self._refresh_mount_table()
                    self._refresh_summary()
                    self._save_draft_now()
            elif bid == "btn-env-add":
                ek = self.query_one("#inp-env-key", Input).value.strip()
                ev = self.query_one("#inp-env-val", Input).value
                emsg = self.query_one("#env-msg", Static)
                if not ek:
                    emsg.update("Please enter a variable name.")
                    return
                emsg.update("")
                self._env[ek] = ev
                self.query_one("#inp-env-key", Input).value = ""
                self.query_one("#inp-env-val", Input).value = ""
                self._refresh_env_table()
                self._refresh_summary()
                self._save_draft_now()
            elif bid == "btn-env-rm":
                table = self.query_one("#env-table", DataTable)
                keys = sorted(self._env)
                if keys and table.cursor_row < len(keys):
                    self._env.pop(keys[table.cursor_row], None)
                    self._refresh_env_table()
                    self._refresh_summary()
                    self._save_draft_now()
            elif bid == "btn-svc-mount-add":
                svc_id = self.query_one("#inp-svc-mount-service", Input).value.strip()
                raw_src = self.query_one("#inp-svc-mount-source", Input).value.strip()
                raw_tgt = self.query_one("#inp-svc-mount-target", Input).value.strip()
                m_mode = self.query_one("#sel-svc-mount-mode", Select).value
                msg = self.query_one("#svc-mount-msg", Static)
                if not svc_id or not raw_src or not raw_tgt:
                    msg.update("Please enter service name, host path, and container target.")
                    return
                resolved_src = Path(raw_src).expanduser()
                if not resolved_src.exists():
                    msg.update(f"Warning: '{resolved_src}' does not exist yet (create it before launching).")
                else:
                    msg.update("")
                self._service_mounts.append(
                    {
                        "service": svc_id,
                        "source": str(resolved_src),
                        "target": raw_tgt,
                        "mode": str(m_mode) if m_mode else "ro",
                    }
                )
                self.query_one("#inp-svc-mount-source", Input).value = ""
                self.query_one("#inp-svc-mount-target", Input).value = ""
                self._refresh_svc_mount_table()
                self._refresh_summary()
                self._save_draft_now()
            elif bid == "btn-svc-mount-rm":
                table = self.query_one("#svc-mount-table", DataTable)
                if self._service_mounts and table.cursor_row < len(self._service_mounts):
                    self._service_mounts.pop(table.cursor_row)
                    self._refresh_svc_mount_table()
                    self._refresh_summary()
                    self._save_draft_now()
            elif bid == "btn-custom-svc-add":
                cs_id = self.query_one("#inp-custom-svc-name", Input).value.strip()
                cs_img = self.query_one("#inp-custom-svc-image", Input).value.strip()
                cs_ports = self.query_one("#inp-custom-svc-ports", Input).value.strip()
                cmsg = self.query_one("#custom-svc-msg", Static)
                if not cs_id or not cs_img or not cs_ports:
                    cmsg.update("Please enter service name, container image, and port(s).")
                    return
                cmsg.update("")
                self._custom_services.append(
                    {"id": cs_id, "image": cs_img, "ports": cs_ports, "command": ""}
                )
                self.query_one("#inp-custom-svc-name", Input).value = ""
                self.query_one("#inp-custom-svc-image", Input).value = ""
                self.query_one("#inp-custom-svc-ports", Input).value = ""
                self._refresh_custom_svc_table()
                self._refresh_summary()
                self._save_draft_now()
            elif bid == "btn-custom-svc-rm":
                table = self.query_one("#custom-svc-table", DataTable)
                if self._custom_services and table.cursor_row < len(self._custom_services):
                    self._custom_services.pop(table.cursor_row)
                    self._refresh_custom_svc_table()
                    self._refresh_summary()
                    self._save_draft_now()
            elif bid == "btn-ssh-keygen":
                pname = self.query_one("#inp-name", Input).value.strip() or default_name
                kp_inp = self.query_one("#inp-ssh-key-path", Input)
                raw_kp = kp_inp.value.strip()
                dest = (
                    Path(raw_kp).expanduser()
                    if raw_kp
                    else default_ssh_key_path(pname, config_dir())
                )
                ssh_msg = self.query_one("#ssh-msg", Static)
                if dest.is_file():
                    kp_inp.value = str(dest)
                    pub_p = Path(str(dest) + ".pub")
                    pub_line = pub_p.read_text(encoding="utf-8", errors="replace").strip() if pub_p.is_file() else ""
                    ssh_msg.update(
                        f"Using existing SSH key at {dest}"
                        + (f"\nPublic key: {pub_line}" if pub_line else "")
                    )
                else:
                    try:
                        priv_p, pub_p = generate_ssh_keypair(
                            dest,
                            comment=f"aivory-{pname}",
                            passphrase=False,
                            force=False,
                        )
                        kp_inp.value = str(priv_p)
                        self.query_one("#sw-ssh-enabled", Switch).value = True
                        pub_line = pub_p.read_text(encoding="utf-8", errors="replace").strip()
                        ssh_msg.update(f"Generated {priv_p}\nPublic key (add to authorized_keys): {pub_line}")
                    except Exception as exc:
                        ssh_msg.update(f"Error generating key: {exc}")
                self._refresh_summary()
                self._save_draft_now()
            elif bid == "btn-repo-rm":
                table = self.query_one("#repo-table", DataTable)
                if self._repos and table.cursor_row < len(self._repos):
                    self._repos.pop(table.cursor_row)
                    self._refresh_repo_table()
                    self._refresh_summary()
                    self._save_draft_now()
            elif bid == "btn-repo-toggle":
                table = self.query_one("#repo-table", DataTable)
                if self._repos and table.cursor_row < len(self._repos):
                    r = self._repos[table.cursor_row]
                    r["mode"] = "ro" if r.get("mode") == "rw" else "rw"
                    self._refresh_repo_table()
                    self._refresh_summary()
                    self._save_draft_now()
            elif bid == "btn-masks-all":
                for wid in ("#list-mask-dirs", "#list-mask-files", "#list-mask-ro"):
                    w = self.query_one(wid, SelectionList)
                    for opt in w.options:
                        w.select(opt.value)
                self._refresh_summary()
                self._save_draft_now()
            elif bid == "btn-masks-none":
                for wid in ("#list-mask-dirs", "#list-mask-files", "#list-mask-ro"):
                    w = self.query_one(wid, SelectionList)
                    for opt in w.options:
                        w.deselect(opt.value)
                self._refresh_summary()
                self._save_draft_now()
            elif bid == "btn-suggest-clients":
                svcs = list(self.query_one("#list-services", SelectionList).selected)
                tc_list = self.query_one("#list-toolchains", SelectionList)
                for tc_id in suggested_toolchains_for_services(svcs):
                    tc_list.select(tc_id)
                self._refresh_summary()
                self._save_draft_now()
            elif bid == "btn-prev":
                tabs = self.query_one("#tabs", TabbedContent)
                idx = TAB_IDS.index(tabs.active) if tabs.active in TAB_IDS else 0
                tabs.active = TAB_IDS[max(0, idx - 1)]
            elif bid == "btn-next":
                tabs = self.query_one("#tabs", TabbedContent)
                idx = TAB_IDS.index(tabs.active) if tabs.active in TAB_IDS else 0
                tabs.active = TAB_IDS[min(len(TAB_IDS) - 1, idx + 1)]
            elif bid in ("btn-save", "btn-save-bar"):
                self.action_save_profile()
            elif bid == "btn-reset":
                self._reset_to_defaults()
            elif bid == "btn-cancel":
                self.action_cancel()

        def action_save_profile(self) -> None:
            p = self._collect_profile()
            errs = p.validate()
            if errs:
                self._refresh_summary()
                self.query_one("#tabs", TabbedContent).active = "tab-summary"
                return
            self._saved = True
            self.exit(p)

        def action_cancel(self) -> None:
            self._save_draft_now()
            self.exit(None)

        def on_unmount(self) -> None:
            self._save_draft_now()

    return AivoryWizardApp()


def run_wizard(
    existing: Profile | None = None,
    *,
    default_name: str = "default",
    initial_repo: Path | None = None,
    draft_state: dict[str, Any] | None = None,
    on_draft_change: Callable[[dict[str, Any]], None] | None = None,
    on_reset_draft: Callable[[], None] | None = None,
) -> Profile | None:
    """Launch the full-screen Textual wizard TUI and return a validated Profile (or None)."""
    return create_wizard_app(
        existing=existing,
        default_name=default_name,
        initial_repo=initial_repo,
        draft_state=draft_state,
        on_draft_change=on_draft_change,
        on_reset_draft=on_reset_draft,
    ).run()
