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

# Real .git directories must never expose content in any mounted repo.
for entry in ${AIVORY_REPOS:-}; do
  rname="${entry%%:*}"
  [ -n "$rname" ] || continue
  if [ -d "$WORKSPACE/$rname/.git" ] && [ -n "$(ls -A "$WORKSPACE/$rname/.git" 2>/dev/null)" ]; then
    say "REAL GIT HISTORY VISIBLE: $WORKSPACE/$rname/.git"
    bad=1
  fi
done
if [ "$bad" -ne 0 ]; then
  say "ERROR: the sandbox mounts are not as expected, refusing to start."
  exit 1
fi

# --- 2. Generated configuration & instructions ---------------------------------
mkdir -p "$HOME/.codex" "$HOME/.claude" "$HOME/.gemini/config" "$HOME/.gemini/antigravity-cli" "$HOME/.aivory"
chmod 700 "$HOME/.aivory"

if [ -f "$GEN/AGENTS.md" ]; then
  install -m 0644 "$GEN/AGENTS.md" "$HOME/.codex/AGENTS.md"
  install -m 0644 "$GEN/AGENTS.md" "$HOME/.claude/CLAUDE.md"
  install -m 0644 "$GEN/AGENTS.md" "$HOME/.gemini/GEMINI.md"
  install -m 0644 "$GEN/AGENTS.md" "$HOME/.gemini/AGENTS.md"
fi

if [ -f "$GEN/codex/config.toml" ]; then
  {
    if [ "$agent" = codex ]; then
      [ -z "${MODEL:-}" ]  || printf 'model = "%s"\n' "$MODEL"
      [ -z "${EFFORT:-}" ] || printf 'model_reasoning_effort = "%s"\n' "$EFFORT"
    fi
    cat "$GEN/codex/config.toml"
  } > "$HOME/.codex/config.toml"
fi

if [ -f "$GEN/agy/mcp_config.json" ]; then
  install -m 0644 "$GEN/agy/mcp_config.json" "$HOME/.gemini/config/mcp_config.json"
fi
if [ -f "$GEN/agy/hooks.json" ]; then
  install -m 0644 "$GEN/agy/hooks.json" "$HOME/.gemini/config/hooks.json"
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
  if [ -n "${GEMINI_API_KEY:-}" ]; then
    jq '. + {modelProvider: "gemini"}' "$GEN/agy/settings.json" > "$HOME/.aivory/agy-settings.json"
  else
    cp "$GEN/agy/settings.json" "$HOME/.aivory/agy-settings.json"
  fi
  install -m 0644 "$HOME/.aivory/agy-settings.json" "$HOME/.gemini/antigravity-cli/settings.json"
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
          --disable-extensions --disable-sync --disable-features=Translate,MediaRouter --lang=it-IT \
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
  local repo_root="$WORKSPACE/$repo_name"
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
  [ "${AIVORY_SESSION_GIT:-1}" = "1" ] || return 0
  [ -n "${AIVORY_REPOS:-}" ] || return 0
  mkdir -p "$SESSION_GIT_ROOT"
  exec 9>>"$HOME/.aivory/session-git.lock"
  if ! flock -xn 9; then
    flock -s 9
    say "another aivory session of $agent is running: keeping its session git baselines"
    return 0
  fi
  for entry in ${AIVORY_REPOS:-}; do
    rname="${entry%%:*}"
    rmode="${entry#*:}"
    if [ "$rmode" = "rw" ] && [ -n "$rname" ]; then
      session_git_repo "$rname"
    fi
  done
  flock -s 9
}

# --- 6. Agent command & login --------------------------------------------------
agent_cmd() {
  case "$agent" in
    codex)
      cmd=(codex) ;;
    claude)
      cmd=(claude)
      [ -z "${MODEL:-}" ]  || cmd+=(--model "$MODEL")
      [ -z "${EFFORT:-}" ] || cmd+=(--effort "$EFFORT") ;;
    agy)
      cmd=(agy --sandbox --settings "$HOME/.aivory/agy-settings.json")
      [ -z "${MODEL:-}" ]  || cmd+=(--model "$MODEL")
      [ -z "${EFFORT:-}" ] || cmd+=(--effort "$EFFORT") ;;
    *)
      say "ERROR: unknown agent '$agent' (claude | codex | agy)"
      exit 1 ;;
  esac
}

logged_in() {
  case "$agent" in
    codex)  codex login status >/dev/null 2>&1 ;;
    claude) [ -n "${ANTHROPIC_API_KEY:-}" ] || [ -s "$HOME/.claude/.credentials.json" ] ;;
    agy)    [ -n "${GEMINI_API_KEY:-}" ] || [ -e "$agy_oauth_file" ] ;;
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
  esac
}

agent_cmd
case "$mode" in
  doctor)
    start_forwards; session_git_all
    exec bash "$AV/container/doctor.sh" ;;
  login)
    do_login
    if [ "$agent" = claude ] && ! logged_in; then exec "${cmd[@]}"; fi
    if [ "$agent" = agy ] && [ -z "${GEMINI_API_KEY:-}" ]; then exec "${cmd[@]}"; fi ;;
  shell)
    start_forwards; session_git_all; start_browser
    exec bash ;;
  run)
    start_forwards; session_git_all; start_browser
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
    start_forwards; session_git_all; start_browser
    if ! logged_in; then
      echo "You are not logged in to $agent yet."
      do_login
    fi
    exec "${cmd[@]}" "$@" ;;
  *)
    say "ERROR: unknown mode '$mode'"
    exit 1 ;;
esac
