# aivory

Polymorphic rootless Podman sandbox for coding agents (**Claude Code**, **Codex**, **Antigravity CLI**, **OpenCode**).

Each environment is defined by a **TOML profile** (`~/.config/aivory/profiles/<name>.toml`) configured through a **Textual TUI wizard**. You can mount one or more repositories (`rw` or `ro`, with optional custom container `mount_path`), add agnostic extra host mounts (`[[mounts]]`) and non-secret environment variables (`[env]`), choose which agents, toolchains, extra packages, and sidecar services to install, tune the inner bubblewrap sandbox, assign a dedicated agent SSH identity (`[ssh]`), and customize secret masks.

## Security Guarantees

- **Rootless Podman**: container user mapped to your UID (`keep-id`), read-only root filesystem, `cap_drop: ALL`, `no-new-privileges`.
- **Configurable network + `--squid` override**: by default, `internal` networks with no direct access to the internet or host services (each agent reaches only its own provider through a dedicated Squid allowlist proxy). You can enable direct internet access per profile during `aivory init`/`config` and still force Squid for a single launch with `aivory --squid`.
- **Customizable inner bubblewrap sandbox**: enable/disable nested bubblewrap (`bwrap` / `codex sandbox` / `agy --sandbox`), configure commands allowed to run outside bubblewrap (Claude Code), extra `allowWrite`/`denyRead` paths, approval/bypass policies, and inner sandbox network access.
- **Fail-closed secret masking**: customizable default preset (`.git`, `.env*`, keys/certificates, `secrets/`, cloud credentials, and `readonly_paths` for agent/editor configs), inode tracking against renames, and startup verification — applied across repositories and directory extra mounts.
- **Dedicated agent SSH identity (`[ssh]`)**: assign the agent its own keypair (`aivory ssh-keygen`) rather than exposing your personal `~/.ssh`, using an isolated host `ssh-agent` (default) or a read-only key mount, sanitized `ssh_config`/`config.d/`, and an optional allowlisted host SSH tunnel when `internet_access = false`.
- **Configurable Git mode (`session` / `log-only` / `host-ro` / `host-rw` / `none`)**: by default real `.git` directories stay hidden and each `rw` repo gets an isolated single-commit `session-git` baseline; you can also provide a read-only commit-log snapshot with no diffs (`log-only`), expose real `.git` read-only (`host-ro`) or writable with protected `.git/hooks` (`host-rw`), or disable `git` entirely (`none`).
- **Tamper-proof agent policies**: `AGENTS.md`, managed settings, and `guard.py` hooks are generated dynamically in `~/.local/state/aivory/<profile>/generated/` (never written into your repositories).
- **Local inference via Strata (`--strata`)**: optionally connect `opencode`, `claude`, or `codex` to a native host [Strata](https://github.com/Niko1221/Strata) server through a locked-down Unix-socket bridge (`127.0.0.1:<port>` only, zero direct internet egress). Currently focused on AMD GPUs/APUs (`aivory strata setup|doctor|models|presets|use|up|down|monitor|status`).

## Requirements

- Linux with **rootless Podman** (>= 4.7)
- **podman-compose** (or `docker-compose` v2)
- **Python >= 3.11** (with `venv`)
- Optional for `Ctrl+V` screenshot paste: `wl-clipboard` (Wayland) or `xclip` (X11)
- Optional for local Strata inference (AMD GPUs/APUs): `amdgpu` driver, `/dev/kfd`, and user membership in `render` and `video` groups

## Installation

```bash
cd /path/to/aivory
./install.sh
```

The installer creates/reuses `.venv`, installs `aivory` in editable mode (`pip install -e .`), links `~/.local/bin/aivory`, and prints the next steps.

## TUI Wizard (`aivory init` / `aivory config`)

### 1. Profile & Repos — multi-repository (`rw` / `ro`)
![Profile & Repos](docs/screenshots/wizard-repos.svg)

### 2. Services — isolated sidecars (DB, cache, broker)
![Services](docs/screenshots/wizard-services.svg)

### 3. Network & Sandbox — direct egress vs `--squid` and bubblewrap
![Network & Sandbox](docs/screenshots/wizard-security.svg)

### 4. Summary — profile overview and enabled commands
![Summary](docs/screenshots/wizard-summary.svg)

## Documentation

- [`docs/aivory_wizard.md`](docs/aivory_wizard.md) — detailed tab-by-tab guide to every option in `aivory init` and `aivory config`.
- [`docs/aivory.md`](docs/aivory.md) — profiles, on-disk layout, advanced TOML options, security model, `--squid`, `--strata` local inference, `session-git`, and persistence.

## Quick Start

```bash
aivory init          # Textual TUI wizard (autosaves JSON draft and resumes if interrupted)
aivory init --fresh  # start over ignoring any saved draft
aivory build         # build the minimal image for the selected agents/toolchains
aivory doctor        # run the security self-test inside the container
aivory               # launch the default agent
```

## Local Inference with Strata (AMD GPUs)

Run `opencode`, `claude`, or `codex` offline against a native host [Strata](https://github.com/Niko1221/Strata) server via a locked-down Unix-socket bridge (no GPU passthrough into the container):

```bash
aivory strata setup                                    # check AMD GPU/KFD/groups & install Strata
aivory strata models --context 128k                    # inspect models sized for your VRAM + RAM
aivory strata use qwen4-35b-a3b Balanced --context 128k
aivory doctor opencode --strata                        # verify container isolation + Strata bridge
aivory opencode --strata                               # launch OpenCode against local Strata
aivory strata monitor [--web]                          # live TUI monitor or browser dashboard
```

## Profiles & Multi-Repository Management

```bash
aivory profile list
aivory profile use <name>
aivory profile show [name]
aivory config [name]
aivory profile add-repo ~/Projects/other-repo --ro [--mount-path /workspace/other/src]
aivory profile rm-repo other-repo
aivory profile delete <name>
```

Profiles live in `~/.config/aivory/profiles/<name>.toml`.  
Generated artifacts (`Dockerfile`, `compose.yml`, `compose.masks.yml`, `generated/AGENTS.md`, policies, logs, browser state, persistent memory) live in `~/.local/state/aivory/<name>/`.

## Main Commands

```bash
aivory [-p <profile>] [-r <repo>] [--squid] [--strata] ...  select profile, starting repo, Squid override, or local Strata
aivory [claude|codex|agy|opencode] [--strata] [args...]     start default or selected agent
aivory strata setup|doctor|models|presets|use|up|down|monitor|status  manage host Strata inference (AMD GPUs)
aivory shell [agent] [--strata]                  interactive bash inside the sandbox
aivory run [agent] [--strata] -- <cmd...>        run a command inside the sandbox
aivory login [agent]                             log in / set API key
aivory browser [agent] [opts] [prompt]           run agent with live noVNC browser
aivory psql|mariadb|mysql|redis|valkey|mongosh [args...]  sidecar CLIs
aivory logs [target]                             follow output captured by `make <target>`
aivory doctor [agent] [--strata]                 run full self-test
aivory status                                    show configuration and running containers
aivory ssh-keygen [profile]                       generate a dedicated ed25519 SSH keypair for the agent
aivory build [--force]                           (re)build the sandbox image
aivory update                                    update base images and agent CLIs
aivory proxy-log [agent]                         inspect Squid proxy logs
aivory db-reset [service]                        reset sandbox DB volume
aivory down                                      stop proxies and sidecars
aivory uninstall [--yes] [--dry-run]             remove all containers, volumes, images, config, state, and install
```
