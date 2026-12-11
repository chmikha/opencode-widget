#!/usr/bin/env python3
"""OpenCode floating widget.

A small, frameless, always-on-top desktop widget with a native chat panel.
It talks to OpenCode through the CLI (`opencode run -s <session>`) and
streams replies as they arrive. Features: model/agent pickers, session
history, working-directory picker, thinking/auto-approve toggles, and a
resize grip. No browser, no web view.
"""
import json
import os
import re
import subprocess
import uuid
import fcntl

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

APP_DIR = os.path.expanduser("~/.local/share/opencode/widget")
STATE_FILE = os.path.join(APP_DIR, "state.json")
MODEL_STATE = os.path.expanduser("~/.local/state/opencode/model.json")
AUTOSTART_FILE = os.path.expanduser("~/.config/autostart/opencode-widget.desktop")
SCRIPT_PATH = os.path.abspath(__file__)

AUTOSTART_CONTENT = f"""[Desktop Entry]
Type=Application
Name=OpenCode Widget
Comment=Floating OpenCode chat widget
Exec=python3 {SCRIPT_PATH}
Icon=utilities-terminal
Terminal=false
X-GNOME-Autostart-enabled=true
X-GNOME-Autostart-Delay=5
Hidden=false
"""


def autostart_enabled():
    return os.path.exists(AUTOSTART_FILE)


def set_autostart(enabled):
    try:
        if enabled:
            os.makedirs(os.path.dirname(AUTOSTART_FILE), exist_ok=True)
            with open(AUTOSTART_FILE, "w") as fh:
                fh.write(AUTOSTART_CONTENT)
        elif os.path.exists(AUTOSTART_FILE):
            os.remove(AUTOSTART_FILE)
    except OSError:
        pass

DEFAULT_W, DEFAULT_H = 430, 600
MIN_W, MIN_H = 340, 360

AGENTS = ["build", "plan", "general", "explore", "koli", "raphael", "ultra"]

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

CSS = b"""
.root { background-color: transparent; }
.panel {
    background-color: rgba(24, 26, 32, 0.92);
    border: 1px solid rgba(255, 255, 255, 0.18);
    border-radius: 14px;
}
.header { padding: 8px 10px 4px 10px; }
.title { color: #ffffff; font-weight: bold; font-size: 13px; }
.entry {
    background-color: rgba(0, 0, 0, 0.45);
    color: #ffffff;
    border: 1px solid rgba(255, 255, 255, 0.20);
    border-radius: 8px;
    padding: 7px 9px;
}
.entry-placeholder {
    color: rgba(255, 255, 255, 0.35);
    font-size: 12px;
}
.chat text { background-color: transparent; color: #e6e6e6; }
.chat { background-color: transparent; }
.btn {
    background-image: none;
    background-color: rgba(255,255,255,0.10);
    color: #ffffff;
    border: none;
    border-radius: 7px;
    padding: 4px 8px;
}
.btn:hover { background-color: rgba(255,255,255,0.20); }
.send {
    background-image: none;
    background-color: #2563eb;
    color: #ffffff;
    border: none;
    border-radius: 8px;
    padding: 6px 12px;
    font-weight: bold;
}
.send:hover { background-color: #3b82f6; }
.send:disabled { background-color: #1e3a8a; }
.close { color: rgba(255,255,255,0.6); }
.close:hover { color: #ff5555; }
.combo, .combo button {
    background-image: none;
    background-color: rgba(255,255,255,0.08);
    color: #e6e6e6;
    border: 1px solid rgba(255,255,255,0.14);
    border-radius: 7px;
    min-height: 22px;
    padding: 1px 4px;
    font-size: 12px;
}
.combo button:hover { background-color: rgba(255,255,255,0.16); }
.status { color: #8b8f98; font-size: 11px; }
.grip { color: rgba(255,255,255,0.55); font-size: 15px; }
.drag-grip { color: rgba(255,255,255,0.45); font-size: 13px; }
popover, popover.background { background-color: #1b1d23; color: #e6e6e6; }
.sess-btn { padding: 4px 6px; font-size: 12px; }
.sess-sub { color: #8b8f98; font-size: 10px; }
"""


# --- state -----------------------------------------------------------------
def _load_state():
    try:
        with open(STATE_FILE) as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _save_state(state):
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        with open(STATE_FILE, "w") as fh:
            json.dump(state, fh)
    except OSError:
        pass


def new_session_id():
    return "ses_" + uuid.uuid4().hex[:26]


def acquire_single_instance():
    """Keep one widget only (startup + manual launch shouldn't duplicate)."""
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        fh = open(os.path.join(APP_DIR, "instance.lock"), "w")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.write(str(os.getpid()))
        fh.flush()
        return fh  # keep the fd referenced for the process lifetime
    except OSError:
        return None


def _capture(cmd, cwd=None):
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30, cwd=cwd
        )
        return res.stdout or ""
    except (FileNotFoundError, subprocess.SubprocessError):
        return ""


def list_models():
    out = _capture(["opencode", "models"])
    models = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return models


def list_favorite_models():
    """Read the model favorites OpenCode stores for the web UI.

    Returns strings in the CLI form provider/model (plus #variant when set).
    """
    try:
        with open(MODEL_STATE) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    out = []
    seen = set()
    for fav in data.get("favorite", []):
        pid = fav.get("providerID")
        mid = fav.get("modelID")
        if not pid or not mid:
            continue
        ref = f"{pid}/{mid}"
        variant = fav.get("variant")
        if variant and variant != "default":
            ref += f"#{variant}"
        if ref not in seen:
            seen.add(ref)
            out.append(ref)
    return out


def _short_model(ref):
    if len(ref) <= 24:
        return ref
    return ref[:11] + "…" + ref[-10:]


def list_sessions(limit=20):
    out = _capture(["opencode", "session", "list"])
    sessions = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].startswith("ses"):
            title = parts[1].strip() or "(untitled)"
            date = parts[2].strip() if len(parts) > 2 else ""
            sessions.append((parts[0], title, date))
        if len(sessions) >= limit:
            break
    return sessions


def load_history(sid):
    """Return [(role, text)] for a session, text-only parts."""
    out = _capture(["opencode", "session", "export", sid])
    if not out:
        return []
    try:
        data = json.loads(out)
    except ValueError:
        return []
    rows = []
    for msg in data.get("messages", []):
        mtype = msg.get("type")
        if mtype == "user":
            text = (msg.get("text") or "").strip()
            if text:
                rows.append(("you", text))
        elif mtype == "assistant":
            parts = []
            for item in msg.get("content", []):
                if item.get("type") == "text" and item.get("text"):
                    parts.append(item["text"])
            text = "\n".join(parts).strip()
            if text:
                rows.append(("ai", text))
    return rows


class Widget(Gtk.Window):
    def __init__(self):
        super().__init__(title="OpenCode")
        state = _load_state()
        self.sid = state.get("sid") or new_session_id()
        self.model = state.get("model") or ""
        self.agent = state.get("agent") or "build"
        self.cwd = state.get("dir") or os.path.expanduser("~")
        self.thinking = bool(state.get("thinking", False))
        self.auto_approve = bool(state.get("auto", True))
        self.show_input = bool(state.get("show_input", True))
        self.proc = None
        self._buffer = None
        self._started = False
        self._pending = ""
        self.last_reply = ""
        self._cur_reply = []
        self._rz = None

        self.set_decorated(False)
        self.set_resizable(True)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.stick()
        w = state.get("w") if isinstance(state.get("w"), int) else DEFAULT_W
        h = state.get("h") if isinstance(state.get("h"), int) else DEFAULT_H
        self.set_default_size(max(w, MIN_W), max(h, MIN_H))
        self.set_size_request(MIN_W, MIN_H)

        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual and screen.is_composited():
            self.set_visual(visual)
        self.set_app_paintable(True)
        self.get_style_context().add_class("root")

        x, y = state.get("x"), state.get("y")
        if isinstance(x, int) and isinstance(y, int):
            self.move(x, y)
        else:
            display = Gdk.Display.get_default()
            monitor = display.get_primary_monitor() or display.get_monitor(0)
            geom = monitor.get_geometry()
            self.move(geom.width - max(w, DEFAULT_W) - 40, 80)

        self._build_ui()
        self.input_row.set_visible(self.show_input)
        self._populate_models()
        self.update_status()
        self.entry_view.grab_focus()

    # --- UI ----------------------------------------------------------------
    def _build_ui(self):
        self.overlay = Gtk.Overlay()
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        panel.get_style_context().add_class("panel")
        self.overlay.add(panel)
        self.add(self.overlay)

        # Header (drag handle)
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        header.get_style_context().add_class("header")

        # Drag area: an EventBox (own GdkWindow) is required for
        # gtk_window_begin_move_drag to work on Wayland.
        self.drag_box = Gtk.EventBox()
        self.drag_box.set_visible_window(False)
        self.drag_box.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
        )
        self.drag_box.set_tooltip_text("Drag to move")
        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        drag_grip = Gtk.Label(label="⠿")
        drag_grip.get_style_context().add_class("drag-grip")
        title = Gtk.Label()
        title.set_markup('<span foreground="#4ade80">⚡</span>  OpenCode')
        title.get_style_context().add_class("title")
        title.set_halign(Gtk.Align.START)
        title_row.pack_start(drag_grip, False, False, 0)
        title_row.pack_start(title, False, False, 0)
        self.drag_box.add(title_row)
        self.drag_box.connect("button-press-event", self.on_drag)
        self.drag_box.connect("realize", self._set_handle_cursor, "grab")
        header.pack_start(self.drag_box, True, True, 0)

        self.history_btn = Gtk.MenuButton()
        self.history_btn.set_label("History")
        self.history_btn.get_style_context().add_class("btn")
        self._sessions_popover = Gtk.Popover()
        self._sessions_popover.set_position(Gtk.PositionType.BOTTOM)
        self.history_btn.set_popover(self._sessions_popover)
        self.history_btn.connect("clicked", self.on_history_clicked)
        header.pack_end(self.history_btn, False, False, 0)

        self.settings_btn = Gtk.MenuButton()
        self.settings_btn.set_label("⚙")
        self.settings_btn.get_style_context().add_class("btn")
        self.settings_btn.set_popover(self._build_settings_popover())
        header.pack_end(self.settings_btn, False, False, 0)

        self.new_btn = Gtk.Button(label="+")
        self.new_btn.set_tooltip_text("New chat")
        self.new_btn.get_style_context().add_class("btn")
        self.new_btn.connect("clicked", self.on_new)
        header.pack_end(self.new_btn, False, False, 0)

        self.edit_btn = Gtk.Button(label="✎")
        self.edit_btn.set_tooltip_text("Toggle input")
        self.edit_btn.get_style_context().add_class("btn")
        self.edit_btn.connect("clicked", self.on_toggle_input)
        header.pack_end(self.edit_btn, False, False, 0)

        close_btn = Gtk.Button(label="✕")
        close_btn.get_style_context().add_class("btn")
        close_btn.get_style_context().add_class("close")
        close_btn.connect("clicked", lambda *_: self.close())
        header.pack_end(close_btn, False, False, 0)

        panel.pack_start(header, False, False, 0)

        # Toolbar: model / agent / directory
        self.toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        toolbar = self.toolbar
        toolbar.set_margin_start(10)
        toolbar.set_margin_end(10)
        toolbar.set_margin_bottom(6)

        self.model_combo = Gtk.ComboBoxText()
        self.model_combo.get_style_context().add_class("combo")
        self.model_combo.set_tooltip_text("Model")
        self.model_combo.connect("changed", self.on_model_changed)
        toolbar.pack_start(self.model_combo, True, True, 0)

        self.agent_combo = Gtk.ComboBoxText()
        self.agent_combo.get_style_context().add_class("combo")
        self.agent_combo.set_tooltip_text("Agent")
        for a in AGENTS:
            self.agent_combo.append(a, a)
        if self.agent not in AGENTS:
            AGENTS.append(self.agent)
            self.agent_combo.append(self.agent, self.agent)
        self.agent_combo.set_active_id(self.agent)
        self.agent_combo.connect("changed", self.on_agent_changed)
        toolbar.pack_start(self.agent_combo, False, False, 0)

        self.dir_btn = Gtk.Button(label="📁")
        self.dir_btn.set_tooltip_text(self.cwd)
        self.dir_btn.get_style_context().add_class("btn")
        self.dir_btn.connect("clicked", self.on_pick_dir)
        toolbar.pack_end(self.dir_btn, False, False, 0)

        panel.pack_start(toolbar, False, False, 0)

        # Chat transcript
        self.view = Gtk.TextView()
        self.view.set_editable(False)
        self.view.set_cursor_visible(False)
        self.view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.view.set_left_margin(10)
        self.view.set_right_margin(10)
        self.view.set_top_margin(6)
        self.view.set_bottom_margin(6)
        self.view.get_style_context().add_class("chat")
        self._buffer = self.view.get_buffer()
        self._buffer.create_tag("you", foreground="#7dd3fc", weight=700)
        self._buffer.create_tag("ai", foreground="#e6e6e6")
        self._buffer.create_tag("meta", foreground="#8b8f98", style=2)
        self.view.connect("key-press-event", self.on_view_key)

        self.scroller = Gtk.ScrolledWindow()
        self.scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroller.get_style_context().add_class("chat")
        self.scroller.add(self.view)
        panel.pack_start(self.scroller, True, True, 0)

        # Input row
        self.input_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row = self.input_row
        row.set_margin_start(10)
        row.set_margin_end(10)
        row.set_margin_top(6)
        row.set_margin_bottom(2)

        self.entry_view = Gtk.TextView()
        self.entry_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.entry_view.set_accepts_tab(False)
        self.entry_view.get_style_context().add_class("entry")
        self.entry_buf = self.entry_view.get_buffer()
        self.entry_buf.connect("changed", self._update_placeholder)
        self.entry_view.connect("key-press-event", self.on_input_key)

        entry_scroller = Gtk.ScrolledWindow()
        entry_scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        entry_scroller.set_size_request(-1, 46)
        entry_scroller.add(self.entry_view)

        self.entry_overlay = Gtk.Overlay()
        self.entry_overlay.add(entry_scroller)
        self.placeholder_label = Gtk.Label(label="Message OpenCode… (Enter to send, Shift+Enter for newline)")
        self.placeholder_label.set_halign(Gtk.Align.START)
        self.placeholder_label.set_valign(Gtk.Align.START)
        self.placeholder_label.set_margin_start(12)
        self.placeholder_label.set_margin_top(10)
        self.placeholder_label.get_style_context().add_class("entry-placeholder")
        self.entry_overlay.add_overlay(self.placeholder_label)
        self._update_placeholder()
        row.pack_start(self.entry_overlay, True, True, 0)

        self.action_btn = Gtk.Button(label="Send")
        self.action_btn.get_style_context().add_class("btn")
        self.action_btn.connect("clicked", self.on_action)
        row.pack_end(self.action_btn, False, False, 0)
        panel.pack_end(row, False, False, 0)

        # Status + resize grip
        foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        foot.set_margin_start(12)
        foot.set_margin_end(6)
        foot.set_margin_bottom(6)
        self.status = Gtk.Label(label="")
        self.status.get_style_context().add_class("status")
        self.status.set_halign(Gtk.Align.START)
        self.status.set_ellipsize(Pango.EllipsizeMode.END)
        self.status_box = Gtk.EventBox()
        self.status_box.set_visible_window(False)
        self.status_box.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.status_box.set_tooltip_text("Drag to move")
        self.status_box.add(self.status)
        self.status_box.connect("button-press-event", self.on_drag)
        self.status_box.connect("realize", self._set_handle_cursor, "grab")
        foot.pack_start(self.status_box, True, True, 0)
        panel.pack_end(foot, False, False, 0)

        self._add_resize_handles()

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        self.connect("destroy", self.on_destroy)
        self.connect("key-press-event", self.on_key)
        self.connect("focus-in-event", self._refresh_models)

    def _build_settings_popover(self):
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        self.think_check = Gtk.CheckButton(label="Show thinking")
        self.think_check.set_active(self.thinking)
        self.think_check.connect("toggled", self.on_toggle_thinking)
        box.pack_start(self.think_check, False, False, 0)

        self.auto_check = Gtk.CheckButton(label="Auto-approve tools")
        self.auto_check.set_active(self.auto_approve)
        self.auto_check.connect("toggled", self.on_toggle_auto)
        box.pack_start(self.auto_check, False, False, 0)

        self.input_check = Gtk.CheckButton(label="Show input")
        self.input_check.set_active(self.show_input)
        self.input_check.connect("toggled", self.on_toggle_input_check)
        box.pack_start(self.input_check, False, False, 0)

        self.autostart_check = Gtk.CheckButton(label="Launch at login")
        self.autostart_check.set_active(autostart_enabled())
        self.autostart_check.connect("toggled", self.on_toggle_autostart)
        box.pack_start(self.autostart_check, False, False, 0)

        box.pack_start(Gtk.Separator(), False, False, 2)

        copy_btn = Gtk.Button(label="Copy last reply")
        copy_btn.get_style_context().add_class("btn")
        copy_btn.connect("clicked", self.on_copy_last)
        box.pack_start(copy_btn, False, False, 0)

        copy_all_btn = Gtk.Button(label="Copy transcript")
        copy_all_btn.get_style_context().add_class("btn")
        copy_all_btn.connect("clicked", self.on_copy_transcript)
        box.pack_start(copy_all_btn, False, False, 0)

        clear_btn = Gtk.Button(label="Clear transcript")
        clear_btn.get_style_context().add_class("btn")
        clear_btn.connect("clicked", lambda *_: self._buffer.set_text(""))
        box.pack_start(clear_btn, False, False, 0)

        box.show_all()
        pop.add(box)
        return pop

    # --- model / agent / dir ----------------------------------------------
    def _populate_models(self):
        models = list_favorite_models()
        if not models:
            models = list_models()  # fall back to everything if no favorites
        self._model_options = models
        active = self.model_combo.get_active_id() or self.model or ""
        self.model_combo.remove_all()
        self.model_combo.append("", "default")
        for m in models:
            self.model_combo.append(m, _short_model(m))
        if active:
            if not self.model_combo.set_active_id(active):
                self.model_combo.append(active, _short_model(active))
                self.model_combo.set_active_id(active)
        else:
            self.model_combo.set_active_id("")

    def _refresh_models(self, *_):
        favs = list_favorite_models()
        if not favs:
            favs = list_models()
        if favs != getattr(self, "_model_options", None):
            self._populate_models()
        return False

    def on_model_changed(self, combo):
        self.model = combo.get_active_id() or ""
        self._save()
        self.update_status()

    def on_agent_changed(self, combo):
        self.agent = combo.get_active_id() or "build"
        self._save()
        self.update_status()

    def on_pick_dir(self, _btn):
        dialog = Gtk.FileChooserDialog(
            title="Choose working directory",
            transient_for=self,
            action=Gtk.FileChooserAction.SELECT_FOLDER,
        )
        dialog.add_buttons(
            "Cancel", Gtk.ResponseType.CANCEL, "Select", Gtk.ResponseType.OK
        )
        dialog.set_current_folder(self.cwd)
        if dialog.run() == Gtk.ResponseType.OK:
            self.cwd = dialog.get_filename()
            self.dir_btn.set_tooltip_text(self.cwd)
            self._save()
            self.update_status()
        dialog.destroy()

    def update_status(self):
        base = os.path.basename(self.cwd.rstrip("/")) or self.cwd
        model = self.model or "default"
        prefix = "⏳ " if self.proc is not None else ""
        self.status.set_text(f"{prefix}📁 {base} · {model} · {self.agent}")
        self.dir_btn.set_tooltip_text(self.cwd)

    # --- history -----------------------------------------------------------
    def on_history_clicked(self, _btn):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_start(6)
        box.set_margin_end(6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        sessions = list_sessions(20)
        if not sessions:
            box.pack_start(Gtk.Label(label="No sessions"), False, False, 4)
        for sid, title, date in sessions:
            b = Gtk.Button()
            v = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            tl = Gtk.Label(label=title[:44])
            tl.set_halign(Gtk.Align.START)
            tl.set_ellipsize(Pango.EllipsizeMode.END)
            dl = Gtk.Label(label=date)
            dl.get_style_context().add_class("sess-sub")
            dl.set_halign(Gtk.Align.START)
            v.pack_start(tl, False, False, 0)
            v.pack_start(dl, False, False, 0)
            b.add(v)
            b.get_style_context().add_class("sess-btn")
            b.connect("clicked", self.on_resume, sid)
            box.pack_start(b, False, False, 0)
        box.show_all()
        scroller = Gtk.ScrolledWindow()
        scroller.set_size_request(300, 280)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.add(box)
        scroller.show_all()
        old = self._sessions_popover.get_child()
        if old is not None:
            self._sessions_popover.remove(old)
        self._sessions_popover.add(scroller)

    def on_resume(self, _btn, sid):
        self._sessions_popover.hide()
        self.sid = sid
        rows = load_history(sid)
        self._buffer.set_text("")
        for role, text in rows[-60:]:
            if role == "you":
                self._insert("You\n", "you")
                self._insert(text + "\n\n", "ai")
            else:
                self._insert("OpenCode\n", "ai")
                self._insert(text + "\n\n", "ai")
        if not rows:
            self._insert("(session has no text messages)\n\n", "meta")
        self._save()

    # --- toggles / clipboard ----------------------------------------------
    def on_toggle_thinking(self, chk):
        self.thinking = chk.get_active()
        self._save()

    def on_toggle_auto(self, chk):
        self.auto_approve = chk.get_active()
        self._save()

    def on_toggle_input(self, *_):
        self.show_input = not self.show_input
        self.input_row.set_visible(self.show_input)
        if hasattr(self, "input_check"):
            self.input_check.set_active(self.show_input)
        self._save()

    def on_toggle_input_check(self, chk):
        self.show_input = chk.get_active()
        self.input_row.set_visible(self.show_input)
        self._save()

    def on_toggle_autostart(self, chk):
        set_autostart(chk.get_active())

    def on_copy_last(self, _btn):
        if self.last_reply:
            clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            clip.set_text(self.last_reply, -1)
            clip.store()

    def on_copy_transcript(self, _btn):
        text = self._buffer.get_text(
            self._buffer.get_start_iter(), self._buffer.get_end_iter(), False
        )
        if text:
            clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            clip.set_text(text, -1)
            clip.store()

    # --- drag / resize / lifecycle ----------------------------------------
    def on_drag(self, widget, event):
        if event.button != 1:
            return False
        self.begin_move_drag(
            event.button, int(event.x_root), int(event.y_root), event.time
        )
        return True

    def _add_resize_handles(self):
        # Top edge (compositor resize, supports move)
        self._make_resize_handle(
            Gtk.Align.FILL, Gtk.Align.START, -1, 7, False, False, "ns-resize",
            begin=True, edge=Gdk.WindowEdge.NORTH,
        )
        # Bottom edge (manual)
        self._make_resize_handle(
            Gtk.Align.FILL, Gtk.Align.END, -1, 7, False, True, "ns-resize",
            manual=True,
        )
        # Left edge (compositor resize)
        self._make_resize_handle(
            Gtk.Align.START, Gtk.Align.FILL, 7, -1, False, False, "ew-resize",
            begin=True, edge=Gdk.WindowEdge.WEST,
        )
        # Right edge (manual)
        self._make_resize_handle(
            Gtk.Align.END, Gtk.Align.FILL, 7, -1, True, False, "ew-resize",
            manual=True,
        )
        # Top-left corner
        self._make_resize_handle(
            Gtk.Align.START, Gtk.Align.START, 16, 16, False, False, "nwse-resize",
            begin=True, edge=Gdk.WindowEdge.NORTH_WEST,
        )
        # Top-right corner
        self._make_resize_handle(
            Gtk.Align.END, Gtk.Align.START, 16, 16, False, False, "nesw-resize",
            begin=True, edge=Gdk.WindowEdge.NORTH_EAST,
        )
        # Bottom-left corner
        self._make_resize_handle(
            Gtk.Align.START, Gtk.Align.END, 16, 16, False, False, "nesw-resize",
            begin=True, edge=Gdk.WindowEdge.SOUTH_WEST,
        )
        # Bottom-right corner (manual, visible grip)
        corner = self._make_resize_handle(
            Gtk.Align.END, Gtk.Align.END, 22, 22, True, True, "nwse-resize",
            manual=True,
        )
        corner.set_tooltip_text("Drag to resize")
        grip = Gtk.Label(label="◢")
        grip.get_style_context().add_class("grip")
        grip.set_halign(Gtk.Align.END)
        grip.set_valign(Gtk.Align.END)
        corner.add(grip)

    def _make_resize_handle(self, halign, valign, w, h, can_w, can_h, cursor,
                           manual=False, begin=False, edge=None):
        box = Gtk.EventBox()
        box.set_halign(halign)
        box.set_valign(valign)
        if w > 0 or h > 0:
            box.set_size_request(w, h)
        box.set_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
        )
        box._resize_mode = "manual" if manual else "begin"
        box._resize_edge = edge
        box._resize_can = (can_w, can_h)
        box.connect("button-press-event", self.on_resize_press)
        box.connect("motion-notify-event", self.on_resize_motion)
        box.connect("button-release-event", self.on_resize_release)
        box.connect("realize", self._set_handle_cursor, cursor)
        self.overlay.add_overlay(box)
        return box

    def _set_handle_cursor(self, widget, cursor_name):
        try:
            cursor = Gdk.Cursor.new_from_name(widget.get_display(), cursor_name)
            widget.get_window().set_cursor(cursor)
        except Exception:
            pass

    def on_resize_press(self, widget, event):
        if event.button != 1:
            return False
        mode = getattr(widget, "_resize_mode", "manual")
        if mode == "begin":
            edge = getattr(widget, "_resize_edge", None)
            try:
                self.begin_resize_drag(edge, event.button, int(event.x_root),
                                      int(event.y_root), event.time)
            except Exception:
                pass
            return True
        can_w, can_h = getattr(widget, "_resize_can", (False, False))
        width, height = self.get_size()
        self._rz = (event.x_root, event.y_root, width, height, can_w, can_h)
        return True

    def on_resize_motion(self, _widget, event):
        if self._rz is None:
            return False
        if not (event.state & Gdk.ModifierType.BUTTON1_MASK):
            return False
        sx, sy, w0, h0, can_w, can_h = self._rz
        width, height = self.get_size()
        if can_w:
            width = max(MIN_W, int(w0 + (event.x_root - sx)))
        if can_h:
            height = max(MIN_H, int(h0 + (event.y_root - sy)))
        self.resize(width, height)
        return True

    def on_resize_release(self, _widget, _event):
        if self._rz is not None:
            self._rz = None
            self._save()
        return True

    def on_key(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape and self.proc is not None:
            self._terminate()
            return True
        return False

    def on_view_key(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape and self.proc is not None:
            self._terminate()
            return True
        return False

    def _save(self):
        x, y = self.get_position()
        w, h = self.get_size()
        _save_state(
            {
                "sid": self.sid,
                "x": x,
                "y": y,
                "w": w,
                "h": h,
                "model": self.model,
                "agent": self.agent,
                "dir": self.cwd,
                "thinking": self.thinking,
                "auto": self.auto_approve,
                "show_input": self.show_input,
            }
        )

    def on_destroy(self, *_):
        self._terminate()
        self._save()
        Gtk.main_quit()

    # --- transcript helpers ------------------------------------------------
    def _insert(self, text, tag=None):
        end = self._buffer.get_end_iter()
        if tag:
            self._buffer.insert_with_tags_by_name(end, text, tag)
        else:
            self._buffer.insert(end, text)
        self._scroll_end()

    def _scroll_end(self):
        self._buffer.place_cursor(self._buffer.get_end_iter())
        self.view.scroll_to_mark(self._buffer.get_insert(), 0.0, False, 0.0, 0.0)

    # --- send / stream -----------------------------------------------------
    def on_action(self, _btn):
        if self.proc is not None:
            self._terminate()
            return
        self.on_send(self.entry_view)

    def on_input_key(self, _widget, event):
        if event.keyval == Gdk.KEY_Return and not (event.state & Gdk.ModifierType.SHIFT_MASK):
            self.on_send(self.entry_view)
            return True
        return False

    def _update_placeholder(self, *_):
        has_text = self.entry_buf.get_char_count() > 0
        self.placeholder_label.set_visible(not has_text)

    def _handle_slash(self, text):
        parts = text.split(None, 1)
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if cmd == "/help":
            self._insert(
                "Commands: /new /clear /model [id] /agent [id] /dir [path] "
                "/models /sessions\n",
                "meta",
            )
            return True
        if cmd == "/new":
            self.on_new(None)
            return True
        if cmd == "/clear":
            self._buffer.set_text("")
            return True
        if cmd == "/model":
            if arg:
                self.model = arg
                if arg not in list_favorite_models():
                    self.model_combo.append(arg, _short_model(arg))
                self.model_combo.set_active_id(arg)
                self._save()
                self.update_status()
                self._insert(f"Model set to {arg}\n", "meta")
            else:
                self._insert("Models:\n" + "\n".join(list_favorite_models()) + "\n", "meta")
            return True
        if cmd == "/agent":
            if arg:
                if arg not in AGENTS:
                    AGENTS.append(arg)
                    self.agent_combo.append(arg, arg)
                self.agent = arg
                self.agent_combo.set_active_id(arg)
                self._save()
                self.update_status()
                self._insert(f"Agent set to {arg}\n", "meta")
            else:
                self._insert("Agents: " + ", ".join(AGENTS) + "\n", "meta")
            return True
        if cmd == "/dir":
            if arg:
                if os.path.isdir(arg):
                    self.cwd = arg
                    self.dir_btn.set_tooltip_text(self.cwd)
                    self._save()
                    self.update_status()
                    self._insert(f"Directory set to {arg}\n", "meta")
                else:
                    self._insert(f"Not a directory: {arg}\n", "meta")
            else:
                self._insert(f"Directory: {self.cwd}\n", "meta")
            return True
        if cmd == "/models":
            self._insert("Favorites:\n" + "\n".join(list_favorite_models()) + "\n", "meta")
            return True
        if cmd == "/sessions":
            sessions = list_sessions(15)
            self._insert(
                "Sessions:\n" + "\n".join(f"{s[0]}  {s[1]}" for s in sessions) + "\n",
                "meta",
            )
            return True
        return False

    def _build_cmd(self, text):
        cmd = ["opencode", "run", "-s", self.sid]
        if self.model:
            cmd += ["-m", self.model]
        if self.agent:
            cmd += ["--agent", self.agent]
        if self.thinking:
            cmd += ["--thinking"]
        if self.auto_approve:
            cmd += ["--auto"]
        cmd.append(text)
        return cmd

    def on_send(self, _widget):
        if self.proc is not None:
            return
        text = self.entry_buf.get_text(
            self.entry_buf.get_start_iter(), self.entry_buf.get_end_iter(), False
        ).strip()
        if not text:
            return
        if text.startswith("/"):
            self.entry_buf.set_text("")
            self._handle_slash(text)
            return
        self.entry_buf.set_text("")
        self.entry_buf.set_text("")
        self.entry_view.set_sensitive(False)
        self.action_btn.set_label("Stop")
        self._started = False
        self._pending = ""
        self._cur_reply = []

        if self._buffer.get_char_count() > 0:
            self._insert("\n")
        self._insert("You\n", "you")
        self._insert(text + "\n\n", "ai")
        self._insert("OpenCode\n", "ai")
        self.update_status()

        cwd = self.cwd if os.path.isdir(self.cwd) else None
        try:
            self.proc = subprocess.Popen(
                self._build_cmd(text),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                cwd=cwd,
            )
        except FileNotFoundError:
            self._insert("[opencode not found on PATH]\n", "meta")
            self._finish()
            return
        except OSError as exc:
            self._insert(f"[failed to start: {exc}]\n", "meta")
            self._finish()
            return

        GLib.io_add_watch(self.proc.stdout, GLib.IO_IN | GLib.IO_HUP, self.on_output)

    def on_output(self, source, condition):
        try:
            data = os.read(source.fileno(), 4096)
        except OSError:
            data = b""
        if data:
            self._pending += data.decode("utf-8", "replace")
            self._flush_pending()
            return True
        self._finish()
        return False

    def _flush_pending(self):
        text = ANSI_RE.sub("", self._pending)
        if not self._started:
            cleaned = text.lstrip("\r\n ")
            if cleaned.startswith(">"):
                nl = cleaned.find("\n")
                if nl == -1:
                    self._pending = cleaned
                    return
                text = cleaned[nl + 1:]
                self._started = True
            elif cleaned:
                text = cleaned
                self._started = True
            else:
                self._pending = cleaned
                return
        if text:
            self._cur_reply.append(text)
            self._insert(text, "ai")
        self._pending = ""

    def _finish(self):
        if self.proc is not None:
            try:
                self.proc.stdout.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=2)
            except Exception:
                pass
            self.proc = None
        self._insert("\n", "ai")
        self.last_reply = "".join(self._cur_reply).strip()
        self.action_btn.set_label("Send")
        self.entry_view.set_sensitive(True)
        self.update_status()
        self.entry_view.grab_focus()
        self._fetch_usage()

    def _fetch_usage(self):
        import threading

        def worker():
            out = _capture(["opencode", "session", "export", self.sid])
            try:
                data = json.loads(out)
            except (ValueError, TypeError):
                return
            info = data.get("info", {}) if isinstance(data, dict) else {}
            cost = info.get("cost", 0)
            toks = info.get("tokens", {}) or {}
            total_in = toks.get("input", 0) + (toks.get("cache", {}) or {}).get("read", 0)
            total_out = toks.get("output", 0) + toks.get("reasoning", 0)
            model = info.get("model", {}).get("id") if isinstance(info.get("model"), dict) else self.model
            line = f"\n[{model or 'default'} · ${cost:.4f} · in {total_in} out {total_out} tokens]\n"
            GLib.idle_add(self._append_meta, line)

        threading.Thread(target=worker, daemon=True).start()

    def _append_meta(self, text):
        self._insert(text, "meta")
        return False

    def _terminate(self):
        if self.proc is not None:
            try:
                self.proc.terminate()
            except OSError:
                pass
            self.proc = None
            self._insert("⏹ stopped\n", "meta")
            self.action_btn.set_label("Send")
            self.entry_view.set_sensitive(True)
            self.update_status()

    # --- new chat ----------------------------------------------------------
    def on_new(self, *_):
        self._terminate()
        self.sid = new_session_id()
        self._buffer.set_text("")
        self.last_reply = ""
        self._save()
        self._insert("New chat started.\n\n", "meta")
        self.action_btn.set_label("Send")
        self.entry_view.set_sensitive(True)
        self.entry_view.grab_focus()


def main():
    lock = acquire_single_instance()
    if lock is None:
        return  # another widget is already running
    widget = Widget()
    widget.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
