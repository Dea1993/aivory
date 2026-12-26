"""Declarative catalog of agents, toolchains, sidecar services, features, and mask presets."""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_PROXY_IMAGE = "docker.io/ubuntu/squid:latest"
STRATA_SUPPORTED_AGENTS = frozenset({"opencode", "claude", "codex"})


@dataclass(frozen=True)
class AgentSpec:
    id: str
    label: str
    description: str
    default_version: str
    default_model: str
    allowlist_file: str
    home_volume: str
    requires_toolchains: tuple[str, ...] = ()


@dataclass(frozen=True)
class ToolchainSpec:
    id: str
    label: str
    description: str
    category: str  # "runtime" | "browser" | "tools"
    default_version: str = ""
    versionable: bool = False
    apt_packages: tuple[str, ...] = ()
    requires_toolchains: tuple[str, ...] = ()


@dataclass(frozen=True)
class ServiceSpec:
    id: str
    label: str
    description: str
    default_image: str
    ports: tuple[int, ...]
    default_user: str = ""
    default_password: str = ""
    default_database: str = ""
    volume_target: str = ""
    supports_init_dir: bool = False
    ready_cmd: tuple[str, ...] = ()
    cli_cmd: tuple[str, ...] = ()
    suggested_toolchains: tuple[str, ...] = ()
    read_only: bool = False
    command: tuple[str, ...] = ()
    config_hints: tuple[str, ...] = ()


@dataclass(frozen=True)
class FeatureSpec:
    id: str
    label: str
    description: str
    default_enabled: bool = True
    requires_toolchains: tuple[str, ...] = ()
    relevant_services: tuple[str, ...] = ()


@dataclass(frozen=True)
class MaskPreset:
    dir_names: tuple[str, ...]
    file_names: tuple[str, ...]
    readonly_paths: tuple[str, ...]


AGENTS: dict[str, AgentSpec] = {
    "claude": AgentSpec(
        id="claude",
        label="Claude Code",
        description="Anthropic Claude Code CLI",
        default_version="latest",
        default_model="opus",
        allowlist_file="allowlist.claude.txt",
        home_volume="home_claude",
        requires_toolchains=("node",),
    ),
    "codex": AgentSpec(
        id="codex",
        label="Codex",
        description="OpenAI Codex CLI",
        default_version="latest",
        default_model="",
        allowlist_file="allowlist.codex.txt",
        home_volume="home_codex",
        requires_toolchains=("node",),
    ),
    "agy": AgentSpec(
        id="agy",
        label="Antigravity CLI",
        description="Google Antigravity CLI (agy)",
        default_version="latest",
        default_model="",
        allowlist_file="allowlist.agy.txt",
        home_volume="home_agy",
        requires_toolchains=(),
    ),
    "opencode": AgentSpec(
        id="opencode",
        label="OpenCode",
        description="OpenCode CLI coding agent (local Strata & cloud models)",
        default_version="latest",
        default_model="",
        allowlist_file="allowlist.opencode.txt",
        home_volume="home_opencode",
        requires_toolchains=("node",),
    ),
}


TOOLCHAINS: dict[str, ToolchainSpec] = {
    "python": ToolchainSpec(
        id="python",
        label="Python",
        description="Python runtime with venv, pip, pytest, and ruff/flake8",
        category="runtime",
        default_version="3.13",
        versionable=True,
    ),
    "node": ToolchainSpec(
        id="node",
        label="Node.js",
        description="Node.js runtime with npm and npx",
        category="runtime",
        default_version="22",
        versionable=True,
    ),
    "go": ToolchainSpec(
        id="go",
        label="Go",
        description="Go compiler and toolchain",
        category="runtime",
        default_version="1.24",
        versionable=True,
    ),
    "rust": ToolchainSpec(
        id="rust",
        label="Rust",
        description="Rust toolchain via rustup (cargo, rustc)",
        category="runtime",
        default_version="stable",
        versionable=True,
    ),
    "php": ToolchainSpec(
        id="php",
        label="PHP",
        description="PHP CLI with common extensions and Composer",
        category="runtime",
        apt_packages=("php-cli", "php-xml", "php-mbstring", "php-curl", "composer"),
    ),
    "java": ToolchainSpec(
        id="java",
        label="Java",
        description="Headless JDK and Maven",
        category="runtime",
        apt_packages=("default-jdk-headless", "maven"),
    ),
    "playwright": ToolchainSpec(
        id="playwright",
        label="Playwright Browser",
        description="Playwright MCP, Chromium, Xvnc and noVNC for live UI testing",
        category="browser",
        default_version="0.0.84",
        versionable=True,
        requires_toolchains=("node",),
    ),
    "pg-client": ToolchainSpec(
        id="pg-client",
        label="PostgreSQL Client",
        description="psql, pg_dump, pg_isready CLI tools",
        category="tools",
        apt_packages=("postgresql-client",),
    ),
    "mariadb-client": ToolchainSpec(
        id="mariadb-client",
        label="MariaDB / MySQL Client",
        description="mariadb / mysql CLI client tools",
        category="tools",
        apt_packages=("mariadb-client",),
    ),
    "redis-tools": ToolchainSpec(
        id="redis-tools",
        label="Redis / Valkey Client",
        description="redis-cli client tools",
        category="tools",
        apt_packages=("redis-tools",),
    ),
    "build-essential": ToolchainSpec(
        id="build-essential",
        label="Build Essential",
        description="C/C++ compiler toolchain and pkg-config",
        category="tools",
        apt_packages=("build-essential", "pkg-config"),
    ),
}


SERVICES: dict[str, ServiceSpec] = {
    "postgres": ServiceSpec(
        id="postgres",
        label="PostgreSQL",
        description="PostgreSQL relational database",
        default_image="docker.io/library/postgres:18",
        ports=(5432,),
        default_user="sandbox",
        default_password="sandbox",
        default_database="app",
        volume_target="/var/lib/postgresql",
        supports_init_dir=True,
        ready_cmd=("pg_isready", "-q"),
        cli_cmd=("psql",),
        suggested_toolchains=("pg-client",),
        config_hints=("/etc/postgresql/postgresql.conf",),
    ),
    "pgbouncer": ServiceSpec(
        id="pgbouncer",
        label="PgBouncer",
        description="PostgreSQL connection pooler (connects to postgres sidecar on net_svc)",
        default_image="docker.io/edoburu/pgbouncer:latest",
        ports=(6432,),
        default_user="sandbox",
        default_password="sandbox",
        default_database="app",
        suggested_toolchains=("pg-client",),
        config_hints=("/etc/pgbouncer/pgbouncer.ini", "/etc/pgbouncer/userlist.txt"),
    ),
    "mariadb": ServiceSpec(
        id="mariadb",
        label="MariaDB",
        description="MariaDB relational database",
        default_image="docker.io/library/mariadb:11",
        ports=(3306,),
        default_user="sandbox",
        default_password="sandbox",
        default_database="app",
        volume_target="/var/lib/mysql",
        supports_init_dir=True,
        ready_cmd=("healthcheck.sh", "--connect", "--innodb_initialized"),
        cli_cmd=("mariadb",),
        suggested_toolchains=("mariadb-client",),
        config_hints=("/etc/mysql/conf.d/custom.cnf",),
    ),
    "mysql": ServiceSpec(
        id="mysql",
        label="MySQL",
        description="MySQL relational database",
        default_image="docker.io/library/mysql:8.4",
        ports=(3306,),
        default_user="sandbox",
        default_password="sandbox",
        default_database="app",
        volume_target="/var/lib/mysql",
        supports_init_dir=True,
        ready_cmd=("mysqladmin", "ping", "-h", "127.0.0.1"),
        cli_cmd=("mysql",),
        suggested_toolchains=("mariadb-client",),
        config_hints=("/etc/mysql/conf.d/custom.cnf",),
    ),
    "redis": ServiceSpec(
        id="redis",
        label="Redis",
        description="Redis in-memory key-value store",
        default_image="docker.io/library/redis:7",
        ports=(6379,),
        read_only=True,
        command=("redis-server", "--save", "", "--appendonly", "no"),
        ready_cmd=("redis-cli", "ping"),
        cli_cmd=("redis-cli",),
        suggested_toolchains=("redis-tools",),
        config_hints=("/usr/local/etc/redis/redis.conf",),
    ),
    "valkey": ServiceSpec(
        id="valkey",
        label="Valkey",
        description="Valkey in-memory key-value store (Redis compatible)",
        default_image="docker.io/valkey/valkey:8",
        ports=(6379,),
        read_only=True,
        command=("valkey-server", "--save", "", "--appendonly", "no"),
        ready_cmd=("valkey-cli", "ping"),
        cli_cmd=("valkey-cli",),
        suggested_toolchains=("redis-tools",),
        config_hints=("/usr/local/etc/valkey/valkey.conf",),
    ),
    "rabbitmq": ServiceSpec(
        id="rabbitmq",
        label="RabbitMQ",
        description="RabbitMQ AMQP message broker",
        default_image="docker.io/library/rabbitmq:4",
        ports=(5672,),
        default_user="guest",
        default_password="guest",
        ready_cmd=("rabbitmq-diagnostics", "-q", "ping"),
        config_hints=("/etc/rabbitmq/rabbitmq.conf", "/etc/rabbitmq/definitions.json"),
    ),
    "mongodb": ServiceSpec(
        id="mongodb",
        label="MongoDB",
        description="MongoDB document database",
        default_image="docker.io/library/mongo:8",
        ports=(27017,),
        default_user="sandbox",
        default_password="sandbox",
        default_database="app",
        volume_target="/data/db",
        ready_cmd=("mongosh", "--quiet", "--eval", "db.adminCommand('ping').ok"),
        cli_cmd=("mongosh",),
        config_hints=("/etc/mongod.conf",),
    ),
    "mailpit": ServiceSpec(
        id="mailpit",
        label="Mailpit",
        description="Local SMTP sink and web UI for email testing",
        default_image="docker.io/axllent/mailpit:latest",
        ports=(1025, 8025),
    ),
    "minio": ServiceSpec(
        id="minio",
        label="MinIO",
        description="S3-compatible local object storage",
        default_image="docker.io/minio/minio:latest",
        ports=(9000, 9001),
        default_user="minioadmin",
        default_password="minioadmin",
        volume_target="/data",
        command=("server", "/data", "--console-address", ":9001"),
    ),
}


FEATURES: dict[str, FeatureSpec] = {
    "persistent_memory": FeatureSpec(
        id="persistent_memory",
        label="Persistent Memory",
        description="Per-agent persistent memory stored outside repositories",
        default_enabled=True,
    ),
    "clipboard_images": FeatureSpec(
        id="clipboard_images",
        label="Clipboard Image Bridge",
        description="Image-only Ctrl+V bridge from host to container",
        default_enabled=True,
    ),
    "browser_live": FeatureSpec(
        id="browser_live",
        label="Live Browser (noVNC)",
        description="Visible Chromium via Playwright MCP and noVNC viewer",
        default_enabled=False,
        requires_toolchains=("playwright",),
    ),
    "db_cli": FeatureSpec(
        id="db_cli",
        label="Database & Cache CLI",
        description="Expose interactive CLI shortcuts for enabled database/cache sidecars",
        default_enabled=True,
        relevant_services=("postgres", "mariadb", "mysql", "redis", "valkey", "mongodb"),
    ),
    "service_logs": FeatureSpec(
        id="service_logs",
        label="Service Logs Capture",
        description="Capture command/service logs to STATE_DIR for `aivory logs`",
        default_enabled=True,
    ),
}


DEFAULT_MASK_PRESET = MaskPreset(
    dir_names=(
        ".git",
        "secrets",
        "secret",
        ".secrets",
        ".secret",
        ".aws",
        ".ssh",
        ".gnupg",
        ".kube",
        ".docker",
        ".codex",
    ),
    file_names=(
        "*.pem",
        "*.key",
        "*.p12",
        "*.pfx",
        "*.p8",
        "*.jks",
        "*.keystore",
        "*.pepk",
        "*.ppk",
        "*.crt",
        "*.cer",
        "*.der",
        "*.csr",
        "*.gpg",
        "*.kdbx",
        "*.mobileprovision",
        "id_rsa*",
        "id_dsa*",
        "id_ecdsa*",
        "id_ed25519*",
        ".env",
        ".env.*",
        "*.env",
        ".envrc",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".pgpass",
        ".htpasswd",
        "*client_secret*.json",
        "credentials*.json",
        "*service-account*.json",
        "*service_account*.json",
        "google-services.json",
        "GoogleService-Info.plist",
        "*.sql.gz",
        "*.sql.bz2",
        "*.sql.xz",
        "*.dump",
    ),
    readonly_paths=(
        ".claude",
        ".agents",
        ".agent",
        ".gemini",
        ".opencode",
        ".cursor",
        ".vscode",
        ".idea",
        ".githooks",
        ".husky",
        "AGENTS.md",
        "CLAUDE.md",
        "GEMINI.md",
        "opencode.json",
        ".mcp.json",
        ".cursorrules",
        ".pre-commit-config.yaml",
    ),
)


COMMON_EXCLUDED_COMMANDS: tuple[tuple[str, str], ...] = (
    ("git *", "Git commands via the isolated session-git wrapper"),
    ("uv *", "Python uv package and project manager"),
    ("pip *", "Python pip package installer"),
    ("poetry *", "Python Poetry dependency manager"),
    ("pnpm *", "Node.js pnpm package manager"),
    ("yarn *", "Node.js Yarn package manager"),
    ("bun *", "Bun JavaScript runtime and package manager"),
    ("docker *", "Docker CLI"),
    ("podman *", "Podman CLI"),
    ("curl *", "HTTP requests with curl"),
    ("wget *", "HTTP downloads with wget"),
    ("ssh *", "SSH client"),
    ("gh *", "GitHub CLI"),
    ("terraform *", "Terraform CLI"),
    ("kubectl *", "Kubernetes CLI"),
    ("ansible *", "Ansible CLI"),
)
