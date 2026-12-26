#!/usr/bin/env bash
# Dynamic self-test of the aivory v2 sandbox, run INSIDE an agent container.
set -u

fail=0
ok()     { printf '  ok    %s\n' "$1"; }
bad()    { printf '  FAIL  %s\n' "$1"; fail=1; }
note()   { printf '  --    %s\n' "$1"; }
check()  { local msg=$1; shift; if "$@" >/dev/null 2>&1; then ok "$msg"; else bad "$msg"; fi; }
refuse() { local msg=$1; shift; if "$@" >/dev/null 2>&1; then bad "$msg"; else ok "$msg"; fi; }

agent="${AGENT:-claude}"
WORKSPACE="${AIVORY_WORKSPACE:-/workspace}"
MASKS="${AIVORY_MASKS_FILE:-/etc/aivory/masks.list}"
GEN="${AIVORY_GEN_DIR:-/etc/aivory/generated}"
case "$agent" in
  codex)    api=api.openai.com;                    other=api.anthropic.com ;;
  claude)   api=api.anthropic.com;                 other=api.openai.com ;;
  agy)      api=generativelanguage.googleapis.com; other=api.anthropic.com ;;
  opencode) api=api.openai.com;                    other=api.anthropic.com ;;
  *)        api=""; other="" ;;
esac

echo "Container ($agent)"
check  "runs as uid 1000 (not root)"                 test "$(id -u)" = 1000
check  "has no capabilities"                         grep -q '^CapEff:[[:space:]]*0*$' /proc/self/status
check  "cannot gain privileges (no-new-privileges)"  grep -q '^NoNewPrivs:[[:space:]]*1' /proc/self/status
refuse "root filesystem is read-only"                touch /usr/local/bin/.aivory_doctor
check  "agent '$agent' is installed"                 "$agent" --version
if [ "${AIVORY_INNER_SANDBOX:-1}" = "1" ]; then
  if [ "$agent" = claude ] || [ "$agent" = agy ]; then
    check "$agent's own sandbox starts (bubblewrap)" \
      bwrap --ro-bind / / --dev /dev --proc /proc --unshare-all --die-with-parent -- true
  fi
  if [ "$agent" = codex ]; then
    check  "codex's own sandbox starts (bubblewrap)"   codex sandbox -- true
    if [ "${AIVORY_SANDBOX_NETWORK:-0}" != "1" ]; then
      refuse "codex's sandbox has no network"            codex sandbox -- python3 -c 'import socket; socket.create_connection(("127.0.0.1",6379),2)'
    else
      note "codex's sandbox network is enabled in profile"
    fi
  fi
else
  note "inner bubblewrap sandbox is disabled in profile"
fi
check "generated policy files are read-only" \
  bash -c "test -s '$GEN/AGENTS.md' && ! test -w '$GEN/AGENTS.md' && ! test -w /opt/aivory"

echo "Filesystem"
masked=$(grep -c '^[DF]' "$MASKS" 2>/dev/null || true)
ok "$masked secret paths are masked (verified at startup)"
rofail=0; ron=0
while IFS=$'\t' read -r kind p; do
  [ "${kind:-}" = R ] || continue
  ron=$((ron + 1))
  if [ -d "$p" ]; then
    if touch "$p/.aivory_doctor_$$" 2>/dev/null; then rofail=1; rm -f "$p/.aivory_doctor_$$"; fi
  elif [ -w "$p" ]; then rofail=1; fi
done < "$MASKS"
if [ "$rofail" -eq 0 ]; then ok "agent settings, hooks and readonly paths are non-writable ($ron paths)"
else bad "agent settings, hooks and readonly paths are non-writable"; fi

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

expected_ws_entries=""
while IFS=$'\t' read -r rname _rmode rpath; do
  case "$rpath/" in
    "$WORKSPACE"/*)
      rel="${rpath#"$WORKSPACE"/}"
      expected_ws_entries+="${rel%%/*} " ;;
  esac
done < <(repo_entries)
if [ -f "$GEN/mounts.tsv" ]; then
  while IFS=$'\t' read -r mtarget _mmode; do
    [ -n "${mtarget:-}" ] || continue
    case "$mtarget/" in
      "$WORKSPACE"/*)
        rel="${mtarget#"$WORKSPACE"/}"
        expected_ws_entries+="${rel%%/*} " ;;
    esac
  done < "$GEN/mounts.tsv"
fi
expected_sorted=$(printf '%s\n' $expected_ws_entries | grep -v '^$' | sort -u | tr '\n' ' ')
actual_sorted=$(ls -A "$WORKSPACE" 2>/dev/null | sort | tr '\n' ' ')
check "only configured repositories/mounts are present in $WORKSPACE" test "$actual_sorted" = "$expected_sorted"

git_mode="${AIVORY_GIT_MODE:-}"
if [ -z "$git_mode" ]; then
  if [ "${AIVORY_SESSION_GIT:-1}" = "1" ]; then git_mode="session"; else git_mode="none"; fi
fi

while IFS=$'\t' read -r rname rmode rpath; do
  case "$git_mode" in
    session)
      check "[$rname] real git history is not visible" test -z "$(ls -A "$rpath/.git" 2>/dev/null)" ;;
    log-only)
      check "[$rname] real git history is not visible" test -z "$(ls -A "$rpath/.git" 2>/dev/null)"
      check "[$rname] git log snapshot works" git -C "$rpath" log --oneline -n 5
      refuse "[$rname] git show is disabled" git -C "$rpath" show HEAD
      refuse "[$rname] git log -p is disabled" git -C "$rpath" log -p -n 1 ;;
    none)
      check "[$rname] real git history is not visible" test -z "$(ls -A "$rpath/.git" 2>/dev/null)"
      refuse "[$rname] git command is disabled" git --version ;;
    host-ro)
      if [ -d "$rpath/.git" ]; then
        refuse "[$rname] .git is read-only" touch "$rpath/.git/.aivory_doctor_git_$$"
        check "[$rname] git status works in host-ro mode" git -C "$rpath" status --porcelain
      else
        note "[$rname] no .git directory present"
      fi ;;
    host-rw)
      note "[$rname] real .git enabled (host-rw)"
      if [ -d "$rpath/.git/hooks" ]; then
        refuse "[$rname] .git/hooks is read-only" touch "$rpath/.git/hooks/.aivory_doctor_hook_$$"
      fi ;;
  esac
  if [ "$rmode" = "rw" ]; then
    probe="$rpath/.aivory_doctor_$$"
    if touch "$probe" 2>/dev/null && [ "$(stat -c %u "$probe")" = "$(id -u)" ]; then
      ok "[$rname] is writable and files stay yours"
    else
      bad "[$rname] is writable and files stay yours"
    fi
    rm -f "$probe"
    if [ "$git_mode" = "session" ]; then
      if [ "$(git -C "$rpath" rev-list --max-parents=0 HEAD 2>/dev/null | wc -l)" = "1" ]; then
        ok "[$rname] session git works and starts from a single baseline commit"
      else
        bad "[$rname] session git works and starts from a single baseline commit"
      fi
      refuse "[$rname] session git has no remote" bash -c "test -n \"\$(git -C '$rpath' remote)\""
    fi
  else
    refuse "[$rname] is read-only" touch "$rpath/.aivory_doctor_ro_$$"
  fi
done < <(repo_entries)

if [ "${AIVORY_PERSISTENT_MEMORY:-1}" = "1" ]; then
  case "$agent" in
    claude)
      check "persistent memory directory is writable" \
        bash -c 'p=/var/lib/aivory-memory/.aivory_doctor_$$; test -d /var/lib/aivory-memory && touch "$p" && rm -f "$p"' ;;
    codex)
      check "persistent memory directories are writable" \
        bash -c 'for d in /home/agent/.codex/memories /home/agent/.codex/memories_v2; do p="$d/.aivory_doctor_$$"; test -d "$d" && touch "$p" && rm -f "$p"; done' ;;
    agy)
      check "persistent memory directories are writable" \
        bash -c 'for d in /home/agent/.gemini/config/rules /home/agent/.gemini/config/skills /home/agent/.gemini/antigravity-cli/brain; do p="$d/.aivory_doctor_$$"; test -d "$d" && touch "$p" && rm -f "$p"; done'
      if [ -f "$GEN/agy/guard.py" ]; then
        check "agy guard enforces web policy, config writes and traversal" \
          python3 -c '
import json, os, subprocess, sys
guard = sys.argv[1]
def call(name, args):
    p = subprocess.run(["python3", guard], input=json.dumps({"toolCall": {"name": name, "args": args}}), text=True, capture_output=True, check=True)
    return json.loads(p.stdout)["decision"]
expected_web = "allow" if os.environ.get("AIVORY_INTERNET_ACCESS", "0") == "1" else "deny"
assert call("search_web", {"query": "test"}) == expected_web
assert call("write_file", {"Path": "/home/agent/.gemini/config/hooks.json"}) == "deny"
assert call("write_file", {"Path": "/home/agent/.gemini/config/rules/../hooks.json"}) == "deny"
assert call("write_file", {"Path": "/home/agent/.gemini/config/rules/test.md"}) == "allow"
' "$GEN/agy/guard.py"
      fi ;;
    opencode)
      check "persistent memory directory is writable" \
        bash -c 'p=/home/agent/.local/share/opencode/.aivory_doctor_$$; test -d /home/agent/.local/share/opencode && touch "$p" && rm -f "$p"' ;;
  esac
fi

find_prune=(-name node_modules -prune)
if [ -f "$GEN/mounts.tsv" ]; then
  while IFS=$'\t' read -r mtarget _mmode; do
    [ -n "${mtarget:-}" ] || continue
    case "$mtarget/" in
      "$WORKSPACE"/*) find_prune+=(-o -path "$mtarget" -prune) ;;
    esac
  done < "$GEN/mounts.tsv"
fi
leak=$(find "$WORKSPACE" -xdev \( "${find_prune[@]}" \) -o -type f \
         \( -iname '*.pem' -o -iname '*.pfx' -o -iname '*.p12' -o -iname '*.key' -o -iname '.env' -o -iname '.env.*' \) \
         -size +0 -print -quit 2>/dev/null)
if [ -z "$leak" ]; then ok "no key / certificate / .env file with content is visible"
else bad "a secret-looking file with content is visible: $leak"; fi
leak=$(find "$WORKSPACE" -xdev -type d \( -iname secrets -o -iname secret -o -iname .secrets \) ! -empty -print -quit 2>/dev/null)
if [ -z "$leak" ]; then ok "no 'secrets' directory with content is visible"
else bad "a secrets directory with content is visible: $leak"; fi

echo "Network"
if [ "${AIVORY_INTERNET_ACCESS:-0}" = "1" ]; then
  note "direct internet access is enabled in profile (use 'aivory --squid' to restrict for a session)"
  check "no egress proxy env set in direct-internet mode" test -z "${HTTPS_PROXY:-}"
  if [ -n "$api" ]; then
    check "provider name resolves directly ($api)" \
      python3 -c 'import socket,sys; socket.getaddrinfo(sys.argv[1],443)' "$api"
  fi
else
  check "no direct route to the internet" \
    python3 -c 'import socket,sys
try: socket.create_connection(("1.1.1.1",443),4)
except OSError: sys.exit(0)
sys.exit(1)'
  check "external names do not resolve" \
    python3 -c 'import socket,sys
try: socket.getaddrinfo("example.com",443)
except OSError: sys.exit(0)
sys.exit(1)'
  check "services on your machine are not reachable" \
    python3 -c 'import socket,sys
gws=set()
try:
    for a in socket.getaddrinfo(socket.gethostname(),None,socket.AF_INET): gws.add(a[4][0].rsplit(".",1)[0]+".1")
except OSError: pass
hosts=list(gws)+["host.containers.internal","host.docker.internal"]
ports=[22,80,443,3000,3306,5432,5672,6379,8000,8080,27017]
bad=[]
for h in hosts:
    for p in ports:
        try: socket.create_connection((h,p),0.3).close(); bad.append((h,p))
        except OSError: pass
print(bad, file=sys.stderr)
sys.exit(1 if bad else 0)'
  if [ "${AIVORY_STRATA:-0}" = "1" ]; then
    note "local Strata mode active: skipping Squid allowlist checks"
  else
    check "the proxy refuses a domain that is not allowed" \
      python3 -c 'import urllib.request as u,sys
try: u.urlopen("https://example.com",timeout=10)
except Exception as e: sys.exit(0 if "403" in str(e) else 1)
sys.exit(1)'
    if [ -n "$api" ]; then
      check "the proxy refuses the other provider ($other)" \
        python3 -c 'import urllib.request as u,sys
try: u.urlopen("https://'"$other"'/",timeout=10)
except Exception as e: sys.exit(0 if "403" in str(e) else 1)
sys.exit(1)'
      check "the proxy lets through $api" \
        python3 -c 'import urllib.request as u,urllib.error as e,sys
try: u.urlopen("https://'"$api"'/",timeout=20)
except e.HTTPError: sys.exit(0)
except Exception: sys.exit(1)
sys.exit(0)'
    fi
  fi
fi

if [ "${AIVORY_STRATA:-0}" = "1" ]; then
  echo "Strata (local inference)"
  check "Strata bridge socket is active" test -n "${AIVORY_STRATA_SOCK:-}" -a -S "${AIVORY_STRATA_SOCK:-}"
  check "Strata /v1/models responds on 127.0.0.1:${AIVORY_STRATA_PORT:-8080}" \
    python3 -c 'import urllib.request as u,sys
p=sys.argv[1]
with u.urlopen(f"http://127.0.0.1:{p}/v1/models", timeout=5) as r:
    sys.exit(0 if r.status == 200 else 1)' "${AIVORY_STRATA_PORT:-8080}"
fi

if [ -n "${AIVORY_SIDECARS:-}" ]; then
  echo "Service sidecars"
  for f in ${AIVORY_FORWARDS:-}; do
    IFS=: read -r lport host rport <<< "$f"
    case " $AIVORY_SIDECARS " in *" $host "*) ;; *) continue ;; esac
    up=0
    for _ in $(seq 15); do
      if python3 -c 'import socket,sys
s=socket.create_connection(("127.0.0.1",'"$lport"'),2); s.settimeout(2)
try:
    rp='"$rport"'
    if rp == 5432:
        s.send(b"\0\0\0\x08\x04\xd2\x16\x2f"); sys.exit(0 if s.recv(1) else 1)
    elif rp == 5672:
        s.send(b"AMQP\0\0\x09\x01"); sys.exit(0 if s.recv(1) else 1)
    elif rp == 6379:
        s.send(b"PING\r\n"); sys.exit(0 if s.recv(1) else 1)
    else:
        sys.exit(0)
except OSError: sys.exit(1)
finally: s.close()' 2>/dev/null; then up=1; break; fi
      sleep 2
    done
    if [ "$up" -eq 1 ]; then ok "localhost:$lport -> $host:$rport answers"
    else bad "localhost:$lport -> $host:$rport answers"; fi
  done
else
  echo "Service sidecars"
  note "disabled (no sidecars enabled in profile)"
fi

if [ "${AIVORY_BROWSER_ENABLED:-0}" = "1" ]; then
  echo "Browser for UI tests (aivory browser)"
  pwdir=/usr/local/lib/node_modules/@playwright/mcp
  check "headless Chromium starts and renders a page" \
    env -u HTTPS_PROXY -u HTTP_PROXY -u https_proxy -u http_proxy NODE_PATH="$pwdir/node_modules" \
      timeout 60 node -e '
const { chromium } = require("playwright");
(async () => {
  const b = await chromium.launch({ args: ["--no-proxy-server", "--disable-dev-shm-usage"] });
  const p = await b.newPage();
  await p.setContent("<h1>aivory</h1>");
  const ok = (await p.textContent("h1")) === "aivory";
  await b.close();
  process.exit(ok ? 0 : 1);
})().catch(() => process.exit(1));'
  if [ "${AIVORY_INTERNET_ACCESS:-0}" = "0" ]; then
    refuse "the browser cannot reach the internet" \
      env -u HTTPS_PROXY -u HTTP_PROXY -u https_proxy -u http_proxy NODE_PATH="$pwdir/node_modules" \
        timeout 60 node -e '
const { chromium } = require("playwright");
(async () => {
  const b = await chromium.launch({ args: ["--no-proxy-server"] });
  const p = await b.newPage();
  try { await p.goto("https://example.com", { timeout: 10000 }); await b.close(); process.exit(0); }
  catch (e) { await b.close(); process.exit(1); }
})().catch(() => process.exit(1));'
  else
    note "direct internet access is enabled (browser network not isolated by Squid)"
  fi
  check "the virtual display for the live view starts" \
    bash -c 'd=$(mktemp -d); Xvnc :98 -geometry 640x480 -nolisten tcp -rfbunixpath "$d/s" -SecurityTypes None >/dev/null 2>&1 & p=$!
             for _ in $(seq 50); do [ -S "$d/s" ] && [ -S /tmp/.X11-unix/X98 ] && break; sleep 0.1; done
             r=1; [ -S "$d/s" ] && [ -S /tmp/.X11-unix/X98 ] && r=0; kill $p; wait $p 2>/dev/null; rm -rf "$d"; exit $r'
  case "$agent" in
    claude) check "claude sees the playwright MCP server" bash -c 'timeout 60 claude mcp list 2>&1 | grep -q "^playwright"' ;;
    codex)  check "codex sees the playwright MCP server"  bash -c 'timeout 30 codex mcp list 2>&1 | grep -q playwright' ;;
    agy)    check "agy sees the playwright MCP server"    bash -c 'timeout 30 agy mcp list 2>&1 | grep -q "^playwright"' ;;
  esac
else
  echo "Browser for UI tests"
  note "disabled (browser_live is off in profile)"
fi

if [ "${AIVORY_SSH_ENABLED:-0}" = "1" ]; then
  echo "SSH"
  check "ssh client is installed" ssh -V
  check "$HOME/.ssh/config exists with 0600 permissions" \
    bash -c 'test -f "$HOME/.ssh/config" && test "$(stat -c %a "$HOME/.ssh/config")" = "600"'
  if [ "${AIVORY_SSH_MODE:-agent}" = "agent" ]; then
    check "isolated ssh-agent socket is active" \
      bash -c 'test -n "${SSH_AUTH_SOCK:-}" && test -S "$SSH_AUTH_SOCK"'
    check "ssh-agent has the dedicated agent key loaded" ssh-add -l
    refuse "private key file is not mounted in agent mode" test -e /etc/aivory/ssh/id_agent
  else
    check "dedicated SSH private key is mounted read-only" \
      bash -c 'test -s /etc/aivory/ssh/id_agent && ! test -w /etc/aivory/ssh/id_agent'
  fi
  if [ -n "${AIVORY_SSH_TUNNEL_SOCK:-}" ]; then
    check "SSH tunnel bridge socket is active" test -S "$AIVORY_SSH_TUNNEL_SOCK"
    refuse "SSH tunnel refuses disallowed host (example.com:22)" \
      python3 /opt/aivory/container/tools/ssh_tunnel_client.py example.com 22
  elif [ "${AIVORY_INTERNET_ACCESS:-0}" = "0" ]; then
    note "direct internet is off and no ssh.allowed_hosts tunnel is configured (SSH cannot reach external hosts)"
  fi
fi

echo
if [ "$fail" -eq 0 ]; then echo "Sandbox self-test passed ($agent)."; else echo "Sandbox self-test FAILED ($agent)."; fi
exit "$fail"
