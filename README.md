# OpenCode Widget

A small, frameless, always-on-top desktop widget for [OpenCode](https://opencode.ai).
Native GTK3 chat panel — no browser, no embedded web view.

It talks to the OpenCode server API: prompts are sent over HTTP and replies
stream in token-by-token through the SSE event feed. Interactive prompts —
permission dialogs and model questions/forms — are rendered inline and answered
right from the widget.

## Features

- Frameless, always-on-top compact chat panel
- Streaming replies; press `Esc` to interrupt
- Inline interactive prompts:
  - **Permission requests** → Allow once / Always / Reject
  - **Model questions (forms)** → option lists, checkboxes, text fields; submit inline
- Talks to the OpenCode server API (SSE), so prompts are answerable
- Model picker restricted to **your favorite models** (read from
  `~/.local/state/opencode/model.json`)
- Agent picker (build, plan, general, explore, …)
- Session history (last 20) with transcript resume
- Working-directory picker
- Settings popover:
  - Show thinking
  - Auto-approve tools (`--auto`)
  - Speak replies (text-to-speech via speech-dispatcher)
  - Show/hide the input area (read-only monitor mode)
  - Copy last reply / copy transcript
  - Launch at login (autostart toggle)
- Multiline input: **Enter** sends, **Shift+Enter** inserts a newline
- Slash commands: `/help`, `/new`, `/clear`, `/model [id]`, `/agent [id]`,
  `/dir [path]`, `/models`, `/sessions`
- Usage meter after each reply: model · cost · input/output tokens
- Drag to move (header grip `⠿` or status bar), resize from **all edges and corners**
- Remembers size, position, model, agent, directory and toggles between runs
  - On Wayland the widget runs through XWayland (`GDK_BACKEND=x11`) so it can
    set and read its screen position; native Wayland forbids both. Opt out with
    `OPENCODE_WIDGET_BACKEND=wayland` (position memory is then unavailable).
- Single instance (a second launch exits)

## Requirements

- Python 3 with PyGObject (`python3-gi`) and GTK 3
- OpenCode CLI on `PATH` (also used to discover the running server URL)
- A running OpenCode server (`opencode service start`); the widget reads its
  URL and password from `~/.config/opencode/service.json`

On Debian/Ubuntu:

```sh
sudo apt install python3-gi gir1.2-gtk-3.0
```

## Install

```sh
mkdir -p ~/.local/share/applications
cp opencode-widget.desktop ~/.local/share/applications/
chmod +x ~/.local/share/applications/opencode-widget.desktop
update-desktop-database ~/.local/share/applications
```

Then launch **OpenCode Widget** from your app grid, or run:

```sh
python3 opencode_widget.py
```

To start it automatically at login, use **⚙ → Launch at login**, which creates
`~/.config/autostart/opencode-widget.desktop`.

## Where state lives

- `~/.local/share/opencode/widget/state.json` — session id, model, agent,
  directory, window geometry and toggles.

## License

MIT
