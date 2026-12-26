# aivory Architecture & Reference

This document explains how `aivory` profiles, isolation layers, wrappers, and persistence work under the hood — focusing on concepts not covered in `README.md` or `aivory help`.

For a field-by-field walkthrough of the TUI wizard, see [`aivory_wizard.md`](aivory_wizard.md).

---

## Profiles & On-Disk Layout

Every `aivory` environment is a standalone **profile** stored as TOML outside all repositories.

### Configuration directory (`~/.config/aivory/`, override with `AIVORY_CONFIG_DIR`)

| Path | Purpose |
|---|---|
| `profiles/<name>.toml` | Source of truth for a profile (repos, agents, toolchains, services, masks, network, sandbox, resources, features) |
| `active` | Name of the default active profile (managed by `aivory profile use <name>`) |
| `drafts/<name>.json` | Autosaved JSON draft for `aivory init` (or `edit-<name>.json` for `aivory config`) |

### State directory (`~/.local/state/aivory/<profile>/`, override with `AIVORY_STATE_DIR`)

All generated runtime artifacts live here — **nothing is ever written into your mounted repositories** except changes you or the agent intentionally make to `rw` repo files:

| Path | Purpose |
|---|---|
| `Dockerfile` | Minimal container image definition for enabled agents/toolchains |
| `compose.yml` | Generated rootless Podman compose stack |
| `compose.squid.yml` | Separate compose stack generated only when launching with `aivory --squid` on an open-network profile |
| `compose.masks.yml` | Bind-mount overrides covering secrets and read-only config paths |
| `generated/` | Dynamic `AGENTS.md`, agent settings, `guard.py` hooks, Codex `requirements.toml`, `repos.tsv`/`mounts.tsv`, sanitized `ssh/` configs, Postgres init script |
| `generated-squid/` | Parallel generated policy tree used exclusively by `aivory --squid` sessions |
| `masks.list` | TSV manifest verified fail-closed by the container entrypoint at every start |
| `masks.inodes` | Inode records tracking explicitly masked paths across parent-directory renames |
| `readonly.missing` | Read-only config paths absent at launch (checked post-session for unexpected creation) |
| `empty/` & `empty.file` | Verified-empty read-only bind-mount sources |
| `logs/` | Output captured by the `make` wrapper for `aivory logs [target]` |
| `browser/<agent>/` | Unix VNC socket (`vnc.sock`) and optional session recordings |
| `memory/<agent>/` | Host-side persistent agent memory directories |
| `clipboard/` | Temporary Unix socket for the image-only clipboard bridge |
| `ssh/` | Temporary Unix sockets (`agent-*.sock`, `tunnel-*.sock`) and allowlist for the isolated SSH bridge |
| `strata/` | Temporary Unix sockets (`strata-*.sock`) for the host Strata inference bridge |
| `image.fingerprint` | Hash used to decide whether `aivory build` needs to rebuild the image |
| `agents.stamp` | Timestamp bumped by `aivory update` to force refreshing agent CLI layers |

Shared host-level Strata runtime files live directly under `~/.local/state/aivory/`: `strata.log` (live launcher/server output), `strata.pid` (while a foreground launcher stays alive), and `strata-plan-cache.json` (24-hour cache of `strata launch --plan --output json` results).

### Profile selection

Commands resolve the target profile in order:
1. `-p <name>` / `--profile <name>`
2. Active profile from `~/.config/aivory/active`
3. Automatically, if only a single profile exists

### Editing a profile by hand

You never have to re-run `aivory config` to tweak a setting. Edit `~/.config/aivory/profiles/<name>.toml` directly with any editor:

- Every command validates the TOML on load and reports exact errors if a field is invalid.
- Runtime/policy changes apply automatically on the next launch; image-level changes (`agents`, `toolchain`, `dockerfile_snippet`) update `image.fingerprint` and rebuild automatically (or run `aivory -p <name> build`).
- Never hand-edit derived files under `~/.local/state/aivory/<name>/` (`Dockerfile`, `compose.yml`, `compose.masks.yml`, `generated/*`): they are overwritten from the profile TOML on every run.

---

## Advanced TOML Options

Some profile fields are intentionally kept out of the wizard UI and can be edited directly in `~/.config/aivory/profiles/<name>.toml`:

- **`repos[].mount_path`**: optional absolute container path overriding `/workspace/<repo>` (e.g., `/workspace/wubook/src` when sibling folders are mounted via `[[mounts]]`).
- **`repos[].overlay_dir`**: optional host directory of read-only dummy/stub files overlaid over matching relative paths inside the repository. Fails closed if the directory is missing, automatically masks matching host `.pyc` / `__pycache__/*.pyc` bytecode files, verifies every overlay read-only in `masks.list`, and suppresses key-scanner warnings on the overlaid host files.
- **`[[mounts]]`**: agnostic extra host mounts (`source`, `target`, `mode = "ro"|"rw"`, optional `apply_masks`, optional `description`). Directory mounts are secret-masked automatically unless `apply_masks = false`. Single-file mounts default to `apply_masks = false` and can intentionally overlay a file inside a repo/directory without colliding with masks.
- **`[env]`**: non-secret custom environment variables injected into the agent container (protected keys like `HOME`, `PATH`, `HTTP_PROXY`, `SSH_AUTH_SOCK`, `AIVORY_*`, and provider API keys are rejected).
- **`[ssh]`**: dedicated agent SSH identity (`enabled`, `mode = "agent"|"mount"`, `key_path`, `config_path`, `config_d_dir`, `known_hosts_path`, `strict_host_key_checking = "accept-new"|"yes"`, `allowed_hosts`).
- **`[strata]`**: host-side [Strata](https://github.com/Niko1221/Strata) local inference settings (`enabled`, `port = 8080`, `preset = ""`, `family`, `model`, `context = "32k"`, `auto_start = true`, `extra_args = []`). Used when launching with `aivory <agent> --strata` (supported agents: `opencode`, `claude`, `codex`).
- **`image` / `proxy_image`**: override the sandbox image tag or Squid proxy image (`docker.io/ubuntu/squid:latest`).
- **`agents.<id>.version` / `agents.<id>.effort`**: pin a specific agent CLI version or initial reasoning effort.
- **`toolchain.pip_requirements` / `toolchain.pip_extra_args`**: host paths to `requirements.txt` files staged into the build context and installed into `/opt/venv` (with optional `pip` flags like `["--no-binary", "lxml,xmlsec"]`); editing a `requirements.txt` file automatically updates `image.fingerprint` and triggers a rebuild.
- **`toolchain.dockerfile_snippet`**: raw Dockerfile instructions appended after agent/toolchain layers.
- **`services.<id>` overrides & custom sidecars**:
  - `image` — custom container image tag (required for custom sidecars not in the built-in catalog, e.g. `[services.memcached]`).
  - `ports` — list of container ports (required for custom sidecars; overrides catalog ports when set).
  - `local_port` / `extra_ports` — remap `localhost` forwards to resolve port conflicts (e.g., running both `mariadb` and `mysql`).
  - `mounts` — list of `"host_path:container_path[:ro|rw]"` bind mounts into the sidecar container (e.g. `rabbitmq.conf`, `definitions.json`, `pgbouncer.ini`). Recommended host location: `~/.config/aivory/configs/<profile>/<service>/`.
  - `command` — override container command args (`list[str]`).
  - `user`, `password`, `env` — override default sandbox credentials or environment variables.
  - `databases` — list of databases to create; when `postgres` lists more than one DB, `aivory` generates `generated/services/postgres-init.sh` to create each DB and load SQL files from `init_dir` (files named `<db>.<something>.sql` load in pass 2 into `<db>`).
- **Per-repository mask rules** (inside `[[repos]]`):
  - `mask_extra_dir_names`, `mask_extra_dirs`, `mask_extra_file_names`, `mask_extra_paths`, `mask_extra_readonly_paths`
  - `mask_exclude_dir_names`, `mask_exclude_file_names`, `mask_exclude_readonly_paths` (`.git` handling is controlled globally by `features.git_mode`)
- **`features` tuning**:
  - `session_git_max_file_mb` (default `10`): files larger than this are excluded from `session-git` baselines.
  - `git_log_limit` (default `200`): maximum number of commits exported into `generated/git-log/<repo>.json` when `git_mode = "log-only"`.
  - `browser_port` (default `6080`), `browser_slowmo` (default `400` ms).

Re-run `aivory build` after changing `Dockerfile`-affecting fields (agents, versions, toolchains, extra packages, or `dockerfile_snippet`).

---

## Defense-in-Depth Security Model

`aivory` layers independent controls so no single mistake or agent misbehavior exposes your host or secrets:

### 1. Outer rootless Podman container
- Mapped to your host UID (`userns_mode: keep-id:uid=1000,gid=1000`), so files created in `rw` repos stay owned by you.
- Read-only root filesystem, `cap_drop: ALL`, `no-new-privileges:true`, size-capped `tmpfs` mounts (`/tmp`, `/run`, `/var/tmp`).
- Optional Linux cgroup limits (`mem_limit`, `cpus`, `pids_limit`).

### 2. Fail-closed secret masking
- Before launching the container, `aivory` scans every mounted repository and generates `compose.masks.yml` mounting empty read-only files/directories over secrets (and read-only bind mounts over existing agent/editor config files in `rw` repos).
- For masked `.py` files, matching `.pyc` / `__pycache__/*.pyc` bytecode files are masked automatically too.
- At container startup, `entrypoint.sh` verifies every entry in `masks.list` and checks `.git` matches `git_mode` (empty in `session`/`log-only`/`none`, read-only in `host-ro`, `.git/hooks` read-only in `host-rw`); if anything fails, **the container refuses to start**.
- `masks.inodes` tracks explicitly masked paths by inode so renaming a parent directory on the host keeps the target masked (with a warning).
- `readonly.missing` records config paths (`AGENTS.md`, `.claude`, `.vscode`, etc.) that did not exist at launch; if an agent creates any of them during the session, `aivory` prints a warning on exit.
- `aivory build` and `aivory doctor` run an embedded private-key scanner over unmasked text files and warn if anything looks suspicious.

### 3. Network isolation & `--squid` override
- **Restricted mode (default, `internet_access = false`)**:
  - Each agent container attaches to an isolated `internal: true` network (`net_<agent>`).
  - Only `proxy-<agent>` (Squid) bridges `net_<agent>` and `egress`, enforcing HTTPS-only `CONNECT` on port `443` to domains in `assets/proxy/allowlist.<agent>.txt` (no reverse DNS lookups).
  - Sidecars share a separate `internal: true` network (`net_svc`) forwarded onto `127.0.0.1`/`[::1]` inside the agent container using `socat`.
  - Agent web tools (`WebFetch`/`WebSearch`, `web_search`, `search_web`/`read_url_content`) are denied.
- **Open-network mode (`internet_access = true`)**:
  - Agent containers attach directly to `egress`, no `HTTP_PROXY`/`HTTPS_PROXY` env vars are injected, Squid is not started, and web tools are enabled.
- **One-shot `aivory --squid`**:
  - Passing `--squid` before a command (e.g., `aivory --squid`, `aivory -p myprof --squid shell`, `aivory --squid doctor`) leaves your saved profile untouched.
  - When the profile has `internet_access = true`, `aivory` writes separate `compose.squid.yml` and `generated-squid/` artifacts, starts `proxy-<agent>`, strips `egress`, and disables both web tools and inner bubblewrap network access **for that launch only**.
  - Running `aivory` again without `--squid` immediately restores the profile's normal open-network config.

### 4. Inner bubblewrap sandbox
Each agent receives dynamically generated policies tailored to your `[sandbox]` and `[network]` settings:
- **Claude Code** (`generated/claude/settings.json` + `guard.py`): `sandbox.enabled`, `failIfUnavailable`, `autoAllowBashIfSandboxed`, `allowUnsandboxedCommands`, `excludedCommands` (commands allowed to bypass nested `bwrap` and run directly in Podman), `network`, and `filesystem.{allowWrite,denyRead}`.
- **Codex** (`generated/codex/config.toml` + dynamically generated `requirements.toml`): switches between `default_permissions = "aivory"` (with `[permissions.aivory.filesystem]` and optional `[permissions.aivory.network]`) when bubblewrap is enabled, or `sandbox_mode = "danger-full-access"` when disabled. Mandatory credential denies (`~/.codex/auth.json`, `~/.aivory`) are always emitted last so custom entries cannot override them.
- **Antigravity CLI** (`generated/agy/settings.json` + `guard.py` + `--sandbox` flag): toggles `enableTerminalSandbox` and `--sandbox`, maps `auto_allow_bash` to `toolPermission`, applies `allow_write`/`deny_read`, and enforces `allow_unsandboxed_commands` on `BypassSandbox` calls.
- **OpenCode** (`generated/opencode/opencode.json`): emits ordered `permissions` rules (evaluated last-match-wins: broad `read`/`write` allows on mounted repos/mounts first, secret `read` denies and protected config `write` denies last). Outer isolation relies on rootless Podman, read-only rootfs, and fail-closed secret masks.

Run `aivory doctor [agent]` at any time to verify all active guarantees dynamically from inside the container.

### 5. Dedicated SSH identity & allowlisted tunnel
- Personal `~/.ssh` keys are never mounted into the container.
- In **`agent` mode** (default), `aivory` starts an ephemeral `ssh-agent` on the host with only the dedicated key loaded and mounts only its Unix socket (`/var/lib/aivory-ssh/agent-*.sock`, `:ro` directory); the private key file never enters the container.
- In **`mount` mode**, only the dedicated private key is bind-mounted read-only at `/etc/aivory/ssh/id_agent` (explicitly denied to agent file-read tools and `guard.py` hooks).
- Any `config_path` / `config_d_dir` provided by the user is sanitized (`IdentityFile`, `IdentityAgent`, `ForwardAgent`, `LocalCommand`, `PermitLocalCommand` stripped; `Include ...config.d/...` rewritten safely), with `IdentitiesOnly yes` and `ForwardAgent no` enforced at the top of `~/.ssh/config`.
- When `internet_access = false` (or `aivory --squid` is active), outbound SSH is blocked unless `ssh.allowed_hosts` is configured, in which case `ssh_tunnel_bridge.py` runs on the host and forwards `ProxyCommand` connections strictly to the resolved `(host, port)` allowlist.

---

## Multi-Repository Workflow, Workdir & Wrappers

### Workdir resolution

When launching a session command (`aivory`, `shell`, `run`, `browser`), the starting directory inside the container is chosen in this order:
1. If `-r <repo>` / `--repo <repo>` is passed: `<mount_path>` (or `<mount_path>/<workdir>` if that repo sets `workdir`).
2. If your host `cwd` is inside one of the mounted repos: the matching `<mount_path>/<relpath>`.
3. If the profile has a single repo: `<mount_path>/<workdir>` (or `<mount_path>` if `workdir` is empty).
4. Otherwise (multiple repos, launched from outside): `/workspace`.

### Git modes (`features.git_mode`)

`aivory` supports 5 modes controlled by `features.git_mode` (legacy `session_git = false` maps to `"none"`):

- **`session` (default)**: real `.git` directories are masked empty. `entrypoint.sh` maintains a separate git repo under `/home/agent/session-git/<repo>` for every **`rw`** repo (skipped for `ro` repos), reset at startup to a single baseline commit excluding masked paths and files larger than `session_git_max_file_mb`. The `git` wrapper automatically routes calls (including `-C <path>`) with zero remotes and zero real history.
- **`log-only`**: real `.git` directories are masked empty so historical file contents/objects never enter the container. Before launch, `aivory` exports commit metadata only (hash, date, author name, subject, body — up to `features.git_log_limit`) into `generated/git-log/<repo>.json`. The `git` wrapper serves `git log` (supporting `--oneline`, `-n`, `--grep`, `-i`, `--author`, `--reverse`) from that snapshot and rejects `show`, `diff`, `status`, and diff/patch/stat flags (`-p`, `--stat`, `--name-only`, etc.).
- **`host-ro`**: real `.git` is mounted read-only (never walked by secret masking) and the `git` wrapper sets `GIT_OPTIONAL_LOCKS=0`. Read commands (`status`, `diff`, `log`, `blame`) work while writes are blocked.
- **`host-rw`**: real `.git` is writable on `rw` repos while `.git/hooks` stays protected read-only.
- **`none`**: real `.git` is masked empty, no `session-git` is created, and the `git` wrapper rejects all `git` invocations with exit code `1`.

### `make` log capture

When `service_logs = true`, `/opt/aivory/container/bin/make` tees command output into `/var/log/aivory/<target>.log` (mounted from `~/.local/state/aivory/<profile>/logs/`). Inspect or tail logs from the host with:

```bash
aivory logs            # list available target logs
aivory logs <target>   # follow output (ANSI escape codes stripped)
```

---

## State & Persistence

- **Agent home volumes**: each agent gets a persistent named Podman volume (`home_claude`, `home_codex`, `home_agy`, `home_opencode`) storing login tokens/OAuth state, CLI caches, and `session-git`.
- **Persistent memory**: when `persistent_memory = true`, native agent memory directories are bind-mounted from `~/.local/state/aivory/<profile>/memory/<agent>/` so memories survive volume resets while staying outside all repositories.
- **Model & effort persistence**:
  - `entrypoint.sh` records the last profile-supplied `MODEL`/`EFFORT` in `~/.aivory/last-profile-model` and `~/.aivory/last-profile-effort`.
  - On first launch, the profile default seeds the agent config (`~/.claude/settings.json`, `~/.codex/config.toml`, `~/.gemini/antigravity-cli/settings.json`).
  - If you switch models inside an agent (e.g., `/model`), that selection is **preserved across restarts** even if the profile still lists the old default.
  - If you explicitly change the model in the profile via `aivory config`, `aivory` detects the mismatch against `last-profile-model` and applies the new profile value.
  - For `agy`, `enableTerminalSandbox`, `toolPermission`, `modelProvider`, `permissions.deny`, and generated file/MCP `permissions.allow` rules are always enforced from the profile, while user-persisted `command(...)` rules in `permissions.allow` (excluding blanket wildcards like `command(*)`) are preserved across restarts and synced to both `~/.gemini/antigravity-cli/settings.json` and `~/.aivory/agy-settings.json`.

---

## Live Browser & Clipboard Bridge

- **Live browser (`aivory browser [agent] [opts] [prompt]`)**:
  - Starts an internal `Xvnc` display (`:99`) backed by a Unix socket inside `browser/<agent>/vnc.sock` and a separate `browser-view` container running `websockify` + `noVNC` bound strictly to `127.0.0.1:<browser_port>`.
  - The Chromium instance launched by `mcp.sh` runs with `--no-proxy-server` and Playwright origin restrictions limited to `http(s)://localhost:*` and `http(s)://127.0.0.1:*` (plus `browser_run_code_unsafe` disabled).
  - In restricted mode, external URLs are unreachable; in open-network mode, the browser is not isolated by Squid.
  - Pass `--record` to save videos under `~/.local/state/aivory/<profile>/browser/<agent>/recordings/`, `--no-open` to skip opening the viewer URL, `--print` for non-interactive runs, or `--slow <ms>` to tune Playwright `slowMo`.
- **Image-only clipboard bridge (`clipboard_images = true`)**:
  - During interactive `agent`/`shell` sessions, `aivory` starts a host-side Unix socket bridge that serves **only image MIME types** (`wl-paste` / `xclip` wrappers inside the container), allowing `Ctrl+V` screenshot pasting without exposing text clipboard contents.

---

## Local Inference with Strata (`--strata`)

`aivory` integrates with a native host [Strata](https://github.com/Niko1221/Strata) server using the same Unix-socket bridge pattern as the clipboard and SSH bridges:

- **Security model & agent routing**: Strata runs on the host (no GPU device passthrough into the rootless container). When you launch `aivory <agent> --strata` (supported: `opencode`, `claude`, `codex`; `agy` is rejected), `strata_bridge.py` opens a `0600` Unix socket under `state_dir/strata/` that forwards strictly to `127.0.0.1:<port>` on the host. Inside the container, `entrypoint.sh` maps that socket back to `127.0.0.1:<port>` via `socat`, skips Squid (`proxy-<agent>` unless `--squid` is also passed), and unsets HTTP/HTTPS proxy env vars when `internet_access = false`:
  - **`opencode`**: writes `provider.strata` (`@ai-sdk/openai-compatible` pointing to `http://127.0.0.1:<port>/v1`) and sets `model = "strata/<loaded_model>"` in `~/.config/opencode/opencode.json` (with `OPENCODE_DISABLE_AUTOUPDATE=true`).
  - **`claude`**: exports `ANTHROPIC_BASE_URL=http://127.0.0.1:<port>`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_API_KEY`, and `ANTHROPIC_MODEL`.
  - **`codex`**: exports `OPENAI_BASE_URL=http://127.0.0.1:<port>/v1` and `OPENAI_API_KEY`.
- **AMD hardware focus (`aivory strata`)**:
  - `gfx1100` / `gfx1101` / `gfx1102` (e.g., **Radeon RX 7800 XT**): supported discrete RDNA 3 VRAM + system RAM MoE offloading.
  - `gfx1150` (e.g., **Ryzen AI 7 PRO 360 / Strix Point APU**): experimental RDNA 3.5 APU target; `aivory` automatically passes `STRATA_EXPERIMENTAL_GFX1150=1` when launching Strata and recommends Linux kernel >= 6.10.
  - `aivory strata setup [--yes] [--dry-run]`: checks `/dev/kfd`, `/dev/dri/renderD*`, and `render`/`video` groups (printing the `sudo usermod` command if missing without ever invoking `sudo`), installs Strata as your user, and verifies `strata --version`.
- **Model discovery & selection**:
  - `aivory strata models [--family F] [--context C] [--refresh] [--no-plan]` queries `strata launch --plan --output json` in parallel across candidate builds and caches results for **24 hours** in `~/.local/state/aivory/strata-plan-cache.json` (pass `--refresh` to re-probe or `--no-plan` for instant offline estimates).
  - Real `model_gb`, titles, warnings, and drafting info from Strata's `schema_version: 1` plan JSON are used to classify each build as `fits` (VRAM+RAM), `tight` (non-SSD warning or close budget), `ssd-stream` (SSD/Tier C warning or real `model_gb` exceeding physical VRAM+RAM / APU unified RAM), or `too-large`.
  - Curated candidates include **Qwen4-35B-A3B MoE** (`qwen4-35b-a3b`: `Compact`, `Balanced`, `Ultra`, `GSQ-RCO-IQ3_S`) and **Qwen3.8-Flash-Next 125B MoE** (`qwen`, `unsloth`, `coder`, `swift`).
  - Save a choice to the active profile with `aivory strata use <family> <model> [--context C] [--port P]`, `aivory strata use <model> [--context C]`, or `aivory strata use --preset <name>` (list Strata presets with `aivory strata presets`).
- **Lifecycle & monitoring**:
  - `aivory strata up|down|status`: starts/stops/inspects the host server (`strata launch --no-tui --yes --access local`, handling daemonizing `0`-exit launches). During startup, `aivory` streams live progress from `~/.local/state/aivory/strata.log` to `stderr` with an activity-aware 600s inactivity timeout (capped at 1800s).
  - `aivory strata monitor [--web]`: opens Strata's terminal TUI monitor (`strata monitor --url http://127.0.0.1:<port>`) or launches the web dashboard in your browser (`--web`).
- **OpenCode offline config & permissions**: when `opencode` is enabled, `@ai-sdk/openai-compatible` is pre-baked alongside `@opencode/cli` so `aivory opencode --strata` works without internet access. Generated `opencode.json` enforces ordered `permissions` (denies emitted last) matching your mounted repos and secret masks. The image creates `/home/agent/{.config,.cache,.local,.local/share,.local/state}/opencode` owned by uid `1000`, and `entrypoint.sh` falls back to `XDG_STATE_HOME`/`XDG_CACHE_HOME` under `~/.aivory/` for older volumes with root-owned parent dirs.
