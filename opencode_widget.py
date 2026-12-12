#!/usr/bin/env python3
"""OpenCode floating widget.

A small, frameless, always-on-top desktop widget with a native chat panel.
It talks to the OpenCode server API: prompts are sent over HTTP and replies
stream in through the SSE event feed. Interactive prompts (permission
dialogs and model questions/forms) are rendered inline and answered from the
widget. Features: model/agent pickers, session history, working-directory
picker, thinking/auto-approve toggles, and a resize grip. No browser, no web
view.
"""
import base64
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import fcntl
from datetime import datetime, timedelta
from collections import defaultdict

try:
    import gi
    gi.require_version("Notify", "0.7")
    from gi.repository import Notify
    NOTIFY_AVAILABLE = True
except (ImportError, ValueError):
    NOTIFY_AVAILABLE = False

# Native Wayland does not let a client set or read back its global window
# position, so the widget cannot remember where it was placed. XWayland (X11)
# does, so prefer the X11 backend when a display is available. Override with
# OPENCODE_WIDGET_BACKEND=wayland to opt out.
if os.environ.get("DISPLAY") and not os.environ.get("OPENCODE_WIDGET_BACKEND"):
    os.environ["GDK_BACKEND"] = "x11"

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Pango", "1.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

APP_DIR = os.path.expanduser("~/.local/share/opencode/widget")
STATE_FILE = os.path.join(APP_DIR, "state.json")
MODEL_STATE = os.path.expanduser("~/.local/state/opencode/model.json")
SERVICE_FILE = os.path.expanduser("~/.config/opencode/service.json")
DEFAULT_SERVER = "http://127.0.0.1:49374"
AUTOSTART_FILE = os.path.expanduser("~/.config/autostart/opencode-widget.desktop")
SCRIPT_PATH = os.path.abspath(__file__)

AUTOSTART_CONTENT = f"""[Desktop Entry]
Type=Application
Name=OpenCode Widget
Comment=Floating OpenCode chat widget
Exec=python3 {SCRIPT_PATH}
Icon=opencode-widget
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
    background-color: rgba(20, 22, 30, 0.55);
    border: 1px solid rgba(255, 255, 255, 0.28);
    border-radius: 18px;
    box-shadow: 0 8px 32px rgba(0, 0, 0, 0.35);
}
.header { padding: 8px 10px 4px 10px; }
.title { color: #ffffff; font-weight: bold; font-size: 13px; }
.entry {
    background-color: rgba(255, 255, 255, 0.08);
    color: #ffffff;
    border: 1px solid rgba(255, 255, 255, 0.22);
    border-radius: 10px;
    padding: 7px 9px;
}
.entry text { background-color: transparent; color: #ffffff; }
.entry-placeholder {
    color: rgba(255, 255, 255, 0.35);
    font-size: 12px;
}
.chat text { background-color: transparent; color: #e6e6e6; }
.chat { background-color: transparent; }
.btn {
    background-image: none;
    background-color: rgba(255,255,255,0.12);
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
    border: 1px solid rgba(255,255,255,0.22);
    border-radius: 10px;
    min-height: 22px;
    padding: 1px 6px;
    font-size: 12px;
}
.combo button:hover { background-color: rgba(255,255,255,0.16); }
.status { color: #8b8f98; font-size: 11px; }
.grip { color: rgba(255,255,255,0.55); font-size: 15px; }
.drag-grip { color: rgba(255,255,255,0.45); font-size: 13px; }
popover, popover.background { background-color: rgba(20, 22, 30, 0.60); color: #e6e6e6; }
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


def _strip_jsonc(text):
    out = []
    i = 0
    n = len(text)
    in_str = False
    esc = False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        out.append(c)
        i += 1
    s = "".join(out)
    s = re.sub(r",(\s*[}\]])", r"\1", s)
    return s


def _load_jsonc(path):
    try:
        with open(path) as fh:
            raw = fh.read()
    except OSError:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        try:
            return json.loads(_strip_jsonc(raw))
        except ValueError:
            return None


def _collect_mcp():
    """Return {name: (enabled, path, container_kind)} across config files."""
    result = {}
    for path in (
        os.path.expanduser("~/.config/opencode/opencode.json"),
        os.path.expanduser("~/.config/opencode/opencode.jsonc"),
    ):
        data = _load_jsonc(path)
        if not isinstance(data, dict):
            continue
        mcp = data.get("mcp")
        if not isinstance(mcp, dict):
            continue
        if isinstance(mcp.get("servers"), dict):
            container, kind = mcp["servers"], "servers"
        else:
            container, kind = mcp, "flat"
        for name, cfg in container.items():
            if not isinstance(cfg, dict):
                continue
            enabled = cfg.get("enabled", not cfg.get("disabled", False))
            result[name] = (bool(enabled), path, kind)
    return result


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


# --- server API -------------------------------------------------------------
def _server_url():
    env = os.environ.get("OPENCODE_SERVER")
    if env:
        return env.rstrip("/")
    out = _capture(["opencode", "service", "status"])
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("http://") or line.startswith("https://"):
            return line.rstrip("/")
    # Server not running: start it
    _capture(["opencode", "service", "start"])
    time.sleep(2)
    out = _capture(["opencode", "service", "status"])
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("http://") or line.startswith("https://"):
            return line.rstrip("/")
    return DEFAULT_SERVER


def _service_password():
    try:
        with open(SERVICE_FILE) as fh:
            data = json.load(fh)
        return data.get("password", "")
    except (OSError, ValueError):
        return ""


class Api:
    """Minimal sync client for the OpenCode server HTTP API."""

    def __init__(self):
        self.base = _server_url()
        self.password = _service_password()

    def _auth(self):
        token = base64.b64encode(f"opencode:{self.password}".encode()).decode()
        return "Basic " + token

    def request(self, method, path, body=None, timeout=30):
        url = self.base + path
        data = None
        headers = {"Authorization": self._auth()}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                parsed = json.loads(raw) if raw else None
            except ValueError:
                parsed = raw.decode("utf-8", "replace")
            return exc.code, parsed
        except (urllib.error.URLError, OSError) as exc:
            return 0, str(exc)

    def get(self, path, timeout=30):
        return self.request("GET", path, timeout=timeout)

    def post(self, path, body=None, timeout=30):
        return self.request("POST", path, body if body is not None else {}, timeout)

    def stream(self):
        """Yield decoded event dicts from the SSE endpoint. Blocks; run in a thread."""
        url = self.base + "/api/event"
        req = urllib.request.Request(
            url, headers={"Authorization": self._auth(), "Accept": "text/event-stream"}
        )
        with urllib.request.urlopen(req, timeout=None) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload:
                    continue
                try:
                    yield json.loads(payload)
                except ValueError:
                    continue


# --- local data layer (observability) ---------------------------------------
class Observability:
    """Query local OpenCode SQLite for usage analytics."""

    def __init__(self):
        self.db_path = os.path.expanduser("~/.local/share/opencode/opencode.db")

    def _connect(self):
        try:
            conn = sqlite3.connect(self.db_path, timeout=5)
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            return None

    def get_recent_sessions(self, limit=50, days=30):
        """Return recent sessions with cost/token/model info."""
        conn = self._connect()
        if not conn:
            return []
        cutoff = int((datetime.now() - timedelta(days=days)).timestamp() * 1000)
        try:
            rows = conn.execute("""
                SELECT id, title, agent, model, cost, tokens_input, tokens_output,
                       tokens_reasoning, tokens_cache_read, tokens_cache_write,
                       time_created
                FROM session_v2
                WHERE time_created > ? AND (cost > 0 OR tokens_input > 0 OR tokens_output > 0)
                ORDER BY time_created DESC
                LIMIT ?
            """, (cutoff, limit)).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error:
            return []
        finally:
            conn.close()

    def get_model_switches(self, days=30):
        """Return model switch events from session_message."""
        conn = self._connect()
        if not conn:
            return []
        cutoff = int((datetime.now() - timedelta(days=days)).timestamp() * 1000)
        try:
            rows = conn.execute("""
                SELECT session_id, time_created, data
                FROM session_message
                WHERE type = 'model-switched' AND time_created > ?
                ORDER BY time_created DESC
            """, (cutoff,)).fetchall()
            result = []
            for r in rows:
                try:
                    d = json.loads(r["data"])
                    result.append({
                        "session_id": r["session_id"],
                        "time": r["time_created"],
                        "model": d.get("model", {}).get("id"),
                        "provider": d.get("model", {}).get("providerID"),
                        "variant": d.get("model", {}).get("variant"),
                    })
                except (json.JSONDecodeError, KeyError):
                    continue
            return result
        finally:
            conn.close()

    def get_daily_usage(self, days=30):
        """Aggregate cost/tokens by day."""
        sessions = self.get_recent_sessions(limit=1000, days=days)
        daily = defaultdict(lambda: {"cost": 0.0, "tokens_in": 0, "tokens_out": 0, "sessions": 0})
        for s in sessions:
            ts = s["time_created"] / 1000
            day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            daily[day]["cost"] += s["cost"] or 0
            daily[day]["tokens_in"] += s["tokens_input"] or 0
            daily[day]["tokens_out"] += (s["tokens_output"] or 0) + (s["tokens_reasoning"] or 0)
            daily[day]["sessions"] += 1
        # Return sorted by day
        return [{"day": k, **v} for k, v in sorted(daily.items())]

    def get_agent_model_matrix(self, days=30):
        """Return Agent × Model usage matrix."""
        sessions = self.get_recent_sessions(limit=1000, days=days)
        matrix = defaultdict(lambda: defaultdict(lambda: {"cost": 0.0, "tokens": 0, "sessions": 0}))
        agents = set()
        models = set()
        for s in sessions:
            agent = s["agent"] or "unknown"
            model_raw = s["model"]
            if model_raw:
                try:
                    m = json.loads(model_raw) if isinstance(model_raw, str) else model_raw
                    model = m.get("id", "unknown")
                except (json.JSONDecodeError, TypeError):
                    model = str(model_raw)
            else:
                model = "unknown"
            agents.add(agent)
            models.add(model)
            cost = s["cost"] or 0
            tokens = (s["tokens_input"] or 0) + (s["tokens_output"] or 0)
            matrix[agent][model]["cost"] += cost
            matrix[agent][model]["tokens"] += tokens
            matrix[agent][model]["sessions"] += 1
        return {
            "agents": sorted(agents),
            "models": sorted(models),
            "matrix": {a: dict(m) for a, m in matrix.items()},
        }

    def get_forecast(self, days=30, quota_limit=None):
        """Simple burn-rate forecast: days until quota exhausted."""
        daily = self.get_daily_usage(days)
        if not daily:
            return None
        # Average daily cost over last 7 days
        recent = daily[-7:] if len(daily) >= 7 else daily
        avg_cost = sum(d["cost"] for d in recent) / len(recent)
        total_cost = sum(d["cost"] for d in daily)
        if avg_cost <= 0:
            return {"avg_daily_cost": 0, "total_cost": total_cost, "days_to_limit": None}
        if quota_limit and quota_limit > 0:
            remaining = quota_limit - total_cost
            days_to_limit = max(0, remaining / avg_cost) if remaining > 0 else 0
        else:
            days_to_limit = None
        return {
            "avg_daily_cost": avg_cost,
            "total_cost": total_cost,
            "days_to_limit": days_to_limit,
            "quota_limit": quota_limit,
        }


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
        self.minimalist = bool(state.get("minimalist", False))
        self.keep_above = bool(state.get("keep_above", False))
        self.speak = bool(state.get("speak", False))
        self._buffer = None
        self._started = False
        self._pending = ""
        self.last_reply = ""
        self._cur_reply = []
        self._rz = None
        self.api = Api()
        self._busy = False
        self._sse_thread = None
        self._prompt_box = None
        self._streaming_msgid = None
        self._usage = None
        self._error_shown = False
        self._cfg_timer = None
        self._reply_mark = None
        self._header_timer = None
        self._speech_proc = None
        self._record_proc = None
        self._recording = False
        self._play_proc = None
        self._speech_file = None
        self.obs = Observability()

        self.set_decorated(False)
        self.set_resizable(True)
        self.set_keep_above(self.keep_above)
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
        # (0, 0) is what the old Wayland build wrote when it could not read the
        # real position, so treat it as "unset" and fall back to the default.
        if isinstance(x, int) and isinstance(y, int) and not (x == 0 and y == 0):
            self.move(x, y)
        else:
            display = Gdk.Display.get_default()
            monitor = display.get_primary_monitor() or display.get_monitor(0)
            geom = monitor.get_geometry()
            self.move(geom.width - max(w, DEFAULT_W) - 20, 20)

        self._build_ui()
        self.input_row.set_visible(self.show_input)
        self._apply_minimalist()
        self._populate_models()
        self.update_status()
        self.entry_view.grab_focus()
        self._start_sse()
        self.connect("configure-event", self.on_configure)
        self.add_events(Gdk.EventMask.POINTER_MOTION_MASK)
        self.header.set_opacity(1.0)

    # --- UI ----------------------------------------------------------------
    def _build_ui(self):
        self.overlay = Gtk.Overlay()
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        panel.get_style_context().add_class("panel")
        self.overlay.add(panel)
        self.add(self.overlay)

        # Header (drag handle)
        self.header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.header.get_style_context().add_class("header")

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
        self.header.pack_start(self.drag_box, True, True, 0)

        self.history_btn = Gtk.MenuButton()
        self.history_btn.set_label("History")
        self.history_btn.get_style_context().add_class("btn")
        self._sessions_popover = Gtk.Popover()
        self._sessions_popover.set_position(Gtk.PositionType.BOTTOM)
        self.history_btn.set_popover(self._sessions_popover)
        self.history_btn.connect("clicked", self.on_history_clicked)
        self.header.pack_end(self.history_btn, False, False, 0)

        self.settings_btn = Gtk.MenuButton()
        self.settings_btn.set_label("⚙")
        self.settings_btn.get_style_context().add_class("btn")
        self.settings_btn.set_popover(self._build_settings_popover())
        self.header.pack_end(self.settings_btn, False, False, 0)

        pass
        self.new_btn = Gtk.Button(label="+")
        self.new_btn.set_tooltip_text("New chat")
        self.new_btn.get_style_context().add_class("btn")
        self.new_btn.connect("clicked", self.on_new)
        self.header.pack_end(self.new_btn, False, False, 0)

        self.edit_btn = Gtk.Button(label="✎")
        self.edit_btn.set_tooltip_text("Toggle input")
        self.edit_btn.get_style_context().add_class("btn")
        self.edit_btn.connect("clicked", self.on_toggle_input)
        self.header.pack_end(self.edit_btn, False, False, 0)

        close_btn = Gtk.Button(label="✕")
        close_btn.get_style_context().add_class("btn")
        close_btn.get_style_context().add_class("close")
        close_btn.connect("clicked", lambda *_: self.close())
        self.header.pack_end(close_btn, False, False, 0)

        panel.pack_start(self.header, False, False, 0)

        # Toolbar: model / agent / directory
        self.toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        toolbar = self.toolbar
        toolbar.set_margin_start(10)
        toolbar.set_margin_end(10)
        toolbar.set_margin_bottom(6)

        self.model_combo = Gtk.MenuButton(label="Model")
        self.model_combo.get_style_context().add_class("combo")
        self.model_combo.set_tooltip_text("Model")
        self._model_popover = Gtk.Popover()
        self._model_popover.set_position(Gtk.PositionType.BOTTOM)
        self.model_combo.set_popover(self._model_popover)
        self.model_combo.connect("clicked", self.on_model_menu_clicked)
        toolbar.pack_start(self.model_combo, True, True, 0)

        self.agent_combo = Gtk.MenuButton(label="Agent")
        self.agent_combo.get_style_context().add_class("combo")
        self.agent_combo.set_tooltip_text("Agent")
        self._agent_popover = Gtk.Popover()
        self._agent_popover.set_position(Gtk.PositionType.BOTTOM)
        self.agent_combo.set_popover(self._agent_popover)
        self.agent_combo.connect("clicked", self.on_agent_menu_clicked)
        self.agent_combo.set_label(self.agent)
        toolbar.pack_start(self.agent_combo, False, False, 0)

        self.dir_btn = Gtk.Button(label="📁")
        self.dir_btn.set_tooltip_text(self.cwd)
        self.dir_btn.get_style_context().add_class("btn")
        self.dir_btn.connect("clicked", self.on_pick_dir)
        toolbar.pack_end(self.dir_btn, False, False, 0)

        pass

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
        self._buffer.create_tag("bold", weight=700)
        self._buffer.create_tag("italic", style=2)
        self._buffer.create_tag("code", family="monospace", foreground="#fbbf24",
                                background="#2a2d35")
        self._buffer.create_tag("codeblock", family="monospace", foreground="#e6e6e6",
                                background="#1e2128", left_margin=8, right_margin=8)
        self._buffer.create_tag("h1", weight=700, size=16 * 1024, foreground="#9ecbff")
        self._buffer.create_tag("h2", weight=700, size=14 * 1024, foreground="#9ecbff")
        self._buffer.create_tag("h3", weight=700, size=12 * 1024, foreground="#9ecbff")
        self.view.connect("key-press-event", self.on_view_key)

        self.scroller = Gtk.ScrolledWindow()
        self.scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroller.get_style_context().add_class("chat")
        self.scroller.add(self.view)
        panel.pack_start(self.scroller, True, True, 0)

        # Interactive prompt area (permissions / forms)
        self.prompt_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.prompt_area.set_margin_start(10)
        self.prompt_area.set_margin_end(10)
        self.prompt_area.set_margin_top(4)
        self.prompt_area.set_no_show_all(True)
        self.prompt_area.hide()
        panel.pack_end(self.prompt_area, False, False, 0)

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
        self.drag_grip_mini = Gtk.Label(label="⠿")
        self.drag_grip_mini.get_style_context().add_class("drag-grip")
        eb = Gtk.EventBox()
        eb.set_visible_window(False)
        eb.add(self.drag_grip_mini)
        eb.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        eb.connect("button-press-event", self.on_drag)
        self._drag_eb = eb
        row.pack_start(eb, False, False, 0)

        self.mic_btn = Gtk.Button(label="🎤")
        self.mic_btn.set_tooltip_text("Voice input (Ctrl+M)")
        self.mic_btn.get_style_context().add_class("btn")
        self.mic_btn.connect("clicked", self.on_mic_clicked)
        row.pack_start(self.mic_btn, False, False, 0)

        self.restore_btn = Gtk.Button(label="⤢")
        self.restore_btn.set_tooltip_text("Exit minimalist mode")
        self.restore_btn.get_style_context().add_class("btn")
        self.restore_btn.connect("clicked", lambda *_: self.minimal_check.set_active(False))
        row.pack_start(self.restore_btn, False, False, 0)
        row.pack_start(self.entry_overlay, True, True, 0)

        panel.pack_end(row, False, False, 0)

        # Status + resize grip
        foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        foot.set_margin_start(12)
        foot.set_margin_end(6)
        foot.set_margin_bottom(6)
        self.spinner = Gtk.Spinner()
        self.spinner.set_no_show_all(True)
        self.spinner.set_valign(Gtk.Align.CENTER)
        foot.pack_start(self.spinner, False, False, 0)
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
        # (disabled: refreshing models on focus-in destroyed open dropdowns)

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

        self.minimal_check = Gtk.CheckButton(label="Minimalist mode")
        self.minimal_check.set_active(self.minimalist)
        self.minimal_check.connect("toggled", self.on_toggle_minimalist)
        box.pack_start(self.minimal_check, False, False, 0)

        self.above_check = Gtk.CheckButton(label="Always on top")
        self.above_check.set_active(self.keep_above)
        self.above_check.connect("toggled", self.on_toggle_keep_above)
        box.pack_start(self.above_check, False, False, 0)

        self.speak_check = Gtk.CheckButton(label="Speak replies")
        self.speak_check.set_active(self.speak)
        self.speak_check.connect("toggled", self.on_toggle_speak)
        box.pack_start(self.speak_check, False, False, 0)

        self.autostart_check = Gtk.CheckButton(label="Launch at login")
        self.autostart_check.set_active(autostart_enabled())
        self.autostart_check.connect("toggled", self.on_toggle_autostart)
        box.pack_start(self.autostart_check, False, False, 0)

        self.mcp_check = Gtk.CheckButton(label="Enable MCP servers")
        self.mcp_check.set_active(True)
        self.mcp_check.connect("toggled", self.on_toggle_mcp)
        box.pack_start(self.mcp_check, False, False, 0)

        box.pack_start(Gtk.Label(label="MCP servers:"), False, False, 0)
        self._mcp_server_checks = {}
        for name, (enabled, _path, _kind) in sorted(_collect_mcp().items()):
            cb = Gtk.CheckButton(label=name)
            cb.set_active(enabled)
            cb.connect("toggled", self._on_mcp_server_toggled, name)
            box.pack_start(cb, False, False, 0)
            self._mcp_server_checks[name] = cb

        self.plugins_check = Gtk.CheckButton(label="Enable plugins")
        self.plugins_check.set_active(True)
        self.plugins_check.connect("toggled", self.on_toggle_plugins)
        box.pack_start(self.plugins_check, False, False, 0)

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
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_kinetic_scrolling(True)
        scroller.set_size_request(260, 420)
        scroller.add(box)
        scroller.show_all()
        pop.add(scroller)
        return pop

    def _build_dashboard_popover(self):
        pop = Gtk.Popover()
        pop.set_position(Gtk.PositionType.BOTTOM)
        pop.set_size_request(520, -1)

        notebook = Gtk.Notebook()
        notebook.set_show_tabs(True)
        notebook.set_show_border(False)

        # Tab 1: Timeline / Heatmap
        timeline_box = self._build_timeline_tab()
        timeline_label = Gtk.Label(label="📈 Timeline")
        notebook.append_page(timeline_box, timeline_label)

        # Tab 2: Agent × Model Matrix
        matrix_box = self._build_matrix_tab()
        matrix_label = Gtk.Label(label="📊 Matrix")
        notebook.append_page(matrix_box, matrix_label)

        # Tab 3: Forecast
        forecast_box = self._build_forecast_tab()
        forecast_label = Gtk.Label(label="🔮 Forecast")
        notebook.append_page(forecast_box, forecast_label)

        pop.add(notebook)
        pop.show_all()
        return pop

    def _build_timeline_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        # Header with refresh
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        hdr.pack_start(Gtk.Label(label="Daily Usage (last 30 days)"), True, True, 0)
        refresh = Gtk.Button(label="⟳")
        refresh.get_style_context().add_class("btn")
        refresh.set_size_request(28, 28)
        refresh.connect("clicked", lambda *_: self._refresh_dashboard())
        hdr.pack_end(refresh, False, False, 0)
        box.pack_start(hdr, False, False, 0)

        # Scrolled list
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_size_request(-1, 280)
        self.timeline_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        scroller.add(self.timeline_list)
        box.pack_start(scroller, True, True, 0)

        return box

    def _build_matrix_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        hdr.pack_start(Gtk.Label(label="Agent × Model Usage"), True, True, 0)
        refresh = Gtk.Button(label="⟳")
        refresh.get_style_context().add_class("btn")
        refresh.set_size_request(28, 28)
        refresh.connect("clicked", lambda *_: self._refresh_dashboard())
        hdr.pack_end(refresh, False, False, 0)
        box.pack_start(hdr, False, False, 0)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroller.set_size_request(-1, 280)
        self.matrix_grid = Gtk.Grid()
        self.matrix_grid.set_row_spacing(2)
        self.matrix_grid.set_column_spacing(4)
        scroller.add(self.matrix_grid)
        box.pack_start(scroller, True, True, 0)

        return box

    def _build_forecast_tab(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        box.set_margin_start(10)
        box.set_margin_end(10)
        box.set_margin_top(10)
        box.set_margin_bottom(10)

        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        hdr.pack_start(Gtk.Label(label="Usage Forecast"), True, True, 0)
        refresh = Gtk.Button(label="⟳")
        refresh.get_style_context().add_class("btn")
        refresh.set_size_request(28, 28)
        refresh.connect("clicked", lambda *_: self._refresh_dashboard())
        hdr.pack_end(refresh, False, False, 0)
        box.pack_start(hdr, False, False, 0)

        # Quota input
        quota_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        quota_row.pack_start(Gtk.Label(label="Quota limit ($):"), False, False, 0)
        self.quota_entry = Gtk.Entry()
        self.quota_entry.set_text("10.00")
        self.quota_entry.set_size_request(80, -1)
        quota_row.pack_start(self.quota_entry, False, False, 0)
        quota_row.pack_start(Gtk.Label(label="(leave empty for no limit)"), False, False, 0)
        box.pack_start(quota_row, False, False, 0)

        # Results
        self.forecast_labels = {}
        for key, label in [
            ("total_cost", "Total cost (30d):"),
            ("avg_daily", "Avg daily cost:"),
            ("days_left", "Days until limit:"),
        ]:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            row.pack_start(Gtk.Label(label=label), False, False, 0)
            self.forecast_labels[key] = Gtk.Label(label="—")
            self.forecast_labels[key].get_style_context().add_class("meta")
            row.pack_start(self.forecast_labels[key], False, False, 0)
            box.pack_start(row, False, False, 0)

        # Notification toggle
        self.notify_check = Gtk.CheckButton(label="Desktop notifications on forecast warning")
        self.notify_check.set_active(False)
        box.pack_start(self.notify_check, False, False, 0)

        return box

    def _refresh_dashboard(self):
        threading.Thread(target=self._load_dashboard_data, daemon=True).start()

    def _load_dashboard_data(self):
        obs = Observability()
        # Timeline
        daily = obs.get_daily_usage(30)
        GLib.idle_add(self._render_timeline, daily)
        # Matrix
        matrix = obs.get_agent_model_matrix(30)
        GLib.idle_add(self._render_matrix, matrix)
        # Forecast
        try:
            quota = float(self.quota_entry.get_text().strip()) if self.quota_entry.get_text().strip() else None
        except ValueError:
            quota = None
        forecast = obs.get_forecast(30, quota)
        GLib.idle_add(self._render_forecast, forecast)

    def _render_timeline(self, daily):
        # Clear
        for child in list(self.timeline_list.get_children()):
            self.timeline_list.remove(child)
        if not daily:
            self.timeline_list.pack_start(Gtk.Label(label="No usage data"), False, False, 0)
            self.timeline_list.show_all()
            return
        max_cost = max(d["cost"] for d in daily) if daily else 1
        for d in daily:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            # Day label
            day_label = Gtk.Label(label=d["day"])
            day_label.set_size_request(90, -1)
            day_label.set_halign(Gtk.Align.START)
            row.pack_start(day_label, False, False, 0)
            # Cost bar
            bar = Gtk.ProgressBar()
            bar.set_fraction(min(1.0, d["cost"] / max_cost))
            bar.set_show_text(True)
            bar.set_text(f'${d["cost"]:.4f}  ({d["sessions"]} sessions, {d["tokens_in"] + d["tokens_out"]} tokens)')
            row.pack_start(bar, True, True, 0)
            self.timeline_list.pack_start(row, False, False, 0)
        self.timeline_list.show_all()

    def _render_matrix(self, matrix):
        for child in list(self.matrix_grid.get_children()):
            self.matrix_grid.remove(child)
        agents = matrix.get("agents", [])
        models = matrix.get("models", [])
        if not agents or not models:
            self.matrix_grid.attach(Gtk.Label(label="No data"), 0, 0, 1, 1)
            self.matrix_grid.show_all()
            return
        # Header row
        self.matrix_grid.attach(Gtk.Label(label="Agent \\ Model"), 0, 0, 1, 1)
        for ci, model in enumerate(models):
            lbl = Gtk.Label(label=model[:20])
            lbl.set_halign(Gtk.Align.START)
            self.matrix_grid.attach(lbl, ci + 1, 0, 1, 1)
        # Data rows
        for ri, agent in enumerate(agents):
            lbl = Gtk.Label(label=agent)
            lbl.set_halign(Gtk.Align.START)
            lbl.get_style_context().add_class("meta")
            self.matrix_grid.attach(lbl, 0, ri + 1, 1, 1)
            for ci, model in enumerate(models):
                cell = matrix.get("matrix", {}).get(agent, {}).get(model, {})
                cost = cell.get("cost", 0)
                sessions = cell.get("sessions", 0)
                if cost > 0 or sessions > 0:
                    txt = f'${cost:.4f} ({sessions})'
                else:
                    txt = "—"
                lbl = Gtk.Label(label=txt)
                lbl.set_halign(Gtk.Align.START)
                if cost > 0:
                    lbl.get_style_context().add_class("meta")
                self.matrix_grid.attach(lbl, ci + 1, ri + 1, 1, 1)
        self.matrix_grid.show_all()

    def _render_forecast(self, forecast):
        if not forecast:
            for k in self.forecast_labels:
                self.forecast_labels[k].set_text("—")
            return
        self.forecast_labels["total_cost"].set_text(f'${forecast["total_cost"]:.4f}')
        self.forecast_labels["avg_daily"].set_text(f'${forecast["avg_daily_cost"]:.4f}/day')
        if forecast["days_to_limit"] is not None:
            days = forecast["days_to_limit"]
            self.forecast_labels["days_left"].set_text(f'{days:.1f} days')
            if days < 3 and NOTIFY_AVAILABLE and self.notify_check.get_active():
                self._notify_forecast_warning(days, forecast["avg_daily_cost"])
        else:
            self.forecast_labels["days_left"].set_text("No limit set")

    def _notify_forecast_warning(self, days, avg_cost):
        if not NOTIFY_AVAILABLE:
            return
        try:
            if not hasattr(self, "_notify_init"):
                Notify.init("OpenCode Widget")
                self._notify_init = True
            n = Notify.Notification.new(
                "OpenCode Forecast Warning",
                f"~{days:.1f} days until quota limit at ${avg_cost:.4f}/day",
                "dialog-warning"
            )
            n.set_urgency(Notify.Urgency.NORMAL)
            n.show()
        except Exception:
            pass

    # --- model / agent / dir ----------------------------------------------
    def _populate_models(self):
        models = list_favorite_models()
        if not models:
            models = list_models()  # fall back to everything if no favorites
        active = self.model or ""
        if active and active not in models:
            models = list(models) + [active]
        self._model_options = models
        self.model_combo.set_label(_short_model(active) if active else "default")

    def _refresh_models(self, *_):
        favs = list_favorite_models()
        if not favs:
            favs = list_models()
        if favs != getattr(self, "_model_options", None):
            self._populate_models()
        return False

    def on_model_changed(self, _btn, selected=None):
        self.model = selected if selected is not None else (self.model or "")
        self.model_combo.set_label(_short_model(self.model) if self.model else "default")
        self._save()
        self.update_status()

    def on_agent_changed(self, _btn, selected=None):
        self.agent = selected if selected is not None else (self.agent or "build")
        self.agent_combo.set_label(self.agent)
        self._save()
        self.update_status()

    def on_model_menu_clicked(self, _btn):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_start(6)
        box.set_margin_end(6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        options = [""] + list(getattr(self, "_model_options", []) or [])
        for m in options:
            label = "default" if m == "" else _short_model(m)
            b = Gtk.Button(label=label)
            b.get_style_context().add_class("sess-btn")
            b.connect("clicked", self.on_model_changed, m)
            box.pack_start(b, False, False, 0)
        box.show_all()
        scroller = Gtk.ScrolledWindow()
        scroller.set_size_request(260, 280)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.add(box)
        scroller.show_all()
        old = self._model_popover.get_child()
        if old is not None:
            self._model_popover.remove(old)
        self._model_popover.add(scroller)

    def on_agent_menu_clicked(self, _btn):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_start(6)
        box.set_margin_end(6)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        if self.agent not in AGENTS:
            AGENTS.append(self.agent)
        for a in AGENTS:
            b = Gtk.Button(label=a)
            b.get_style_context().add_class("sess-btn")
            b.connect("clicked", self.on_agent_changed, a)
            box.pack_start(b, False, False, 0)
        box.show_all()
        scroller = Gtk.ScrolledWindow()
        scroller.set_size_request(160, 280)
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.add(box)
        scroller.show_all()
        old = self._agent_popover.get_child()
        if old is not None:
            self._agent_popover.remove(old)
        self._agent_popover.add(scroller)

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

    def on_mic_clicked(self, _btn):
        if self._recording:
            self._stop_recording()
            return
        self._recording = True
        self.mic_btn.set_label("⏹")
        self.status.set_text("Listening… (click ⏹ to stop)")
        threading.Thread(target=self._record_and_transcribe, daemon=True).start()
        dialog.destroy()

    def _stop_recording(self):
        if self._record_proc is not None:
            try:
                self._record_proc.terminate()
            except OSError:
                pass
        self._record_proc = None
        self._recording = False
        GLib.idle_add(self.mic_btn.set_label, "🎤")
        GLib.idle_add(self.update_status)

    def _record_and_transcribe(self):
        import tempfile, os, subprocess, speech_recognition as sr
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            proc = subprocess.Popen(
                ["arecord", "-q", "-f", "S16_LE", "-r", "16000", "-c", "1", path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self._record_proc = proc
            proc.wait()
        except FileNotFoundError:
            GLib.idle_add(self.status.set_text, "arecord not found")
            self._recording = False
            GLib.idle_add(self.mic_btn.set_label, "🎤")
            return
        if not self._recording:
            # stopped early; still try transcribe partial
            pass
        self._record_proc = None
        self._recording = False
        GLib.idle_add(self.mic_btn.set_label, "🎤")
        GLib.idle_add(self.status.set_text, "Transcribing…")
        try:
            r = sr.Recognizer()
            with sr.AudioFile(path) as source:
                audio = r.record(source)
            text = r.recognize_google(audio)
        except Exception as exc:
            GLib.idle_add(self.status.set_text, f"STT failed: {exc}")
            try:
                os.remove(path)
            except OSError:
                pass
            return
        try:
            os.remove(path)
        except OSError:
            pass
        def _insert_text():
            buf = self.entry_buf
            buf.insert_at_cursor(text + " ")
            self.entry_view.grab_focus()
            self.update_status()
            return False
        GLib.idle_add(_insert_text)

    def update_status(self):
        base = os.path.basename(self.cwd.rstrip("/")) or self.cwd
        model = self.model or "default"
        if self._busy:
            self.status.set_text(f"Working… · 📁 {base} · {model} · {self.agent}")
        else:
            self.status.set_text(f"📁 {base} · {model} · {self.agent}")
        self.dir_btn.set_tooltip_text(self.cwd)
        self._set_busy_indicator(self._busy)

    def _set_busy_indicator(self, on):
        if on:
            self.spinner.show()
            self.spinner.start()
        else:
            self.spinner.stop()
            self.spinner.hide()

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
        self._terminate()
        self._clear_prompts()
        self._busy = False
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

    def _apply_minimalist(self):
        mini = self.minimalist
        self.toolbar.set_visible(not mini)
        self.status_box.set_visible(not mini)
        self.scroller.set_visible(not mini)
        self.header.set_visible(not mini)
        for btn in (self.history_btn, self.settings_btn, self.new_btn, self.edit_btn):
            btn.set_visible(not mini)
        if mini:
            self.set_size_request(260, 46)
            self.resize(260, 46)
        if hasattr(self, "_drag_eb"):
            self._drag_eb.set_visible(mini)
        if hasattr(self, "restore_btn"):
            self.restore_btn.set_visible(mini)

    def on_toggle_minimalist(self, chk):
        self.minimalist = chk.get_active()
        self._apply_minimalist()
        self._save()

    def on_toggle_keep_above(self, chk):
        self.keep_above = chk.get_active()
        self.set_keep_above(self.keep_above)
        self._save()

    def on_toggle_speak(self, chk):
        self.speak = chk.get_active()
        if not self.speak:
            self._stop_speech()
        self._save()

    def on_toggle_autostart(self, chk):
        set_autostart(chk.get_active())

    def on_toggle_mcp(self, chk):
        active = chk.get_active()
        for name in _collect_mcp():
            info = _collect_mcp().get(name)
            if not info:
                continue
            _enabled, path, kind = info
            try:
                data = _load_jsonc(path)
                if not isinstance(data, dict):
                    continue
                container = data.get("mcp", {})
                if kind == "servers":
                    container = container.get("servers", {})
                if name in container:
                    container[name]["enabled"] = bool(active)
                    container[name].pop("disabled", None)
                with open(path, "w") as fh:
                    json.dump(data, fh, indent=2)
                    fh.write("\n")
            except (OSError, ValueError):
                continue

    def _on_mcp_server_toggled(self, chk, name):
        info = _collect_mcp().get(name)
        if not info:
            return
        _enabled, path, kind = info
        try:
            data = _load_jsonc(path)
            if not isinstance(data, dict):
                return
            container = data.get("mcp", {})
            if kind == "servers":
                container = container.get("servers", {})
            if name in container:
                container[name]["enabled"] = bool(chk.get_active())
                container[name].pop("disabled", None)
            with open(path, "w") as fh:
                json.dump(data, fh, indent=2)
                fh.write("\n")
        except (OSError, ValueError):
            pass

    def on_toggle_plugins(self, chk):
        active = chk.get_active()
        pdir = os.path.expanduser("~/.config/opencode/plugins")
        try:
            for name in os.listdir(pdir):
                full = os.path.join(pdir, name)
                if not os.path.isfile(full):
                    continue
                if active and name.endswith(".js.disabled"):
                    os.rename(full, full[:-9])  # remove .disabled
                elif (not active) and name.endswith(".js") and not name.endswith(".disabled"):
                    os.rename(full, full + ".disabled")
        except OSError:
            pass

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
        # Bottom edge (compositor resize)
        self._make_resize_handle(
            Gtk.Align.FILL, Gtk.Align.END, -1, 7, False, True, "ns-resize",
            begin=True, edge=Gdk.WindowEdge.SOUTH,
        )
        # Left edge (compositor resize)
        self._make_resize_handle(
            Gtk.Align.START, Gtk.Align.FILL, 7, -1, False, False, "ew-resize",
            begin=True, edge=Gdk.WindowEdge.WEST,
        )
        # Right edge (compositor resize)
        self._make_resize_handle(
            Gtk.Align.END, Gtk.Align.FILL, 7, -1, True, False, "ew-resize",
            begin=True, edge=Gdk.WindowEdge.EAST,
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
        # Bottom-right corner (compositor resize, visible grip)
        corner = self._make_resize_handle(
            Gtk.Align.END, Gtk.Align.END, 22, 22, True, True, "nwse-resize",
            begin=True, edge=Gdk.WindowEdge.SOUTH_EAST,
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
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl:
            if event.keyval in (Gdk.KEY_n,):
                self.on_new()
                return True
            if event.keyval in (Gdk.KEY_k,):
                self._buffer.set_text("")
                return True
            if event.keyval in (Gdk.KEY_m,):
                self.on_mic_clicked(None)
                return True
            if event.keyval in (Gdk.KEY_0,):
                self.minimal_check.set_active(not self.minimalist)
                return True
            if event.keyval in (Gdk.KEY_l,):
                text = self._buffer.get_text(
                    self._buffer.get_start_iter(), self._buffer.get_end_iter(), False
                )
                if text:
                    Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, -1)
                return True
        if event.keyval == Gdk.KEY_Escape and self._busy:
            self._terminate()
            return True
        return False

    def on_view_key(self, _widget, event):
        if event.keyval == Gdk.KEY_Escape and self._busy:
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
                "minimalist": self.minimalist,
                "keep_above": self.keep_above,
                "speak": self.speak,
            }
        )

    def on_destroy(self, *_):
        self._terminate()
        self._stop_speech()
        self._save()
        Gtk.main_quit()

    def _stop_speech(self):
        for attr in ("_speech_proc", "_play_proc"):
            p = getattr(self, attr, None)
            setattr(self, attr, None)
            if p is not None:
                try:
                    p.terminate()
                except OSError:
                    pass
        path = getattr(self, "_speech_file", None)
        self._speech_file = None
        if path:
            try:
                os.remove(path)
            except OSError:
                pass

    def _speak(self, text):
        if not self.speak or not text:
            return
        self._stop_speech()
        import subprocess
        import tempfile
        import os
        fd, path = tempfile.mkstemp(suffix=".mp3", prefix="edge_tts_")
        os.close(fd)
        self._speech_file = path
        gen = None
        try:
            gen = subprocess.Popen(
                ["edge-tts", "-t", text, "--write-media", path, "--no-progress"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            try:
                os.remove(path)
            except OSError:
                pass
            self._speech_file = None
            return
        self._speech_proc = gen

        def play_when_ready():
            try:
                gen.wait()
            except Exception:
                return
            if self._speech_proc is not gen:
                # stopped in the meantime
                return
            if gen.returncode != 0:
                return
            try:
                player = subprocess.Popen(
                    ["gst-play-1.0", "-q", path],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except FileNotFoundError:
                return
            self._play_proc = player
            try:
                player.wait()
            except Exception:
                pass
            # cleanup after playback
            if self._play_proc is player:
                self._play_proc = None
            try:
                os.remove(path)
            except OSError:
                pass
            if self._speech_file == path:
                self._speech_file = None

        threading.Thread(target=play_when_ready, daemon=True).start()

    def on_configure(self, _widget, _event):
        # Fires on every move/resize. Debounce so a drag doesn't write the
        # state file on every event, then persist the settled position.
        if self._cfg_timer is not None:
            GLib.source_remove(self._cfg_timer)
        self._cfg_timer = GLib.timeout_add(400, self._save_after_configure)
        return False

    def _save_after_configure(self):
        self._cfg_timer = None
        self._save()
        return False

    def _on_motion(self, *_):
        try:
            self.header.set_opacity(1.0)
        except Exception:
            pass
        if self._header_timer is not None:
            GLib.source_remove(self._header_timer)
        self._header_timer = GLib.timeout_add(2500, self._fade_header)
        return False

    def _fade_header(self):
        self._header_timer = None
        try:
            self.header.set_opacity(0.35)
        except Exception:
            pass
        return False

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

    def _render_markdown(self, buf, start_iter, text):
        # Lightweight Markdown -> tagged text. Handles headings, fenced code
        # blocks and inline **bold**, *italic*, `code`.
        import re

        def inline_segments(line):
            # returns list of (text, [tag names])
            parts = re.split(r"(`[^`]+`|\*\*[^*]+\*\*|\*[^*]+\*)", line)
            segs = []
            for p in parts:
                if not p:
                    continue
                if p.startswith("`") and p.endswith("`") and len(p) > 1:
                    segs.append((p[1:-1], ["code"]))
                elif p.startswith("**") and p.endswith("**") and len(p) > 4:
                    segs.append((p[2:-2], ["bold"]))
                elif p.startswith("*") and p.endswith("*") and len(p) > 2:
                    segs.append((p[1:-1], ["italic"]))
                else:
                    segs.append((p, []))
            return segs

        it = start_iter
        lines = text.split("\n")
        in_code = False
        code_buf = []
        for line in lines:
            if line.strip().startswith("```"):
                if in_code:
                    # flush code block
                    code_text = "\n".join(code_buf) + "\n"
                    buf.insert_with_tags_by_name(it, code_text, "codeblock", "ai")
                    it = buf.get_end_iter()
                    code_buf = []
                    in_code = False
                else:
                    in_code = True
                continue
            if in_code:
                code_buf.append(line)
                continue
            if line.startswith("### "):
                segs = inline_segments(line[4:])
                for t, tags in segs:
                    buf.insert_with_tags_by_name(it, t, "h3", "ai", *tags)
                    it = buf.get_end_iter()
                buf.insert(it, "\n")
                it = buf.get_end_iter()
            elif line.startswith("## "):
                segs = inline_segments(line[3:])
                for t, tags in segs:
                    buf.insert_with_tags_by_name(it, t, "h2", "ai", *tags)
                    it = buf.get_end_iter()
                buf.insert(it, "\n")
                it = buf.get_end_iter()
            elif line.startswith("# "):
                segs = inline_segments(line[2:])
                for t, tags in segs:
                    buf.insert_with_tags_by_name(it, t, "h1", "ai", *tags)
                    it = buf.get_end_iter()
                buf.insert(it, "\n")
                it = buf.get_end_iter()
            elif line.strip() == "":
                buf.insert(it, "\n")
                it = buf.get_end_iter()
            else:
                segs = inline_segments(line)
                for t, tags in segs:
                    buf.insert_with_tags_by_name(it, t, "ai", *tags)
                    it = buf.get_end_iter()
                buf.insert(it, "\n")
                it = buf.get_end_iter()
        # flush unterminated code block
        if in_code and code_buf:
            buf.insert_with_tags_by_name(it, "\n".join(code_buf) + "\n", "codeblock", "ai")
            it = buf.get_end_iter()
        # remove trailing extra newline added
        # (keep one)

    # --- send / stream -----------------------------------------------------
    def on_input_key(self, _widget, event):
        if event.keyval == Gdk.KEY_m and (event.state & Gdk.ModifierType.CONTROL_MASK):
            self.on_mic_clicked(None)
            return True
        if event.keyval == Gdk.KEY_0 and (event.state & Gdk.ModifierType.CONTROL_MASK):
            self.minimal_check.set_active(not self.minimalist)
            return True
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
                if arg not in getattr(self, "_model_options", []):
                    self._model_options = list(getattr(self, "_model_options", [])) + [arg]
                self.model_combo.set_label(_short_model(arg))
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
                self.agent = arg
                self.agent_combo.set_label(arg)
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

    # --- transport (server API) -------------------------------------------
    @staticmethod
    def _model_ref(ref):
        if not ref:
            return None
        variant = "default"
        if "#" in ref:
            ref, variant = ref.split("#", 1)
        if "/" not in ref:
            return None
        provider, mid = ref.split("/", 1)
        body = {"id": mid, "providerID": provider}
        if variant and variant != "default":
            body["variant"] = variant
        return body

    def _ensure_session(self):
        cwd = self.cwd if os.path.isdir(self.cwd) else os.path.expanduser("~")
        body = {"id": self.sid, "location": {"directory": cwd}}
        ref = self._model_ref(self.model)
        if ref:
            body["model"] = ref
        if self.agent:
            body["agent"] = self.agent
        self.api.post("/api/session", body)

    def _start_sse(self):
        if self._sse_thread is not None and self._sse_thread.is_alive():
            return
        self._sse_thread = threading.Thread(target=self._sse_loop, daemon=True)
        self._sse_thread.start()

    def _sse_loop(self):
        import time

        while True:
            try:
                for event in self.api.stream():
                    GLib.idle_add(self._on_event, event)
            except Exception:
                pass
            time.sleep(2)

    def _on_event(self, event):
        etype = event.get("type", "")
        data = event.get("data", {}) or {}
        if etype == "permission.asked":
            if self._event_sid(data) == self.sid:
                self._show_permission(data)
            return False
        if etype == "form.created":
            form = data.get("form", data)
            if (form.get("sessionID") or self.sid) == self.sid:
                self._show_form(form)
            return False
        if etype in ("permission.replied", "form.replied", "form.cancelled"):
            self._clear_prompts()
            return False
        if data.get("sessionID") != self.sid:
            return False
        if etype == "session.text.delta":
            delta = data.get("delta", "")
            if delta:
                self._cur_reply.append(delta)
                self._insert(delta, "ai")
                self._streaming_msgid = data.get("assistantMessageID")
        elif etype == "session.text.started":
            self._streaming_msgid = data.get("assistantMessageID")
        elif etype == "session.text.ended":
            self._insert("\n", "ai")
        elif etype == "session.reasoning.delta" and self.thinking:
            delta = data.get("delta", "")
            if delta:
                self._insert(delta, "meta")
        elif etype == "session.usage.updated":
            self._usage = data
        elif etype in ("session.step.failed", "session.execution.failed"):
            err = data.get("error") or {}
            msg = err.get("message") if isinstance(err, dict) else None
            if msg and not self._error_shown:
                self._error_shown = True
                self._insert(f"\n⚠ {msg}\n", "meta")
            if etype == "session.execution.failed":
                self._finish()
        elif etype in ("session.execution.succeeded",):
            self._finish()
        return False

    @staticmethod
    def _event_sid(data):
        if data.get("sessionID"):
            return data["sessionID"]
        for key in ("request", "form", "session"):
            nested = data.get(key)
            if isinstance(nested, dict) and nested.get("sessionID"):
                return nested["sessionID"]
        if isinstance(data.get("session"), dict):
            return data["session"].get("id")
        return None

    def _finish(self):
        if not self._busy:
            return
        self._busy = False
        self.last_reply = "".join(self._cur_reply).strip()
        if self.speak:
            self._speak(self.last_reply)
        if self._reply_mark is not None:
            start = self._buffer.get_iter_at_mark(self._reply_mark)
            end = self._buffer.get_end_iter()
            self._buffer.delete(start, end)
            self._render_markdown(self._buffer, start, self.last_reply)
            self._buffer.delete_mark(self._reply_mark)
            self._reply_mark = None
        self._insert("\n", "ai")
        self.entry_view.set_sensitive(True)
        self.update_status()
        self.entry_view.grab_focus()
        u = self._usage
        if u:
            toks = u.get("tokens", {}) or {}
            total_in = toks.get("input", 0) + (toks.get("cache", {}) or {}).get("read", 0)
            total_out = toks.get("output", 0) + toks.get("reasoning", 0)
            cost = u.get("cost", 0) or 0
            self._insert(
                f"\n[{self.model or 'default'} · ${cost:.4f} · in {total_in} out {total_out} tokens]\n",
                "meta",
            )

    def on_send(self, _widget):
        self._stop_speech()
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
        busy = self._busy
        if not busy:
            self._started = False
            self._pending = ""
            self._cur_reply = []
            self._usage = None
            self._error_shown = False
            self._busy = True
            if self._buffer.get_char_count() > 0:
                self._insert("\n")
            self._insert("You\n", "you")
            self._insert(text + "\n\n", "ai")
            self._insert("OpenCode\n", "ai")
            self._reply_mark = self._buffer.create_mark(None, self._buffer.get_end_iter(), True)
            self.update_status()
            self._start_sse()
        else:
            # Allow steering/queuing a follow-up while a reply is in flight.
            if self._buffer.get_char_count() > 0:
                self._insert("\n")
            self._insert("You\n", "you")
            self._insert(text + "\n\n", "ai")
            self._insert("(queued)\n", "meta")
        threading.Thread(target=self._send_worker, args=(text, busy), daemon=True).start()

    def _send_worker(self, text, busy=False):
        self._ensure_session()
        ref = self._model_ref(self.model)
        if ref:
            self.api.post(f"/api/session/{self.sid}/model", {"model": ref})
        if self.agent:
            self.api.post(f"/api/session/{self.sid}/agent", {"agent": self.agent})
        status, body = self.api.post(
            f"/api/session/{self.sid}/prompt", {"text": text}
        )
        if status not in (200, 201):
            if busy:
                GLib.idle_add(self._insert, f"[send failed ({status}): {body}]\n", "meta")
            else:
                GLib.idle_add(self._send_failed, status, body)

    def _send_failed(self, status, body):
        self._insert(f"[send failed ({status}): {body}]\n", "meta")
        self._finish()
        return False

    def _terminate(self):
        if not self._busy:
            return
        self._busy = False
        self._stop_speech()
        threading.Thread(
            target=lambda: self.api.post(f"/api/session/{self.sid}/interrupt"),
            daemon=True,
        ).start()
        self._insert("⏹ stopped\n", "meta")
        self.entry_view.set_sensitive(True)
        self.update_status()

    # --- interactive prompts ----------------------------------------------
    def _clear_prompts(self):
        for child in list(self.prompt_area.get_children()):
            self.prompt_area.remove(child)
        self.prompt_area.hide()
        self.prompt_area.set_no_show_all(True)

    def _show_prompt_area(self):
        self.prompt_area.set_no_show_all(False)
        self.prompt_area.show_all()

    def _show_permission(self, data):
        req = data.get("request", data)
        rid = req.get("id")
        if not rid:
            return
        action = req.get("action", "action")
        resources = req.get("resources") or []
        msg = req.get("message") or f"Allow {action}?"
        self._clear_prompts()

        label = Gtk.Label()
        detail = f"{msg}\n{', '.join(resources)}" if resources else msg
        label.set_markup(f"<b>🔐 Permission</b>\n{GLib.markup_escape_text(detail)}")
        label.set_xalign(0)
        label.set_line_wrap(True)
        self.prompt_area.pack_start(label, False, False, 0)

        btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        for text, decision in (("Allow once", "once"), ("Always", "always"), ("Reject", "reject")):
            b = Gtk.Button(label=text)
            b.get_style_context().add_class("btn")
            b.connect("clicked", self.on_permission_reply, rid, decision)
            btns.pack_start(b, False, False, 0)
        self.prompt_area.pack_start(btns, False, False, 0)
        self._show_prompt_area()

    def on_permission_reply(self, _btn, rid, decision):
        self._clear_prompts()
        threading.Thread(
            target=lambda: self.api.post(
                f"/api/session/{self.sid}/permission/{rid}/reply",
                {"decision": decision},
            ),
            daemon=True,
        ).start()

    def _show_form(self, form):
        fid = form.get("id")
        if not fid:
            return
        fields = form.get("fields", []) or []
        self._clear_prompts()

        title = form.get("title") or "Choose"
        label = Gtk.Label()
        label.set_markup(f"<b>❓ {GLib.markup_escape_text(title)}</b>")
        label.set_xalign(0)
        label.set_line_wrap(True)
        self.prompt_area.pack_start(label, False, False, 0)

        self._form_widgets = {}
        for field in fields:
            if field.get("hidden"):
                continue
            key = field.get("key")
            ftype = field.get("type", "string")
            ftitle = field.get("title") or key or ""
            options = field.get("options") or []
            if not key:
                continue
            flabel = Gtk.Label(label=ftitle)
            flabel.set_xalign(0)
            self.prompt_area.pack_start(flabel, False, False, 0)
            if ftype == "multiselect" and options:
                checks = []
                for opt in options:
                    cb = Gtk.CheckButton(label=opt.get("label", opt.get("value")))
                    cb._value = opt.get("value")
                    checks.append(cb)
                    self.prompt_area.pack_start(cb, False, False, 0)
                self._form_widgets[key] = ("multi", checks)
            elif options:
                combo = Gtk.ComboBoxText()
                combo.get_style_context().add_class("combo")
                for opt in options:
                    combo.append(opt.get("value"), opt.get("label", opt.get("value")))
                combo.set_active(0)
                self.prompt_area.pack_start(combo, False, False, 0)
                self._form_widgets[key] = ("combo", combo)
            elif ftype == "boolean":
                cb = Gtk.CheckButton(label="yes")
                self.prompt_area.pack_start(cb, False, False, 0)
                self._form_widgets[key] = ("bool", cb)
            else:
                entry = Gtk.Entry()
                entry.get_style_context().add_class("entry")
                self.prompt_area.pack_start(entry, False, False, 0)
                self._form_widgets[key] = ("entry", entry)

        submit = Gtk.Button(label="Submit")
        submit.get_style_context().add_class("btn")
        submit.connect("clicked", self.on_form_reply, fid)
        self.prompt_area.pack_start(submit, False, False, 0)
        self._show_prompt_area()

    def on_form_reply(self, _btn, fid):
        answer = {}
        for key, (kind, widget) in getattr(self, "_form_widgets", {}).items():
            if kind == "multi":
                answer[key] = [w._value for w in widget if w.get_active()]
            elif kind == "combo":
                answer[key] = widget.get_active_id()
            elif kind == "bool":
                answer[key] = widget.get_active()
            else:
                answer[key] = widget.get_text()
        self._clear_prompts()
        threading.Thread(
            target=lambda: self.api.post(
                f"/api/session/{self.sid}/form/{fid}/reply", {"answer": answer}
            ),
            daemon=True,
        ).start()


    # --- new chat ----------------------------------------------------------
    def on_new(self, *_):
        self._terminate()
        self._clear_prompts()
        self._busy = False
        self.sid = new_session_id()
        self._buffer.set_text("")
        self.last_reply = ""
        self._save()
        self._insert("New chat started.\n\n", "meta")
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
