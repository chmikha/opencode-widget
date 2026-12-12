# OpenCode Floating Widget

A small, frameless, always-on-top desktop widget for [OpenCode](https://opencode.ai).  
Chat with your OpenCode server from a compact floating panel — no browser required.

![screenshot](assets/screenshot.png)

## Features

- Native chat panel streaming over SSE
- Model & agent pickers
- Session history & resume
- Working-directory picker
- Thinking / auto-approve toggles
- Voice input (mic + Ctrl+M) via cloud speech-to-text
- Spoken replies via edge-tts
- Minimalist single-line mode (Ctrl+0)
- MCP server & plugin toggles
- Glassmorphism UI
- Auto-starts the OpenCode service if needed

## Requirements

- Python 3.10+
- GTK 3 (`python3-gi`, `gir1.2-gtk-3.0`)
- `opencode` CLI on PATH
- `edge-tts` (for spoken replies)
- `arecord` (alsa-utils, for voice input)

## Install

```bash
git clone https://github.com/chmikha/opencode-widget.git
cd opencode-widget
./install.sh
```

## Usage

```bash
python3 opencode_widget.py
```

Autostart at login can be toggled from the settings popover.

## Shortcuts

| Key | Action |
|-----|--------|
| Enter | Send message |
| Shift+Enter | New line |
| Ctrl+M | Toggle voice input |
| Ctrl+0 | Toggle minimalist mode |
| Ctrl+N | New chat |
| Ctrl+K | Clear transcript |

## License

MIT