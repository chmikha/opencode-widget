# OpenCode Web UI Widget — Design

**Intent:** Turn the broken "gadget" into a usable desktop app that shows the
real OpenCode web interface, so every OpenCode feature (chat, sessions,
models, agents, tools, permissions) is available without leaving a floating
window.

**Why the old widget did nothing:** it launched `gnome-terminal` (not
installed) and passed the prompt as a directory argument to `opencode`.

**Approach (chosen: embed web UI):**
- GTK3 window hosting a `WebKit2.WebView`.
- Resolve the background service URL with `opencode service status`; start it
  with `opencode service start` if absent.
- Mint a pairing token: `opencode pair -y` prints
  `http://127.0.0.1:<port>/auth/connect/<code>`; GET it with
  `Accept: application/json` to receive `{"token": ...}`.
- Load `<service_url>/?auth_token=<token>`. The web app reads `auth_token`
  and authenticates (verified: `Basic opencode:<token>` returns 200).
- Re-pair button re-mints and reloads; Open-in-browser loads a fresh connect
  link in the system browser; Close quits.
- Window size persisted to `~/.local/share/opencode/widget/size.json`.

**Non-goals:** reimplementing chat natively; managing multiple servers;
remote/hosted servers.

**Constraints:** PyGObject + WebKit2 only; tolerate the service being down;
never leave a stale process.
