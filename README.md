# OpenCode Widget

A small, frameless, always-on-top desktop widget for [OpenCode](https://opencode.ai).
Native GTK3 chat panel — no browser, no embedded web view.

It talks to OpenCode through the CLI (`opencode run -s <session>`) and streams
replies token-by-token as they arrive.

## Features

- Frameless, always-on-top compact chat panel
- Streaming replies, Stop button / `Esc` to interrupt
- Model picker restricted to **your favorite models** (read from
  `~/.local/state/opencode/model.json`)
- Agent picker (build, plan, general, explore, …)
- Session history (last 20) with transcript resume
- Working-directory picker
- Settings popover:
  - Show thinking
  - Auto-approve tools (`--auto`)
  - Show/hide the input area (read-only monitor mode)
  - Copy last reply / copy transcript
  - Launch at login (autostart toggle)
- Multiline input: **Enter** sends, **Shift+Enter** inserts a newline
- Slash commands: `/help`, `/new`, `/clear`, `/model [id]`, `/agent [id]`,
  `/dir [path]`, `/models`, `/sessions`
- Usage meter after each reply: model · cost · input/output tokens
- Drag to move (header grip `⠿` or status bar), resize from **all edges and corners**
- Remembers size, position, model, agent, directory and toggles between runs
- Single instance (a second launch exits)

## Requirements

- Python 3 with PyGObject (`python3-gi`) and GTK 3
- OpenCode CLI on `PATH`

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
