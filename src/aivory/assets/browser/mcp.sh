#!/usr/bin/env bash
# aivory - the `playwright` MCP server of the agents (Claude Code:
# .claude/managed-mcp.json, Codex: .codex/config.toml, Antigravity:
# .agy/mcp_config.json). Started by the agent.
#
# The browser is Playwright's Chromium, inside the agent container:
#  - headed on the virtual display :99 when `aivory browser` started one
#    (the developer watches it through noVNC), headless otherwise;
#  - no proxy at all: it reaches only what the container reaches directly,
#    i.e. the services on localhost and nothing outside;
#  - only http(s) on localhost / 127.0.0.1 (Playwright's own guardrail, on top);
#  - the cursor overlay (cursor.js) shows where the agent moves and clicks.
#
# Settings of the session come from ~/.aivory/browser.env, written by the
# entrypoint: Codex starts MCP servers with a reduced environment.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
state=/var/lib/aivory-browser
# The configuration lives where the agent's own tools cannot write (~/.aivory).
conf="$HOME/.aivory/browser-mcp.json"
out=/tmp/aivory-browser
mkdir -p "$out"

AIVORY_BROWSER_SLOWMO=400 AIVORY_BROWSER_RECORD=""
# shellcheck disable=SC1090
[ -r "$HOME/.aivory/browser.env" ] && . "$HOME/.aivory/browser.env"
[[ $AIVORY_BROWSER_SLOWMO =~ ^[0-9]+$ ]] || AIVORY_BROWSER_SLOWMO=400

# Nothing of this process tree goes through the provider's proxy or clipboard bridge.
unset HTTPS_PROXY HTTP_PROXY https_proxy http_proxy ALL_PROXY all_proxy NO_PROXY no_proxy
unset WAYLAND_DISPLAY XDG_SESSION_TYPE AIVORY_CLIPBOARD_SOCK
export PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
export PATH=/usr/local/bin:/usr/bin:/bin

headless=true
if [ -S /tmp/.X11-unix/X99 ]; then
  export DISPLAY=:99
  headless=false
fi

record=null
if [ -n "$AIVORY_BROWSER_RECORD" ] && [ "$headless" = false ] && [ -w "$state" ]; then
  rec="$state/recordings/$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$rec"
  record=$(jq -n --arg d "$rec" '{dir: $d, size: {width: 1440, height: 810}}')
fi

# Window = display size; the page area is the window minus the tab and address bars.
jq -n \
  --argjson headless "$headless" \
  --argjson slowmo "$AIVORY_BROWSER_SLOWMO" \
  --argjson record "$record" \
  --arg cursor "$here/cursor.js" \
  --arg out "$out" '
{
  browser: {
    browserName: "chromium",
    isolated: true,
    launchOptions: {
      headless: $headless,
      slowMo: $slowmo,
      args: ["--no-proxy-server", "--window-position=0,0", "--window-size=1440,900",
             "--disable-dev-shm-usage", "--no-first-run", "--no-default-browser-check",
             "--disable-features=Translate,MediaRouter", "--lang=it-IT"]
    },
    contextOptions: ({
      viewport: {width: 1440, height: 810},
      ignoreHTTPSErrors: true,
      locale: "it-IT"
    } + (if $record == null then {} else {recordVideo: $record} end)),
    initScript: [$cursor]
  },
  network: {
    allowedOrigins: ["https://localhost:*", "http://localhost:*",
                     "https://127.0.0.1:*", "http://127.0.0.1:*"]
  },
  outputDir: $out
}' > "$conf"

exec node /usr/local/lib/node_modules/@playwright/mcp/cli.js \
  --config "$conf" --ignore-https-errors "$@"
