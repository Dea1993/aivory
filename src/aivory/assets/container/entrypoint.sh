#!/usr/bin/env bash
# Entrypoint of aivory v2 agent containers (multi-repo, profile-driven).
#  1. Verifies fail-closed that secret masks and read-only mounts are active
#  2. Installs generated agent configs and instructions into $HOME
#  3. Starts localhost port forwards to enabled service sidecars
#  4. Optionally starts Xvnc live browser display
#  5. Initializes isolated per-repo session-git baselines (rw repos only)
#  6. Dispatches: agent [args...] | login | shell | doctor | run <cmd...>
set -euo pipefail

AV="${AIVORY_AV_DIR:-/opt/aivory}"
GEN="${AIVORY_GEN_DIR:-/etc/aivory/generated}"
MASKS="${AIVORY_MASKS_FILE:-/etc/aivory/masks.list}"
WORKSPACE="${AIVORY_WORKSPACE:-/workspace}"
SESSION_GIT_ROOT="${AIVORY_SESSION_GIT_ROOT:-$HOME/session-git}"
REAL_GIT="${AIVORY_REAL_GIT:-/usr/bin/git}"
agent="${AGENT:-claude}"
mode="${1:-agent}"
[ "$#" -gt 0 ] && shift

say() { printf 'aivory: %s\n' "$*" >&2; }

# Wrappers first: multi-repo session `git`, `make` log capture, clipboard bridge.
export PATH="$AV/container/bin:$PATH"

# Image-only clipboard bridge (host -> container) when started interactively.
if [ -n "${AIVORY_CLIPBOARD_SOCK:-}" ] && [ -S "$AIVORY_CLIPBOARD_SOCK" ]; then
  export WAYLAND_DISPLAY=aivory-clipboard
  export XDG_SESSION_TYPE=wayland
fi

# --- 1. Fail-closed verification of secret masks -------------------------------
if [ ! -e "$MASKS" ]; then
  say "ERROR: $MASKS is missing: start the sandbox with the aivory launcher."
  exit 1
fi
bad=0
while IFS=$'\t' read -r kind path; do
  [ -n "${kind:-}" ] || continue
  case "$kind" in
    D)
      { [ -z "$(ls -A "$path" 2>/dev/null)" ] && [ ! -w "$path" ]; } ||
        { say "NOT MASKED (directory): $path"; bad=1; } ;;
    F)
      [ ! -s "$path" ] || { say "NOT MASKED (file): $path"; bad=1; } ;;
    R)
      [ ! -w "$path" ] || { say "NOT READ-ONLY: $path"; bad=1; } ;;
  esac
done < "$MASKS"

git_mode="${AIVORY_GIT_MODE:-}"
if [ -z "$git_mode" ]; then
  if [ "${AIVORY_SESSION_GIT:-1}" = "1" ]; then git_mode="session"; else git_mode="none"; fi
fi

# Verify .git protection matches configured git_mode.
repo_entries() {
  if [ -f "$GEN/repos.tsv" ]; then
    while IFS=$'\t' read -r rname rmode rpath; do
      [ -n "${rname:-}" ] || continue
      printf '%s\t%s\t%s\n' "$rname" "$rmode" "${rpath:-$WORKSPACE/$rname}"
    done < "$GEN/repos.tsv"
  else
    for entry in ${AIVORY_REPOS:-}; do
      rname="${entry%%:*}"
      rmode="${entry#*:}"
      [ -n "$rname" ] || continue
      printf '%s\t%s\t%s\n' "$rname" "$rmode" "$WORKSPACE/$rname"
    done
  fi
}

while IFS=$'\t' read -r rname _rmode rpath; do
  [ -n "$rname" ] || continue
  case "$git_mode" in
    session|log-only|none)
      if [ -d "$rpath/.git" ] && [ -n "$(ls -A "$rpath/.git" 2>/dev/null)" ]; then
        say "REAL GIT HISTORY VISIBLE: $rpath/.git"
        bad=1
      fi ;;
    host-ro)
      if [ -d "$rpath/.git" ] && [ -w "$rpath/.git" ]; then
        say "NOT READ-ONLY (.git): $rpath/.git"
        bad=1
      fi ;;
    host-rw)
      if [ -d "$rpath/.git/hooks" ] && [ -w "$rpath/.git/hooks" ]; then
        say "NOT READ-ONLY (.git/hooks): $rpath/.git/hooks"
        bad=1
      fi ;;
  esac
done < <(repo_entries)
if [ "$bad" -ne 0 ]; then
  say "ERROR: the sandbox mounts are not as expected, refusing to start."
  exit 1
fi

# --- 2. Generated configuration & instructions ---------------------------------
mkdir -p "$HOME/.codex" "$HOME/.claude" "$HOME/.gemini/config" "$HOME/.gemini/antigravity-cli" \
         "$HOME/.config/opencode" "$HOME/.local/share/opencode" "$HOME/.aivory"
chmod 700 "$HOME/.aivory"

# Fallback for existing volumes where ~/.local or ~/.cache was created owned by root.
if ! mkdir -p "$HOME/.local/state/opencode" 2>/dev/null || [ ! -w "$HOME/.local/state/opencode" ]; then
  export XDG_STATE_HOME="$HOME/.aivory/xdg-state"
  mkdir -p "$XDG_STATE_HOME/opencode"
fi
if ! mkdir -p "$HOME/.cache/opencode" 2>/dev/null || [ ! -w "$HOME/.cache/opencode" ]; then
  export XDG_CACHE_HOME="$HOME/.aivory/xdg-cache"
  mkdir -p "$XDG_CACHE_HOME/opencode"
fi

if [ -f "$GEN/AGENTS.md" ]; then
  install -m 0644 "$GEN/AGENTS.md" "$HOME/.codex/AGENTS.md"
  install -m 0644 "$GEN/AGENTS.md" "$HOME/.claude/CLAUDE.md"
  install -m 0644 "$GEN/AGENTS.md" "$HOME/.gemini/GEMINI.md"
  install -m 0644 "$GEN/AGENTS.md" "$HOME/.gemini/AGENTS.md"
  install -m 0644 "$GEN/AGENTS.md" "$HOME/.config/opencode/AGENTS.md"
fi

if [ -f "$GEN/codex/config.toml" ]; then
  if [ "$agent" = codex ]; then
    python3 - "$GEN/codex/config.toml" "$HOME/.codex/config.toml" "$HOME/.aivory" <<'PYEOF'
import json, os, pathlib, sys, tomllib

gen_path = pathlib.Path(sys.argv[1])
cfg_path = pathlib.Path(sys.argv[2])
aivory_dir = pathlib.Path(sys.argv[3])
last_model_path = aivory_dir / "last-profile-model"
last_effort_path = aivory_dir / "last-profile-effort"

env_model = os.environ.get("MODEL", "").strip()
env_effort = os.environ.get("EFFORT", "").strip()

saved_model = ""
saved_effort = ""
if cfg_path.is_file():
    try:
        parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(parsed.get("model"), str):
            saved_model = parsed["model"].strip()
        if isinstance(parsed.get("model_reasoning_effort"), str):
            saved_effort = parsed["model_reasoning_effort"].strip()
    except Exception:
        pass

def resolve(env_val: str, saved_val: str, stamp_path: pathlib.Path) -> str:
    has_last = stamp_path.exists()
    last_val = stamp_path.read_text(encoding="utf-8").strip() if has_last else None
    changed = has_last and (env_val != last_val)
    if changed:
        return env_val
    return saved_val or env_val

eff_model = resolve(env_model, saved_model, last_model_path)
eff_effort = resolve(env_effort, saved_effort, last_effort_path)

header = []
if eff_model:
    header.append(f"model = {json.dumps(eff_model)}")
if eff_effort:
    header.append(f"model_reasoning_effort = {json.dumps(eff_effort)}")
body = gen_path.read_text(encoding="utf-8")
out = ("\n".join(header) + "\n" + body) if header else body
cfg_path.write_text(out, encoding="utf-8")

for p, val in ((last_model_path, env_model), (last_effort_path, env_effort)):
    p.write_text(val, encoding="utf-8")
    os.chmod(p, 0o600)
PYEOF
  else
    cp "$GEN/codex/config.toml" "$HOME/.codex/config.toml"
  fi
fi

if [ "$agent" = claude ]; then
  python3 - "$HOME/.claude/settings.json" "$HOME/.aivory" <<'PYEOF'
import json, os, pathlib, sys

cfg_path = pathlib.Path(sys.argv[1])
aivory_dir = pathlib.Path(sys.argv[2])
last_model_path = aivory_dir / "last-profile-model"
last_effort_path = aivory_dir / "last-profile-effort"

env_model = os.environ.get("MODEL", "").strip()
env_effort = os.environ.get("EFFORT", "").strip()

data = {}
existed = cfg_path.is_file()
if existed:
    try:
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
    except Exception:
        data = {}

def resolve_key(key: str, env_val: str, stamp_path: pathlib.Path) -> bool:
    has_last = stamp_path.exists()
    last_val = stamp_path.read_text(encoding="utf-8").strip() if has_last else None
    changed = has_last and (env_val != last_val)
    raw_saved = data.get(key)
    saved_val = raw_saved.strip() if isinstance(raw_saved, str) else ""
    if changed:
        eff_val = env_val
    else:
        eff_val = saved_val or env_val
    if eff_val:
        if data.get(key) != eff_val:
            data[key] = eff_val
            return True
        return False
    if changed and key in data:
        del data[key]
        return True
    return False

dirty = False
dirty |= resolve_key("model", env_model, last_model_path)
dirty |= resolve_key("effortLevel", env_effort, last_effort_path)

if dirty:
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(cfg_path, 0o600)

for p, val in ((last_model_path, env_model), (last_effort_path, env_effort)):
    p.write_text(val, encoding="utf-8")
    os.chmod(p, 0o600)
PYEOF
fi

if [ -f "$GEN/agy/mcp_config.json" ]; then
  install -m 0644 "$GEN/agy/mcp_config.json" "$HOME/.gemini/config/mcp_config.json"
fi
if [ -f "$GEN/agy/hooks.json" ]; then
  install -m 0644 "$GEN/agy/hooks.json" "$HOME/.gemini/config/hooks.json"
fi
write_opencode_config() {
  [ -f "$GEN/opencode/opencode.json" ] || return 0
  python3 - "$GEN/opencode/opencode.json" "$HOME/.config/opencode/opencode.json" <<'PYEOF'
import json, os, pathlib, sys

gen_path = pathlib.Path(sys.argv[1])
cfg_path = pathlib.Path(sys.argv[2])
data = json.loads(gen_path.read_text(encoding="utf-8"))

if os.environ.get("AIVORY_STRATA") == "1":
    sport = os.environ.get("AIVORY_STRATA_PORT", "8080").strip() or "8080"
    smodel = os.environ.get("AIVORY_STRATA_MODEL", "").strip() or "strata-local"
    providers = dict(data.get("provider") or {})
    providers["strata"] = {
        "npm": "@ai-sdk/openai-compatible",
        "name": "Strata (local)",
        "options": {
            "baseURL": f"http://127.0.0.1:{sport}/v1",
            "apiKey": "strata-local",
        },
        "models": {
            smodel: {
                "name": f"Strata ({smodel})",
            }
        },
    }
    data["provider"] = providers
    data["model"] = f"strata/{smodel}"
else:
    env_model = os.environ.get("MODEL", "").strip()
    if env_model:
        data["model"] = env_model

cfg_path.parent.mkdir(parents=True, exist_ok=True)
cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
os.chmod(cfg_path, 0o644)
PYEOF
}
[ "$agent" != opencode ] || {
  write_opencode_config
  [ "${AIVORY_STRATA:-0}" != "1" ] || export OPENCODE_DISABLE_AUTOUPDATE=true
}

if [ "${AIVORY_SSH_ENABLED:-0}" = "1" ] && [ -f "$GEN/ssh/client_config" ]; then
  mkdir -p "$HOME/.ssh"
  chmod 700 "$HOME/.ssh"
  install -m 0600 "$GEN/ssh/client_config" "$HOME/.ssh/config"
  [ -e "$HOME/.ssh/known_hosts" ] || ( umask 077; : > "$HOME/.ssh/known_hosts" )
fi

# API keys saved by the first login (personal, kept in the agent's home volume).
anthropic_key_file="$HOME/.aivory/anthropic_api_key"
if [ "$agent" = claude ] && [ -s "$anthropic_key_file" ]; then
  ANTHROPIC_API_KEY=$(cat "$anthropic_key_file")
  export ANTHROPIC_API_KEY
fi
gemini_key_file="$HOME/.aivory/gemini_api_key"
agy_oauth_file="$HOME/.aivory/agy_oauth"
if [ "$agent" = agy ] && [ -s "$gemini_key_file" ]; then
  GEMINI_API_KEY=$(cat "$gemini_key_file")
  export GEMINI_API_KEY
fi
write_agy_settings() {
  [ -f "$GEN/agy/settings.json" ] || return 0
  python3 - "$GEN/agy/settings.json" "$HOME/.aivory/agy-settings.json" "$HOME/.gemini/antigravity-cli/settings.json" "$HOME/.aivory" <<'PYEOF'
import json, os, pathlib, sys

gen_path = pathlib.Path(sys.argv[1])
aivory_cfg = pathlib.Path(sys.argv[2])
cli_cfg = pathlib.Path(sys.argv[3])
aivory_dir = pathlib.Path(sys.argv[4])
last_model_path = aivory_dir / "last-profile-model"
last_effort_path = aivory_dir / "last-profile-effort"

env_model = os.environ.get("MODEL", "").strip()
env_effort = os.environ.get("EFFORT", "").strip()

candidates = []
for idx, path in enumerate((aivory_cfg, cli_cfg)):
    if not path.is_file():
        continue
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            candidates.append((path.stat().st_mtime_ns, idx, loaded))
    except Exception:
        continue
candidates.sort(key=lambda item: (item[0], item[1]))

merged = {}
for _, _, d in candidates:
    merged.update(d)

def extract_saved_command_allows(cfg: dict) -> list[str]:
    perms = cfg.get("permissions")
    if not isinstance(perms, dict):
        return []
    raw_allow = perms.get("allow")
    if not isinstance(raw_allow, list):
        return []
    kept: list[str] = []
    for item in raw_allow:
        if not isinstance(item, str):
            continue
        if not (item.startswith("command(") and item.endswith(")")):
            continue
        inner = item[len("command("):-1].strip()
        if not inner or set(inner) <= {"*"}:
            continue
        if item not in kept:
            kept.append(item)
    return kept

saved_cmd_allows = extract_saved_command_allows(merged)

for protected in ("enableTerminalSandbox", "toolPermission", "permissions", "modelProvider"):
    merged.pop(protected, None)

def resolve_key(key: str, env_val: str, stamp_path: pathlib.Path) -> None:
    has_last = stamp_path.exists()
    last_val = stamp_path.read_text(encoding="utf-8").strip() if has_last else None
    changed = has_last and (env_val != last_val)
    raw_saved = merged.get(key)
    saved_val = raw_saved.strip() if isinstance(raw_saved, str) else ""
    eff_val = env_val if changed else (saved_val or env_val)
    if eff_val:
        merged[key] = eff_val
    elif changed:
        merged.pop(key, None)

resolve_key("model", env_model, last_model_path)
resolve_key("effort", env_effort, last_effort_path)

gen_data = json.loads(gen_path.read_text(encoding="utf-8"))
merged.update(gen_data)
if saved_cmd_allows:
    base_perms = merged.get("permissions")
    perms = dict(base_perms) if isinstance(base_perms, dict) else {}
    raw_gen_allow = perms.get("allow")
    allow_list = list(raw_gen_allow) if isinstance(raw_gen_allow, list) else []
    for rule in saved_cmd_allows:
        if rule not in allow_list:
            allow_list.append(rule)
    perms["allow"] = allow_list
    merged["permissions"] = perms
if os.environ.get("GEMINI_API_KEY"):
    merged["modelProvider"] = "gemini"

rendered = json.dumps(merged, indent=2) + "\n"
for target in (aivory_cfg, cli_cfg):
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered, encoding="utf-8")
    os.chmod(target, 0o644)

for p, val in ((last_model_path, env_model), (last_effort_path, env_effort)):
    p.write_text(val, encoding="utf-8")
    os.chmod(p, 0o600)
PYEOF
}
[ "$agent" != agy ] || write_agy_settings

# --- 3. Port forwards to enabled sidecars on localhost -------------------------
start_forwards() {
  local f lport host rport
  [ -n "${AIVORY_SIDECARS:-}" ] || return 0
  command -v socat >/dev/null 2>&1 || return 0
  for f in ${AIVORY_FORWARDS:-}; do
    IFS=: read -r lport host rport <<< "$f"
    [[ $lport =~ ^[0-9]+$ && $rport =~ ^[0-9]+$ && $host =~ ^[A-Za-z0-9.-]+$ ]] ||
      { say "WARNING: bad AIVORY_FORWARDS entry '$f'"; continue; }
    case " $AIVORY_SIDECARS " in *" $host "*) ;; *) continue ;; esac
    setsid socat "TCP4-LISTEN:$lport,bind=127.0.0.1,fork,reuseaddr" "TCP:$host:$rport" >/dev/null 2>&1 &
    if [ -r /proc/net/if_inet6 ]; then
      setsid socat "TCP6-LISTEN:$lport,bind=[::1],ipv6only=1,fork,reuseaddr" "TCP:$host:$rport" >/dev/null 2>&1 &
    fi
  done
}

# --- 3b. Local host Strata inference bridge on localhost -----------------------
start_strata() {
  [ "${AIVORY_STRATA:-0}" = "1" ] || return 0
  local sport="${AIVORY_STRATA_PORT:-8080}"
  local ssock="${AIVORY_STRATA_SOCK:-}"
  if [ "${AIVORY_INTERNET_ACCESS:-0}" = "0" ]; then
    unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy
  fi
  if [ -n "$ssock" ] && [ -S "$ssock" ] && command -v socat >/dev/null 2>&1; then
    [[ $sport =~ ^[0-9]+$ ]] || { say "ERROR: invalid AIVORY_STRATA_PORT '$sport'"; exit 1; }
    setsid socat "TCP4-LISTEN:$sport,bind=127.0.0.1,fork,reuseaddr" "UNIX-CONNECT:$ssock" >/dev/null 2>&1 &
    if [ -r /proc/net/if_inet6 ]; then
      setsid socat "TCP6-LISTEN:$sport,bind=[::1],ipv6only=1,fork,reuseaddr" "UNIX-CONNECT:$ssock" >/dev/null 2>&1 &
    fi
    for _ in $(seq 20); do
      if python3 -c 'import socket,sys; s=socket.create_connection(("127.0.0.1", int(sys.argv[1])), 0.2); s.close()' "$sport" 2>/dev/null; then
        break
      fi
      sleep 0.1
    done
  else
    say "WARNING: Strata bridge socket '$ssock' is not available"
  fi
  case "$agent" in
    claude)
      export ANTHROPIC_BASE_URL="http://127.0.0.1:${sport}"
      export ANTHROPIC_AUTH_TOKEN="strata-local"
      export ANTHROPIC_API_KEY="${ANTHROPIC_API_KEY:-strata-local}"
      if [ -n "${AIVORY_STRATA_MODEL:-}" ]; then
        export ANTHROPIC_MODEL="${AIVORY_STRATA_MODEL}"
      fi ;;
    codex)
      export OPENAI_BASE_URL="http://127.0.0.1:${sport}/v1"
      export OPENAI_API_KEY="${OPENAI_API_KEY:-strata-local}" ;;
    opencode)
      export OPENCODE_DISABLE_AUTOUPDATE=true
      write_opencode_config ;;
  esac
}

# --- 4. Virtual display for live browser (`aivory browser`) --------------------
BROWSER_DIR=/var/lib/aivory-browser
start_browser() {
  [ "${AIVORY_BROWSER_ENABLED:-0}" = "1" ] || return 0
  local slowmo="${AIVORY_BROWSER_SLOWMO:-${BROWSER_SLOWMO:-400}}" sock="$BROWSER_DIR/vnc.sock"
  [[ $slowmo =~ ^[0-9]+$ ]] || slowmo=400
  printf 'AIVORY_BROWSER_SLOWMO=%s\nAIVORY_BROWSER_RECORD=%s\n' \
    "$slowmo" "$([ "${AIVORY_BROWSER_RECORD:-}" = 1 ] && echo 1)" > "$HOME/.aivory/browser.env"
  [ "${AIVORY_BROWSER:-0}" = "1" ] || return 0
  if [ ! -w "$BROWSER_DIR" ]; then
    say "WARNING: $BROWSER_DIR is not writable: the browser stays headless (not visible)"
    return 0
  fi
  if [ -S "$sock" ] && python3 -c 'import socket,sys; socket.socket(socket.AF_UNIX).connect(sys.argv[1])' "$sock" 2>/dev/null; then
    say "WARNING: another aivory session of $agent is showing its browser: this one stays headless"
    return 0
  fi
  rm -f "$sock"
  setsid Xvnc :99 -geometry 1440x900 -depth 24 -nolisten tcp \
    -rfbunixpath "$sock" -rfbunixmode 0600 -SecurityTypes None -AlwaysShared \
    >"$HOME/.aivory/xvnc.log" 2>&1 < /dev/null &
  for _ in $(seq 50); do [ -S /tmp/.X11-unix/X99 ] && [ -S "$sock" ] && break; sleep 0.1; done
  if [ -S /tmp/.X11-unix/X99 ] && [ -S "$sock" ]; then
    export DISPLAY=:99
    local chrome waiting="$AV/browser/waiting.html"
    chrome=$(ls -d /opt/ms-playwright/chromium-*/chrome-linux*/chrome 2>/dev/null | head -1 || true)
    if [ -n "$chrome" ] && [ -f "$waiting" ]; then
      env -u HTTPS_PROXY -u HTTP_PROXY -u https_proxy -u http_proxy \
          -u WAYLAND_DISPLAY -u XDG_SESSION_TYPE -u AIVORY_CLIPBOARD_SOCK \
        setsid "$chrome" --no-sandbox --test-type --disable-infobars --no-proxy-server \
          --no-first-run --no-default-browser-check --disable-dev-shm-usage --disable-gpu \
          --disable-extensions --disable-sync --disable-features=Translate,MediaRouter --lang=en-US \
          --user-data-dir=/tmp/aivory-waiting-profile \
          --window-position=0,0 --window-size=1440,900 \
          --app="data:text/html;charset=utf-8;base64,$(base64 -w0 "$waiting")" \
          >"$HOME/.aivory/waiting.log" 2>&1 < /dev/null &
    fi
  else
    say "WARNING: the browser display did not start (see ~/.aivory/xvnc.log): the browser stays headless"
  fi
}

# --- 5. Multi-repo session git (one isolated baseline per rw repo) -------------
session_git_repo() {
  local repo_name=$1
  local repo_root=${2:-$WORKSPACE/$repo_name}
  local gdir="$SESSION_GIT_ROOT/$repo_name"
  local t0=$SECONDS first=0 max="${SESSION_GIT_MAX_FILE_MB:-10}"

  [ -d "$repo_root" ] || return 0
  mkdir -p "$gdir"
  if [ ! -d "$gdir/objects" ]; then
    first=1
    GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" init -q -b session
    say "creating session git for '$repo_name'..."
  fi
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" config user.name "aivory session"
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" config user.email "session@aivory.invalid"
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" config core.logAllRefUpdates false
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" config core.looseCompression 1
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" config core.untrackedCache true
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" config core.hooksPath /dev/null
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" config commit.gpgsign false
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" config gc.auto 0
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" config advice.addIgnoredFile false
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" symbolic-ref HEAD refs/heads/session
  mkdir -p "$gdir/info"
  {
    echo "# GENERATED at every session start by aivory"
    printf '%s\n' '__pycache__/' '*.pyc' 'node_modules/' '.git/'
    # Masked paths inside this repository only.
    awk -F'\t' -v prefix="$repo_root/" '
      ($1=="D"||$1=="F") && index($2, prefix)==1 {
        p = substr($2, length(prefix))
        gsub(/[][*?\\]/, "\\\\&", p)
        print p
      }
    ' "$MASKS"
    # Large files.
    find "$repo_root" -xdev -type f -size "+${max}M" -printf '/%P\n' 2>/dev/null | sed 's/[][*?\\]/\\&/g'
  } > "$gdir/info/exclude"

  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" update-ref -d refs/heads/session 2>/dev/null || true
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" add -A >/dev/null 2>&1 ||
    say "WARNING: session git [$repo_name]: some files could not be added"
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" commit -q --allow-empty \
    -m "session baseline $(date '+%Y-%m-%d %H:%M')" >/dev/null 2>&1 ||
    { say "WARNING: could not create session git baseline for '$repo_name'"; return 0; }
  GIT_DIR="$gdir" GIT_WORK_TREE="$repo_root" "$REAL_GIT" prune --expire=now >/dev/null 2>&1 || true
  [ "$first" -eq 0 ] && [ $((SECONDS - t0)) -lt 5 ] ||
    say "session git ready for '$repo_name' ($((SECONDS - t0))s)"
}

session_git_all() {
  [ "$git_mode" = "session" ] || return 0
  [ -n "${AIVORY_REPOS:-}" ] || [ -s "$GEN/repos.tsv" ] || return 0
  mkdir -p "$SESSION_GIT_ROOT"
  exec 9>>"$HOME/.aivory/session-git.lock"
  if ! flock -xn 9; then
    flock -s 9
    say "another aivory session of $agent is running: keeping its session git baselines"
    return 0
  fi
  while IFS=$'\t' read -r rname rmode rpath; do
    if [ "$rmode" = "rw" ] && [ -n "$rname" ]; then
      session_git_repo "$rname" "$rpath"
    fi
  done < <(repo_entries)
  flock -s 9
}

# --- 6. Agent command & login --------------------------------------------------
agent_cmd() {
  case "$agent" in
    codex)
      cmd=(codex) ;;
    claude)
      cmd=(claude) ;;
    agy)
      cmd=(agy)
      [ "${AIVORY_INNER_SANDBOX:-1}" = "1" ] && cmd+=(--sandbox)
      cmd+=(--settings "$HOME/.aivory/agy-settings.json") ;;
    opencode)
      cmd=(opencode) ;;
    *)
      say "ERROR: unknown agent '$agent' (claude | codex | agy | opencode)"
      exit 1 ;;
  esac
}

logged_in() {
  case "$agent" in
    codex)    [ "${AIVORY_STRATA:-0}" = "1" ] || codex login status >/dev/null 2>&1 ;;
    claude)   [ -n "${ANTHROPIC_API_KEY:-}" ] || [ -s "$HOME/.claude/.credentials.json" ] ;;
    agy)      [ -n "${GEMINI_API_KEY:-}" ] || [ -e "$agy_oauth_file" ] ;;
    opencode) [ "${AIVORY_STRATA:-0}" = "1" ] || [ -s "$HOME/.local/share/opencode/auth.json" ] || [ -n "${OPENAI_API_KEY:-}" ] || [ -n "${ANTHROPIC_API_KEY:-}" ] || [ -n "${OPENROUTER_API_KEY:-}" ] ;;
  esac
}

do_login() {
  local key=""
  if [ ! -t 0 ]; then
    say "ERROR: login needs a terminal."
    exit 1
  fi
  case "$agent" in
    codex)
      read -r -s -p "OpenAI API key (empty to log in with a ChatGPT account): " key; echo
      if [ -n "$key" ]; then
        printf '%s\n' "$key" | codex login --with-api-key
      else
        codex login --device-auth
      fi ;;
    claude)
      read -r -s -p "Anthropic API key (empty to log in with a Claude account): " key; echo
      if [ -n "$key" ]; then
        ( umask 077; printf '%s\n' "$key" > "$anthropic_key_file" )
        export ANTHROPIC_API_KEY="$key"
        echo "API key saved."
      else
        rm -f "$anthropic_key_file"; unset ANTHROPIC_API_KEY
        echo "Claude will ask you to log in when it starts (/login)."
      fi ;;
    agy)
      read -r -s -p "Gemini API key (empty to log in with a Google account): " key; echo
      if [ -n "$key" ]; then
        ( umask 077; printf '%s\n' "$key" > "$gemini_key_file" )
        rm -f "$agy_oauth_file"
        export GEMINI_API_KEY="$key"
        write_agy_settings
        echo "API key saved."
      else
        rm -f "$gemini_key_file"; unset GEMINI_API_KEY
        : > "$agy_oauth_file"
        write_agy_settings
        echo "Antigravity will ask you to log in when it starts."
      fi ;;
    opencode)
      echo "OpenCode supports cloud providers via 'opencode auth login' or offline local Strata via 'aivory opencode --strata'."
      opencode auth login || true ;;
  esac
}

agent_cmd
case "$mode" in
  doctor)
    start_forwards; start_strata; session_git_all
    exec bash "$AV/container/doctor.sh" ;;
  login)
    do_login
    if [ "$agent" = claude ] && ! logged_in; then exec "${cmd[@]}"; fi
    if [ "$agent" = agy ] && [ -z "${GEMINI_API_KEY:-}" ]; then exec "${cmd[@]}"; fi ;;
  shell)
    start_forwards; start_strata; session_git_all; start_browser
    exec bash ;;
  run)
    start_forwards; start_strata; session_git_all; start_browser
    exec "$@" ;;
  agent)
    if [ "$agent" = agy ]; then
      for a in "$@"; do
        case "$a" in
          --dangerously-skip-permissions|--dangerously-skip-permissions=*)
            say "ERROR: --dangerously-skip-permissions is disabled in this sandbox."
            exit 1 ;;
        esac
      done
    fi
    start_forwards; start_strata; session_git_all; start_browser
    if ! logged_in; then
      echo "You are not logged in to $agent yet."
      do_login
    fi
    exec "${cmd[@]}" "$@" ;;
  *)
    say "ERROR: unknown mode '$mode'"
    exit 1 ;;
esac
