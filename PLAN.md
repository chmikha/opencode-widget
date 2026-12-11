# OpenCode Web UI Widget — Implementation Plan

**Goal:** Replace the non-functional GTK launcher with a floating desktop window that embeds the real OpenCode web UI, authenticated against the local OpenCode background service.

**Architecture:** A single Python GTK3 app (`~/opencode_widget.py`) hosting a `WebKit2.WebView`. On launch (and on Re-pair) it resolves the service URL via `opencode service status` (starting the service if needed), mints a one-time pairing token via `opencode pair -y` + the `/auth/connect/<code>` endpoint, and loads `<url>/?auth_token=<token>`. Errors render an inline diagnostic page.

**Tech Stack:** Python 3, PyGObject (Gtk 3.0), WebKit2 4.1, OpenCode v2 HTTP API.

**Spec:** `~/.local/share/opencode/widget/DESIGN.md`

## Global Constraints
- No third-party Python deps beyond PyGObject + WebKit2 (both installed).
- Reuse the existing background service; never bind a new port unless starting the service.
- Tokens are short-lived/single-use; always re-mint on Re-pair.
- Must not crash if the service is down — show a diagnostic and a retry path.

## Review Focus
- Service not running on first launch → we start it and wait, then pair.
- `opencode pair` output format changes → regex must tolerate extra text, match the `/auth/connect/` URL only.
- Token rejected / expired after reload → `load-failed` shows a page telling the user to press Re-pair.
- Window size restored from a corrupt/missing JSON file → fall back to defaults.
- WebKit not available → fail with a clear message, not a traceback dialog.

---

### Task 1: Widget rewrite
**Files:** Modify `~/opencode_widget.py`
- [ ] Replace the launcher with `service_url()`, `pair_token(url)`, `App(Gtk.Window)` using `WebKit2.WebView`.
- [ ] Verify: `python3 -c "import ast;ast.parse(open('/home/sakura/opencode_widget.py').read())"` exits 0.
- [ ] Verify: launch, confirm window opens and process stays alive with empty log.

### Task 2: Desktop launcher
**Files:** Create `~/.local/share/applications/opencode-widget.desktop`
- [ ] `Exec=python3 /home/sakura/opencode_widget.py`, `Terminal=false`, `Icon=utilities-terminal`.
- [ ] Verify: `desktop-file-validate` exits 0.
