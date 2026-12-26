"""Dynamic artifact generator for aivory v2.

Generates per-profile sandbox artifacts inside `state_dir`:
  - Dockerfile                       minimal image for selected agents & toolchains
  - compose.yml                      rootless Podman compose stack (podman-compose compatible)
  - AGENTS.md                        tailored sandbox instructions for the configured repos
  - generated/claude/{settings.json,managed-mcp.json,guard.py}
  - generated/codex/config.toml
  - generated/agy/{settings.json,mcp_config.json,hooks.json,guard.py}
  - generated/services/postgres-init.sh  (when postgres has multiple databases)

Uses Python stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .catalog import AGENTS, SERVICES, TOOLCHAINS
from .masks import collect_repo_overlays
from .schema import Profile, ServiceConfig, parse_service_mount
from .ssh import (
    extract_public_key_text,
    parse_ssh_config_hosts,
    render_ssh_client_config,
    resolve_ssh_allowed_targets,
    sanitize_ssh_config_text,
    validate_ssh_key_file,
)

ASSETS_DIR = Path(__file__).resolve().parent / "assets"


@dataclass
class GeneratedArtifacts:
    dockerfile_path: Path
    compose_path: Path
    agents_md_path: Path
    generated_dir: Path
    image_fingerprint: str
    proxy_fingerprints: dict[str, str] = field(default_factory=dict)


def _atomic_write(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _yq(value: str) -> str:
    """Single-quoted YAML string with Compose interpolation disabled."""
    return "'" + value.replace("'", "''").replace("$", "$$") + "'"


def _yaml_inline_list(items: list[str]) -> str:
    return "[" + ", ".join(_yq(x) for x in items) + "]"


def _dedupe(items: list[str] | tuple[str, ...]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item and item not in seen:
            out.append(item)
            seen.add(item)
    return out


def compute_image_fingerprint(dockerfile_text: str, agents_stamp: str = "0") -> str:
    h = hashlib.sha256()
    h.update(dockerfile_text.encode("utf-8"))
    h.update(b"\n")
    h.update(agents_stamp.encode("utf-8"))
    return h.hexdigest()[:16]


def compute_proxy_fingerprint(agent_id: str, assets_dir: Path = ASSETS_DIR) -> str:
    h = hashlib.sha256()
    squid_conf = assets_dir / "proxy" / "squid.conf"
    allowlist = assets_dir / "proxy" / AGENTS[agent_id].allowlist_file
    if squid_conf.is_file():
        h.update(squid_conf.read_bytes())
    if allowlist.is_file():
        h.update(allowlist.read_bytes())
    return h.hexdigest()[:16]


def _extra_mask_lists(profile: Profile) -> tuple[list[str], list[str]]:
    """Collect custom extra dir/file name patterns across profile and all repos."""
    extra_dirs = list(profile.masks.extra_dir_names)
    extra_files = list(profile.masks.extra_file_names)
    for repo in profile.repos:
        extra_dirs.extend(repo.mask_extra_dir_names)
        extra_files.extend(repo.mask_extra_file_names)
    return _dedupe(extra_dirs), _dedupe(extra_files)


# --- Dockerfile ---------------------------------------------------------------

def _stage_pip_requirements(profile: Profile, state_dir: Path) -> list[tuple[str, str]]:
    """Copy configured requirements.txt files into state_dir/build-reqs/ and return (rel_path, sha)."""
    req_dir = state_dir / "build-reqs"
    if req_dir.is_dir():
        for old in req_dir.iterdir():
            if old.is_file() or old.is_symlink():
                old.unlink()
    if not profile.toolchain.pip_requirements:
        return []
    req_dir.mkdir(parents=True, exist_ok=True)
    staged: list[tuple[str, str]] = []
    for idx, raw_path in enumerate(profile.toolchain.pip_requirements):
        src = Path(raw_path).expanduser().resolve()
        if not src.is_file():
            raise RuntimeError(f"Python requirements file not found: {src}")
        data = src.read_bytes()
        sha = hashlib.sha256(data).hexdigest()[:16]
        fname = f"req-{idx}-{src.name}"
        _atomic_write(req_dir / fname, data.decode("utf-8", errors="replace"), 0o644)
        staged.append((f"build-reqs/{fname}", sha))
    return staged


def render_dockerfile(
    profile: Profile,
    *,
    staged_requirements: list[tuple[str, str]] | None = None,
) -> str:
    profile.check()
    toolchains = profile.effective_toolchains()
    enabled_agents = profile.enabled_agents()

    py_ver = profile.toolchain.versions.get("python", TOOLCHAINS["python"].default_version)
    node_ver = profile.toolchain.versions.get("node", TOOLCHAINS["node"].default_version)
    go_ver = profile.toolchain.versions.get("go", TOOLCHAINS["go"].default_version)
    rust_ver = profile.toolchain.versions.get("rust", TOOLCHAINS["rust"].default_version)
    pw_ver = profile.toolchain.versions.get("playwright", TOOLCHAINS["playwright"].default_version)

    has_node = "node" in toolchains
    has_python = "python" in toolchains
    has_go = "go" in toolchains
    has_rust = "rust" in toolchains
    has_playwright = "playwright" in toolchains
    has_agy = "agy" in enabled_agents

    lines: list[str] = [
        f"# GENERATED by aivory for profile '{profile.name}' - do not edit.",
        "# Contains no repository code and no credentials.",
        f"ARG PYTHON_VERSION={py_ver}",
    ]
    if has_node:
        lines.append(f"ARG NODE_VERSION={node_ver}")
    if has_go:
        lines.append(f"ARG GO_VERSION={go_ver}")
    lines.append("")

    if has_node:
        lines.extend([
            "FROM docker.io/library/node:${NODE_VERSION}-trixie-slim AS node",
            "",
        ])

    if has_go:
        lines.extend([
            "FROM docker.io/library/golang:${GO_VERSION}-trixie AS golang",
            "",
        ])

    if has_agy:
        agy_ver = profile.agents["agy"].version or "latest"
        lines.extend([
            "FROM docker.io/library/python:${PYTHON_VERSION}-slim-trixie AS agy",
            "RUN apt-get update \\",
            " && apt-get install -y --no-install-recommends ca-certificates curl \\",
            " && rm -rf /var/lib/apt/lists/*",
            f"ARG AGY_VERSION={agy_ver}",
            "ARG AGENTS_STAMP=0",
            'RUN echo "agents stamp: ${AGENTS_STAMP}" \\',
            " && mkdir -p /tmp/agy-home \\",
            " && curl -fsSL https://antigravity.google/cli/install.sh -o /tmp/install-agy.sh \\",
            ' && if [ "${AGY_VERSION}" = latest ]; then \\',
            '      HOME=/tmp/agy-home bash /tmp/install-agy.sh; \\',
            "    else \\",
            '      HOME=/tmp/agy-home VERSION="${AGY_VERSION}" AGY_VERSION="${AGY_VERSION}" bash /tmp/install-agy.sh; \\',
            "    fi \\",
            " && install -m 0755 /tmp/agy-home/.local/bin/agy /usr/local/bin/agy \\",
            " && /usr/local/bin/agy --version",
            "",
        ])

    lines.extend([
        "# --- Final image -------------------------------------------------------------",
        "FROM docker.io/library/python:${PYTHON_VERSION}-slim-trixie",
    ])

    if has_node:
        lines.extend([
            "COPY --from=node /usr/local/bin/node /usr/local/bin/node",
            "COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules",
            "RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \\",
            " && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx",
        ])

    if has_go:
        lines.extend([
            "COPY --from=golang /usr/local/go /usr/local/go",
            "ENV PATH=/usr/local/go/bin:$PATH",
        ])

    # Base + toolchain + extra apt packages.
    apt_pkgs: list[str] = [
        "ca-certificates",
        "git",
        "ripgrep",
        "fd-find",
        "make",
        "patch",
        "less",
        "jq",
        "procps",
        "socat",
        "curl",
        "openssl",
        "gettext-base",
        "bubblewrap",
    ]
    for tc_id in toolchains:
        apt_pkgs.extend(TOOLCHAINS[tc_id].apt_packages)
    if profile.ssh.enabled:
        apt_pkgs.append("openssh-client")
    apt_pkgs.extend(profile.toolchain.extra_apt)
    apt_pkgs = _dedupe(apt_pkgs)

    quoted_apt = " ".join(shlex.quote(p) for p in apt_pkgs)
    lines.extend([
        "",
        "RUN apt-get update \\",
        " && apt-get install -y --no-install-recommends \\",
        f"      {quoted_apt} \\",
        " && rm -rf /var/lib/apt/lists/*",
    ])

    # Python virtualenv (when python toolchain, extra_pip, or pip_requirements requested).
    if staged_requirements is not None:
        req_entries = list(staged_requirements)
    else:
        req_entries = [
            (f"build-reqs/req-{idx}-{Path(p).name}", "")
            for idx, p in enumerate(profile.toolchain.pip_requirements)
        ]

    pip_pkgs: list[str] = []
    if has_python:
        pip_pkgs.extend(["pytest", "ruff"])
    pip_pkgs.extend(profile.toolchain.extra_pip)
    pip_pkgs = _dedupe(pip_pkgs)
    if pip_pkgs or req_entries:
        lines.extend([
            "",
            "RUN python -m venv /opt/venv",
            "ENV PATH=/opt/venv/bin:$PATH PIP_DISABLE_PIP_VERSION_CHECK=1",
        ])
        if req_entries:
            hashes = [sha for _, sha in req_entries if sha]
            if hashes:
                lines.append(f"# requirements-sha256: {','.join(hashes)}")
            lines.append("RUN mkdir -p /tmp/aivory-reqs")
            req_flags: list[str] = []
            for rel_ctx, _sha in req_entries:
                bname = Path(rel_ctx).name
                lines.append(f"COPY {rel_ctx} /tmp/aivory-reqs/{bname}")
                req_flags.append(f"-r {shlex.quote(f'/tmp/aivory-reqs/{bname}')}")
            extra_args = " ".join(shlex.quote(a) for a in profile.toolchain.pip_extra_args)
            extra_part = f"{extra_args} " if extra_args else ""
            lines.append(
                f"RUN pip install --no-cache-dir {extra_part}{' '.join(req_flags)} && rm -rf /tmp/aivory-reqs"
            )
        if pip_pkgs:
            quoted_pip = " ".join(shlex.quote(p) for p in pip_pkgs)
            lines.append(f"RUN pip install --no-cache-dir {quoted_pip}")

    if has_rust:
        lines.extend([
            "",
            "ENV RUSTUP_HOME=/opt/rust/rustup CARGO_HOME=/opt/rust/cargo",
            "ENV PATH=/opt/rust/cargo/bin:$PATH",
            "RUN mkdir -p /opt/rust \\",
            " && curl -fsSL https://sh.rustup.rs | sh -s -- -y --no-modify-path "
            f"--default-toolchain {shlex.quote(rust_ver)}",
        ])

    if has_playwright:
        lines.extend([
            "",
            "ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright",
            "RUN apt-get update \\",
            " && apt-get install -y --no-install-recommends \\",
            "      tigervnc-standalone-server novnc websockify fonts-liberation fonts-noto-color-emoji \\",
            f" && npm install -g {shlex.quote(f'@playwright/mcp@{pw_ver}')} \\",
            " && cd /usr/local/lib/node_modules/@playwright/mcp \\",
            " && npx --no-install playwright install --with-deps chromium \\",
            " && npm cache clean --force \\",
            " && rm -rf /var/lib/apt/lists/*",
        ])

    if profile.toolchain.extra_npm and has_node:
        quoted_npm = " ".join(shlex.quote(p) for p in _dedupe(profile.toolchain.extra_npm))
        lines.extend([
            "",
            f"RUN npm install -g {quoted_npm} && npm cache clean --force",
        ])

    # Agent CLIs layer (after toolchains so updates stay fast).
    npm_agents: list[str] = []
    if "claude" in enabled_agents:
        cver = profile.agents["claude"].version or "latest"
        npm_agents.append(shlex.quote(f"@anthropic-ai/claude-code@{cver}"))
    if "codex" in enabled_agents:
        xver = profile.agents["codex"].version or "latest"
        npm_agents.append(shlex.quote(f"@openai/codex@{xver}"))
    if "opencode" in enabled_agents:
        over = profile.agents["opencode"].version or "latest"
        npm_agents.append(shlex.quote(f"@opencode/cli@{over}"))
        npm_agents.append(shlex.quote("@ai-sdk/openai-compatible"))

    lines.append("")
    lines.append("ARG AGENTS_STAMP=0")
    if npm_agents:
        lines.extend([
            'RUN echo "agents stamp: ${AGENTS_STAMP}" \\',
            f" && npm install -g {' '.join(npm_agents)} \\",
            " && npm cache clean --force",
        ])
    if has_agy:
        lines.append("COPY --from=agy /usr/local/bin/agy /usr/local/bin/agy")

    snippet = profile.toolchain.dockerfile_snippet.strip()
    if snippet:
        lines.extend([
            "",
            "# --- Custom profile Dockerfile snippet ---------------------------------------",
            snippet,
        ])

    lines.extend([
        "",
        "RUN groupadd -g 1000 agent && useradd -m -u 1000 -g 1000 -s /bin/bash agent \\",
        " && mkdir -p /workspace /etc/claude-code /etc/codex /etc/antigravity /etc/aivory /etc/aivory/ssh \\",
        "             /var/lib/aivory-memory /var/lib/aivory-ssh /var/log/aivory \\",
        " && install -d -o 1000 -g 1000 \\",
        "             /home/agent/.claude \\",
        "             /home/agent/.codex /home/agent/.codex/memories /home/agent/.codex/memories_v2 \\",
        "             /home/agent/.gemini /home/agent/.gemini/config \\",
        "             /home/agent/.gemini/config/rules /home/agent/.gemini/config/skills \\",
        "             /home/agent/.gemini/antigravity-cli /home/agent/.gemini/antigravity-cli/brain \\",
        "             /home/agent/.config /home/agent/.config/opencode \\",
        "             /home/agent/.cache /home/agent/.cache/opencode \\",
        "             /home/agent/.local /home/agent/.local/share /home/agent/.local/share/opencode \\",
        "             /home/agent/.local/state /home/agent/.local/state/opencode \\",
        " && install -d -m 0700 -o 1000 -g 1000 /home/agent/.ssh",
        "",
        "USER agent",
        "WORKDIR /workspace",
    ])

    return "\n".join(lines) + "\n"


# --- Service init script (Postgres multi-DB) ----------------------------------

def render_postgres_init_script(cfg: ServiceConfig) -> str:
    dbs_str = " ".join(shlex.quote(db) for db in cfg.databases)
    return "\n".join([
        "#!/usr/bin/env bash",
        "# GENERATED by aivory - creates extra databases and loads /aivory-initdb.",
        "set -euo pipefail",
        f"dbs=({dbs_str})",
        'for db in "${dbs[@]}"; do',
        '  [[ $db =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || { echo "aivory: invalid db name $db" >&2; exit 1; }',
        '  if ! psql -U "$POSTGRES_USER" -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname=\'$db\'" | grep -q 1; then',
        '    echo "aivory: creating database $db"',
        '    createdb -U "$POSTGRES_USER" -O "$POSTGRES_USER" "$db"',
        "  fi",
        "done",
        'if [ -d /aivory-initdb ]; then',
        "  shopt -s nullglob",
        '  load() {',
        '    echo "aivory: loading $(basename "$1") into $2"',
        '    case "$1" in',
        '      *.gz) gunzip -c "$1" | psql -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$2" ;;',
        '      *)    psql -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$2" -f "$1" ;;',
        "    esac",
        "  }",
        "  for pass in 1 2; do",
        '    for f in /aivory-initdb/*.sql /aivory-initdb/*.sql.gz; do',
        '      name=$(basename "$f"); name=${name%.gz}; name=${name%.sql}',
        '      base=${name%%.*}',
        '      target=${dbs[0]:-postgres}; known=0',
        '      for db in "${dbs[@]}"; do [ "$db" = "$base" ] && { target=$db; known=1; }; done',
        '      if [ "$known" -eq 1 ] && [ "$name" != "$base" ]; then',
        '        [ "$pass" -eq 2 ] && load "$f" "$target"',
        "      else",
        '        [ "$pass" -eq 1 ] && load "$f" "$target"',
        "      fi",
        "    done",
        "  done",
        "fi",
        "",
    ])


# --- compose.yml --------------------------------------------------------------

def _service_env(sid: str, cfg: ServiceConfig) -> dict[str, str]:
    spec = SERVICES.get(sid)
    if spec is None:
        return dict(cfg.env)
    user = cfg.user or spec.default_user
    password = cfg.password or spec.default_password
    db = cfg.databases[0] if cfg.databases else spec.default_database
    env: dict[str, str] = {}
    if sid == "postgres":
        env["POSTGRES_USER"] = user
        env["POSTGRES_PASSWORD"] = password
        env["POSTGRES_DB"] = db or "postgres"
    elif sid == "pgbouncer":
        env["DB_HOST"] = "postgres"
        env["DB_PORT"] = "5432"
        env["DB_USER"] = user
        env["DB_PASSWORD"] = password
        env["DB_NAME"] = db or "app"
        env["LISTEN_PORT"] = "6432"
        env["AUTH_TYPE"] = "scram-sha-256"
    elif sid == "mariadb":
        env["MARIADB_ROOT_PASSWORD"] = password
        env["MARIADB_USER"] = user
        env["MARIADB_PASSWORD"] = password
        if db:
            env["MARIADB_DATABASE"] = db
    elif sid == "mysql":
        env["MYSQL_ROOT_PASSWORD"] = password
        env["MYSQL_USER"] = user
        env["MYSQL_PASSWORD"] = password
        if db:
            env["MYSQL_DATABASE"] = db
    elif sid == "rabbitmq":
        if user:
            env["RABBITMQ_DEFAULT_USER"] = user
        if password:
            env["RABBITMQ_DEFAULT_PASS"] = password
    elif sid == "mongodb":
        if user:
            env["MONGO_INITDB_ROOT_USERNAME"] = user
        if password:
            env["MONGO_INITDB_ROOT_PASSWORD"] = password
        if db:
            env["MONGO_INITDB_DATABASE"] = db
    elif sid == "minio":
        if user:
            env["MINIO_ROOT_USER"] = user
        if password:
            env["MINIO_ROOT_PASSWORD"] = password
    env.update(cfg.env)
    return env


def _postgres_needs_init_script(cfg: ServiceConfig) -> bool:
    return len(cfg.databases) > 1


def render_compose(
    profile: Profile,
    state_dir: Path,
    *,
    assets_dir: Path = ASSETS_DIR,
    agents_stamp: str = "0",
    generated_subdir: str = "generated",
) -> str:
    profile.check()
    enabled_agents = profile.enabled_agents()
    enabled_services = profile.enabled_services()
    forwards = profile.effective_forwards()
    image = profile.effective_image()
    state_str = str(state_dir)
    gen_dir_str = f"{state_str}/{generated_subdir}"
    assets_str = str(assets_dir)
    internet = profile.network.internet_access
    inner_sandbox = profile.sandbox.enabled
    sandbox_net = internet and (profile.sandbox.network_access or bool(profile.sandbox.allowed_domains))
    git_mode = profile.effective_git_mode()

    if len(profile.repos) == 1:
        r0 = profile.repos[0]
        r0_root = r0.resolved_mount_path()
        default_workdir = f"{r0_root}/{r0.workdir.strip('/')}" if r0.workdir else r0_root
    else:
        default_workdir = "/workspace"

    no_proxy_hosts = ["localhost", "127.0.0.1", "::1", *enabled_services]
    no_proxy = ",".join(no_proxy_hosts)
    repos_env = " ".join(f"{r.resolved_name()}:{r.mode}" for r in profile.repos)

    lines: list[str] = [
        f"# GENERATED by aivory for profile '{profile.name}' - do not edit.",
        f"name: aivory-{profile.name}",
        "",
        "x-podman:",
        "  in_pod: false",
        "",
        "services:",
    ]

    # --- Egress proxies (one per enabled agent) ---
    for agent_id in enabled_agents:
        fp = compute_proxy_fingerprint(agent_id, assets_dir=assets_dir)
        allowlist = assets_dir / "proxy" / AGENTS[agent_id].allowlist_file
        squid_conf = assets_dir / "proxy" / "squid.conf"
        lines.extend([
            f"  proxy-{agent_id}:",
            f"    image: {_yq(profile.proxy_image)}",
            '    restart: "no"',
            "    security_opt:",
            "      - label=disable",
            "      - no-new-privileges:true",
            "    labels:",
            f"      aivory.proxy-config: {_yq(fp)}",
            "    volumes:",
            f"      - {_yq(f'{squid_conf}:/etc/squid/squid.conf:ro')}",
            f"      - {_yq(f'{allowlist}:/etc/squid/allowlist.txt:ro')}",
            "    networks:",
            f"      net_{agent_id}:",
            "        aliases: [proxy]",
            "      egress: {}",
            "",
        ])

    # --- Agent containers ---
    for agent_id in enabled_agents:
        acfg = profile.agents[agent_id]
        lines.extend([
            f"  {agent_id}:",
            f"    image: {_yq(image)}",
            "    build:",
            f"      context: {_yq(state_str)}",
            "      dockerfile: Dockerfile",
            "      args:",
            f"        AGENTS_STAMP: {_yq(agents_stamp)}",
            '    entrypoint: ["bash", "/opt/aivory/container/entrypoint.sh"]',
            "    init: true",
            "    stdin_open: true",
            "    tty: true",
            '    user: "1000:1000"',
            '    userns_mode: "keep-id:uid=1000,gid=1000"',
            f"    working_dir: {_yq(default_workdir)}",
            "    read_only: true",
            "    tmpfs:",
            f"      - {_yq(f'/tmp:exec,mode=1777,size={profile.resources.tmp_size}')}",
            "      - /run:mode=755,size=16m",
            "      - /var/tmp:mode=1777,size=64m",
            "    cap_drop:",
            "      - ALL",
            "    security_opt:",
            "      - no-new-privileges:true",
            "      - label=disable",
            "      - unmask=/proc/*",
        ])
        if profile.resources.pids_limit > 0:
            lines.append(f"    pids_limit: {profile.resources.pids_limit}")
        if profile.resources.mem_limit not in ("", "0"):
            lines.append(f"    mem_limit: {_yq(profile.resources.mem_limit)}")
        if profile.resources.cpus not in ("", "0", "0.0"):
            lines.append(f"    cpus: {profile.resources.cpus}")

        lines.extend([
            "    environment:",
            "      HOME: /home/agent",
            f"      AGENT: {_yq(agent_id)}",
            f"      MODEL: {_yq(acfg.model)}",
            f"      EFFORT: {_yq(acfg.effort)}",
        ])
        if not internet:
            lines.extend([
                "      HTTPS_PROXY: http://proxy:3128",
                "      HTTP_PROXY: http://proxy:3128",
                "      https_proxy: http://proxy:3128",
                "      http_proxy: http://proxy:3128",
                f"      NO_PROXY: {_yq(no_proxy)}",
                f"      no_proxy: {_yq(no_proxy)}",
            ])
        lines.extend([
            f"      AIVORY_INTERNET_ACCESS: {_yq('1' if internet else '0')}",
            f"      AIVORY_INNER_SANDBOX: {_yq('1' if inner_sandbox else '0')}",
            f"      AIVORY_SANDBOX_NETWORK: {_yq('1' if sandbox_net else '0')}",
            f"      AIVORY_REPOS: {_yq(repos_env)}",
            f"      AIVORY_GIT_MODE: {_yq(git_mode)}",
            f"      AIVORY_SESSION_GIT: {_yq('1' if git_mode == 'session' else '0')}",
            f"      SESSION_GIT_MAX_FILE_MB: {_yq(str(profile.features.session_git_max_file_mb))}",
            f"      AIVORY_SIDECARS: {_yq(' '.join(enabled_services))}",
            f"      AIVORY_FORWARDS: {_yq(' '.join(forwards))}",
            f"      AIVORY_BROWSER_ENABLED: {_yq('1' if profile.features.browser_live else '0')}",
            f"      BROWSER_SLOWMO: {_yq(str(profile.features.browser_slowmo))}",
            f"      AIVORY_SERVICE_LOGS: {_yq('1' if profile.features.service_logs else '0')}",
            f"      AIVORY_PERSISTENT_MEMORY: {_yq('1' if profile.features.persistent_memory else '0')}",
            f"      AIVORY_SSH_ENABLED: {_yq('1' if profile.ssh.enabled else '0')}",
            f"      AIVORY_SSH_MODE: {_yq(profile.ssh.mode)}",
            '      PYTHONDONTWRITEBYTECODE: "1"',
            '      PYTHONUNBUFFERED: "1"',
            '      DISABLE_AUTOUPDATER: "1"',
            '      DISABLE_TELEMETRY: "1"',
            '      DISABLE_ERROR_REPORTING: "1"',
        ])
        for ek in sorted(profile.env):
            lines.append(f"      {ek}: {_yq(profile.env[ek])}")
        lines.append("    volumes:")

        for repo in profile.repos:
            host_path = str(Path(repo.path).expanduser().resolve())
            target = repo.resolved_mount_path()
            suffix = ":ro" if repo.mode == "ro" else ""
            lines.append(f"      - {_yq(f'{host_path}:{target}{suffix}')}")

        for mount in profile.mounts:
            host_src = str(Path(mount.source).expanduser().resolve())
            target = mount.resolved_target()
            suffix = ":ro" if mount.mode == "ro" else ""
            lines.append(f"      - {_yq(f'{host_src}:{target}{suffix}')}")

        lines.extend([
            f"      - {_yq(f'{assets_str}:/opt/aivory:ro')}",
            f"      - {_yq(f'{gen_dir_str}:/etc/aivory/generated:ro')}",
            f"      - {_yq(f'{state_str}/masks.list:/etc/aivory/masks.list:ro')}",
        ])
        if "claude" in enabled_agents:
            lines.append(
                f"      - {_yq(f'{gen_dir_str}/claude/settings.json:/etc/claude-code/managed-settings.json:ro')}"
            )
            lines.append(
                f"      - {_yq(f'{gen_dir_str}/claude/managed-mcp.json:/etc/claude-code/managed-mcp.json:ro')}"
            )
        if "codex" in enabled_agents:
            lines.append(
                f"      - {_yq(f'{gen_dir_str}/codex/requirements.toml:/etc/codex/requirements.toml:ro')}"
            )
        if profile.features.service_logs:
            lines.append(f"      - {_yq(f'{state_str}/logs:/var/log/aivory')}")
        if profile.features.browser_live:
            lines.append(f"      - {_yq(f'{state_str}/browser/{agent_id}:/var/lib/aivory-browser')}")
        if profile.features.clipboard_images:
            lines.append(f"      - {_yq(f'{state_str}/clipboard:/var/lib/aivory-clipboard:ro')}")
        lines.append(f"      - {_yq(f'{state_str}/strata:/var/lib/aivory-strata:ro')}")
        if profile.ssh.enabled:
            lines.append(f"      - {_yq(f'{state_str}/ssh:/var/lib/aivory-ssh:ro')}")
            if profile.ssh.mode == "mount" and profile.ssh.key_path.strip():
                host_key = str(Path(profile.ssh.key_path).expanduser().resolve())
                lines.append(f"      - {_yq(f'{host_key}:/etc/aivory/ssh/id_agent:ro')}")
        lines.append(f"      - home_{agent_id}:/home/agent")
        if profile.features.persistent_memory:
            if agent_id == "claude":
                lines.append(f"      - {_yq(f'{state_str}/memory/claude:/var/lib/aivory-memory')}")
            elif agent_id == "codex":
                lines.append(f"      - {_yq(f'{state_str}/memory/codex/memories:/home/agent/.codex/memories')}")
                lines.append(f"      - {_yq(f'{state_str}/memory/codex/memories_v2:/home/agent/.codex/memories_v2')}")
            elif agent_id == "agy":
                lines.append(f"      - {_yq(f'{state_str}/memory/agy/rules:/home/agent/.gemini/config/rules')}")
                lines.append(f"      - {_yq(f'{state_str}/memory/agy/skills:/home/agent/.gemini/config/skills')}")
                lines.append(f"      - {_yq(f'{state_str}/memory/agy/brain:/home/agent/.gemini/antigravity-cli/brain')}")
            elif agent_id == "opencode":
                lines.append(f"      - {_yq(f'{state_str}/memory/opencode:/home/agent/.local/share/opencode')}")

        lines.append("    networks:")
        lines.append("      - egress" if internet else f"      - net_{agent_id}")
        if enabled_services:
            lines.append("      - net_svc")
        lines.append("")

    # --- Optional live browser viewer (noVNC) ---
    if profile.features.browser_live:
        view_default = profile.default_agent
        lines.extend([
            "  browser-view:",
            f"    image: {_yq(image)}",
            "    pull_policy: never",
            '    restart: "no"',
            "    entrypoint:",
            f'      - "websockify"',
            f'      - "--web"',
            f'      - "/usr/share/novnc"',
            f'      - "6080"',
            f'      - "--unix-target"',
            f'      - "/var/lib/aivory-browser/${{BROWSER_VIEW_AGENT:-{view_default}}}/vnc.sock"',
            '    user: "1000:1000"',
            '    userns_mode: "keep-id:uid=1000,gid=1000"',
            "    read_only: true",
            "    tmpfs:",
            "      - /tmp:size=16m",
            "    cap_drop:",
            "      - ALL",
            "    security_opt:",
            "      - no-new-privileges:true",
            "      - label=disable",
            "    pids_limit: 64",
            "    mem_limit: 256m",
            "    volumes:",
            f"      - {_yq(f'{state_str}/browser:/var/lib/aivory-browser:ro')}",
            "    ports:",
            f'      - "127.0.0.1:{profile.features.browser_port}:6080"',
            "    network_mode: pasta",
            "",
        ])

    # --- Service sidecars ---
    named_svc_volumes: list[str] = []
    for sid in enabled_services:
        spec = SERVICES.get(sid)
        scfg = profile.services[sid]
        simage = scfg.image or (spec.default_image if spec else "")
        scommand = list(scfg.command) if scfg.command else (list(spec.command) if spec else [])
        lines.extend([
            f"  {sid}:",
            f"    image: {_yq(simage)}",
            '    restart: "no"',
            "    security_opt:",
            "      - label=disable",
            "      - no-new-privileges:true",
        ])
        if scommand:
            lines.append(f"    command: {_yaml_inline_list(scommand)}")
        if spec and spec.read_only:
            lines.append("    read_only: true")
            lines.append("    tmpfs:")
            lines.append("      - /data")

        env = _service_env(sid, scfg)
        if env:
            lines.append("    environment:")
            for k in sorted(env):
                lines.append(f"      {k}: {_yq(env[k])}")

        svc_vols: list[str] = []
        if spec and spec.volume_target:
            vol_name = f"svc_{sid}"
            named_svc_volumes.append(vol_name)
            svc_vols.append(f"{vol_name}:{spec.volume_target}")
        if spec and spec.supports_init_dir:
            if sid == "postgres" and _postgres_needs_init_script(scfg):
                init_sh = state_dir / "generated" / "services" / "postgres-init.sh"
                svc_vols.append(f"{init_sh}:/docker-entrypoint-initdb.d/00-aivory-dbs.sh:ro")
                if scfg.init_dir:
                    init_path = Path(scfg.init_dir).expanduser().resolve()
                    target = f"/aivory-initdb/{init_path.name}" if init_path.is_file() else "/aivory-initdb"
                    svc_vols.append(f"{init_path}:{target}:ro")
            elif scfg.init_dir:
                init_path = Path(scfg.init_dir).expanduser().resolve()
                target = (
                    f"/docker-entrypoint-initdb.d/{init_path.name}"
                    if init_path.is_file()
                    else "/docker-entrypoint-initdb.d"
                )
                svc_vols.append(f"{init_path}:{target}:ro")
        for mspec in scfg.mounts:
            host_raw, c_target, m_mode = parse_service_mount(mspec)
            host_p = str(Path(host_raw).expanduser().resolve())
            suffix = ":ro" if m_mode == "ro" else ""
            svc_vols.append(f"{host_p}:{c_target}{suffix}")
        if svc_vols:
            lines.append("    volumes:")
            for v in svc_vols:
                lines.append(f"      - {_yq(v)}")

        lines.extend([
            "    networks:",
            "      - net_svc",
            "",
        ])

    # --- Networks ---
    lines.append("networks:")
    for agent_id in enabled_agents:
        lines.extend([
            f"  net_{agent_id}:",
            "    internal: true",
        ])
    if enabled_services:
        lines.extend([
            "  net_svc:",
            "    internal: true",
        ])
    lines.append("  egress: {}")

    # --- Volumes ---
    lines.append("")
    lines.append("volumes:")
    for agent_id in enabled_agents:
        lines.append(f"  home_{agent_id}:")
    for vol_name in named_svc_volumes:
        lines.append(f"  {vol_name}:")

    return "\n".join(lines) + "\n"


# --- Agent policies & guards --------------------------------------------------

def _excluded_commands(profile: Profile) -> list[str]:
    cmds: list[str] = []
    if profile.sandbox.use_default_excluded_commands:
        cmds.extend(["make", "make *"])
        tcs = set(profile.effective_toolchains())
        svcs = set(profile.enabled_services())
        if "python" in tcs:
            cmds.extend(["python *", "python3 *", "pytest *", "ruff *"])
        if "node" in tcs:
            cmds.extend(["node *", "npm *", "npx *"])
        if "go" in tcs:
            cmds.extend(["go *"])
        if "rust" in tcs:
            cmds.extend(["cargo *"])
        if "php" in tcs:
            cmds.extend(["php *", "composer *"])
        if "java" in tcs:
            cmds.extend(["java *", "mvn *"])
        if "postgres" in svcs or "pg-client" in tcs:
            cmds.extend(["psql *"])
        if "mariadb" in svcs or "mysql" in svcs or "mariadb-client" in tcs:
            cmds.extend(["mariadb *", "mysql *"])
        if "redis" in svcs or "valkey" in svcs or "redis-tools" in tcs:
            cmds.extend(["redis-cli *", "valkey-cli *"])
        if "mongodb" in svcs:
            cmds.extend(["mongosh *"])
        if profile.ssh.enabled:
            cmds.extend(["ssh *", "scp *", "sftp *", "rsync *"])
    cmds.extend(profile.sandbox.excluded_commands)
    return _dedupe(cmds)


def render_claude_settings(profile: Profile) -> str:
    rw_roots = [r.resolved_mount_path() for r in profile.repos if r.mode == "rw"]
    all_roots = [r.resolved_mount_path() for r in profile.repos]
    mount_all = [m.resolved_target() for m in profile.mounts]
    mount_rw = [m.resolved_target() for m in profile.mounts if m.mode == "rw"]
    mount_dirs = [
        m.resolved_target()
        for m in profile.mounts
        if not Path(m.source).expanduser().is_file()
    ]

    additional_dirs = _dedupe([*all_roots, *mount_dirs])
    allow_rules: list[str] = []
    for p in _dedupe([*all_roots, *mount_all]):
        norm = p.lstrip("/")
        allow_rules.append(f"Read(//{norm}/**)")
        allow_rules.append(f"Read(//{norm})")
    allow_rules.append("Read(//tmp/**)")
    allow_rules.append("Read(//opt/aivory/**)")
    for p in _dedupe([*rw_roots, *mount_rw]):
        norm = p.lstrip("/")
        allow_rules.append(f"Edit(//{norm}/**)")
        allow_rules.append(f"Edit(//{norm})")
    if profile.ssh.enabled:
        allow_rules.extend([
            "Read(//home/agent/.ssh/config)",
            "Read(//home/agent/.ssh/known_hosts)",
            "Read(//etc/aivory/generated/ssh/**)",
        ])
    if "python" in profile.effective_toolchains():
        allow_rules.append("Read(//opt/venv/**)")

    git_mode = profile.effective_git_mode()
    allow_write = ["/tmp", "/home/agent/.cache"]
    if git_mode == "session":
        allow_write.append("/home/agent/session-git")
    if profile.features.service_logs:
        allow_write.append("/var/log/aivory")
    if profile.features.persistent_memory:
        additional_dirs.append("/var/lib/aivory-memory")
        allow_write.append("/var/lib/aivory-memory")
        allow_rules.extend([
            "Read(//var/lib/aivory-memory/**)",
            "Edit(//var/lib/aivory-memory/**)",
            "Write(//var/lib/aivory-memory/**)",
        ])
    if profile.features.browser_live:
        allow_rules.append("mcp__playwright__*")
    allow_write = _dedupe([*allow_write, *mount_rw, *profile.sandbox.allow_write])

    deny_rules: list[str] = []
    if not profile.network.internet_access:
        deny_rules.extend(["WebFetch", "WebSearch"])
    if git_mode == "host-ro":
        deny_rules.append("Edit(//**/.git/**)")
    elif git_mode == "host-rw":
        deny_rules.append("Edit(//**/.git/hooks/**)")
    deny_rules.extend([
        "mcp__playwright__browser_run_code_unsafe",
        "Read(//**/.env)",
        "Read(//**/.env.*)",
        "Read(//**/*.env)",
        "Read(//**/.envrc)",
        "Read(//**/*.pem)",
        "Read(//**/*.key)",
        "Read(//**/*.p12)",
        "Read(//**/*.pfx)",
        "Read(//**/*.p8)",
        "Read(//**/*.jks)",
        "Read(//**/*.keystore)",
        "Read(//**/*.crt)",
        "Read(//**/*.cer)",
        "Read(//**/*.der)",
        "Read(//**/secrets/**)",
        "Read(//**/Secrets/**)",
        "Read(//**/SECRETS/**)",
        "Read(//**/secret/**)",
        "Read(//**/.secrets/**)",
        "Read(//**/.aws/**)",
        *(
            [
                "Read(//workspace/**/.ssh/**)",
                "Read(//home/agent/.ssh/id_*)",
            ]
            if profile.ssh.enabled
            else ["Read(//**/.ssh/**)"]
        ),
        "Read(//etc/aivory/ssh/**)",
        "Read(//home/agent/.aivory/**)",
        "Read(//home/agent/.claude/.credentials.json)",
        "Edit(//**/.claude/**)",
        "Edit(//**/.agents/**)",
        "Edit(//**/.agent/**)",
        "Edit(//**/.gemini/**)",
        "Edit(//**/GEMINI.md)",
        "Edit(//**/.mcp.json)",
        "Edit(//opt/aivory/**)",
        "Edit(//etc/**)",
    ])

    deny_read = _dedupe([
        "/home/agent/.aivory",
        "/etc/aivory/ssh",
        "/home/agent/.claude/.credentials.json",
        "/home/agent/.codex/auth.json",
        "/home/agent/.gemini/antigravity-cli/jetski_state.pbtxt",
        *profile.sandbox.deny_read,
    ])

    if profile.network.internet_access:
        if profile.sandbox.allowed_domains:
            sandbox_network: dict = {
                "allowedDomains": list(profile.sandbox.allowed_domains),
                "strictAllowlist": True,
            }
        elif profile.sandbox.network_access:
            sandbox_network = {
                "allowedDomains": ["*"],
                "strictAllowlist": False,
            }
        else:
            sandbox_network = {
                "allowedDomains": [],
                "strictAllowlist": True,
            }
    else:
        sandbox_network = {
            "allowedDomains": [],
            "strictAllowlist": True,
        }
    if profile.sandbox.allow_local_binding:
        sandbox_network["allowLocalBinding"] = True

    data: dict = {
        "permissions": {
            "defaultMode": "auto",
            "disableBypassPermissionsMode": "disable",
            "additionalDirectories": additional_dirs,
            "allow": allow_rules,
            "deny": deny_rules,
        },
        "allowManagedPermissionRulesOnly": True,
        "allowManagedHooksOnly": False,
        "allowManagedMcpServersOnly": True,
        "allowedMcpServers": [],
        "enableAllProjectMcpServers": False,
        "sandbox": {
            "enabled": profile.sandbox.enabled,
            "failIfUnavailable": profile.sandbox.enabled,
            "autoAllowBashIfSandboxed": profile.sandbox.auto_allow_bash,
            "allowUnsandboxedCommands": profile.sandbox.allow_unsandboxed_commands,
            "excludedCommands": _excluded_commands(profile),
            "network": sandbox_network,
            "filesystem": {
                "allowWrite": allow_write,
                "denyRead": deny_read,
            },
            "credentials": {
                "envVars": [
                    {"name": "ANTHROPIC_API_KEY", "mode": "deny"},
                ],
            },
        },
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Read|Edit|Write|NotebookEdit|Grep|Glob|Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python3 /etc/aivory/generated/claude/guard.py",
                        }
                    ],
                }
            ]
        },
        "env": {
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_ERROR_REPORTING": "1",
        },
    }
    if profile.features.persistent_memory:
        data["autoMemoryEnabled"] = True
        data["autoMemoryDirectory"] = "/var/lib/aivory-memory"

    return json.dumps(data, indent=2) + "\n"


def render_claude_mcp(profile: Profile) -> str:
    servers: dict = {}
    if profile.features.browser_live:
        servers["playwright"] = {
            "type": "stdio",
            "command": "/opt/aivory/browser/mcp.sh",
            "args": [],
        }
    return json.dumps({"mcpServers": servers}, indent=2) + "\n"


def render_claude_guard(profile: Profile) -> str:
    extra_dirs, extra_files = _extra_mask_lists(profile)
    ssh_enabled = profile.ssh.enabled
    ssh_patterns = (
        '    r"/workspace/[^\\s\'\\"]*/\\.ssh" + E,\n'
        '    r"\\.ssh/id_",\n'
        if ssh_enabled
        else '    B + r"\\.ssh" + E,\n'
    )
    return f'''#!/usr/bin/env python3
"""GENERATED by aivory - PreToolUse hook for Claude Code."""
from fnmatch import fnmatchcase
import json
import re
import sys

B = r"(?:^|[/\\s'\\"=:(<>|;&,])"
E = r"(?:$|[/\\s'\\"):<>|;&,])"

COMMON_PATTERNS = [
    B + r"\\.secrets?" + E,
    B + r"\\.(?:aws|gnupg|kube|docker)" + E,
{ssh_patterns}    r"/etc/aivory/ssh" + E,
    B + r"id_agent\\b",
    B + r"\\.env(?:\\.[\\w.-]+)?" + E,
    B + r"\\.envrc" + E,
    r"[\\w*-]\\.(?:pem|pfx|p12|p8|jks|keystore|ppk|crt|cer|der|kdbx|gpg|mobileprovision)" + E,
    B + r"id_(?:rsa|dsa|ecdsa|ed25519)\\b",
    r"(?:/home/agent|~|\\$HOME)/\\.aivory" + E,
    r"\\.credentials\\.json" + E,
    r"\\.codex/auth\\.json" + E,
    r"\\.gemini/antigravity-cli/jetski_state\\.pbtxt" + E,
]

PATH_SECRET = re.compile(
    "|".join(COMMON_PATTERNS + [
        B + r"secrets?" + E,
        r"[\\w*-]\\.env" + E,
        r"[\\w*-]\\.key" + E,
    ]),
    re.IGNORECASE,
)

SHELL_SECRET = re.compile(
    "|".join(COMMON_PATTERNS + [
        r"/secrets?" + E,
        B + r"secrets?/",
        B + r"(?!(?:process|req|request|ctx|context|self|this|os|sys|window|global)\\.)[\\w*-]+\\.env" + E,
        r"(?:/[\\w.*-]*|\\*)\\.key" + E,
        B + r"[\\w.-]*(?:ssl|tls|priv|server|client|host|ca|cert|rsa|ecdsa|ed25519|dsa|ssh|sign|secret|master|root|prod)[\\w.-]*\\.key" + E,
    ]),
    re.IGNORECASE,
)

EXTRA_DIR_NAMES = {extra_dirs!r}
EXTRA_FILE_NAMES = {extra_files!r}


def match_extra(text: str) -> str | None:
    if not EXTRA_DIR_NAMES and not EXTRA_FILE_NAMES:
        return None
    for token in re.split(r"[\\s'\\"=:(<>|;&,]+", text):
        parts = [p for p in token.split("/") if p]
        for part in parts:
            low = part.lower()
            for pat in EXTRA_DIR_NAMES:
                if fnmatchcase(low, pat.lower()):
                    return part
            for pat in EXTRA_FILE_NAMES:
                if fnmatchcase(low, pat.lower()):
                    return part
    return None


def main() -> int:
    try:
        call = json.load(sys.stdin)
    except Exception:
        return 0
    tool = call.get("tool_name", "")
    args = call.get("tool_input") or {{}}
    if tool == "Bash":
        texts = [str(args.get("command", ""))]
    elif tool == "Grep":
        texts = [str(args[k]) for k in ("path", "glob") if args.get(k)]
    elif tool == "Glob":
        texts = [str(args[k]) for k in ("path", "pattern") if args.get(k)]
    else:
        texts = [str(args[k]) for k in ("file_path", "notebook_path", "path") if args.get(k)]
    pattern = SHELL_SECRET if tool == "Bash" else PATH_SECRET
    for text in texts:
        hit = None
        m = pattern.search(text)
        if m:
            hit = m.group(0).strip()
        else:
            hit = match_extra(text)
        if hit:
            print(json.dumps({{
                "hookSpecificOutput": {{
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        f"aivory: '{{hit}}' looks like a secret path "
                        "(off limits in this sandbox)."
                    ),
                }}
            }}))
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def render_codex_requirements(profile: Profile) -> str:
    allowed_policies = _dedupe([profile.sandbox.approval_policy, "on-request"])
    allowed_modes = (
        ["read-only", "workspace-write"]
        if profile.sandbox.enabled
        else ["read-only", "workspace-write", "danger-full-access"]
    )
    policies_toml = ", ".join(json.dumps(p) for p in allowed_policies)
    modes_toml = ", ".join(json.dumps(m) for m in allowed_modes)
    return "\n".join([
        f"# GENERATED by aivory for profile '{profile.name}' - do not edit.",
        "# Limits that neither the agent nor a command-line flag can lift.",
        f"allowed_approval_policies = [{policies_toml}]",
        f"allowed_sandbox_modes = [{modes_toml}]",
        "",
    ])


def render_codex_config(profile: Profile) -> str:
    web_search = "live" if profile.network.internet_access else "disabled"
    lines: list[str] = [
        f"# GENERATED by aivory for profile '{profile.name}' - do not edit.",
        f"approval_policy = {json.dumps(profile.sandbox.approval_policy)}",
        (
            'default_permissions = "aivory"'
            if profile.sandbox.enabled
            else 'sandbox_mode = "danger-full-access"'
        ),
        f"web_search = {json.dumps(web_search)}",
        "check_for_update_on_startup = false",
        "",
        "[analytics]",
        "enabled = false",
    ]
    if profile.features.persistent_memory:
        lines.extend([
            "",
            "[features]",
            "memories = true",
            "",
            "[memories]",
            "generate_memories = true",
            "use_memories = true",
        ])

    lines.extend([
        "",
        "[permissions.aivory]",
        'extends = ":workspace"',
        "",
        "[permissions.aivory.filesystem]",
        "glob_scan_max_depth = 8",
    ])
    for repo in profile.repos:
        rpath = repo.resolved_mount_path()
        perm = "write" if repo.mode == "rw" else "read"
        lines.append(f"{json.dumps(rpath)} = {json.dumps(perm)}")

    for mount in profile.mounts:
        mpath = mount.resolved_target()
        perm = "write" if mount.mode == "rw" else "read"
        lines.append(f"{json.dumps(mpath)} = {json.dumps(perm)}")

    mandatory_denies = {"/home/agent/.codex/auth.json", "/home/agent/.aivory", "/etc/aivory/ssh"}
    for extra_w in _dedupe(profile.sandbox.allow_write):
        if extra_w not in mandatory_denies:
            lines.append(f"{json.dumps(extra_w)} = \"write\"")

    lines.append('"/opt/aivory" = "read"')
    if profile.features.service_logs:
        lines.append('"/var/log/aivory" = "write"')
    if profile.features.persistent_memory:
        lines.append('"/home/agent/.codex/memories" = "write"')
        lines.append('"/home/agent/.codex/memories_v2" = "write"')

    for extra_d in _dedupe(profile.sandbox.deny_read):
        if extra_d not in mandatory_denies:
            lines.append(f"{json.dumps(extra_d)} = \"deny\"")

    # Mandatory credential denies emitted last so custom rules cannot override them.
    lines.extend([
        '"/etc/aivory/ssh" = "deny"',
        '"/home/agent/.codex/auth.json" = "deny"',
        '"/home/agent/.aivory" = "deny"',
    ])

    if (
        profile.sandbox.enabled
        and profile.network.internet_access
        and (profile.sandbox.network_access or profile.sandbox.allowed_domains)
    ):
        lines.extend([
            "",
            "[permissions.aivory.network]",
            "enabled = true",
            "",
            "[permissions.aivory.network.domains]",
        ])
        domains = _dedupe(profile.sandbox.allowed_domains) or ["*"]
        for dom in domains:
            lines.append(f'{json.dumps(dom)} = "allow"')

    lines.extend([
        "",
        '[permissions.aivory.filesystem.":workspace_roots"]',
        '"**/.env" = "deny"',
        '"**/.env.*" = "deny"',
        '"**/*.env" = "deny"',
        '"**/*.pem" = "deny"',
        '"**/*.key" = "deny"',
        '"**/*.p12" = "deny"',
        '"**/*.pfx" = "deny"',
        '"**/*.p8" = "deny"',
        '"**/*.jks" = "deny"',
        '"**/*.keystore" = "deny"',
        '"**/*.crt" = "deny"',
        '"**/*.cer" = "deny"',
        '"**/secrets" = "deny"',
        '"**/Secrets" = "deny"',
        '"**/SECRETS" = "deny"',
        '"**/.secrets" = "deny"',
    ])

    if profile.features.browser_live:
        lines.extend([
            "",
            "[mcp_servers.playwright]",
            'command = "/opt/aivory/browser/mcp.sh"',
            "startup_timeout_sec = 30",
            "tool_timeout_sec = 180",
            'disabled_tools = ["browser_run_code_unsafe"]',
        ])

    for repo in profile.repos:
        rpath = repo.resolved_mount_path()
        lines.extend([
            "",
            f"[projects.{json.dumps(rpath)}]",
            'trust_level = "trusted"',
        ])
        if repo.workdir:
            wpath = f"{rpath}/{repo.workdir.strip('/')}"
            lines.extend([
                f"[projects.{json.dumps(wpath)}]",
                'trust_level = "trusted"',
            ])

    return "\n".join(lines) + "\n"


def render_agy_settings(profile: Profile) -> str:
    all_roots = _dedupe([
        *(r.resolved_mount_path() for r in profile.repos),
        *(m.resolved_target() for m in profile.mounts),
    ])
    rw_roots = _dedupe([
        *(r.resolved_mount_path() for r in profile.repos if r.mode == "rw"),
        *(m.resolved_target() for m in profile.mounts if m.mode == "rw"),
    ])

    allow: list[str] = []
    for p in all_roots:
        allow.append(f"read_file({p})")
    for p in rw_roots:
        allow.append(f"write_file({p})")
    if profile.ssh.enabled:
        allow.extend([
            "read_file(/home/agent/.ssh/config)",
            "read_file(/home/agent/.ssh/known_hosts)",
            "read_file(/etc/aivory/generated/ssh)",
        ])
    if profile.features.persistent_memory:
        for mp in (
            "/home/agent/.gemini/antigravity-cli/brain",
            "/home/agent/.gemini/config/rules",
            "/home/agent/.gemini/config/skills",
        ):
            allow.append(f"read_file({mp})")
            allow.append(f"write_file({mp})")
    if profile.features.browser_live:
        allow.append("mcp(playwright/*)")
    for extra_w in _dedupe(profile.sandbox.allow_write):
        allow.append(f"read_file({extra_w})")
        allow.append(f"write_file({extra_w})")

    deny = [
        "mcp(playwright/browser_run_code_unsafe)",
        "read_file(/home/agent/.aivory)",
        "read_file(/etc/aivory/ssh)",
        "read_file(/home/agent/.gemini/antigravity-cli/jetski_state.pbtxt)",
        "read_file(/home/agent/.claude)",
        "read_file(/home/agent/.codex)",
        "write_file(/home/agent/.aivory)",
        "write_file(/home/agent/.gemini/antigravity-cli/settings.json)",
        "write_file(/home/agent/.gemini/antigravity-cli/jetski_state.pbtxt)",
        "write_file(/home/agent/.gemini/config/hooks.json)",
        "write_file(/home/agent/.gemini/config/mcp_config.json)",
        "write_file(/home/agent/.gemini/config/plugins)",
        "write_file(/home/agent/.gemini/config/AGENTS.md)",
        "write_file(/home/agent/.gemini/config/GEMINI.md)",
        "write_file(/home/agent/.gemini/GEMINI.md)",
        "write_file(/home/agent/.gemini/AGENTS.md)",
        "write_file(/opt/aivory)",
        "write_file(/etc)",
    ]
    for extra_d in _dedupe(profile.sandbox.deny_read):
        deny.append(f"read_file({extra_d})")

    if profile.sandbox.enabled:
        tool_permission = "proceed-in-sandbox" if profile.sandbox.auto_allow_bash else "ask"
    else:
        tool_permission = "proceed-auto" if profile.sandbox.auto_allow_bash else "ask"

    data = {
        "enableTerminalSandbox": profile.sandbox.enabled,
        "toolPermission": tool_permission,
        "permissions": {
            "allow": _dedupe(allow),
            "deny": _dedupe(deny),
        },
    }
    return json.dumps(data, indent=2) + "\n"


def render_agy_mcp(profile: Profile) -> str:
    servers: dict = {}
    if profile.features.browser_live:
        servers["playwright"] = {
            "command": "/opt/aivory/browser/mcp.sh",
            "args": [],
            "disabled": False,
        }
    return json.dumps({"mcpServers": servers}, indent=2) + "\n"


def render_agy_hooks() -> str:
    data = {
        "aivory-guard": {
            "PreToolUse": [
                {
                    "matcher": (
                        "search_web|read_url_content|run_command|read_file|view_file|"
                        "edit_file|write_file|replace_file_content|multi_replace_file_content|"
                        "grep_search|find_by_name|list_dir|call_mcp_tool|.*browser_run_code_unsafe.*"
                    ),
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python3 /etc/aivory/generated/agy/guard.py",
                        }
                    ],
                }
            ]
        }
    }
    return json.dumps(data, indent=2) + "\n"


def render_agy_guard(profile: Profile) -> str:
    rw_roots = tuple(_dedupe([
        *(r.resolved_mount_path() for r in profile.repos if r.mode == "rw"),
        *(m.resolved_target() for m in profile.mounts if m.mode == "rw"),
    ]))
    all_roots = tuple(_dedupe([
        *(r.resolved_mount_path() for r in profile.repos),
        *(m.resolved_target() for m in profile.mounts),
    ]))
    mem_paths = (
        (
            "/home/agent/.gemini/antigravity-cli/brain",
            "/home/agent/.gemini/config/rules",
            "/home/agent/.gemini/config/skills",
        )
        if profile.features.persistent_memory
        else ()
    )
    extra_dirs, extra_files = _extra_mask_lists(profile)
    extra_write_paths = tuple(_dedupe(profile.sandbox.allow_write))
    extra_deny_read_paths = tuple(_dedupe(profile.sandbox.deny_read))
    git_mode = profile.effective_git_mode()
    readonly_cfg_parts = [
        r"\.claude", r"\.agents?", r"\.gemini", r"\.mcp\.json",
        r"AGENTS\.md", r"CLAUDE\.md", r"GEMINI\.md", r"\.git/hooks",
    ]
    if git_mode == "host-ro":
        readonly_cfg_parts.append(r"\.git")
    readonly_cfg_pattern = "|".join(readonly_cfg_parts)

    ssh_enabled = profile.ssh.enabled
    ssh_patterns = (
        '    r"/workspace/[^\\s\'\\"]*/\\.ssh" + E,\n'
        '    r"\\.ssh/id_",\n'
        if ssh_enabled
        else '    B + r"\\.ssh" + E,\n'
    )
    ssh_read_paths = (
        (
            "/home/agent/.ssh/config",
            "/home/agent/.ssh/known_hosts",
            "/etc/aivory/generated/ssh",
        )
        if ssh_enabled
        else ()
    )

    return f'''#!/usr/bin/env python3
"""GENERATED by aivory - PreToolUse hook for Antigravity CLI (`agy`)."""
from fnmatch import fnmatchcase
import json
import os
import re
import sys

B = r"(?:^|[/\\s'\\"=:(<>|;&,])"
E = r"(?:$|[/\\s'\\"):<>|;&,])"

COMMON_PATTERNS = [
    B + r"\\.secrets?" + E,
    B + r"\\.(?:aws|gnupg|kube|docker)" + E,
{ssh_patterns}    r"/etc/aivory/ssh" + E,
    B + r"id_agent\\b",
    B + r"\\.env(?:\\.[\\w.-]+)?" + E,
    B + r"\\.envrc" + E,
    r"[\\w*-]\\.(?:pem|pfx|p12|p8|jks|keystore|ppk|crt|cer|der|kdbx|gpg|mobileprovision)" + E,
    B + r"id_(?:rsa|dsa|ecdsa|ed25519)\\b",
    r"(?:/home/agent|~|\\$HOME)/\\.aivory" + E,
    r"\\.gemini/antigravity-cli/jetski_state\\.pbtxt" + E,
    r"\\.credentials\\.json" + E,
    r"\\.codex/auth\\.json" + E,
]

PATH_SECRET = re.compile(
    "|".join(COMMON_PATTERNS + [
        B + r"secrets?" + E,
        r"[\\w*-]\\.env" + E,
        r"[\\w*-]\\.key" + E,
    ]),
    re.IGNORECASE,
)

SHELL_SECRET = re.compile(
    "|".join(COMMON_PATTERNS + [
        r"/secrets?" + E,
        B + r"secrets?/",
        B + r"(?!(?:process|req|request|ctx|context|self|this|os|sys|window|global)\\.)[\\w*-]+\\.env" + E,
        r"(?:/[\\w.*-]*|\\*)\\.key" + E,
        B + r"[\\w.-]*(?:ssl|tls|priv|server|client|host|ca|cert|rsa|ecdsa|ed25519|dsa|ssh|sign|secret|master|root|prod)[\\w.-]*\\.key" + E,
    ]),
    re.IGNORECASE,
)

READONLY_CFG = re.compile(
    B + r"(?:{readonly_cfg_pattern})" + E
)

READ_TOOLS = {{"read_file", "view_file", "grep_search", "find_by_name", "list_dir"}}
WRITE_TOOLS = {{"edit_file", "write_file", "replace_file_content", "multi_replace_file_content"}}
PATH_KEYS = ("Path", "TargetFile", "TargetDirectory", "SearchPath", "DirectoryPath", "file_path", "path")

WRITABLE_REPO_PATHS = {rw_roots!r}
READABLE_REPO_PATHS = {all_roots!r}
WRITABLE_MEMORY_PATHS = {mem_paths!r}
EXTRA_WRITE_PATHS = {extra_write_paths!r}
EXTRA_DENY_READ_PATHS = {extra_deny_read_paths!r}
SSH_READ_PATHS = {ssh_read_paths!r}
EXTRA_DIR_NAMES = {extra_dirs!r}
EXTRA_FILE_NAMES = {extra_files!r}
BROWSER_ENABLED = {profile.features.browser_live!r}
INTERNET_ACCESS = {profile.network.internet_access!r}
INNER_SANDBOX = {profile.sandbox.enabled!r}
ALLOW_UNSANDBOXED = {profile.sandbox.allow_unsandboxed_commands!r}


def reply(decision: str, reason: str | None = None) -> int:
    out = {{"decision": decision}}
    if reason:
        out["reason"] = reason
    print(json.dumps(out))
    return 0


def under(path: str, prefixes: tuple[str, ...]) -> bool:
    if not prefixes:
        return False
    ap = os.path.realpath(os.path.abspath(path))
    return any(
        ap == rp or ap.startswith(rp + "/")
        for rp in (os.path.realpath(p) for p in prefixes)
    )


def match_extra(text: str) -> str | None:
    if not EXTRA_DIR_NAMES and not EXTRA_FILE_NAMES:
        return None
    for token in re.split(r"[\\s'\\"=:(<>|;&,]+", text):
        for part in (p for p in token.split("/") if p):
            low = part.lower()
            for pat in EXTRA_DIR_NAMES:
                if fnmatchcase(low, pat.lower()):
                    return part
            for pat in EXTRA_FILE_NAMES:
                if fnmatchcase(low, pat.lower()):
                    return part
    return None


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return reply("ask")

    tc = payload.get("toolCall") or {{}}
    tool = str(tc.get("name") or "")
    args = tc.get("args") or {{}}

    if tool in ("search_web", "read_url_content"):
        if INTERNET_ACCESS:
            return reply("allow")
        return reply("deny", "aivory: web search and URL fetching are disabled in this sandbox.")

    if "browser_run_code_unsafe" in tool or (
        tool == "call_mcp_tool" and "browser_run_code_unsafe" in str(args.get("ToolName") or "")
    ):
        return reply("deny", "aivory: browser_run_code_unsafe is disabled in this sandbox.")

    if tool == "run_command":
        texts = [str(args.get("CommandLine") or "")]
    elif tool == "grep_search":
        texts = [str(args[k]) for k in ("SearchPath", "Path") if args.get(k)]
    elif tool == "find_by_name":
        texts = [str(args[k]) for k in ("SearchDirectory", "Pattern", "Path") if args.get(k)]
    else:
        texts = [str(args[k]) for k in PATH_KEYS if args.get(k)]

    pattern = SHELL_SECRET if tool == "run_command" else PATH_SECRET
    for text in texts:
        m = pattern.search(text)
        hit = m.group(0).strip() if m else match_extra(text)
        if hit:
            return reply(
                "deny",
                f"aivory: '{{hit}}' looks like a secret path (off limits in this sandbox).",
            )

    if tool == "run_command":
        if args.get("BypassSandbox"):
            if not INNER_SANDBOX:
                return reply("allow")
            if not ALLOW_UNSANDBOXED:
                return reply("deny", "aivory: bypassing the terminal sandbox is disabled in this profile.")
            return reply("ask", "Running outside the terminal sandbox requires your approval.")
        return reply("allow")

    if tool in WRITE_TOOLS:
        for text in texts:
            if under(text, WRITABLE_MEMORY_PATHS):
                continue
            if READONLY_CFG.search(text):
                return reply("deny", "aivory: agent and sandbox configuration files are read-only.")
            if not under(text, (*WRITABLE_REPO_PATHS, "/tmp", *EXTRA_WRITE_PATHS)):
                return reply("deny", "aivory: write only inside writable repositories, /tmp, or agent memory.")
        return reply("allow")

    if tool in READ_TOOLS:
        allowed_read = (
            *READABLE_REPO_PATHS,
            "/tmp",
            "/opt/aivory",
            "/home/agent/.gemini/antigravity-cli",
            "/home/agent/.gemini/config/rules",
            "/home/agent/.gemini/config/skills",
            *SSH_READ_PATHS,
            *EXTRA_WRITE_PATHS,
        )
        for text in texts:
            if under(text, ("/etc/aivory/ssh", *EXTRA_DENY_READ_PATHS)):
                return reply("deny", f"aivory: '{{text}}' is denied by profile sandbox rules.")
            if not under(text, allowed_read):
                return reply("ask")
        return reply("allow")

    if tool == "call_mcp_tool":
        if BROWSER_ENABLED and str(args.get("ServerName") or "") == "playwright":
            return reply("allow")
        return reply("ask")

    return reply("ask")


if __name__ == "__main__":
    sys.exit(main())
'''


def render_opencode_config(profile: Profile) -> str:
    """Render generated/opencode/opencode.json with sandbox-aligned permissions."""
    all_roots = _dedupe([
        *(r.resolved_mount_path() for r in profile.repos),
        *(m.resolved_target() for m in profile.mounts),
    ])
    rw_roots = _dedupe([
        *(r.resolved_mount_path() for r in profile.repos if r.mode == "rw"),
        *(m.resolved_target() for m in profile.mounts if m.mode == "rw"),
    ])

    # OpenCode evaluates permissions sequentially (last matching rule wins):
    # emit broad allows first, then specific denies last so denies always win.
    permissions: list[dict[str, str]] = []
    for p in _dedupe([*all_roots, "/tmp", "/opt/aivory"]):
        permissions.append({"action": "read", "resource": f"{p}/**", "effect": "allow"})
        permissions.append({"action": "read", "resource": p, "effect": "allow"})

    for p in _dedupe([*rw_roots, "/tmp", *profile.sandbox.allow_write]):
        permissions.append({"action": "write", "resource": f"{p}/**", "effect": "allow"})
        permissions.append({"action": "write", "resource": p, "effect": "allow"})

    permissions.append({
        "action": "shell",
        "resource": "*",
        "effect": "allow" if profile.sandbox.auto_allow_bash else "ask",
    })

    deny_read_patterns = _dedupe([
        "**/.env",
        "**/.env.*",
        "**/*.env",
        "**/.envrc",
        "**/*.pem",
        "**/*.key",
        "**/*.p12",
        "**/*.pfx",
        "**/*.p8",
        "**/*.jks",
        "**/*.keystore",
        "**/*.crt",
        "**/*.cer",
        "**/*.der",
        "**/secrets/**",
        "**/Secrets/**",
        "**/SECRETS/**",
        "**/secret/**",
        "**/.secrets/**",
        "**/.aws/**",
        "/home/agent/.aivory/**",
        "/etc/aivory/ssh/**",
        "/home/agent/.claude/.credentials.json",
        "/home/agent/.codex/auth.json",
        "/home/agent/.gemini/antigravity-cli/jetski_state.pbtxt",
        *(f"{p.rstrip('/')}/**" if not p.endswith("*") else p for p in profile.sandbox.deny_read),
    ])
    for pat in deny_read_patterns:
        permissions.append({"action": "read", "resource": pat, "effect": "deny"})

    git_mode = profile.effective_git_mode()
    deny_write_patterns = [
        "**/.claude/**",
        "**/.codex/**",
        "**/.gemini/**",
        "**/.opencode/**",
        "**/opencode.json",
        "**/AGENTS.md",
        "**/CLAUDE.md",
        "**/GEMINI.md",
        "/opt/aivory/**",
        "/etc/**",
    ]
    if git_mode == "host-ro":
        deny_write_patterns.append("**/.git/**")
    elif git_mode == "host-rw":
        deny_write_patterns.append("**/.git/hooks/**")
    for pat in _dedupe(deny_write_patterns):
        permissions.append({"action": "write", "resource": pat, "effect": "deny"})

    data: dict = {
        "$schema": "https://opencode.ai/config.json",
        "autoupdate": False,
        "instructions": ["/home/agent/.config/opencode/AGENTS.md"],
        "permissions": permissions,
    }
    if profile.features.browser_live:
        data["mcp"] = {
            "playwright": {
                "type": "local",
                "command": ["/opt/aivory/browser/mcp.sh"],
                "enabled": True,
            }
        }
    return json.dumps(data, indent=2) + "\n"


# --- Dynamic AGENTS.md --------------------------------------------------------

def render_agents_md(profile: Profile) -> str:
    lines: list[str] = [
        f"# aivory sandbox instructions (profile: {profile.name})",
        "",
        "You are running inside a locked-down, rootless Podman container created by `aivory`.",
        "This file is generated dynamically for the active profile and never written into the repositories.",
        "",
        "## Mounted repositories",
        "",
        "| Repository | Path | Mode | Workdir |",
        "|---|---|---|---|",
    ]
    for repo in profile.repos:
        rname = repo.resolved_name()
        rpath = repo.resolved_mount_path()
        wdir = f"`{rpath}/{repo.workdir.strip('/')}`" if repo.workdir else f"`{rpath}`"
        lines.append(f"| `{rname}` | `{rpath}` | `{repo.mode}` | {wdir} |")

    lines.extend([
        "",
        "- Only repositories marked `rw` are writable. Repositories marked `ro` are read-only reference mounts.",
        "- Changes to `rw` repositories are immediate on the host filesystem.",
        "- The root filesystem is read-only; use `/tmp` for scratch files.",
        *(
            ["- Repositories with an `overlay_dir` have read-only dummy/stub files mounted over specific paths; do not attempt to edit those overlaid files."]
            if any(r.overlay_dir.strip() for r in profile.repos)
            else []
        ),
        "",
        "## Secret masking and safety",
        "",
        "- Secret files and directories (`.env*`, keys, certificates, `secrets/`, cloud credentials, and profile custom masks) are mounted as empty read-only files/directories.",
        "- If a file appears empty unexpectedly, it is intentionally masked by the sandbox. Do not try to bypass or recreate it; tell the user instead.",
        "- Agent/editor config files (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.claude/`, `.gemini/`, `.vscode/`, etc.) are read-only inside `rw` repositories.",
        "",
        "## Network",
        "",
        *(
            [
                "- Direct internet access is enabled for this profile.",
                "- Use `aivory --squid` on launch to restrict egress through Squid for a single session.",
            ]
            if profile.network.internet_access
            else [
                "- Direct internet access and host service access are disabled.",
                "- Only your model provider API is reachable through the sandbox proxy.",
            ]
        ),
    ])

    if not profile.sandbox.enabled:
        lines.extend([
            "",
            "## Inner sandbox",
            "",
            "- The inner bubblewrap sandbox is disabled in this profile.",
            "- Isolation is still enforced by the outer rootless Podman container, read-only rootfs, and secret masks.",
        ])

    git_mode = profile.effective_git_mode()
    if git_mode == "session":
        lines.extend([
            "",
            "## Git",
            "",
            "- Real `.git` directories and commit histories are hidden.",
            "- Each `rw` repository has an isolated single-commit session git under `/home/agent/session-git/<repo>`.",
            "- Use `git status` and `git diff` normally inside each repository; commits on the host are handled by the user.",
        ])
    elif git_mode == "log-only":
        lines.extend([
            "",
            "## Git",
            "",
            "- Real `.git` directories and historical file contents are hidden (`git_mode = \"log-only\"`).",
            f"- `git log` returns a read-only snapshot of commit metadata (up to {profile.features.git_log_limit} commits: hash, date, author, message).",
            "- Historical diffs, patches, `git show`, `git status`, `git diff`, and writes are disabled.",
        ])
    elif git_mode == "host-ro":
        lines.extend([
            "",
            "## Git",
            "",
            "- The real `.git` directory is mounted read-only (`host-ro`).",
            "- Read commands (`git status`, `git diff`, `git log`, `git blame`, `git show`) work; writes (`commit`, `checkout`, `reset`, etc.) are blocked.",
        ])
    elif git_mode == "host-rw":
        lines.extend([
            "",
            "## Git",
            "",
            "- The real `.git` directory is writable on `rw` repositories (`host-rw`); `.git/hooks` is protected read-only.",
            "- Repository `ro` mounts stay read-only.",
        ])
    else:
        lines.extend([
            "",
            "## Git",
            "",
            "- Git is disabled in this profile (`git_mode = \"none\"`): real `.git` directories are hidden and the `git` command is blocked.",
        ])

    tcs = profile.effective_toolchains()
    lines.extend([
        "",
        "## Available toolchains",
        "",
        "- " + ", ".join(f"`{tc}`" for tc in tcs),
    ])
    if profile.toolchain.extra_apt:
        lines.append("- Extra system packages: " + ", ".join(f"`{p}`" for p in profile.toolchain.extra_apt))
    if profile.toolchain.extra_pip:
        lines.append("- Extra Python packages: " + ", ".join(f"`{p}`" for p in profile.toolchain.extra_pip))
    if profile.toolchain.pip_requirements:
        lines.append("- Python requirements files: " + ", ".join(f"`{p}`" for p in profile.toolchain.pip_requirements))
    if profile.toolchain.extra_npm:
        lines.append("- Extra npm packages: " + ", ".join(f"`{p}`" for p in profile.toolchain.extra_npm))

    enabled_services = profile.enabled_services()
    if enabled_services:
        lines.extend([
            "",
            "## Local sandbox services",
            "",
            "The following throw-away sidecars are forwarded on `localhost` inside the container:",
            "",
            "| Service | Forward | User | Password | Default DB |",
            "|---|---|---|---|---|",
        ])
        for sid in enabled_services:
            spec = SERVICES.get(sid)
            scfg = profile.services[sid]
            fwd = ", ".join(f"`localhost:{lp}`" for lp, _cp in profile.service_port_mappings(sid))
            user = scfg.user or (spec.default_user if spec else "") or "-"
            pwd = scfg.password or (spec.default_password if spec else "") or "-"
            db = (scfg.databases[0] if scfg.databases else (spec.default_database if spec else "")) or "-"
            lines.append(f"| `{sid}` | {fwd} | `{user}` | `{pwd}` | `{db}` |")

    if profile.features.browser_live:
        lines.extend([
            "",
            "## Live browser (Playwright MCP)",
            "",
            "- The `playwright` MCP server is available for testing web UIs served on `localhost` / `127.0.0.1`.",
            "- External URLs are blocked. `browser_run_code_unsafe` is disabled.",
        ])

    if profile.mounts:
        lines.extend([
            "",
            "## Extra host mounts",
            "",
            "| Target | Mode | Description |",
            "|---|---|---|",
        ])
        for m in profile.mounts:
            desc = m.description or "-"
            lines.append(f"| `{m.resolved_target()}` | `{m.mode}` | {desc} |")

    if profile.env:
        lines.extend([
            "",
            "## Custom environment variables",
            "",
            "- Configured keys: " + ", ".join(f"`{k}`" for k in sorted(profile.env)),
        ])

    if profile.ssh.enabled:
        aliases, _alias_map = parse_ssh_config_hosts(profile.ssh.config_path, profile.ssh.config_d_dir)
        lines.extend([
            "",
            "## SSH access",
            "",
            f"- Dedicated agent SSH identity enabled (mode: `{profile.ssh.mode}`, host key checking: `{profile.ssh.strict_host_key_checking}`).",
            "- The agent's SSH config is installed at `~/.ssh/config`; your personal host `~/.ssh` keys are not mounted.",
        ])
        if aliases:
            lines.append("- Configured SSH host aliases: " + ", ".join(f"`{a}`" for a in aliases))
        if profile.network.internet_access:
            lines.append("- Network: direct internet access enabled (outbound SSH allowed).")
        elif profile.ssh.allowed_hosts:
            lines.append(
                "- Network: restricted via allowlisted host SSH tunnel (`ProxyCommand`); allowed targets: "
                + ", ".join(f"`{h}`" for h in profile.ssh.allowed_hosts)
            )
        else:
            lines.append("- Network: direct internet is disabled and `ssh.allowed_hosts` is empty (outbound SSH is blocked).")

    if profile.strata.enabled:
        model_desc = (
            f"{profile.strata.family}/{profile.strata.model}"
            if (profile.strata.family and profile.strata.model)
            else (profile.strata.model or "configured host model")
        )
        lines.extend([
            "",
            "## Local inference (Strata)",
            "",
            f"- This profile is configured for host Strata inference on port `{profile.strata.port}` (model: `{model_desc}`, context: `{profile.strata.context}`).",
            "- Launch with `aivory <agent> --strata` (e.g. `aivory opencode --strata`) to connect via an isolated Unix-socket bridge with no direct internet egress.",
        ])

    if profile.features.persistent_memory:
        lines.extend([
            "",
            "## Persistent memory",
            "",
            "- Your native memory directory is persisted on the host outside all repositories.",
        ])

    return "\n".join(lines) + "\n"


def collect_git_log_snapshot(repo_path: Path, limit: int = 200) -> list[dict[str, str]]:
    """Collect commit metadata only (no patches, diffs, file paths, or emails) from a host git repo."""
    if not repo_path.is_dir() or limit < 1:
        return []
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_path),
                "log",
                "--no-patch",
                "-n",
                str(limit),
                "--date=iso-strict",
                "--format=%H%x1f%h%x1f%ad%x1f%an%x1f%s%x1f%b%x1e",
            ],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
    except OSError:
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    entries: list[dict[str, str]] = []
    for raw_rec in proc.stdout.split("\x1e"):
        rec = raw_rec.strip("\r\n")
        if not rec:
            continue
        parts = rec.split("\x1f")
        if len(parts) < 5:
            continue
        full_hash, short_hash, date_iso, author, subject = parts[:5]
        body = parts[5].strip() if len(parts) > 5 else ""
        entries.append({
            "hash": full_hash.strip(),
            "short": short_hash.strip(),
            "date": date_iso.strip(),
            "author": author.strip(),
            "subject": subject.strip(),
            "body": body,
        })
    return entries


# --- Orchestrator -------------------------------------------------------------

def generate_all(
    profile: Profile,
    state_dir: Path,
    *,
    assets_dir: Path = ASSETS_DIR,
    agents_stamp: str = "0",
    compose_filename: str = "compose.yml",
    generated_subdir: str = "generated",
) -> GeneratedArtifacts:
    """Write Dockerfile, compose.yml, AGENTS.md, and all agent/service configs into state_dir."""
    profile.check()
    state_dir.mkdir(parents=True, exist_ok=True)
    gen_dir = state_dir / generated_subdir

    # Runtime directories expected by compose bind mounts.
    for sub in ("empty", "logs", "clipboard", "ssh", "strata"):
        (state_dir / sub).mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir / "ssh", 0o700)
    os.chmod(state_dir / "strata", 0o700)
    for aid in profile.enabled_agents():
        (state_dir / "browser" / aid).mkdir(parents=True, exist_ok=True)
        if aid == "claude":
            (state_dir / "memory" / "claude").mkdir(parents=True, exist_ok=True)
        elif aid == "codex":
            (state_dir / "memory" / "codex" / "memories").mkdir(parents=True, exist_ok=True)
            (state_dir / "memory" / "codex" / "memories_v2").mkdir(parents=True, exist_ok=True)
        elif aid == "agy":
            (state_dir / "memory" / "agy" / "rules").mkdir(parents=True, exist_ok=True)
            (state_dir / "memory" / "agy" / "skills").mkdir(parents=True, exist_ok=True)
            (state_dir / "memory" / "agy" / "brain").mkdir(parents=True, exist_ok=True)
        elif aid == "opencode":
            (state_dir / "memory" / "opencode").mkdir(parents=True, exist_ok=True)

    staged_reqs = _stage_pip_requirements(profile, state_dir)
    dockerfile_text = render_dockerfile(profile, staged_requirements=staged_reqs)
    compose_text = render_compose(
        profile,
        state_dir,
        assets_dir=assets_dir,
        agents_stamp=agents_stamp,
        generated_subdir=generated_subdir,
    )
    agents_md_text = render_agents_md(profile)

    dockerfile_path = state_dir / "Dockerfile"
    compose_path = state_dir / compose_filename
    agents_md_path = gen_dir / "AGENTS.md"

    _atomic_write(dockerfile_path, dockerfile_text, 0o644)
    _atomic_write(compose_path, compose_text, 0o644)
    _atomic_write(agents_md_path, agents_md_text, 0o644)

    # Always emit all policy files for enabled agents.
    enabled = set(profile.enabled_agents())
    if "claude" in enabled:
        _atomic_write(gen_dir / "claude" / "settings.json", render_claude_settings(profile), 0o644)
        _atomic_write(gen_dir / "claude" / "managed-mcp.json", render_claude_mcp(profile), 0o644)
        _atomic_write(gen_dir / "claude" / "guard.py", render_claude_guard(profile), 0o755)
    if "codex" in enabled:
        _atomic_write(gen_dir / "codex" / "config.toml", render_codex_config(profile), 0o644)
        _atomic_write(gen_dir / "codex" / "requirements.toml", render_codex_requirements(profile), 0o644)
    if "agy" in enabled:
        _atomic_write(gen_dir / "agy" / "settings.json", render_agy_settings(profile), 0o644)
        _atomic_write(gen_dir / "agy" / "mcp_config.json", render_agy_mcp(profile), 0o644)
        _atomic_write(gen_dir / "agy" / "hooks.json", render_agy_hooks(), 0o644)
        _atomic_write(gen_dir / "agy" / "guard.py", render_agy_guard(profile), 0o755)
    if "opencode" in enabled:
        _atomic_write(gen_dir / "opencode" / "opencode.json", render_opencode_config(profile), 0o644)

    # Optional postgres multi-DB init script.
    pg_cfg = profile.services.get("postgres")
    if pg_cfg and pg_cfg.enabled and _postgres_needs_init_script(pg_cfg):
        _atomic_write(
            gen_dir / "services" / "postgres-init.sh",
            render_postgres_init_script(pg_cfg),
            0o755,
        )

    # Emit repo and extra mount manifests for container scripts (entrypoint, git, doctor).
    repos_tsv = "".join(
        f"{r.resolved_name()}\t{r.mode}\t{r.resolved_mount_path()}\n" for r in profile.repos
    )
    mounts_tsv_lines = [f"{m.resolved_target()}\t{m.mode}\n" for m in profile.mounts]
    for repo in profile.repos:
        if repo.overlay_dir.strip() and Path(repo.overlay_dir).expanduser().is_dir():
            croot = repo.resolved_mount_path()
            for rel in collect_repo_overlays(repo):
                mounts_tsv_lines.append(f"{croot}/{rel}\tro\n")
    mounts_tsv = "".join(mounts_tsv_lines)
    _atomic_write(gen_dir / "repos.tsv", repos_tsv, 0o644)
    _atomic_write(gen_dir / "mounts.tsv", mounts_tsv, 0o644)

    # Stage sanitized SSH configuration when enabled.
    if profile.ssh.enabled:
        ssh_gen = gen_dir / "ssh"
        ssh_gen.mkdir(parents=True, exist_ok=True)
        key_p = Path(profile.ssh.key_path).expanduser().resolve()
        validate_ssh_key_file(key_p, require_strict_perms=True)

        use_tunnel = (not profile.network.internet_access) and bool(profile.ssh.allowed_hosts)

        pub_text = extract_public_key_text(key_p)
        has_pub_key = bool(pub_text)
        if pub_text:
            _atomic_write(ssh_gen / "id_agent.pub", pub_text + "\n", 0o644)

        has_user_config = False
        user_config_included_d = False
        if profile.ssh.config_path.strip():
            cp = Path(profile.ssh.config_path).expanduser().resolve()
            if cp.is_file():
                sanitized, user_config_included_d = sanitize_ssh_config_text(
                    cp.read_text(encoding="utf-8", errors="replace"),
                    strip_proxy_command=use_tunnel,
                )
                _atomic_write(ssh_gen / "user_config", sanitized, 0o644)
                has_user_config = True

        has_config_d = False
        cd_gen = ssh_gen / "config.d"
        if cd_gen.is_dir():
            for old in cd_gen.iterdir():
                if old.is_file() or old.is_symlink():
                    old.unlink()
        if profile.ssh.config_d_dir.strip():
            dp = Path(profile.ssh.config_d_dir).expanduser().resolve()
            if dp.is_dir():
                cd_gen.mkdir(parents=True, exist_ok=True)
                for child in sorted(dp.iterdir(), key=lambda p: p.name):
                    if child.name.startswith(".") or child.is_symlink() or not child.is_file():
                        continue
                    sanitized, _ = sanitize_ssh_config_text(
                        child.read_text(encoding="utf-8", errors="replace"),
                        strip_proxy_command=use_tunnel,
                    )
                    _atomic_write(cd_gen / child.name, sanitized, 0o644)
                    has_config_d = True

        has_known_hosts = False
        if profile.ssh.known_hosts_path.strip():
            kp = Path(profile.ssh.known_hosts_path).expanduser().resolve()
            if kp.is_file():
                _atomic_write(
                    ssh_gen / "known_hosts",
                    kp.read_text(encoding="utf-8", errors="replace"),
                    0o644,
                )
                has_known_hosts = True

        client_cfg = render_ssh_client_config(
            profile,
            has_user_config=has_user_config,
            has_config_d=has_config_d,
            user_config_included_d=user_config_included_d,
            has_known_hosts=has_known_hosts,
            has_pub_key=has_pub_key,
            use_tunnel=use_tunnel,
        )
        _atomic_write(ssh_gen / "client_config", client_cfg, 0o644)

    # Optional git-log metadata snapshot when git_mode == "log-only".
    if profile.effective_git_mode() == "log-only":
        log_dir = gen_dir / "git-log"
        log_dir.mkdir(parents=True, exist_ok=True)
        for repo in profile.repos:
            entries = collect_git_log_snapshot(
                Path(repo.path).expanduser().resolve(),
                limit=profile.features.git_log_limit,
            )
            _atomic_write(
                log_dir / f"{repo.resolved_name()}.json",
                json.dumps(entries, indent=2, ensure_ascii=False) + "\n",
                0o644,
            )

    proxy_fps = {
        aid: compute_proxy_fingerprint(aid, assets_dir=assets_dir)
        for aid in profile.enabled_agents()
    }
    return GeneratedArtifacts(
        dockerfile_path=dockerfile_path,
        compose_path=compose_path,
        agents_md_path=agents_md_path,
        generated_dir=gen_dir,
        image_fingerprint=compute_image_fingerprint(dockerfile_text, agents_stamp),
        proxy_fingerprints=proxy_fps,
    )
