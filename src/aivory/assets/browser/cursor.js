// aivory - visible cursor for the browser the agent drives (`aivory browser`).
//
// Playwright sends mouse and keyboard input through the DevTools protocol: the
// page receives real events, but no pointer is drawn on the display. This
// init script (loaded in every page by container/browser/mcp.sh) draws one:
//  - an arrow that glides to wherever the agent moves the mouse;
//  - a pulse on every click (red: left button, blue: other buttons);
//  - an outline around the field that has the focus, with the keys typed.
// Everything lives in a closed shadow root, aria-hidden and without pointer
// events: it is invisible to the agent's page snapshots and to the page itself.
(() => {
  if (window.top !== window || window.__aivoryCursor) return;
  window.__aivoryCursor = true;

  const KEY = 'aivory-cursor-pos';
  let pos = { x: 40, y: 40 };
  try { pos = JSON.parse(sessionStorage.getItem(KEY)) || pos; } catch (e) {}

  const host = document.createElement('aivory-cursor');
  host.setAttribute('aria-hidden', 'true');
  host.style.cssText = 'all:initial;position:fixed;inset:0;pointer-events:none;z-index:2147483647;';
  const root = host.attachShadow({ mode: 'closed' });
  root.innerHTML = `
    <style>
      :host { all: initial; }
      .cursor { position: fixed; left: 0; top: 0; width: 24px; height: 24px;
                transition: transform 250ms ease-out; will-change: transform;
                filter: drop-shadow(0 1px 2px rgba(0,0,0,.5)); }
      .pulse { position: fixed; width: 36px; height: 36px; margin: -18px 0 0 -18px;
               border-radius: 50%; border: 3px solid #e5383b; box-sizing: border-box;
               animation: pulse 600ms ease-out forwards; }
      .pulse.other { border-color: #1e6fd9; }
      @keyframes pulse { from { transform: scale(.3); opacity: 1; }
                         to   { transform: scale(1.6); opacity: 0; } }
      .focus { position: fixed; border: 2px solid #f4a100; border-radius: 4px;
               box-shadow: 0 0 0 4px rgba(244,161,0,.25); transition: all 150ms ease-out;
               display: none; }
      .keys { position: fixed; padding: 2px 8px; border-radius: 4px; background: #222;
              color: #fff; font: 12px/18px monospace; white-space: pre; max-width: 420px;
              overflow: hidden; text-overflow: ellipsis; display: none; }
    </style>
    <div class="focus"></div>
    <div class="keys"></div>
    <svg class="cursor" viewBox="0 0 24 24">
      <path d="M3 2 L3 19 L7.5 14.8 L10.6 21.5 L13.4 20.2 L10.4 13.7 L16.5 13.4 Z"
            fill="#fff" stroke="#111" stroke-width="1.4" stroke-linejoin="round"/>
    </svg>`;
  const cursor = root.querySelector('.cursor');
  const focusBox = root.querySelector('.focus');
  const keys = root.querySelector('.keys');

  const place = (x, y) => {
    pos = { x, y };
    cursor.style.transform = `translate(${x - 3}px, ${y - 2}px)`;
    try { sessionStorage.setItem(KEY, JSON.stringify(pos)); } catch (e) {}
  };
  place(pos.x, pos.y);

  const pulse = (x, y, button) => {
    const p = document.createElement('div');
    p.className = 'pulse' + (button === 0 ? '' : ' other');
    p.style.left = x + 'px';
    p.style.top = y + 'px';
    root.appendChild(p);
    setTimeout(() => p.remove(), 700);
  };

  let focused = null;
  let typed = '';
  let hideKeys = 0;
  const showFocus = () => {
    if (!focused || !focused.isConnected) { focusBox.style.display = 'none'; keys.style.display = 'none'; return; }
    const r = focused.getBoundingClientRect();
    Object.assign(focusBox.style, { display: 'block', left: (r.left - 3) + 'px', top: (r.top - 3) + 'px',
                                    width: (r.width + 6) + 'px', height: (r.height + 6) + 'px' });
    Object.assign(keys.style, { left: r.left + 'px', top: Math.max(0, r.top - 24) + 'px' });
  };
  const isField = (el) => el && (el.isContentEditable ||
    /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));

  const opts = { capture: true, passive: true };
  addEventListener('mousemove', (e) => place(e.clientX, e.clientY), opts);
  addEventListener('mousedown', (e) => { place(e.clientX, e.clientY); pulse(e.clientX, e.clientY, e.button); }, opts);
  addEventListener('focusin', (e) => {
    focused = isField(e.target) ? e.target : null;
    typed = '';
    keys.style.display = 'none';
    showFocus();
  }, opts);
  addEventListener('focusout', () => { focused = null; showFocus(); }, opts);
  let lastKey = 0;
  addEventListener('keydown', (e) => {
    lastKey = Date.now();
    const named = { Enter: '⏎', Tab: '⇥', Backspace: '⌫', Escape: 'Esc', ArrowUp: '↑',
                    ArrowDown: '↓', ArrowLeft: '←', ArrowRight: '→', ' ': '␣' };
    const k = named[e.key] || (e.key.length === 1 ? e.key : `[${e.key}]`);
    // Never show what is typed in a password field.
    const secret = e.target && e.target.type === 'password';
    typed = (typed + (secret && e.key.length === 1 ? '•' : k)).slice(-60);
    keys.textContent = '⌨ ' + typed;
    keys.style.display = 'block';
    if (!focused) {
      Object.assign(keys.style, { left: (pos.x + 16) + 'px', top: (pos.y + 16) + 'px' });
    }
    clearTimeout(hideKeys);
    hideKeys = setTimeout(() => { keys.style.display = 'none'; typed = ''; }, 2500);
  }, opts);
  // Playwright's fill() inserts the text without key events: show the value.
  addEventListener('input', (e) => {
    if (e.target !== focused || Date.now() - lastKey < 100) return;
    const v = e.target.type === 'password' ? '•'.repeat(String(e.target.value).length) : String(e.target.value);
    keys.textContent = '⌨ ' + v.slice(-60);
    keys.style.display = 'block';
    clearTimeout(hideKeys);
    hideKeys = setTimeout(() => { keys.style.display = 'none'; }, 2500);
  }, opts);
  addEventListener('scroll', showFocus, opts);
  addEventListener('resize', showFocus, opts);

  // Attached to <html>, not <body>: pages that replace the body keep it. Put
  // back if a page removes it.
  const attach = () => { if (!host.isConnected && document.documentElement) document.documentElement.appendChild(host); };
  if (document.documentElement) attach();
  else document.addEventListener('DOMContentLoaded', attach, { once: true });
  new MutationObserver(attach).observe(document, { childList: true, subtree: false });
  document.addEventListener('DOMContentLoaded', () => {
    attach();
    new MutationObserver(attach).observe(document.documentElement, { childList: true });
  }, { once: true });
})();
