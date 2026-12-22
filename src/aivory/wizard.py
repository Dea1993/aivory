"""Configuration helpers, JSON draft state conversion, and Textual TUI wizard."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from .catalog import AGENTS, FEATURES, SERVICES, TOOLCHAINS
from .schema import (
    AgentConfig,
    FeaturesConfig,
    MaskConfig,
    Profile,
    RepoConfig,
    ResourcesConfig,
    ServiceConfig,
    ToolchainConfig,
)

TAB_IDS = ["tab-repos", "tab-agents", "tab-toolchain", "tab-services", "tab-features", "tab-summary"]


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
        [{"path": str(initial_repo), "name": "", "mode": "rw", "workdir": ""}]
        if initial_repo
        else []
    )
    return {
        "active_tab": "tab-repos",
        "name": name,
        "repos": repos,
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
        "selected_services": [],
        "service_init_dirs": {
            sid: "" for sid, spec in SERVICES.items() if spec.supports_init_dir
        },
        "selected_features": [fid for fid, spec in FEATURES.items() if spec.default_enabled],
        "use_default_preset": True,
        "extra_dir_names": "",
        "extra_file_names": "",
        "extra_paths": "",
        "exclude_dir_names": "",
        "exclude_file_names": "",
        "mem_limit": "4g",
        "cpus": "4",
        "pids_limit": "512",
        "tmp_size": "1g",
    }


def profile_to_wizard_state(profile: Profile, *, active_tab: str = "tab-repos") -> dict[str, Any]:
    """Convert an existing Profile to a JSON-serializable wizard state dict."""
    return {
        "active_tab": active_tab if active_tab in TAB_IDS else "tab-repos",
        "name": profile.name,
        "repos": [
            {
                "path": r.path,
                "name": r.name,
                "mode": r.mode,
                "workdir": r.workdir,
            }
            for r in profile.repos
        ],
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
        "selected_services": profile.enabled_services(),
        "service_init_dirs": {
            sid: (profile.services[sid].init_dir if sid in profile.services else "")
            for sid, spec in SERVICES.items()
            if spec.supports_init_dir
        },
        "selected_features": [
            fid for fid in FEATURES if getattr(profile.features, fid, False)
        ],
        "use_default_preset": profile.masks.use_default_preset,
        "extra_dir_names": " ".join(profile.masks.extra_dir_names),
        "extra_file_names": " ".join(profile.masks.extra_file_names),
        "extra_paths": " ".join(profile.masks.extra_paths),
        "exclude_dir_names": " ".join(profile.masks.exclude_dir_names),
        "exclude_file_names": " ".join(profile.masks.exclude_file_names),
        "mem_limit": profile.resources.mem_limit,
        "cpus": profile.resources.cpus,
        "pids_limit": str(profile.resources.pids_limit),
        "tmp_size": profile.resources.tmp_size,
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

    services: dict[str, ServiceConfig] = {}
    for sid in SERVICES:
        prev_s = existing.services.get(sid) if existing else None
        is_enabled = sid in selected_services
        if is_enabled or prev_s is not None:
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
            )

    prev_feat = existing.features if existing else FeaturesConfig()
    features = FeaturesConfig(
        session_git=("session_git" in selected_features),
        session_git_max_file_mb=prev_feat.session_git_max_file_mb,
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

    cleaned_versions = {
        k: v.strip()
        for k, v in toolchain_versions.items()
        if k in TOOLCHAINS and v.strip()
    }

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
            dockerfile_snippet=(existing.toolchain.dockerfile_snippet if existing else ""),
        ),
        services=services,
        masks=MaskConfig(
            use_default_preset=use_default_preset,
            extra_dir_names=parse_csv_or_space(extra_dir_names),
            extra_dirs=(list(existing.masks.extra_dirs) if existing else []),
            extra_file_names=parse_csv_or_space(extra_file_names),
            extra_paths=parse_csv_or_space(extra_paths),
            extra_readonly_paths=(list(existing.masks.extra_readonly_paths) if existing else []),
            exclude_dir_names=parse_csv_or_space(exclude_dir_names),
            exclude_file_names=parse_csv_or_space(exclude_file_names),
            exclude_readonly_paths=(list(existing.masks.exclude_readonly_paths) if existing else []),
        ),
        resources=ResourcesConfig(
            mem_limit=mem_limit.strip() or "4g",
            cpus=cpus.strip() or "4",
            pids_limit=pids_int,
            tmp_size=tmp_size.strip() or "1g",
        ),
        features=features,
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
        rname = name or (Path(path.rstrip("/")).name if path.rstrip("/") else "")
        prev = prev_by_name.get(rname)
        if prev is not None:
            repos.append(
                RepoConfig(
                    path=path,
                    name=name,
                    mode=mode,
                    workdir=workdir,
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
            repos.append(RepoConfig(path=path, name=name, mode=mode, workdir=workdir))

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
        selected_services=list(state.get("selected_services", [])),
        service_init_dirs={str(k): str(v) for k, v in dict(state.get("service_init_dirs", {})).items()},
        selected_features=list(state.get("selected_features", [])),
        use_default_preset=bool(state.get("use_default_preset", True)),
        extra_dir_names=str(state.get("extra_dir_names", "")),
        extra_file_names=str(state.get("extra_file_names", "")),
        extra_paths=str(state.get("extra_paths", "")),
        exclude_dir_names=str(state.get("exclude_dir_names", "")),
        exclude_file_names=str(state.get("exclude_file_names", "")),
        mem_limit=str(state.get("mem_limit", "4g")),
        cpus=str(state.get("cpus", "4")),
        pids_limit=str(state.get("pids_limit", "512")),
        tmp_size=str(state.get("tmp_size", "1g")),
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
        TITLE = "aivory — Configurazione profilo sandbox"
        BINDINGS = [
            Binding("ctrl+s", "save_profile", "Salva", show=True),
            Binding("ctrl+q", "cancel", "Salva bozza & esci", show=True),
            Binding("escape", "cancel", "Salva bozza & esci", show=False),
        ]
        CSS = """
        Screen { layout: vertical; }
        .section-title { text-style: bold; margin: 1 0 0 0; color: $accent; }
        .row { height: auto; margin: 0 0 1 0; }
        .row Input { width: 1fr; margin-right: 1; }
        .row Select { width: 18; margin-right: 1; }
        .field-label { width: 22; padding-top: 1; }
        #repo-table { height: 8; margin: 1 0; }
        .warn-box { color: $warning; margin: 1 0; }
        .err-box { color: $error; margin: 1 0; }
        .ok-box { color: $success; margin: 1 0; }
        #nav-bar { height: 3; dock: bottom; padding: 0 1; }
        #nav-bar Button { margin-right: 1; }
        SelectionList { height: auto; max-height: 14; margin: 0 0 1 0; }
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
                }
                for r in base_state.get("repos", [])
                if isinstance(r, dict)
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
                with TabPane("1. Profilo & Repo", id="tab-repos"):
                    with VerticalScroll():
                        yield Label("Nome profilo (minuscolo, a-z 0-9 _ -)", classes="section-title")
                        yield Input(
                            value=str(st.get("name", default_name)),
                            placeholder="es. my-project",
                            id="inp-name",
                        )
                        yield Label("Repository montati (1 o più)", classes="section-title")
                        yield DataTable(id="repo-table", cursor_type="row")
                        with Horizontal(classes="row"):
                            yield Button("Inverti rw/ro", id="btn-repo-toggle")
                            yield Button("Rimuovi selezionato", id="btn-repo-rm", variant="error")
                        yield Label("Aggiungi repository", classes="section-title")
                        with Horizontal(classes="row"):
                            yield Input(placeholder="Percorso host (es. ~/Projects/app)", id="inp-repo-path")
                            yield Input(placeholder="Nome opzionale", id="inp-repo-name")
                            yield Select([("rw", "rw"), ("ro", "ro")], value="rw", id="sel-repo-mode")
                            yield Input(placeholder="Workdir opz.", id="inp-repo-workdir")
                            yield Button("Aggiungi", id="btn-repo-add", variant="primary")
                        yield Static("", id="repo-msg")

                with TabPane("2. Agenti", id="tab-agents"):
                    with VerticalScroll():
                        yield Label("Agenti AI da installare nell'immagine", classes="section-title")
                        yield SelectionList[str](
                            *[
                                (f"{spec.label} — {spec.description}", aid, aid in sel_agents)
                                for aid, spec in AGENTS.items()
                            ],
                            id="list-agents",
                        )
                        yield Label("Agente predefinito", classes="section-title")
                        def_agent = str(st.get("default_agent", "claude"))
                        yield Select(
                            [(spec.label, aid) for aid, spec in AGENTS.items()],
                            value=(def_agent if def_agent in AGENTS else "claude"),
                            id="sel-default-agent",
                        )
                        yield Label("Modelli (opzionale, vuoto = default CLI)", classes="section-title")
                        for aid, spec in AGENTS.items():
                            with Horizontal(classes="row"):
                                yield Label(f"{spec.label}:", classes="field-label")
                                yield Input(
                                    value=str(agent_models.get(aid, spec.default_model)),
                                    placeholder="es. opus",
                                    id=f"inp-model-{aid}",
                                )

                with TabPane("3. Toolchain", id="tab-toolchain"):
                    with VerticalScroll():
                        yield Label("Preset toolchain e pacchetti di sistema", classes="section-title")
                        yield SelectionList[str](
                            *[
                                (f"{spec.label} [{spec.category}] — {spec.description}", tid, tid in sel_tcs)
                                for tid, spec in TOOLCHAINS.items()
                            ],
                            id="list-toolchains",
                        )
                        yield Label("Versioni toolchain (opzionale)", classes="section-title")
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
                        yield Label("Pacchetti extra (separati da spazio o virgola)", classes="section-title")
                        yield Input(
                            value=str(st.get("extra_apt", "")),
                            placeholder="extra_apt (es. jq sqlite3 libpq-dev)",
                            id="inp-extra-apt",
                        )
                        yield Input(
                            value=str(st.get("extra_pip", "")),
                            placeholder="extra_pip (es. httpx black)",
                            id="inp-extra-pip",
                        )
                        yield Input(
                            value=str(st.get("extra_npm", "")),
                            placeholder="extra_npm (es. typescript tsx)",
                            id="inp-extra-npm",
                        )

                with TabPane("4. Servizi", id="tab-services"):
                    with VerticalScroll():
                        yield Label("Servizi sidecar isolati (rete internal + forward su localhost)", classes="section-title")
                        yield SelectionList[str](
                            *[
                                (
                                    f"{spec.label} (porte: {', '.join(str(p) for p in spec.ports)}) — {spec.description}",
                                    sid,
                                    sid in sel_svcs,
                                )
                                for sid, spec in SERVICES.items()
                            ],
                            id="list-services",
                        )
                        yield Button("Auto-seleziona client DB consigliati", id="btn-suggest-clients")
                        yield Static("", id="svc-warn", classes="warn-box")
                        yield Label("Init SQL opzionale (schema/seed anonimizzati)", classes="section-title")
                        for sid, spec in SERVICES.items():
                            if not spec.supports_init_dir:
                                continue
                            with Horizontal(classes="row"):
                                yield Label(f"{spec.label} init_dir:", classes="field-label")
                                yield Input(
                                    value=str(svc_inits.get(sid, "")),
                                    placeholder="/percorso/schema.sql o cartella/",
                                    id=f"inp-init-{sid}",
                                )

                with TabPane("5. Strumenti & Maschere", id="tab-features"):
                    with VerticalScroll():
                        yield Label("Strumenti e funzionalità aivory da abilitare", classes="section-title")
                        yield SelectionList[str](
                            *[
                                (f"{spec.label} — {spec.description}", fid, fid in sel_feats)
                                for fid, spec in FEATURES.items()
                            ],
                            id="list-features",
                        )
                        yield Label("Maschere segreti (.git resta sempre mascherata)", classes="section-title")
                        with Horizontal(classes="row"):
                            yield Label("Usa preset generico di default:", classes="field-label")
                            yield Switch(
                                value=bool(st.get("use_default_preset", True)),
                                id="sw-preset",
                            )
                        yield Input(
                            value=str(st.get("extra_dir_names", "")),
                            placeholder="Directory extra da mascherare (es. vault certs)",
                            id="inp-mask-extra-dirs",
                        )
                        yield Input(
                            value=str(st.get("extra_file_names", "")),
                            placeholder="Pattern file extra (es. *.local.json *.secret)",
                            id="inp-mask-extra-files",
                        )
                        yield Input(
                            value=str(st.get("extra_paths", "")),
                            placeholder="File specifici extra (relativi ai repo)",
                            id="inp-mask-extra-paths",
                        )
                        yield Input(
                            value=str(st.get("exclude_dir_names", "")),
                            placeholder="Directory escluse dal preset (es. .docker)",
                            id="inp-mask-excl-dirs",
                        )
                        yield Input(
                            value=str(st.get("exclude_file_names", "")),
                            placeholder="Pattern file esclusi dal preset (es. *.crt)",
                            id="inp-mask-excl-files",
                        )
                        yield Label("Limiti risorse container (0 = disabilita limite cgroup)", classes="section-title")
                        with Horizontal(classes="row"):
                            yield Input(value=str(st.get("mem_limit", "4g")), placeholder="MEM (es. 4g)", id="inp-mem")
                            yield Input(value=str(st.get("cpus", "4")), placeholder="CPUs (es. 4)", id="inp-cpus")
                            yield Input(value=str(st.get("pids_limit", "512")), placeholder="PIDs", id="inp-pids")
                            yield Input(value=str(st.get("tmp_size", "1g")), placeholder="TMP (es. 1g)", id="inp-tmp")

                with TabPane("6. Riepilogo", id="tab-summary"):
                    with VerticalScroll():
                        yield Static("", id="summary-text")
                        yield Static("", id="summary-status")
                        yield Button("Salva profilo (Ctrl+S)", id="btn-save", variant="success")

            with Horizontal(id="nav-bar"):
                yield Button("← Indietro", id="btn-prev")
                yield Button("Avanti →", id="btn-next", variant="primary")
                yield Button("Salva profilo", id="btn-save-bar", variant="success")
                yield Button("Ricomincia da zero", id="btn-reset", variant="warning")
                yield Button("Esci (salva bozza)", id="btn-cancel")
            yield Footer()

        def on_mount(self) -> None:
            table = self.query_one("#repo-table", DataTable)
            table.add_columns("Nome", "Percorso", "Modalità", "Workdir")
            self._refresh_repo_table()
            target_tab = str(self._init_state.get("active_tab", "tab-repos"))
            if target_tab in TAB_IDS:
                self.query_one("#tabs", TabbedContent).active = target_tab
            if self._restored_draft:
                self.query_one("#repo-msg", Static).update(
                    "Bozza ripristinata dal salvataggio precedente (puoi ricominciare con 'Ricomincia da zero')."
                )
            self._refresh_summary()
            self._wizard_mounted = True

        def _refresh_repo_table(self) -> None:
            table = self.query_one("#repo-table", DataTable)
            table.clear()
            for idx, r in enumerate(self._repos):
                p = r.get("path", "")
                rname = r.get("name", "") or (Path(p.rstrip("/")).name if p.rstrip("/") else "")
                table.add_row(rname, p, r.get("mode", "rw"), r.get("workdir", "") or "-", key=str(idx))

        def _collect_state(self) -> dict[str, Any]:
            tabs = self.query_one("#tabs", TabbedContent)
            sel_def = self.query_one("#sel-default-agent", Select).value
            return {
                "active_tab": tabs.active if tabs.active in TAB_IDS else "tab-repos",
                "name": self.query_one("#inp-name", Input).value,
                "repos": [dict(r) for r in self._repos],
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
                "selected_services": list(self.query_one("#list-services", SelectionList).selected),
                "service_init_dirs": {
                    sid: self.query_one(f"#inp-init-{sid}", Input).value
                    for sid, spec in SERVICES.items()
                    if spec.supports_init_dir
                },
                "selected_features": list(self.query_one("#list-features", SelectionList).selected),
                "use_default_preset": bool(self.query_one("#sw-preset", Switch).value),
                "extra_dir_names": self.query_one("#inp-mask-extra-dirs", Input).value,
                "extra_file_names": self.query_one("#inp-mask-extra-files", Input).value,
                "extra_paths": self.query_one("#inp-mask-extra-paths", Input).value,
                "exclude_dir_names": self.query_one("#inp-mask-excl-dirs", Input).value,
                "exclude_file_names": self.query_one("#inp-mask-excl-files", Input).value,
                "mem_limit": self.query_one("#inp-mem", Input).value,
                "cpus": self.query_one("#inp-cpus", Input).value,
                "pids_limit": self.query_one("#inp-pids", Input).value,
                "tmp_size": self.query_one("#inp-tmp", Input).value,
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
                self.query_one("#inp-name", Input).value = fresh["name"]
                self.query_one("#repo-msg", Static).update("Bozza azzerata.")
                self._refresh_repo_table()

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

                _reset_list("#list-services", fresh["selected_services"])
                for sid in fresh["service_init_dirs"]:
                    self.query_one(f"#inp-init-{sid}", Input).value = ""

                _reset_list("#list-features", fresh["selected_features"])
                self.query_one("#sw-preset", Switch).value = True
                for inp_id in (
                    "#inp-mask-extra-dirs",
                    "#inp-mask-extra-files",
                    "#inp-mask-extra-paths",
                    "#inp-mask-excl-dirs",
                    "#inp-mask-excl-files",
                ):
                    self.query_one(inp_id, Input).value = ""
                self.query_one("#inp-mem", Input).value = fresh["mem_limit"]
                self.query_one("#inp-cpus", Input).value = fresh["cpus"]
                self.query_one("#inp-pids", Input).value = fresh["pids_limit"]
                self.query_one("#inp-tmp", Input).value = fresh["tmp_size"]

                self.query_one("#tabs", TabbedContent).active = "tab-repos"
                self._refresh_summary()
            finally:
                self._suppress_draft = False

        def _refresh_summary(self) -> None:
            p = self._collect_profile()
            errs = p.validate()
            port_errs = [e for e in errs if "Port conflict" in e]
            self.query_one("#svc-warn", Static).update("\n".join(port_errs))

            lines = [
                f"Profilo: {p.name}",
                f"Agenti: {', '.join(p.enabled_agents()) or 'nessuno'} (default: {p.default_agent})",
                f"Toolchain effettive: {', '.join(p.effective_toolchains())}",
                f"Servizi: {', '.join(p.enabled_services()) or 'nessuno'}",
                f"Forward: {', '.join(p.effective_forwards()) or 'nessuno'}",
                f"Repository ({len(p.repos)}):",
            ]
            for r in p.repos:
                lines.append(f"  - {r.resolved_name()} [{r.mode}] {r.path}")
            lines.append("\nComandi abilitati:")
            for cmd_str, desc in available_commands_for_profile(p):
                lines.append(f"  - {cmd_str}: {desc}")
            self.query_one("#summary-text", Static).update("\n".join(lines))

            status = self.query_one("#summary-status", Static)
            if errs:
                status.update("Errori da correggere:\n" + "\n".join(f"  - {e}" for e in errs))
                status.set_classes("err-box")
            else:
                status.update("Configurazione valida: pronto per salvare.")
                status.set_classes("ok-box")

        def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
            self._refresh_summary()
            self._save_draft_now()

        def on_selection_list_selected_changed(self, event: SelectionList.SelectedChanged) -> None:
            self._refresh_summary()
            self._save_draft_now()

        def on_input_changed(self, event: Input.Changed) -> None:
            if self._wizard_mounted and event.input.id not in ("inp-repo-path", "inp-repo-name", "inp-repo-workdir"):
                self._save_draft_now()

        def on_button_pressed(self, event: Button.Pressed) -> None:
            bid = event.button.id
            if bid == "btn-repo-add":
                raw_path = self.query_one("#inp-repo-path", Input).value.strip()
                msg = self.query_one("#repo-msg", Static)
                if not raw_path:
                    msg.update("Inserisci il percorso del repository.")
                    return
                resolved = Path(raw_path).expanduser()
                if not resolved.is_dir():
                    msg.update(f"Attenzione: la directory '{resolved}' non esiste ancora.")
                else:
                    msg.update("")
                name = self.query_one("#inp-repo-name", Input).value.strip()
                mode_val = self.query_one("#sel-repo-mode", Select).value
                workdir = self.query_one("#inp-repo-workdir", Input).value.strip()
                self._repos.append(
                    {
                        "path": str(resolved),
                        "name": name,
                        "mode": str(mode_val) if mode_val else "rw",
                        "workdir": workdir,
                    }
                )
                self.query_one("#inp-repo-path", Input).value = ""
                self.query_one("#inp-repo-name", Input).value = ""
                self.query_one("#inp-repo-workdir", Input).value = ""
                self._refresh_repo_table()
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
