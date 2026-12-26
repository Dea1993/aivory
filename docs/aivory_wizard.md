# aivory Wizard Guide (`aivory init` / `aivory config`)

`aivory` uses a full-screen Textual TUI wizard to create and edit sandbox profiles stored at `~/.config/aivory/profiles/<name>.toml`.

## Launching, Navigation & Drafts

```bash
aivory init [name]          # Create a new profile (resumes saved draft if present)
aivory init [name] --fresh  # Discard any saved draft and start from defaults
aivory config [name]        # Edit an existing profile (resumes edit draft if present)
aivory config [name] --fresh
```

- When you run `aivory init` from inside a Git repository, that repository is pre-added as the initial `rw` mount.
- Every change is automatically saved as a JSON draft under `~/.config/aivory/drafts/`.
- **Shortcuts**:
  - `Ctrl+S` — Validate and save the profile (jumps to **10. Summary** if there are validation errors).
  - `Ctrl+Q` / `Esc` — Save draft and quit so you can resume later.
  - Bottom bar buttons: **← Back**, **Next →**, **Save profile**, **Reset to defaults**, **Quit (save draft)**.

---

## Tab-by-Tab Reference

### 1. Profile & Repos

![Profile & Repos](screenshots/wizard-repos.svg)

- **Profile name**: identifier for the profile (`^[a-z0-9][a-z0-9_-]{0,31}$`). Profiles are saved as `~/.config/aivory/profiles/<name>.toml` and runtime artifacts go to `~/.local/state/aivory/<name>/`.
- **Mounted repositories**: one or more host folders mounted under `/workspace/<name>`:
  - `rw` — writable; changes apply immediately to the host filesystem and get an isolated `session-git` baseline (if enabled).
  - `ro` — read-only reference mount.
  - **Toggle rw/ro** / **Remove selected** act on the highlighted table row.
- **Add repository**:
  - **Host path**: path on your machine (supports `~`).
  - **Optional name**: mount name under `/workspace/` (defaults to the directory basename).
  - **Mode**: `rw` or `ro`.
  - **Optional workdir**: relative subfolder inside the repo to start in (no leading `/` and no `..`). Leave empty to start at the repo root (or `/workspace` in multi-repo profiles when launched outside any mounted repo). See [`aivory.md`](aivory.md#workdir-resolution) for exact resolution rules.
  - **Optional mount target** (`mount_path`): custom absolute container path (defaults to `/workspace/<name>`). Useful when your Git repo lives in a subfolder (e.g., `~/wubook/src` mounted at `/workspace/wubook/src`) and sibling files outside the repo are mounted alongside it via **Tab 2. Mounts & Env**.
  - **Optional `overlay_dir`**: host directory containing read-only dummy/stub files (e.g., `~/.config/aivory/configs/<name>/overlay/`) that mirror paths inside the repository. Every regular file in `overlay_dir` is bind-mounted read-only over the matching file in the container while leaving the host repository untouched, automatically masking matching host `.pyc` files and suppressing private-key scanner warnings for the overlaid files.

### 2. Mounts & Env

Use this tab to pass indispensable host files or directories that live **outside** your Git repositories (or to overlay sandbox/dev substitutes inside a path) while keeping decryption passwords and unrelated host files completely out of the container.

- **Extra host mounts (`[[mounts]]`)**:
  - **Host path (`source`)**: any file or directory on your machine (supports `~`).
  - **Container target (`target`)**: absolute path inside the container (e.g., `/workspace/wubook/config`, `/etc/myapp/sandbox.ini`). Protected sandbox paths (`/opt/aivory`, `/etc/aivory`, `/home/agent/.aivory`, etc.) are rejected.
  - **Mode**: `ro` (read-only, default) or `rw` (writable).
  - **Masks (`apply_masks`)**:
    - `auto` (default): applies secret masking when `source` is a directory, and does not mask when `source` is a single file (so you can intentionally mount a specific dev/mock config file).
    - `on` / `off`: force masking on or off for directory mounts.
  - **Description**: optional note shown to the agent in `AGENTS.md`.
  - **Example (repo in `<project>/src`, secrets password outside container)**:
    1. In Tab 1, mount `~/wubook/src` at `/workspace/wubook/src` (`rw`).
    2. In Tab 2, mount `~/wubook/etc` at `/workspace/wubook/etc` (`ro`, Masks `auto` — masks any `.env`/`.key` inside `etc/`), and optionally overlay a dev config file `~/wubook/sandbox/secrets.dev.ini` at `/workspace/wubook/etc/secrets.ini` (`ro`, Masks `off`).
    3. Keep the decryption password file (e.g., `~/wubook/.vault-pass`) **unmounted** so it never enters the container.
- **Custom environment variables (`[env]`)**:
  - Non-secret key/value pairs injected into the container (e.g., `APP_CONFIG=/workspace/wubook/etc/sandbox.ini`).
  - Protected runtime keys (`HOME`, `PATH`, `HTTP_PROXY`, `SSH_AUTH_SOCK`, `AIVORY_*`, API keys) cannot be overridden. **Never** store real secrets or passwords in `[env]`.

### 3. Agents

- **AI agents to install**: choose one or more of **Claude Code** (`claude`), **Codex** (`codex`), **Antigravity CLI** (`agy`), and **OpenCode** (`opencode`). Only selected agents are installed into the container image so builds stay small.
- **Default agent**: agent started when running bare `aivory` without specifying `claude`, `codex`, `agy`, or `opencode`.
- **Models (optional)**: initial default model for each agent (leave empty to use the CLI's own default). If you later switch models interactively inside an agent (e.g., `/model`), `aivory` remembers that choice across restarts until you explicitly change the model here via `aivory config`.
- **Local inference — Strata (AMD)**:
  - **Enable Strata local inference**: marks `[strata].enabled = true` in the profile (you can still pass `--strata` on any launch of `opencode`, `claude`, or `codex`).
  - **Auto-start Strata host server**: automatically starts Strata on the host when launching `aivory <agent> --strata` if `127.0.0.1:<port>` is not yet reachable.
  - **Port / Family / Model / Context**: defaults to port `8080` and context `32k` (e.g. family `qwen4-35b-a3b`, model `Balanced`, context `128k`). Use `aivory strata setup`, `aivory strata models --context 128k`, `aivory strata presets` / `use --preset`, and `aivory strata monitor [--web]` on the host to inspect AMD GPU readiness, select a model or Strata preset matching your VRAM/GTT and RAM, and monitor live usage.

### 4. Toolchain

- **Toolchain presets**: select runtimes (`python`, `node`, `go`, `rust`, `php`, `java`), browser stack (`playwright`), or CLI tools (`pg-client`, `mariadb-client`, `redis-tools`, `build-essential`).
  - Required implicit dependencies are added automatically (e.g., `node` is included whenever `claude`, `codex`, `opencode`, or `playwright` is enabled).
- **Toolchain versions (optional)**: override versions for versionable toolchains (`python`, `node`, `go`, `rust`, `playwright`).
- **Extra packages** (space- or comma-separated):
  - `extra_apt` — Debian packages installed via `apt-get`.
  - `extra_pip` — Python packages installed into `/opt/venv`.
  - `extra_npm` — Global npm packages installed via `npm install -g` (when Node.js is present).
  - `pip_requirements` — host paths to one or more `requirements.txt` files installed into `/opt/venv` during `aivory build` (changes trigger an automatic image rebuild).
  - `pip_extra_args` — optional flags passed to `pip install` for `pip_requirements` (e.g., `--no-binary lxml,xmlsec`).

### 5. Services

![Services](screenshots/wizard-services.svg)

- **Isolated sidecar services**: optional throw-away containers (`postgres`, `pgbouncer`, `mariadb`, `mysql`, `redis`, `valkey`, `rabbitmq`, `mongodb`, `mailpit`, `minio`) running on an internal Podman network and forwarded to `localhost` inside the agent container.
  - Default port conflicts (for example enabling both `mariadb` and `mysql` on port `3306`) are flagged immediately and can be resolved in TOML with `local_port`.
- **Auto-select recommended DB clients**: enables the matching client toolchain (`pg-client`, `mariadb-client`, `redis-tools`) for the selected sidecars.
- **Optional SQL init (`init_dir`)**: supported for `postgres`, `mariadb`, and `mysql`. Point to a single `.sql` file or a directory of `.sql`/`.sql.gz` files (use anonymized schema/seed data only) loaded when the database volume is first created.
- **Sidecar config mounts**: mount host config files directly into any sidecar container (e.g., `rabbitmq` → `/etc/rabbitmq/rabbitmq.conf` or `/etc/rabbitmq/definitions.json`; `pgbouncer` → `/etc/pgbouncer/pgbouncer.ini` or `/etc/pgbouncer/userlist.txt`).
- **Custom sidecar services**: add any extra container image (e.g., `memcached`) with its exposed port(s) on the internal `net_svc` network; `aivory` forwards those ports to `localhost` inside the agent container.

### 6. Features & Resources

- **Git mode inside container** (`features.git_mode`):
  - **`session` (default)**: real `.git` stays masked empty; each `rw` repo gets an isolated single-commit baseline `session-git` with no remotes.
  - **`log-only`**: real `.git` stays masked empty; `aivory` generates a read-only snapshot of commit metadata (hash, date, author, message — up to `features.git_log_limit`, default `200`). `git log` works transparently while `git show`, `git diff`, patch/stat flags, and writes are blocked.
  - **`host-ro`**: mounts real `.git` read-only (`log`, `diff`, `blame`, `status` work with `GIT_OPTIONAL_LOCKS=0`; commits/resets are blocked).
  - **`host-rw`**: exposes real `.git` writable on `rw` repos while keeping `.git/hooks` read-only (`ro` repos stay read-only).
  - **`none`**: masks `.git` empty and blocks the `git` command completely inside the container (`git_mode=none`).
- **aivory features**:
  - **Persistent Memory**: keeps each agent's native memory directory on the host outside all repositories.
  - **Clipboard Image Bridge**: image-only `Ctrl+V` paste from host clipboard into the container (`wl-clipboard` or `xclip`).
  - **Live Browser (noVNC)**: enables Playwright MCP, Chromium, Xvnc, and noVNC for `aivory browser` (automatically pulls in the `playwright` toolchain).
  - **Database & Cache CLI**: unlocks shortcut commands such as `aivory psql`, `aivory mariadb`, `aivory redis`, `aivory mongosh`.
  - **Service Logs Capture**: wraps `make <target>` to mirror output to `~/.local/state/aivory/<name>/logs/` for `aivory logs [target]`.
- **Container resource limits** (enforced via Podman Linux cgroups; set any field to `0` to disable that cap):
  - **MEM** (default `4g`): maximum RAM available to the agent container.
  - **CPUs** (default `4`): maximum CPU cores usable by the container.
  - **PIDs** (default `512`): maximum concurrent processes/threads (protects against fork bombs).
  - **TMP** (default `1g`): size cap for the in-memory `/tmp` `tmpfs`.

### 7. Network & Sandbox

![Network & Sandbox](screenshots/wizard-security.svg)

#### Container network access

- **Enable direct internet access** (default: **Off**):
  - **Off (recommended)**: container joins an `internal` network with no direct route to the internet or host services. Traffic goes through a dedicated Squid proxy restricted to the agent provider's allowlist, and agent web tools (`WebFetch`/`WebSearch`, `web_search`, `search_web`) are disabled.
  - **On**: container attaches directly to the `egress` network without Squid or proxy env vars, and agent web tools are enabled.
  - **One-shot override**: regardless of this setting, launching with `aivory --squid` forces Squid restriction (and disables web tools and inner-sandbox networking) **for that single session only**.

#### Inner bubblewrap sandbox (`bwrap` / `codex sandbox` / `agy --sandbox`)

- **Enable inner bubblewrap sandbox** (default: **On**): adds a nested sandbox layer inside the Podman container. Disable only if nested bubblewrap conflicts with your workload; outer Podman isolation, read-only rootfs, secret masks, and Squid (if active) stay enforced.
- **Auto-allow sandboxed shell commands** (default: **On**): auto-approves shell commands running inside the inner sandbox (`autoAllowBashIfSandboxed` in Claude Code; `proceed-in-sandbox` / `proceed-auto` in `agy`).
- **Allow requests to bypass the inner sandbox with approval** (default: **On**): controls `allowUnsandboxedCommands` in Claude Code and `BypassSandbox` handling in `agy/guard.py` (`ask` when on, `deny` when off).
- **Codex approval policy**:
  - `on-request` — ask for approval when Codex requires it (default).
  - `untrusted` — ask for approval for untrusted commands.
  - `never` — disable approval prompts.

#### Commands allowed to run outside bubblewrap (Claude Code only)

> **Important:** These commands are **NOT blocked**. They bypass nested bubblewrap and execute directly inside the Podman container (useful for tools that conflict with `bwrap` or need localhost sockets/sidecars). Podman isolation, read-only rootfs, secret masks, and Squid (if active) still apply.

- **Bypass bubblewrap for default toolchain commands** (default: **On**): includes defaults matching your enabled toolchains/services (`make`, `python`, `pytest`, `ruff`, `node`, `npm`, `npx`, `go`, `cargo`, `php`, `composer`, `java`, `mvn`, `psql`, `mariadb`, `mysql`, `redis-cli`, `valkey-cli`, `mongosh`).
- **Common commands selector**: toggle frequently used tools (`git *`, `uv *`, `pip *`, `poetry *`, `pnpm *`, `yarn *`, `bun *`, `docker *`, `podman *`, `curl *`, `wget *`, `ssh *`, `gh *`, `terraform *`, `kubectl *`, `ansible *`).
- **Additional commands input**: comma- or newline-separated patterns (e.g., `mycli *, gradle *`). Preset selections and custom entries are merged without duplicates.

#### Extra filesystem paths inside bubblewrap

- Absolute paths (space- or comma-separated) forwarded to Claude Code, Codex, and `agy`:
  - **Extra `allowWrite` paths**: additional writable directories (e.g., `/var/cache/pip`).
  - **Extra `denyRead` paths**: additional paths denied for reading (e.g., `/var/lib/custom`). Mandatory credential denies (`~/.aivory`, auth files) can never be overridden.

#### Network inside bubblewrap

These options **only apply when direct internet access is enabled** at the profile level. When launching with `aivory --squid`, they are automatically overridden and blocked for that session.

- **Allow network access for commands running inside bubblewrap**: enables outbound network access for sandboxed shell commands.
- **Allow binding to local ports inside bubblewrap**: sets `allowLocalBinding: true` (Claude Code).
- **Allowed domains inside bubblewrap**: optional space- or comma-separated domain allowlist (e.g., `github.com *.npmjs.org`). When empty and network access is enabled, `*` is allowed.

### 8. SSH Access

Assign a **dedicated SSH keypair** to the agent so it can connect to servers with its own identity and server-side permissions (`~/.ssh/authorized_keys`), without ever exposing your personal `~/.ssh/id_*` keys.

1. Generate a dedicated keypair directly in the wizard by clicking **Generate ed25519 key** (toggling SSH on also pre-fills `~/.config/aivory/ssh/<profile>_ed25519`), or from the CLI:
   ```bash
   aivory ssh-keygen [profile]
   ```
   This creates `~/.config/aivory/ssh/<profile>_ed25519` (`0600`) and prints the `.pub` line to add to your target servers.
2. **Enable dedicated SSH identity**: installs `openssh-client` in the image and configures `~/.ssh/config` inside the container.
3. **Key handling mode**:
   - **`agent` (recommended, default)**: `aivory` starts an isolated `ssh-agent` on the host, loads only the dedicated key, and mounts only the Unix socket (`SSH_AUTH_SOCK`) into the container. The private key file never enters the container and passphrases are supported.
   - **`mount`**: bind-mounts the dedicated private key read-only at `/etc/aivory/ssh/id_agent` (for tools that require a key file on disk).
4. **Optional SSH client config & `known_hosts`**:
   - **`ssh_config` (`config_path`)** and **`config.d` directory (`config_d_dir`)**: pass `~/.ssh/config` and/or `~/.ssh/config.d/` so host aliases (`Host`, `HostName`, `User`, `Port`, `ProxyJump`) work inside the container. Both are sanitized before mounting: `IdentityFile`, `IdentityAgent`, `ForwardAgent`, `LocalCommand`, and `PermitLocalCommand` are stripped, `Include ...config.d/...` is rewritten to the staged directory, and `IdentitiesOnly yes` + `ForwardAgent no` are enforced at the top.
   - **`known_hosts` (`known_hosts_path`)**: optional read-only host keys file (`GlobalKnownHostsFile`).
   - **`StrictHostKeyChecking`**: `accept-new` (default) or `yes`.
5. **Allowed SSH hosts for restricted/Squid mode (`allowed_hosts`)**:
   - When **direct internet access is OFF** (or when launching with `aivory --squid`), outbound SSH is blocked by default.
   - List allowed targets or SSH config aliases (space- or comma-separated, e.g., `staging deploy-box:2222`) to enable a host-side allowlisted TCP tunnel (`ProxyCommand`) that permits SSH **only** to those `(host, port)` pairs.

### 9. Secret Masks

- **`.git` handling is controlled by Git mode in Tab 6** (`session`/`log-only`/`none` mask `.git` empty, `host-ro` mounts `.git` read-only, `host-rw` keeps `.git/hooks` read-only).
- **Default presets** (toggle individually or via **Select all presets** / **Deselect all**):
  - **Secret directories** (case-insensitive anywhere in mounted repos): `secrets`, `secret`, `.secrets`, `.secret`, `.aws`, `.ssh`, `.gnupg`, `.kube`, `.docker`, `.codex`.
  - **Secret file patterns**: `.env*`, `*.env`, `.envrc`, keys/certificates (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, etc.), credential files (`.netrc`, `.npmrc`, `credentials*.json`, `*service-account*.json`, etc.), and DB dumps (`*.sql.gz`, `*.dump`, etc.).
  - **Read-only protected paths** (for `rw` repos): agent/editor configs such as `.claude`, `.agents`, `.gemini`, `.opencode`, `.cursor`, `.vscode`, `.idea`, `.githooks`, `.husky`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `opencode.json`, `.mcp.json`.
- **Custom extra masks**: extra directory names, repo-relative directory paths (glob supported), file name patterns, and exact repo-relative file paths.

### 10. Summary

![Summary](screenshots/wizard-summary.svg)

- Displays the effective configuration: profile name, agents, resolved toolchains, sidecars/forwards, network mode, bubblewrap summary, active mask counts, repositories, and the CLI commands unlocked by your choices.
- Lists any validation errors (e.g., missing repositories, duplicate repo names, port conflicts, relative paths in `allowWrite`/`denyRead`) and enables **Save profile (Ctrl+S)** once valid.
- After saving, `aivory` prints a **Config & files checklist** showing `~/.config/aivory/configs/<name>/`, any missing mount/SSH paths, and suggested config targets for enabled sidecars, then build and verify the sandbox:
  ```bash
  aivory -p <name> build
  aivory -p <name> doctor
  ```

---

## Manual Editing (Without Re-Running the Wizard)

Everything configured in `aivory init` is saved as a plain, human-readable TOML file:

```text
~/.config/aivory/profiles/<name>.toml
```

- Respects `XDG_CONFIG_HOME` (and can be overridden completely with `AIVORY_CONFIG_DIR`).
- The default active profile name is stored in `~/.config/aivory/active`.
- You can edit `<name>.toml` directly in any text editor instead of running `aivory config`:
  - `aivory` validates the TOML automatically every time it loads the profile.
  - **Runtime & policy edits** (repositories, secret masks, network, bubblewrap sandbox, sidecars, features, resource limits) take effect automatically on the next `aivory` launch.
  - **Image-level edits** (agents, versions, toolchains, `extra_apt` / `extra_pip` / `extra_npm`, `dockerfile_snippet`) change the image fingerprint and automatically trigger a rebuild on launch (or explicitly via `aivory -p <name> build`).
  - See [`aivory.md`](aivory.md#advanced-toml-options) for extra TOML fields not exposed in the wizard.

> **Tip:** Edit `~/.config/aivory/profiles/<name>.toml` — **do not** hand-edit files under `~/.local/state/aivory/<name>/` (`Dockerfile`, `compose.yml`, `compose.masks.yml`, `generated/*`), because they are regenerated automatically from the profile TOML on every launch.

