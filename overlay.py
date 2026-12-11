#!/usr/bin/env python3
"""Strata overlay — a compact always-on-top dashboard for the local Strata model server.

Polls <STRATA_URL>/metrics (default http://127.0.0.1:8080) and renders an
always-on-top overlay card styled after the Strata web portal. Toggle with
Alt+Z (GNOME custom shortcut) or run ~/strata-overlay/toggle.

Default metrics: model loaded, decode average, live tok/s, GPU load (+ line
graph), GPU temp, context fill (+ donut gauge), power watts. Everything else
from the portal is optional via the gear-button settings pane
(~/.config/strata-overlay/config.json).

Design notes:
- Runs under XWayland (GDK_BACKEND=x11, set before gi import) so EWMH
  _NET_WM_STATE_ABOVE gives real always-on-top on GNOME Wayland.
- Single instance via a unix socket; the toggle script talks to it.
- Metrics fetched on a worker thread; UI updated via GLib.idle_add.
"""
# Hard-force XWayland (must precede any gi/Gtk import: backend is fixed there):
# EWMH _NET_WM_STATE_ABOVE (real always-on-top on GNOME) only works over X11;
# the Wayland backend silently ignores keep-above.
import os

os.environ["GDK_BACKEND"] = "x11"

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib

import json
import math
import socket
import sys
import threading
import time
from urllib.request import urlopen

try:
    import cairo
except ImportError:  # pragma: no cover - cairo ships with PyGObject on Fedora
    cairo = None

STRATA_URL = os.environ.get("STRATA_URL", "http://127.0.0.1:8080").rstrip("/")
RUN_DIR = os.path.join(
    os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state")),
    "strata-overlay",
)
SOCK_PATH = os.path.join(RUN_DIR, "ctl.sock")
CONFIG_PATH = os.environ.get(
    "STRATA_OVERLAY_CONFIG",
    os.path.join(
        os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
        "strata-overlay",
        "config.json",
    ),
)
MARGIN = 14
WIDTH = 360
SPARK_N = 60

POLL_BUSY_S = 0.7
POLL_IDLE_S = 2.0

STATE_STYLE = {
    "idle": "pill-idle",
    "reading": "pill-reading",
    "decompressing": "pill-decompress",
    "decoding": "pill-decode",
    "queued": "pill-queued",
    "error": "pill-error",
}

# optional portal elements (settings pane), all off by default
OPTIONAL = [
    ("phase", "Phase / queue detail"),
    ("prefill", "Prefill tok/s"),
    ("vram", "VRAM used / total"),
    ("cpu", "CPU load"),
    ("ram", "System RAM"),
    ("kv", "KV cache · experts in VRAM"),
    ("last", "Last request line"),
    ("spark", "tok/s sparkline"),
    ("pcie", "PCIe gen / width"),
]


def default_config():
    return {"elements": {key: False for key, _ in OPTIONAL}}


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
        base = default_config()
        base["elements"].update(cfg.get("elements", {}))
        pos = cfg.get("position")
        if isinstance(pos, dict):
            base["position"] = pos
        return base
    except (OSError, ValueError):
        return default_config()


def save_config(cfg):
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(CONFIG_PATH, "w") as f:
            json.dump(cfg, f, indent=1)
    except OSError as e:
        print(f"[strata-overlay] config save failed: {e}", file=sys.stderr, flush=True)


def human(n):
    if n is None:
        return "—"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return f"{int(n)}"


def gib(b):
    if b is None:
        return "—"
    return f"{b / 2**30:.1f}"


CSS = """
window {
  background-color: rgba(13, 15, 19, 0.92);
  border-radius: 14px;
  border: 1px solid rgba(255, 255, 255, 0.07);
}
.title   { color: #8b949e; font-size: 11px; font-weight: 700; letter-spacing: 2px; }
.model   { color: #6e7681; font-size: 10px; }
.big     { color: #e6edf3; font-size: 28px; font-weight: 700; font-family: monospace; }
.unit    { color: #7d8590; font-size: 11px; }
.sub     { color: #7d8590; font-size: 11px; }
.phase   { color: #58a6ff; font-size: 11px; font-weight: 600; }
.statval { color: #e6edf3; font-size: 14px; font-family: monospace; }
.statkey { color: #7d8590; font-size: 10px; }
.last    { color: #8b949e; font-size: 10px; font-family: monospace; }
.pill    { border-radius: 9px; padding: 1px 8px; font-size: 10px; font-weight: 700; }
.pill-idle       { color: #8b949e; background-color: rgba(139,148,158,0.14); }
.pill-reading    { color: #58a6ff; background-color: rgba(88,166,255,0.14); }
.pill-decompress { color: #f0883e; background-color: rgba(240,136,62,0.14); }
.pill-decode     { color: #3fb950; background-color: rgba(63,185,80,0.14); }
.pill-queued     { color: #d29922; background-color: rgba(210,153,34,0.14); }
.pill-error      { color: #f85149; background-color: rgba(248,81,73,0.14); }
.gear    { background: transparent; border: none; box-shadow: none; padding: 0 4px;
           color: #6e7681; font-size: 13px; }
.gear:hover { color: #e6edf3; }
.pane    { background-color: rgba(255,255,255,0.03); border-radius: 10px; }
.pane-title { color: #8b949e; font-size: 10px; font-weight: 700; letter-spacing: 1px; }
checkbutton { color: #c9d1d9; font-size: 11px; }
"""


class Gauge(Gtk.DrawingArea):
    """Donut gauge (context fill), portal-style."""

    def __init__(self):
        super().__init__()
        self.set_size_request(96, 96)
        self.fraction = 0.0
        self.center = ""
        self.connect("draw", self._draw)

    def set(self, fraction, center_text):
        self.fraction = max(0.0, min(1.0, fraction))
        self.center = center_text
        self.queue_draw()

    def _draw(self, area, cr):
        w = area.get_allocated_width()
        h = area.get_allocated_height()
        cx, cy = w / 2, h / 2
        r = min(w, h) / 2 - 7
        lw = 8
        # track
        cr.set_source_rgba(1, 1, 1, 0.08)
        cr.set_line_width(lw)
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()
        # value arc (teal)
        if self.fraction > 0.001:
            cr.set_source_rgb(0.176, 0.835, 0.749)
            if cairo is not None:
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
            start = -math.pi / 2
            cr.arc(cx, cy, r, start, start + 2 * math.pi * self.fraction)
            cr.stroke()
        # center text
        if self.center:
            cr.set_source_rgb(0.90, 0.92, 0.95)
            try:
                cr.select_font_face("monospace", 0, 0)
            except Exception:
                pass
            cr.set_font_size(17)
            ext = cr.text_extents(self.center)
            cr.move_to(cx - ext.width / 2 - ext.x_bearing, cy - ext.height / 2 - ext.y_bearing)
            cr.show_text(self.center)
        return False


class LineGraph(Gtk.DrawingArea):
    """Scrolling line chart (GPU load 0-100%), portal-style."""

    def __init__(self):
        super().__init__()
        self.set_size_request(-1, 72)
        self.data = []
        self.connect("draw", self._draw)

    def set_data(self, values):
        self.data = [v for v in (values or []) if v is not None]
        self.queue_draw()

    def _draw(self, area, cr):
        w = area.get_allocated_width()
        h = area.get_allocated_height()
        pad = 4
        # gridlines at 0 / 50 / 100
        cr.set_line_width(1)
        for frac in (0.0, 0.5, 1.0):
            y = pad + (1 - frac) * (h - 2 * pad)
            cr.set_source_rgba(1, 1, 1, 0.06)
            cr.move_to(pad, y)
            cr.line_to(w - pad, y)
            cr.stroke()
        data = self.data
        if len(data) < 2:
            return False
        n = len(data)
        step = (w - 2 * pad) / (n - 1)

        def y_of(v):
            return pad + (1 - min(max(v, 0), 100) / 100) * (h - 2 * pad)

        # faint fill
        cr.set_source_rgba(0.345, 0.651, 0.996, 0.12)
        cr.move_to(pad, h - pad)
        for i, v in enumerate(data):
            cr.line_to(pad + i * step, y_of(v))
        cr.line_to(pad + (n - 1) * step, h - pad)
        cr.close_path()
        cr.fill()
        # line
        cr.set_source_rgb(0.345, 0.651, 0.996)
        cr.set_line_width(1.5)
        for i, v in enumerate(data):
            x = pad + i * step
            y = y_of(v)
            if i == 0:
                cr.move_to(x, y)
            else:
                cr.line_to(x, y)
        cr.stroke()
        # current value, top-right
        cur = f"{data[-1]:.0f}%"
        cr.set_source_rgb(0.90, 0.92, 0.95)
        try:
            cr.select_font_face("monospace", 0, 0)
        except Exception:
            pass
        cr.set_font_size(11)
        ext = cr.text_extents(cur)
        cr.move_to(w - pad - ext.width - ext.x_bearing, pad + 10 - ext.y_bearing)
        cr.show_text(cur)
        return False


class Spark(Gtk.DrawingArea):
    """Tiny tok/s sparkline (optional element)."""

    def __init__(self):
        super().__init__()
        self.set_size_request(-1, 42)
        self.data = []
        self.connect("draw", self._draw)

    def _draw(self, area, cr):
        w = area.get_allocated_width()
        h = area.get_allocated_height()
        data = [v for v in self.data if v is not None]
        if len(data) < 2:
            return False
        mx = max(data) or 1.0
        n = len(data)
        step = w / (n - 1)
        cr.set_source_rgba(0.24, 0.72, 0.31, 0.15)
        cr.move_to(0, h)
        for i, v in enumerate(data):
            cr.line_to(i * step, h - (v / mx) * (h - 4) - 2)
        cr.line_to(w, h)
        cr.close_path()
        cr.fill()
        cr.set_source_rgb(0.24, 0.72, 0.31)
        cr.set_line_width(1.5)
        for i, v in enumerate(data):
            x = i * step
            y = h - (v / mx) * (h - 4) - 2
            if i == 0:
                cr.move_to(x, y)
            else:
                cr.line_to(x, y)
        cr.stroke()
        return False


class Overlay:
    def __init__(self):
        self.data = None
        self.stop = False
        self.cfg = load_config()
        self._pill_class = "pill-idle"
        self._build()
        self.apply_config()
        self._start_control_server()
        threading.Thread(target=self._poll_loop, daemon=True).start()

    # ---------- UI helpers ----------

    def _label(self, text="", *classes):
        l = Gtk.Label(label=text)
        for c in classes:
            l.get_style_context().add_class(c)
        return l

    def _stat_cell(self, grid, row, col):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        val = self._label("—", "statval")
        key = self._label("", "statkey")
        key.set_xalign(0)
        box.pack_start(val, False, False, 0)
        box.pack_start(key, False, False, 0)
        grid.attach(box, col, row, 1, 1)
        return box, val

    def _build(self):
        self.win = Gtk.Window()
        self.win.set_title("strata-overlay")
        self.win.set_decorated(False)
        self.win.set_resizable(False)
        self.win.set_keep_above(True)
        self.win.set_skip_taskbar_hint(True)
        self.win.set_skip_pager_hint(True)

        screen = self.win.get_screen()
        rgba = screen.get_rgba_visual()
        if rgba is not None:
            self.win.set_visual(rgba)
        css = Gtk.CssProvider()
        css.load_from_data(CSS.encode())
        Gtk.StyleContext.add_provider_for_screen(
            screen, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_margin_top(12)
        root.set_margin_bottom(12)
        root.set_margin_start(14)
        root.set_margin_end(14)
        self.win.add(root)

        # header: title + state pill + gear
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        header.pack_start(self._label("STRATA", "title"), False, False, 0)
        self.pill = self._label("IDLE", "pill", "pill-idle")
        gear = Gtk.Button(label="⚙")
        gear.get_style_context().add_class("gear")
        gear.set_relief(Gtk.ReliefStyle.NONE)
        gear.connect("clicked", self._toggle_pane)
        header.pack_end(gear, False, False, 0)
        header.pack_end(self.pill, False, False, 6)
        root.pack_start(header, False, False, 0)

        # model loaded line
        self.model = self._label("—", "model")
        self.model.set_xalign(0)
        self.model.set_line_wrap(True)
        root.pack_start(self.model, False, False, 0)

        # speed: live tok/s big + optional prefill
        speed = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.speed = self._label("—", "big")
        speed.pack_start(self.speed, False, False, 0)
        self.speed_unit = self._label("tok/s", "unit")
        self.speed_unit.set_valign(Gtk.Align.END)
        self.speed_unit.set_xalign(0)
        speed.pack_start(self.speed_unit, False, False, 0)
        self.prefill = self._label("", "sub")
        speed.pack_end(self.prefill, False, False, 0)
        root.pack_start(speed, False, False, 0)

        # default stat grid: decode avg | gpu load / gpu temp | power
        grid = Gtk.Grid()
        grid.set_column_spacing(16)
        grid.set_row_spacing(8)
        self._avg_box, self.v_avg = self._stat_cell(grid, 0, 0)
        self._gpu_box, self.v_gpu = self._stat_cell(grid, 0, 1)
        self._temp_box, self.v_temp = self._stat_cell(grid, 1, 0)
        self._power_box, self.v_power = self._stat_cell(grid, 1, 1)
        root.pack_start(grid, False, False, 0)

        # context gauge + fill label
        ctx = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.gauge = Gauge()
        ctx.pack_start(self.gauge, False, False, 0)
        ctxbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        ctxbox.set_valign(Gtk.Align.CENTER)
        k = self._label("CONTEXT FILL", "statkey")
        k.set_xalign(0)
        ctxbox.pack_start(k, False, False, 0)
        self.ctx_label = self._label("—", "statval")
        self.ctx_label.set_xalign(0)
        ctxbox.pack_start(self.ctx_label, False, False, 0)
        self.ctx_sub = self._label("", "sub")
        self.ctx_sub.set_xalign(0)
        ctxbox.pack_start(self.ctx_sub, False, False, 0)
        ctx.pack_start(ctxbox, False, False, 0)
        root.pack_start(ctx, False, False, 0)

        # GPU load line graph
        gpu_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        gk = self._label("GPU LOAD", "statkey")
        gpu_head.pack_start(gk, False, False, 0)
        self.gpu_graph = LineGraph()
        root.pack_start(gpu_head, False, False, 0)
        root.pack_start(self.gpu_graph, False, False, 0)

        # optional: phase / queue
        self.phase = self._label("", "phase")
        self.phase.set_xalign(0)
        root.pack_start(self.phase, False, False, 0)

        # optional grid: vram | cpu | ram
        ogrid = Gtk.Grid()
        ogrid.set_column_spacing(16)
        ogrid.set_row_spacing(8)
        self._vram_box, self.v_vram = self._stat_cell(ogrid, 0, 0)
        self._cpu_box, self.v_cpu = self._stat_cell(ogrid, 0, 1)
        self._ram_box, self.v_ram = self._stat_cell(ogrid, 0, 2)
        root.pack_start(ogrid, False, False, 0)

        # optional kv / pcie
        self.kv_label = self._label("", "sub")
        self.kv_label.set_xalign(0)
        root.pack_start(self.kv_label, False, False, 0)
        self.pcie_label = self._label("", "sub")
        self.pcie_label.set_xalign(0)
        root.pack_start(self.pcie_label, False, False, 0)

        # optional sparkline
        self.spark = Spark()
        root.pack_start(self.spark, False, False, 0)

        # optional last request
        self.last = self._label("", "last")
        self.last.set_xalign(0)
        self.last.set_line_wrap(True)
        root.pack_start(self.last, False, False, 0)

        # settings pane (revealer)
        self.revealer = Gtk.Revealer()
        self.revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        pane.get_style_context().add_class("pane")
        pane.set_margin_top(8)
        pane.set_margin_bottom(8)
        pane.set_margin_start(10)
        pane.set_margin_end(10)
        pt = self._label("OPTIONAL ELEMENTS", "pane-title")
        pt.set_xalign(0)
        pane.pack_start(pt, False, False, 4)
        self.checks = {}
        for key, label in OPTIONAL:
            cb = Gtk.CheckButton(label=label)
            cb.set_active(bool(self.cfg["elements"].get(key, False)))
            cb.connect("toggled", self._on_check, key)
            pane.pack_start(cb, False, False, 0)
            self.checks[key] = cb
        self.revealer.add(pane)
        root.pack_start(self.revealer, False, False, 0)

        # footer
        self.footer = self._label("", "model")
        self.footer.set_xalign(0)
        root.pack_start(self.footer, False, False, 0)

        self.win.set_default_size(WIDTH, -1)
        self.win.connect("key-press-event", self._on_key)
        self.win.connect("button-press-event", self._on_press)
        self.win.connect("button-release-event", self._on_release)
        self.win.show_all()

        disp = Gdk.Display.get_default()
        dname = disp.get_name() if disp is not None else "?"
        print(f"[strata-overlay] display backend: {dname}", file=sys.stderr, flush=True)

        # saved position, else top-right of the primary monitor's work area
        pos = self.cfg.get("position")
        if pos and self._pos_valid(pos):
            self.win.move(int(pos["x"]), int(pos["y"]))
        elif disp is not None:
            mon = disp.get_monitor(0)
            if mon is not None:
                wa = mon.get_workarea()
                self.win.move(wa.x + wa.width - WIDTH - MARGIN, wa.y + MARGIN)
        self._save_id = 0
        self.win.connect("configure-event", self._on_configure)

    # ---------- settings ----------

    def _toggle_pane(self, _btn):
        self.revealer.set_reveal_child(not self.revealer.get_reveal_child())

    def _on_check(self, cb, key):
        self.cfg["elements"][key] = cb.get_active()
        save_config(self.cfg)
        self.apply_config()

    def apply_config(self):
        els = self.cfg["elements"]
        self.phase.set_visible(bool(els.get("phase")))
        self.prefill.set_visible(bool(els.get("prefill")))
        self._vram_box.set_visible(bool(els.get("vram")))
        self._cpu_box.set_visible(bool(els.get("cpu")))
        self._ram_box.set_visible(bool(els.get("ram")))
        self.kv_label.set_visible(bool(els.get("kv")))
        self.last.set_visible(bool(els.get("last")))
        self.spark.set_visible(bool(els.get("spark")))
        self.pcie_label.set_visible(bool(els.get("pcie")))

    # ---------- position persistence ----------

    def _on_configure(self, _w, event):
        # dragging fires many configure events; debounce the save
        if self._save_id:
            GLib.source_remove(self._save_id)
        self._save_id = GLib.timeout_add(400, self._save_position)
        return False

    def _save_position(self):
        self._save_id = 0
        try:
            x, y = self.win.get_position()
        except Exception:
            return False
        self.cfg["position"] = {"x": int(x), "y": int(y)}
        save_config(self.cfg)
        return False

    def _pos_valid(self, pos):
        """Saved coords must land on some monitor, else fall back to default."""
        disp = Gdk.Display.get_default()
        if disp is None:
            return False
        x, y = int(pos.get("x", -1)), int(pos.get("y", -1))
        for i in range(disp.get_n_monitors()):
            m = disp.get_monitor(i)
            if m is None:
                continue
            g = m.get_geometry()
            if g.x <= x <= g.x + g.width and g.y <= y <= g.y + g.height:
                return True
        return False

    # ---------- interaction ----------

    def _on_key(self, _w, event):
        if event.keyval == Gdk.KEY_Escape:
            self.hide()
        return False

    def _on_press(self, _w, event):
        if event.button == 1:
            self.win.begin_move_drag(
                event.button, int(event.x_root), int(event.y_root), event.time
            )
        return False

    def toggle(self):
        if self.win.get_visible():
            self.hide()
        else:
            self.show()
        return False

    def show(self):
        self.win.show()
        # mutter forgets the position of unmapped windows and re-centers them
        # on map; snap back to the saved spot instead
        pos = self.cfg.get("position")
        if pos and self._pos_valid(pos):
            self.win.move(int(pos["x"]), int(pos["y"]))
        self.win.present()
        return False

    def _on_release(self, _w, event):
        # drag ended: save immediately (debounce is backup, not the only path)
        self._save_position()
        return False

    def hide(self):
        self._save_position()
        self.win.hide()
        return False

    def quit(self):
        self.stop = True
        self._save_position()
        try:
            os.unlink(SOCK_PATH)
        except OSError:
            pass
        Gtk.main_quit()
        return False

    # ---------- data ----------

    def _set_pill(self, state):
        cls = STATE_STYLE.get(state, "pill-idle")
        if cls != self._pill_class:
            ctx = self.pill.get_style_context()
            ctx.remove_class(self._pill_class)
            ctx.add_class(cls)
            self._pill_class = cls
        self.pill.set_text(state.upper() if state else "—")

    def _offline(self):
        self._set_pill("error")
        self.pill.set_text("OFFLINE")
        self.speed.set_text("—")
        self.speed_unit.set_text(f"waiting for {STRATA_URL}")
        self.phase.set_text("")
        self.model.set_text("no model loaded")
        for lbl in (self.v_avg, self.v_gpu, self.v_temp, self.v_power,
                    self.v_vram, self.v_cpu, self.v_ram):
            lbl.set_text("—")
        self.gauge.set(0.0, "—")
        self.ctx_label.set_text("context —")
        self.ctx_sub.set_text("")
        self.gpu_graph.set_data([])
        self.kv_label.set_text("")
        self.pcie_label.set_text("")
        self.spark.data = []
        self.spark.queue_draw()
        self.last.set_text("")
        self.footer.set_text(f"Strata unreachable at {STRATA_URL} — retrying…")

    def update(self, data):
        if data is None:
            self._offline()
            return False
        self.data = data
        eng = data.get("engine") or {}
        live = data.get("live") or {}
        hw = data.get("hardware") or {}
        hws = data.get("hardware_static") or {}
        totals = data.get("totals") or {}
        reqs = data.get("requests") or []

        state = live.get("state") or "idle"
        self._set_pill(state)

        # model loaded
        model = eng.get("model")
        self.model.set_text(model if model else "no model loaded")

        # live tok/s (big)
        if live.get("tok_s") is not None:
            self.speed.set_text(f"{live['tok_s']:.0f}")
            self.speed_unit.set_text("tok/s live")
        elif reqs and reqs[0].get("decode_tok_s"):
            self.speed.set_text(f"{reqs[0]['decode_tok_s']:.0f}")
            self.speed_unit.set_text("tok/s last")
        else:
            self.speed.set_text("—")
            self.speed_unit.set_text("tok/s")

        # decode average (session-wide, from totals)
        dec_ms = totals.get("decode_ms") or 0
        out_tok = totals.get("output_tokens") or 0
        if dec_ms > 0 and out_tok > 0:
            self.v_avg.set_text(f"{out_tok / (dec_ms / 1000.0):.1f}")
        else:
            self.v_avg.set_text("—")
        self._set_key(self.v_avg, "Decode avg tok/s")

        # gpu load / temp / power (defaults)
        self.v_gpu.set_text(
            f"{hw['gpu_util']:.0f}%" if hw.get("gpu_util") is not None else "—"
        )
        self._set_key(self.v_gpu, "GPU load")
        self.v_temp.set_text(
            f"{hw['gpu_temp']:.0f}°C" if hw.get("gpu_temp") is not None else "—"
        )
        self._set_key(self.v_temp, "GPU temp")
        pw, pl = hw.get("gpu_power"), hw.get("gpu_power_limit")
        self.v_power.set_text(f"{pw:.0f} W" if pw is not None else "—")
        if pw is not None and pl:
            self._set_key(self.v_power, f"Power / {pl:.0f} W limit")
        else:
            self._set_key(self.v_power, "Power")

        # context gauge
        if state != "idle" and live.get("prompt_total") is not None:
            used = (live.get("prompt_total") or 0) + (live.get("generated") or 0)
        elif reqs:
            r = reqs[0]
            used = (r.get("prompt_total") or 0) + (r.get("output_tokens") or 0)
        else:
            used = 0
        max_ctx = eng.get("max_context") or 0
        if max_ctx:
            frac = min(used / max_ctx, 1.0)
            self.gauge.set(frac, f"{frac * 100:.0f}%")
            self.ctx_label.set_text(f"{human(used)} / {human(max_ctx)} tok")
            kv_res = eng.get("kv_resident")
            self.ctx_sub.set_text(
                f"kv int8 · resident {human(kv_res)}" if kv_res else ""
            )
        else:
            self.gauge.set(0.0, "—")
            self.ctx_label.set_text("context —")
            self.ctx_sub.set_text("")

        # gpu load line graph (history)
        hist = data.get("history") or {}
        self.gpu_graph.set_data(hist.get("gpu_util"))

        # optional: phase / queue
        queued = live.get("queued") or 0
        if state == "idle":
            self.phase.set_text(f"queue {queued}" if queued else "idle")
        else:
            gen, mx = live.get("generated"), live.get("max_tokens")
            detail = ""
            if gen is not None and mx:
                detail = f" · {human(gen)}/{human(mx)} tok"
            elif gen is not None:
                detail = f" · {human(gen)} tok"
            if queued:
                detail += f" · queued {queued}"
            self.phase.set_text(state + detail)

        # optional prefill — same formula as the portal's speed cell:
        # live rate while busy, else run average from totals, else last request
        pf = live.get("prefill_tok_s_mean") if state != "idle" else None
        if pf is None:
            pt, pr, pms = totals.get("prompt_tokens"), totals.get("reused"), totals.get("prompt_ms")
            if pt is not None and pms:
                pf = max(0.0, (pt - (pr or 0)) / (pms / 1000.0))
        if pf is None and reqs:
            r = reqs[0]
            pms = r.get("prompt_ms") or 0
            if pms > 0:
                pf = max(0.0, ((r.get("prompt_tokens") or 0) - (r.get("reused") or 0)) / (pms / 1000.0))
        self.prefill.set_text(f"prefill {pf:,.0f} tok/s" if pf else "prefill —")

        # optional vram / cpu / ram
        self.v_vram.set_text(
            f"{gib(hw.get('gpu_mem_used'))}/{gib(hw.get('gpu_mem_total'))} GiB"
            if hw.get("gpu_mem_used") is not None
            else "—"
        )
        self._set_key(self.v_vram, "VRAM")
        self.v_cpu.set_text(f"{hw['cpu']:.0f}%" if hw.get("cpu") is not None else "—")
        self._set_key(self.v_cpu, "CPU")
        self.v_ram.set_text(
            f"{gib(hw.get('ram_used'))}/{gib(hw.get('ram_total'))} GiB"
            if hw.get("ram_used") is not None
            else "—"
        )
        self._set_key(self.v_ram, "RAM")

        # optional kv / experts
        kv = eng.get("kv")
        resident = eng.get("kv_resident")
        slots = eng.get("expert_slots")
        experts = eng.get("experts")
        parts = []
        if kv:
            parts.append(f"KV {kv}" + (f" · resident {human(resident)}" if resident else ""))
        if slots is not None and experts:
            parts.append(f"experts in VRAM {human(slots)}/{human(experts)}")
        self.kv_label.set_text(" · ".join(parts))

        # optional pcie
        pg, pgm = hw.get("gpu_pcie_gen"), hw.get("gpu_pcie_gen_max")
        pwid, pwidm = hw.get("gpu_pcie_width"), hw.get("gpu_pcie_width_max")
        if pg is not None:
            self.pcie_label.set_text(
                f"PCIe gen {pg}/{pgm} · width {pwid}/{pwidm}"
            )
        else:
            self.pcie_label.set_text("")

        # optional sparkline
        self.spark.data = (hist.get("tok_s") or [])[-SPARK_N:]
        self.spark.queue_draw()

        # optional last request
        if reqs:
            r = reqs[0]
            t = time.strftime("%H:%M:%S", time.localtime(r.get("time") or 0))
            hit = r.get("hit_rate")
            line = (
                f"{t} · {r.get('duration_s', 0):.1f}s · "
                f"{human(r.get('output_tokens'))} out · "
                f"{(r.get('decode_tok_s') or 0):.0f} tok/s"
            )
            if hit is not None:
                line += f" · cache hit {hit * 100:.1f}%"
            self.last.set_text(f"last: {line}")
        else:
            self.last.set_text("")

        # footer
        gpu = hws.get("gpu_name") or ""
        ver = eng.get("engine") or ""
        self.footer.set_text(gpu + (f" · v{ver}" if ver else ""))
        return False

    def _set_key(self, value_label, text):
        box = value_label.get_parent()
        children = box.get_children() if box is not None else []
        if len(children) > 1:
            children[1].set_text(text)

    # ---------- control socket ----------

    def _start_control_server(self):
        os.makedirs(RUN_DIR, exist_ok=True)
        srv = None
        for _ in range(2):
            try:
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(SOCK_PATH)
                break
            except OSError:
                c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                c.settimeout(1.0)
                try:
                    c.connect(SOCK_PATH)
                    c.sendall(b"toggle\n")
                    c.close()
                    sys.exit(0)  # already running -> just toggle it
                except OSError:
                    try:
                        os.unlink(SOCK_PATH)
                    except OSError:
                        pass
        if srv is None:
            sys.exit(1)
        srv.listen(4)
        srv.settimeout(0.5)
        threading.Thread(target=self._accept_loop, args=(srv,), daemon=True).start()

    def _accept_loop(self, srv):
        while not self.stop:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            cmd = ""
            try:
                cmd = conn.recv(64).decode(errors="replace").strip()
            except OSError:
                pass
            finally:
                conn.close()
            if cmd == "toggle":
                GLib.idle_add(self.toggle)
            elif cmd == "show":
                GLib.idle_add(self.show)
            elif cmd == "hide":
                GLib.idle_add(self.hide)
            elif cmd == "quit":
                GLib.idle_add(self.quit)

    # ---------- polling ----------

    def _poll_loop(self):
        while not self.stop:
            data = None
            try:
                with urlopen(STRATA_URL + "/metrics", timeout=3) as r:
                    data = json.loads(r.read().decode())
            except Exception:
                data = None
            GLib.idle_add(self.update, data)
            state = (data or {}).get("live", {}).get("state")
            time.sleep(POLL_BUSY_S if state and state != "idle" else POLL_IDLE_S)


def main():
    Overlay()
    Gtk.main()


if __name__ == "__main__":
    main()