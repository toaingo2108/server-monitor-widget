#!/usr/bin/env python3
"""Server Monitor Widget for Linux (GTK 3).

Small always-on-top desktop widget showing the state of several Linux servers: CPU, RAM, disks,
uptime, network, systemd services and Docker containers. Each server is checked over SSH
(key login, BatchMode) with one short shell script on stdin; nothing is installed on the server.
Optional GNOME top-bar extension and desktop notifications on problems.
"""
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

# Prefer X11/XWayland so "always on top" and window position work on GNOME Wayland.
# (Not passed on to the terminals it opens.)
_GDK_SET_BY_US = "GDK_BACKEND" not in os.environ
os.environ.setdefault("GDK_BACKEND", "x11,wayland")

# package manager -> install command and the packages providing GTK 3 + cairo for Python
PKG = [
    ("apt-get", ["apt-get", "install", "-y"], ["python3-gi", "python3-gi-cairo", "gir1.2-gtk-3.0"]),
    ("dnf", ["dnf", "install", "-y"], ["python3-gobject", "python3-cairo", "gtk3"]),
    ("zypper", ["zypper", "--non-interactive", "install"], ["python3-gobject", "python3-gobject-cairo", "typelib-1_0-Gtk-3_0"]),
    ("pacman", ["pacman", "-S", "--needed", "--noconfirm"], ["python-gobject", "python-cairo", "gtk3"]),
]
_pm = next((p for p in PKG if shutil.which(p[0])), PKG[0])
DEPS = _pm[2]


def _ensure_deps():
    """If GTK bindings are missing, offer to install them with a graphical password prompt."""
    try:
        import cairo  # noqa: F401
        import gi
        gi.require_foreign("cairo")   # python3-gi-cairo: without it GTK cannot hand drawing contexts to Python
        gi.require_version("Gtk", "3.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Gtk, PangoCairo  # noqa: F401
        return
    except Exception:
        pass
    msg = "Server Monitor Widget cần cài thêm thư viện: " + " ".join(DEPS) + "\n\nCài ngay? (sẽ hỏi mật khẩu)"
    ok = True
    if shutil.which("zenity"):
        ok = subprocess.call(["zenity", "--question", "--title=Server Monitor Widget", "--width=420", "--text=" + msg]) == 0
    if not ok:
        sys.exit(1)
    cmd = _pm[1] + DEPS
    rc = subprocess.call((["pkexec"] if shutil.which("pkexec") else ["sudo"]) + cmd)
    if rc != 0:
        err = "Không cài được thư viện. Hãy chạy trong Terminal:\n  sudo " + " ".join(cmd)
        if shutil.which("zenity"):
            subprocess.call(["zenity", "--error", "--title=Server Monitor Widget", "--text=" + err])
        print(err)
        sys.exit(1)
    os.execv(sys.executable, [sys.executable] + sys.argv)


_ensure_deps()

import cairo  # noqa: E402
import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango, PangoCairo  # noqa: E402

# SERVER_MONITOR_WIDGET_HOME points the widget's data at a fake home folder (testing only).
TEST_HOME = os.environ.get("SERVER_MONITOR_WIDGET_HOME")
# SERVER_MONITOR_FAKE_OUTPUT = folder: read <folder>/<server-id>.txt instead of running ssh (testing only)
FAKE_OUTPUT = os.environ.get("SERVER_MONITOR_FAKE_OUTPUT")
HOME = Path(TEST_HOME) if TEST_HOME else Path.home()
CFG_DIR = (HOME / "widget-data") if TEST_HOME else \
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "server-monitor-widget"
SETTINGS_FILE = CFG_DIR / "settings.json"
LOCK_FILE = CFG_DIR / "widget.lock"

WIDTH = 340
SSH_TIMEOUT = 25
HISTORY_SECONDS = 3600   # charts show the last 60 minutes
INTERVALS = [15, 30, 60]
SELF_PATH = os.path.abspath(sys.argv[0])
# version + GitHub repo: build.ps1 fills these in from version.json; the source itself keeps the
# placeholders, and then update checks are off
APP_VERSION = "@APP_VERSION@"
GITHUB_REPO = "@GITHUB_REPO@"
if APP_VERSION.startswith("@"):
    APP_VERSION, GITHUB_REPO = "0.0.0-dev", ""
APP_TITLE = "Server Monitor Widget"
UPDATE_ASSET = "ServerMonitorWidget"                     # the Ubuntu file attached to each GitHub release
# the copy that runs and gets updated sits in a fixed place, so the downloaded / unzipped file
# can be moved or deleted afterwards
INSTALL_PATH = str((HOME / "installed" / UPDATE_ASSET) if TEST_HOME else
                   (Path.home() / ".local" / "share" / "server-monitor-widget" / UPDATE_ASSET))
UPDATE_STATE_FILE = CFG_DIR / "update.json"     # {"snoozeVersion": "1.2.0", "snoozeUntil": unix}
UPDATE_EVERY_SEC = 6 * 3600
# SERVER_MONITOR_WIDGET_UPDATE_FEED = local JSON file used instead of the GitHub API (testing only, with the fake home)
UPDATE_FEED = os.environ.get("SERVER_MONITOR_WIDGET_UPDATE_FEED") if TEST_HOME else None
# menus / autostart start the widget through python3, not the built-in x86-64 launcher, so they
# also work on ARM machines (where only "python3 ServerMonitorWidget" can start it the first time)
PYTHON = shutil.which("python3") or "/usr/bin/python3"
APPS_ENTRY = Path.home() / ".local" / "share" / "applications" / "server-monitor-widget.desktop"
AUTOSTART_ENTRY = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "autostart" / "server-monitor-widget.desktop"
ICON_FILE = Path.home() / ".local" / "share" / "icons" / "server-monitor-widget.svg"
ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <rect x="2" y="2" width="60" height="60" rx="14" fill="#262624"/>
  <circle cx="32" cy="32" r="19" fill="none" stroke="#ffffff" stroke-opacity="0.2" stroke-width="6"/>
  <path d="M32 13 A19 19 0 1 1 13.9 37.9" fill="none" stroke="#3FB950" stroke-width="6" stroke-linecap="round"/>
  <rect x="23" y="24" width="18" height="7" rx="1.5" fill="#ffffff"/>
  <rect x="23" y="33" width="18" height="7" rx="1.5" fill="#ffffff"/>
  <circle cx="27" cy="27.5" r="1.3" fill="#3FB950"/>
  <circle cx="27" cy="36.5" r="1.3" fill="#3FB950"/>
</svg>
"""
SCALES = [0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75]
COLUMN_CHOICES = [0, 1, 2, 3, 4]   # "columns" setting: 0 = automatic
GRID_GAP = 16                      # gap between server columns (unscaled px)


def columns_text(c):
    return "Tự động" if c == 0 else f"{c} cột"


def auto_columns(n):
    """Automatic grid: 1 server -> 1 column, 2-4 -> 2, 5-9 -> 3, 10+ -> 4 (the top bar uses the same rule)."""
    return 1 if n <= 1 else 2 if n <= 4 else 3 if n <= 9 else 4


def scale_text(s):
    return f"{round(s * 100)}%" + (" (mặc định)" if abs(s - 1) < 0.001 else "")


# ======================================================================================
# GNOME Shell extension (top bar). GNOME 45+ (Ubuntu 24.04+). It only reads the files this
# widget writes in CFG_DIR (settings.json, status-<id>.json), starts the widget hidden
# ("--background") when it is not running, and talks to it with signals:
# SIGUSR1 = show / open what the "command" file says, SIGUSR2 = check all servers now.
# ======================================================================================
EXT_UUID = "server-monitor@server-monitor-widget"
EXT_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "gnome-shell" / "extensions" / EXT_UUID
EXT_FILES = {
    "metadata.json": json.dumps({
        "uuid": EXT_UUID,
        "name": "Server Monitor",
        "description": "Trạng thái các server Linux (CPU, RAM, disk, dịch vụ, Docker) trên thanh trên cùng (đi kèm Server Monitor Widget).",
        "shell-version": ["45", "46", "47", "48", "49"],
        "version": 1,
    }, ensure_ascii=False, indent=2) + "\n",
    "stylesheet.css": """.popup-menu-content.smw-menu {
  background-color: transparent; border: none; box-shadow: none; color: #ffffff;
}
.smw-menu .popup-menu-item, .smw-menu .popup-inactive-menu-item { color: #ffffff; }
.smw-menu .popup-menu-item:hover, .smw-menu .popup-menu-item:focus,
.smw-menu .popup-menu-item:active { background-color: rgba(255,255,255,0.10); color: #ffffff; }
.smw-menu .popup-separator-menu-item-separator { background-color: rgba(255,255,255,0.12); }
.popup-menu-boxpointer.smw-pointer {
  -arrow-border-radius: 14px; -arrow-background-color: rgba(38,38,36,0.97); -arrow-border-color: rgba(255,255,255,0.19);
  -arrow-border-width: 1px; color: #ffffff;
}
.smw-pointer .popup-menu-content { background-color: transparent; border: none; box-shadow: none; }
/* popup content: sizes and fonts are set per element from the widget's display size */
.smw-icon { padding: 0; border-radius: 4px; background-color: transparent; }
.smw-icon:hover { background-color: rgba(255,255,255,0.19); }
.smw-icon:active { background-color: rgba(255,255,255,0.28); }
.smw-pill { color: #ffffff; background-color: #2EA043; }
.smw-pill:hover { background-color: #3FB950; }
.smw-banner { background-color: rgba(74,143,231,0.20); }
.smw-banner:hover { background-color: rgba(74,143,231,0.34); }
.smw-panel { spacing: 4px; }
.smw-ring-text { font-size: 8.5px; font-weight: bold; color: #ffffff; }
.smw-name { font-size: 0.86em; margin-right: 6px; }
.smw-link { padding: 0; border-radius: 4px; }
.smw-link:hover { background-color: rgba(255,255,255,0.08); }
""",
    "extension.js": r"""import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import GObject from 'gi://GObject';
import St from 'gi://St';
import Clutter from 'gi://Clutter';
import Pango from 'gi://Pango';
import Cairo from 'cairo';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as Config from 'resource:///org/gnome/shell/misc/config.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const CFG = GLib.build_filenamev([GLib.get_user_config_dir(), 'server-monitor-widget']);
const VERSION = '@VERSION@';   // filled in by the widget; written to ext-loaded so it knows what GNOME runs
const BLUE = '#4A8FE7', YELLOW = '#F2B84B', RED = '#E5484D', GREEN = '#3FB950', GREY = '#8B8B89';
const RING = 22, GIB = 1024 * 1024 * 1024;
const SHELL_MAJOR = parseInt(Config.PACKAGE_VERSION, 10) || 0;

// actor width / height properties are physical px, CSS px are scaled by the shell: multiply sizes given
// to actors by this
function shellScale() {
    try {
        return St.ThemeContext.get_for_stage(global.stage).scale_factor || 1;
    } catch (e) {
        return 1;
    }
}

function readText(name) {
    try {
        const [ok, bytes] = GLib.file_get_contents(GLib.build_filenamev([CFG, name]));
        return ok ? new TextDecoder().decode(bytes).trim() : null;
    } catch (e) {
        return null;
    }
}

function readJson(name) {
    const t = readText(name);
    if (!t) return null;
    try { return JSON.parse(t); } catch (e) { return null; }
}

// blue < 75 <= yellow < threshold <= red (same as the widget)
function barColor(p, thr) { return p >= thr ? RED : p >= 75 ? YELLOW : BLUE; }

function hexRgb(h) {
    const n = parseInt(h.slice(1), 16);
    return [((n >> 16) & 255) / 255, ((n >> 8) & 255) / 255, (n & 255) / 255];
}

function esc(s) { return GLib.markup_escape_text(String(s), -1); }

function parseTime(s) {
    if (!s) return null;
    try { return GLib.DateTime.new_from_iso8601(s, null); } catch (e) { return null; }
}

function ageText(iso) {
    const dt = parseTime(iso);
    if (!dt) return ['', 0];
    const s = Math.max(0, GLib.DateTime.new_now_utc().difference(dt) / 1e6);
    let t;
    if (s < 5) t = 'vừa xong';
    else if (s < 60) t = `${Math.floor(s)} giây trước`;
    else if (s < 3600) t = `${Math.floor(s / 60)} phút trước`;
    else if (s < 86400) t = `${Math.floor(s / 3600)} giờ trước`;
    else t = `${Math.floor(s / 86400)} ngày trước`;
    return [t, s];
}

function fmtSize(used, total) {
    if (total >= 1024 * GIB) return `${(used / 1024 / GIB).toFixed(1)}/${(total / 1024 / GIB).toFixed(1)} TB`;
    if (total >= 100 * GIB) return `${Math.round(used / GIB)}/${Math.round(total / GIB)} GB`;
    return `${(used / GIB).toFixed(1)}/${(total / GIB).toFixed(1)} GB`;
}

function fmtRate(b) {
    const units = ['B/s', 'KB/s', 'MB/s', 'GB/s'];
    let i = 0;
    b = Math.max(0, Number(b) || 0);
    while (b >= 1024 && i < units.length - 1) { b /= 1024; i++; }
    return `${i > 0 && b < 10 ? b.toFixed(1) : Math.round(b)} ${units[i]}`;
}

function fmtUptime(sec) {
    sec = Math.floor(Number(sec) || 0);
    const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
    if (d) return `${d} ngày ${h} giờ`;
    if (h) return `${h} giờ ${m} phút`;
    return `${m} phút`;
}

function loadServers() {
    const s = readJson('settings.json') || {};
    const list = Array.isArray(s.servers) ? s.servers : [];
    return list.filter(x => x && x.Id).map(x => {
        const host = x.Host || '';
        return {
            id: x.Id, name: x.Name || host || 'Server',
            target: x.User && host ? `${x.User}@${host}` : host,
            st: readJson(`status-${x.Id}.json`) || {},
        };
    });
}

function shortName(sv) {
    const s = sv.name;
    return s.length <= 12 ? s : s.slice(0, 11) + '…';
}

// the same ring as the widget's collapsed mode: track, coloured arc, text inside
function makeRing(pct, color, text) {
    const size = Math.round(RING * shellScale());
    const box = new St.Widget({
        layout_manager: new Clutter.BinLayout(),
        width: size, height: size, y_align: Clutter.ActorAlign.CENTER,
    });
    const area = new St.DrawingArea({width: size, height: size});
    area.connect('repaint', a => {
        const cr = a.get_context();
        const [w, h] = a.get_surface_size();
        const size = Math.min(w, h), st = size * 0.12;
        const r = (size - st) / 2, cx = w / 2, cy = h / 2;
        cr.setLineWidth(st);
        cr.setSourceRGBA(1, 1, 1, 0.2);
        cr.arc(cx, cy, r, 0, 2 * Math.PI);
        cr.stroke();
        const p = Math.max(0, Math.min(100, pct));
        if (p > 0) {
            const [rr, gg, bb] = hexRgb(color);
            cr.setSourceRGBA(rr, gg, bb, 1);
            cr.setLineCap(Cairo.LineCap.ROUND);
            cr.newSubPath();
            cr.arc(cx, cy, r, -Math.PI / 2, -Math.PI / 2 + p / 100 * 2 * Math.PI);
            cr.stroke();
        }
        cr.$dispose();
    });
    box.add_child(area);
    box.add_child(new St.Label({
        text, style_class: 'smw-ring-text',
        x_align: Clutter.ActorAlign.CENTER, y_align: Clutter.ActorAlign.CENTER,
    }));
    return box;
}

// panel ring of one server: red "!" on a problem, "–" before the first result
function serverRing(sv) {
    const st = sv.st;
    if (st.problem) return makeRing(100, RED, '!');
    if (st.ring === null || st.ring === undefined) return makeRing(0, BLUE, '–');
    const color = st.level === 'crit' ? RED : st.level === 'warn' ? YELLOW : BLUE;
    return makeRing(st.ring, color, `${Math.round(st.ring)}`);
}

function label(text, cls, extra = {}) {
    return new St.Label({text, style_class: cls, y_align: Clutter.ActorAlign.CENTER, ...extra});
}

// ----- the popup mirrors the widget's expanded view: sizes are the widget's px at 100 %, multiplied
// by its display size (settings.json "scale"); servers in a grid ("columns", same rule as the widget) -----
const CPU_C = '#4A90E2', RAM_C = '#A06CD5', RX_C = '#3FB950', TX_C = '#D29922';
const HIST_S = 3600;
const W_CARD = 340, W_PAD = 16, W_GAP = 16;   // widget: WIDTH, padding, gap between grid columns
const C_TITLE = 'rgba(255,255,255,0.65)', C_DIM = 'rgba(255,255,255,0.5)', C_FAINT = 'rgba(255,255,255,0.4)';
const C_TEXT = 'rgba(255,255,255,0.8)', C_TRACK = 'rgba(255,255,255,0.2)', C_SEP = 'rgba(255,255,255,0.125)';
const C_ICON = 'rgba(255,255,255,0.7)';

function readLayout() {
    const s = readJson('settings.json') || {};
    const scale = Math.max(0.5, Math.min(2.5, Number(s.scale) || 1));
    const columns = [0, 1, 2, 3, 4].includes(s.columns) ? s.columns : 0;
    return {scale, columns};
}

// "Tự động": 1 server -> 1 column, 2-4 -> 2, 5-9 -> 3, 10+ -> 4 (same as the widget)
function autoColumns(n) {
    return n <= 1 ? 1 : n <= 4 ? 2 : n <= 9 ? 3 : 4;
}

// split where two samples are more than `gap` seconds apart (failed checks), so lines break there
function segments(rows, gap) {
    const segs = [];
    let cur = [];
    for (const r of rows) {
        if (cur.length && r[0] - cur[cur.length - 1][0] > gap) {
            segs.push(cur);
            cur = [];
        }
        cur.push(r);
    }
    if (cur.length) segs.push(cur);
    return segs;
}

function drawFrame(cr, w, h, grid50) {
    cr.setSourceRGBA(1, 1, 1, 0.04);
    cr.rectangle(0, 0, w, h);
    cr.fill();
    if (grid50) {
        cr.setSourceRGBA(1, 1, 1, 0.08);
        cr.rectangle(0, Math.round(h / 2), w, 1);
        cr.fill();
    }
    cr.setSourceRGBA(1, 1, 1, 0.15);
    cr.rectangle(0, h - 1, w, 1);
    cr.fill();
}

function drawSeries(cr, segs, t0, w, h, idx, maxv, color, fillAlpha, lw) {
    const [r, g, b] = hexRgb(color);
    const X = t => (t - t0) / HIST_S * w;
    const Y = v => h - 1 - Math.max(0, Math.min(1, (Number(v) || 0) / maxv)) * (h - 2);
    for (const seg of segs) {
        if (seg.length === 1) {
            cr.newPath();
            cr.setSourceRGBA(r, g, b, 1);
            cr.arc(X(seg[0][0]), Y(seg[0][idx]), lw, 0, 2 * Math.PI);
            cr.fill();
            continue;
        }
        if (fillAlpha) {
            cr.newPath();
            cr.moveTo(X(seg[0][0]), h - 1);
            for (const p of seg) cr.lineTo(X(p[0]), Y(p[idx]));
            cr.lineTo(X(seg[seg.length - 1][0]), h - 1);
            cr.closePath();
            cr.setSourceRGBA(r, g, b, fillAlpha);
            cr.fill();
        }
        cr.newPath();
        seg.forEach((p, i) => i ? cr.lineTo(X(p[0]), Y(p[idx])) : cr.moveTo(X(p[0]), Y(p[idx])));
        cr.setSourceRGBA(r, g, b, 1);
        cr.setLineWidth(lw);
        cr.stroke();
    }
}

const Indicator = GObject.registerClass(
class ServerMonitorIndicator extends PanelMenu.Button {
    _init(ext) {
        super._init(0.5, 'Server Monitor', false);   // popup centred under the icon
        this._ext = ext;
        this._servers = [];
        this._S = 1;
        this._sf = 1;
        this._box = new St.BoxLayout({style_class: 'panel-status-menu-box smw-panel'});
        this.add_child(this._box);
        // the widget's own dark card, whatever the system theme (Ubuntu's popups are light)
        this.menu.box.add_style_class_name('smw-menu');
        // one rounded card only: the outer box pointer paints it, the inner box stays transparent;
        // no theme padding either: the content carries the widget's own padding
        this.menu.box.set_style('background-color: transparent; border: none; box-shadow: none; color: #ffffff; padding: 0;');
        // some themes (Yaru) paint the popup on the outer box pointer instead
        this.menu.actor.add_style_class_name('smw-pointer');
        this.menu.actor.set_style('-arrow-border-radius: 14px; -arrow-background-color: rgba(38,38,36,0.97); ' +
            '-arrow-border-color: rgba(255,255,255,0.19); -arrow-border-width: 1px; color: #ffffff;');
        this.menu.connect('open-state-changed', (_m, open) => {
            if (open) {
                this.refresh();
                this._buildMenu();
            }
        });
        this.refresh();
    }

    refresh() {
        this._servers = loadServers();
        this._box.destroy_all_children();
        if (!this._servers.length)
            this._box.add_child(label('Servers', 'smw-name'));
        for (const sv of this._servers) {
            this._box.add_child(serverRing(sv));
            this._box.add_child(label(shortName(sv), 'smw-name'));
        }
        // a menu must have items, or the panel button does not open it; never rebuild under the
        // pointer (the open handler rebuilds it on every open anyway)
        if (!this.menu.isOpen || this.menu.isEmpty()) this._buildMenu();
    }

    // widget px (at 100 %) -> popup px at the widget's display size
    // CSS only (the shell scales CSS px itself)
    _px(n) {
        return Math.round(n * this._S * 100) / 100;
    }

    // widget px (at 100 %) -> actor width / height (physical px)
    _dim(n) {
        return Math.round(n * this._S * this._sf);
    }

    // logical px (as from _px) -> actor width / height (physical px)
    _phys(v) {
        return Math.round(v * this._sf);
    }

    _text(text, size, color, opts = {}) {
        const l = new St.Label({y_align: Clutter.ActorAlign.CENTER, x_expand: !!opts.expand});
        if (opts.markup) l.clutter_text.set_markup(text);
        else l.text = text;
        if (opts.width) l.width = this._phys(opts.width);
        if (opts.wrap) {
            l.clutter_text.line_wrap = true;
            l.clutter_text.ellipsize = Pango.EllipsizeMode.NONE;
        }
        l.set_style(`font-size: ${this._px(size)}px; color: ${color};${opts.bold ? ' font-weight: bold;' : ''}${opts.style || ''}`);
        return l;
    }

    // what = command for the widget ('' = show it): close the popup first, like the widget's own buttons
    _run(what) {
        this.menu.close();
        this._ext.openWidget(what);
    }

    // small square icon button like the widget's header buttons: an explicit size (a symbol the
    // font lacks must not shrink the click target), reacts to the primary button only
    _icon(glyph, size, onClick, color = C_ICON, tip = '') {
        const s = this._px(20);
        const b = new St.Button({
            style_class: 'smw-icon', reactive: true, can_focus: true, track_hover: true,
            button_mask: St.ButtonMask.ONE, y_align: Clutter.ActorAlign.CENTER,
        });
        b.set_style(`width: ${s}px; height: ${s}px; min-width: ${s}px; min-height: ${s}px; ` +
            `padding: 0; border-radius: ${this._px(4)}px;`);
        // "icon:<name>": a symbolic theme icon (same size and baseline for every button);
        // anything else is drawn as text
        let l;
        if (glyph.startsWith('icon:')) {
            l = new St.Icon({
                icon_name: glyph.slice(5), icon_size: Math.round(this._S * (size + 3)),
                x_align: Clutter.ActorAlign.CENTER, y_align: Clutter.ActorAlign.CENTER,
                x_expand: true, y_expand: true,
            });
            l.set_style(`color: ${color};`);
        } else {
            l = new St.Label({
                text: glyph, x_align: Clutter.ActorAlign.CENTER, y_align: Clutter.ActorAlign.CENTER,
                x_expand: true, y_expand: true,
            });
            l.set_style(`font-size: ${this._px(size)}px; color: ${color};`);
        }
        b.set_child(l);
        b._smwTip = tip;
        if (tip) b.accessible_name = tip;
        b.connect('clicked', () => {
            try {
                onClick();
            } catch (e) {
                console.error(`Server Monitor: ${e}`);
            }
        });
        return b;
    }

    // clickable text (service chips, Docker line, banner)
    _link(child, onClick, cls = 'smw-link') {
        const b = new St.Button({
            child, style_class: cls, reactive: true, can_focus: true, track_hover: true,
            button_mask: St.ButtonMask.ONE, x_align: Clutter.ActorAlign.START,
        });
        b.connect('clicked', () => onClick());
        return b;
    }

    _pill(text, onClick) {
        const P = n => this._px(n);
        const l = this._text(text, 12, '#ffffff', {bold: true});
        const b = this._link(l, onClick, 'smw-pill');
        b.set_style(`padding: ${P(6)}px ${P(12)}px; border-radius: ${P(6)}px; margin-top: ${P(8)}px;`);
        return b;
    }

    _header(width, app) {
        const head = new St.BoxLayout({width: this._phys(width), style: `spacing: ${this._px(4)}px; margin-bottom: ${this._px(12)}px;`});
        const title = this._text('Server status', 12.5, C_TITLE, {expand: true});
        head.add_child(title);
        const ver = app.version ? `Phiên bản ${app.version}` : 'Phiên bản';
        // ⬆ blue when a new version is known; otherwise it checks for one (widget command "update")
        const buttons = [
            this._icon('icon:go-up-symbolic', 12, () => this._run('update'), app.update ? BLUE : C_ICON,
                app.update ? `Cập nhật lên ${app.update}` : `${ver} · Kiểm tra cập nhật`),
            this._icon('icon:emblem-system-symbolic', 12, () => this._run('settings'), C_ICON, 'Cài đặt'),
            this._icon('icon:view-refresh-symbolic', 12, () => {
                this.menu.close();
                this._ext.signalWidget('USR2');
            }, C_ICON, 'Kiểm tra lại ngay'),
            this._icon('icon:window-restore-symbolic', 12, () => this._run(''), C_ICON, 'Mở widget'),
        ];
        // the shell has no tooltips for menu content: the title shows the hovered button's hint
        for (const b of buttons) {
            b.connect('notify::hover', () => {
                title.text = b.hover && b._smwTip ? b._smwTip : 'Server status';
            });
            head.add_child(b);
        }
        return head;
    }

    _banner(version, width) {
        const P = n => this._px(n);
        const l = this._text(`⬆ Có bản mới ${version} — Cập nhật`, 11.5, '#ffffff', {bold: true});
        const b = this._link(l, () => this._run('update'), 'smw-banner');
        b.set_style(`width: ${width}px; padding: ${P(5)}px ${P(10)}px; border-radius: ${P(7)}px; margin-bottom: ${P(10)}px;`);
        return b;
    }

    _bar(name, pct, right, thr, CW) {
        const P = n => this._px(n);
        pct = Number(pct) || 0;
        const col = new St.BoxLayout({vertical: true, width: this._phys(CW), style: `margin-bottom: ${P(10)}px;`});
        const top = new St.BoxLayout({style: `spacing: ${P(8)}px;`});
        top.add_child(this._text(name, 12.5, '#ffffff', {bold: true, expand: true}));
        if (right) top.add_child(this._text(right, 11, C_DIM));
        top.add_child(this._text(`${Math.round(pct)}%`, 12, C_TITLE));
        col.add_child(top);
        const h = Math.max(2, this._dim(4)), tw = this._phys(CW);
        const track = new St.Widget({width: tw, height: h});
        track.set_style(`background-color: ${C_TRACK}; border-radius: ${P(2)}px; margin-top: ${P(5)}px;`);
        const fillW = Math.round(tw * Math.max(0, Math.min(100, pct)) / 100);
        if (fillW >= h) {
            const fill = new St.Widget({width: fillW, height: h});
            fill.set_style(`background-color: ${barColor(pct, thr)}; border-radius: ${P(2)}px;`);
            track.add_child(fill);
        }
        col.add_child(track);
        return col;
    }

    _chart(width, height, draw, empty, marginBottom) {
        width = this._phys(width);
        height = this._phys(height);
        const box = new St.Widget({layout_manager: new Clutter.BinLayout(), width, height});
        box.set_style(`margin-bottom: ${marginBottom}px;`);
        const area = new St.DrawingArea({width, height});
        area.connect('repaint', a => {
            const cr = a.get_context();
            const [w, h] = a.get_surface_size();
            try {
                draw(cr, w, h);
            } catch (e) {
                console.error(`Server Monitor: ${e}`);
            }
            cr.$dispose();
        });
        box.add_child(area);
        if (empty) {
            const l = this._text('Đang thu thập dữ liệu…', 9.5, C_FAINT);
            l.x_align = Clutter.ActorAlign.CENTER;
            box.add_child(l);
        }
        return box;
    }

    // the widget's two stacked charts: CPU · RAM (0-100 %) and network (auto scale), 60 minutes
    _charts(st, CW) {
        const P = n => this._px(n);
        const now = Date.now() / 1000, t0 = now - HIST_S;
        const rows = (Array.isArray(st.history) ? st.history : [])
            .filter(r => Array.isArray(r) && r.length >= 5 && Number(r[0]) >= t0);
        const segs = segments(rows, 3 * (st.interval || 30));
        const empty = rows.length < 2;
        const lw = Math.max(1, 1.5 * this._S * this._sf);   // drawn in physical px
        const box = new St.BoxLayout({vertical: true, width: this._phys(CW), style: `margin-bottom: ${P(4)}px;`});

        const h1 = new St.BoxLayout({width: this._phys(CW), style: `margin-bottom: ${P(3)}px;`});
        h1.add_child(this._text('CPU · RAM — 60 phút', 9.5, C_DIM, {expand: true}));
        h1.add_child(this._text(`<span foreground="${CPU_C}">●</span> CPU   <span foreground="${RAM_C}">●</span> RAM`,
            9.5, C_DIM, {markup: true}));
        box.add_child(h1);
        box.add_child(this._chart(CW, P(34), (cr, w, h) => {
            drawFrame(cr, w, h, true);
            if (empty) return;
            drawSeries(cr, segs, t0, w, h, 1, 100, CPU_C, 0.15, lw);
            drawSeries(cr, segs, t0, w, h, 2, 100, RAM_C, 0, lw);
        }, empty, P(6)));

        const peak = rows.reduce((m, r) => Math.max(m, Number(r[3]) || 0, Number(r[4]) || 0), 0);
        const h2 = new St.BoxLayout({width: this._phys(CW), style: `margin-bottom: ${P(3)}px;`});
        h2.add_child(this._text(`Mạng  <span foreground="${RX_C}">↓</span> <span foreground="${TX_C}">↑</span>`,
            9.5, C_DIM, {markup: true, expand: true}));
        if (rows.length) h2.add_child(this._text(`đỉnh ${fmtRate(peak)}`, 9.5, C_DIM));
        box.add_child(h2);
        const maxv = Math.max(peak, 10240);
        box.add_child(this._chart(CW, P(26), (cr, w, h) => {
            drawFrame(cr, w, h, false);
            if (empty) return;
            drawSeries(cr, segs, t0, w, h, 3, maxv, RX_C, 0, lw);
            drawSeries(cr, segs, t0, w, h, 4, maxv, TX_C, 0, lw);
        }, false, P(2)));

        const axis = new St.BoxLayout({width: this._phys(CW)});
        axis.add_child(this._text('-60 phút', 9, C_FAINT, {expand: true}));
        axis.add_child(this._text('bây giờ', 9, C_FAINT));
        box.add_child(axis);
        return box;
    }

    // status line, same wording and colours as the widget
    _status(sv) {
        const st = sv.st;
        if (st.missingHost) return ['Chưa nhập Host: bấm ⚙ để cài đặt', YELLOW];
        if (st.error) return [st.error, RED];
        if (!st.fetchedAt) return ['Chưa kiểm tra', C_FAINT];
        const [t, age] = ageText(st.fetchedAt);
        return [`Cập nhật ${t}`, age > 3 * (st.interval || 30) ? YELLOW : C_FAINT];
    }

    _serverCard(sv, CW) {
        const P = n => this._px(n);
        const st = sv.st;
        const th = st.thresholds || {cpu: 90, ram: 90, disk: 90};
        const box = new St.BoxLayout({vertical: true, width: this._phys(CW), y_align: Clutter.ActorAlign.START});

        // ● name  user@host ……  ☰  >_
        const head = new St.BoxLayout({width: this._phys(CW), style: `spacing: ${P(6)}px; margin-bottom: ${P(5)}px;`});
        const dot = new St.Widget({width: this._dim(8), height: this._dim(8), y_align: Clutter.ActorAlign.CENTER});
        dot.set_style(`background-color: ${st.dot === 'green' ? GREEN : st.dot === 'red' ? RED : GREY}; ` +
            `border-radius: ${P(4)}px;`);
        head.add_child(dot);
        const name = this._text(sv.name, 12, '#ffffff', {bold: true, style: ` max-width: ${P(180)}px;`});
        head.add_child(name);
        head.add_child(this._text(sv.target && sv.target !== sv.name ? sv.target : '', 10.5, C_DIM, {expand: true}));
        head.add_child(this._icon('icon:open-menu-symbolic', 11, () => this._run(`manage:${sv.id}`), C_ICON, 'Quản lý dịch vụ và container'));
        head.add_child(this._icon('icon:utilities-terminal-symbolic', 11, () => this._run(`term:${sv.id}`), C_ICON, `Mở SSH tới ${sv.target || sv.name}`));
        box.add_child(head);

        const d = st.data;
        if (d) {
            const load = Array.isArray(d.load) && d.load.length ? Number(d.load[0]).toFixed(2) : '?';
            box.add_child(this._bar('CPU', d.cpu, `load ${load} · ${d.cpus || '?'} CPU`, th.cpu, CW));
            if (d.mem && d.mem.total)
                box.add_child(this._bar('RAM', d.mem.pct, fmtSize(d.mem.used, d.mem.total), th.ram, CW));
            for (const k of d.disks || [])
                box.add_child(this._bar(`Disk ${k.mount}`, k.pct, fmtSize(k.used, k.total), th.disk, CW));
            box.add_child(this._charts(st, CW));
            const parts = [`↓ ${fmtRate(d.rx)}  ↑ ${fmtRate(d.tx)}`, `Uptime ${fmtUptime(d.uptime)}`];
            if (d.os) parts.push(d.os);
            box.add_child(this._text(parts.join(' · '), 10.5, C_DIM, {width: CW, style: ` margin-bottom: ${P(3)}px;`}));
            const manage = () => this._run(`manage:${sv.id}`);
            if (Array.isArray(d.services) && d.services.length) {
                const chips = d.services.map(x => {
                    const ok = x.state === 'active';
                    return `<span foreground="${ok ? GREEN : RED}">●</span> ` +
                        `<span foreground="${ok ? '#cccccc' : RED}">${esc(x.name)}</span>`;
                });
                box.add_child(this._link(this._text(chips.join('    '), 10.5, C_TEXT,
                    {markup: true, wrap: true, width: CW, style: ` margin-bottom: ${P(3)}px;`}), manage));
            }
            if (d.docker) {
                let m;
                if (d.docker.error) {
                    m = `<span foreground="${RED}">${esc(d.docker.error)}</span>`;
                } else {
                    const cts = d.docker.containers || [];
                    const down = cts.filter(c => c.state !== 'running').map(c => c.name);
                    m = esc(cts.length ? `Docker: ${cts.length - down.length}/${cts.length} đang chạy` : 'Docker: 0 container');
                    if (down.length) {
                        const names = down.slice(0, 4).join(', ') + (down.length > 4 ? ` +${down.length - 4}` : '');
                        m += `  <span foreground="${RED}">· ${esc(names)}</span>`;
                    }
                }
                box.add_child(this._link(this._text(m, 10.5, C_TEXT,
                    {markup: true, wrap: true, width: CW, style: ` margin-bottom: ${P(3)}px;`}), manage));
            }
        }

        const [note, color] = this._status(sv);
        box.add_child(this._text(note, 10, color, {wrap: !!st.error, width: CW}));
        if (st.errorKind === 'auth') {
            const pill = this._pill('Thiết lập SSH key', () => this._run(`setup:${sv.id}`));
            pill.x_align = Clutter.ActorAlign.START;
            box.add_child(pill);
        }
        return box;
    }

    _buildMenu() {
        this.menu.removeAll();
        const lay = readLayout();
        this._S = lay.scale;
        this._sf = shellScale();
        const P = n => this._px(n);
        const app = readJson('app.json') || {};
        const n = this._servers.length;
        const CW = P(W_CARD - 2 * W_PAD), G = P(W_GAP), pad = P(W_PAD);

        let availW = 1600, availH = 900;
        try {
            const wa = Main.layoutManager.getWorkAreaForMonitor(Main.layoutManager.primaryIndex);
            availW = wa.width / this._sf;   // logical px, like CW / G / pad
            availH = wa.height / this._sf;
        } catch (e) {
            console.error(`Server Monitor: ${e}`);
        }
        let cols = lay.columns || autoColumns(n);
        const fit = Math.floor((availW * 0.95 - 2 * pad + G) / (CW + G));
        cols = Math.max(1, Math.min(cols, Math.max(1, n), Math.max(1, fit)));
        const inner = cols * CW + (cols - 1) * G;

        const root = new St.BoxLayout({vertical: true, style: `padding: ${P(12)}px ${pad}px ${P(14)}px ${pad}px;`});
        root.add_child(this._header(inner, app));
        if (app.update) root.add_child(this._banner(app.update, inner));
        if (!n) {
            root.add_child(this._text('Chưa có server nào.', 12, C_TITLE, {width: inner}));
            const pill = this._pill('+ Thêm server', () => this._run('settings'));
            pill.x_align = Clutter.ActorAlign.START;
            root.add_child(pill);
        } else {
            const grid = new St.BoxLayout({vertical: true, width: this._phys(inner)});
            for (let i = 0; i < n; i += cols) {
                if (i > 0) {
                    const sep = new St.Widget({width: this._phys(inner), height: Math.max(1, Math.round(this._sf))});
                    sep.set_style(`background-color: ${C_SEP}; margin-top: ${P(8)}px; margin-bottom: ${P(12)}px;`);
                    grid.add_child(sep);
                }
                const row = new St.BoxLayout({style: `spacing: ${G}px;`});
                for (const sv of this._servers.slice(i, i + cols)) row.add_child(this._serverCard(sv, CW));
                grid.add_child(row);
            }
            // a grid taller than the screen scrolls; the header and its buttons stay put
            const scroll = new St.ScrollView({
                hscrollbar_policy: St.PolicyType.NEVER, vscrollbar_policy: St.PolicyType.AUTOMATIC,
                overlay_scrollbars: true,
            });
            scroll.set_style(`max-height: ${Math.max(P(200), Math.floor(availH * 0.88 - P(70)))}px;`);
            // GNOME 45: St.ScrollView is still an St.Bin there, so set_child exists but is the wrong call
            if (SHELL_MAJOR >= 46) scroll.set_child(grid);
            else scroll.add_actor(grid);
            root.add_child(scroll);
        }

        const item = new PopupMenu.PopupBaseMenuItem({reactive: false, can_focus: false});
        if ('HIDDEN' in PopupMenu.Ornament) item.setOrnament(PopupMenu.Ornament.HIDDEN);
        item.set_style('padding: 0; spacing: 0;');
        item.add_child(root);
        this.menu.addMenuItem(item);
    }
});

export default class ServerMonitorExtension extends Extension {
    enable() {
        try {
            GLib.mkdir_with_parents(CFG, 0o755);
            GLib.file_set_contents(GLib.build_filenamev([CFG, 'ext-loaded']), VERSION);
        } catch (e) {
            console.error(`Server Monitor: ${e}`);
        }
        this._lastSpawn = -Infinity;
        this._indicator = new Indicator(this);
        Main.panel.addToStatusArea(this.uuid, this._indicator, 0, 'right');
        this._ensureRunning();
        this._timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 10, () => {
            try {
                this._indicator.refresh();
                this._ensureRunning();
            } catch (e) {
                console.error(`Server Monitor: ${e}`);
            }
            return GLib.SOURCE_CONTINUE;
        });
    }

    disable() {
        if (this._timer) {
            GLib.source_remove(this._timer);
            this._timer = 0;
        }
        if (this._indicator) {
            this._indicator.destroy();
            this._indicator = null;
        }
    }

    // pid of the running widget (it writes its pid into widget.lock), or 0.
    // The process must really be the widget: never signal a process that reused an old pid.
    _pid() {
        const pid = parseInt(readText('widget.lock') || '', 10);
        const exe = readText('launcher');
        if (!pid || !exe) return 0;
        try {
            const [ok, bytes] = GLib.file_get_contents(`/proc/${pid}/cmdline`);
            if (!ok) return 0;
            const args = new TextDecoder().decode(bytes).split('\0');
            const base = GLib.path_get_basename(exe);
            return args.some(a => a === exe || GLib.path_get_basename(a) === base) ? pid : 0;
        } catch (e) {
            return 0;
        }
    }

    _spawn(args) {
        const exe = readText('launcher');
        if (!exe || !GLib.file_test(exe, GLib.FileTest.EXISTS)) return false;
        // through python3, so it also starts on machines the built-in x86-64 launcher cannot run on (ARM)
        const py = GLib.find_program_in_path('python3') || '/usr/bin/python3';
        try {
            Gio.Subprocess.new([py, exe, ...args], Gio.SubprocessFlags.NONE);
            return true;
        } catch (e) {
            console.error(`Server Monitor: cannot start widget: ${e}`);
            return false;
        }
    }

    // keep the widget running hidden, so the numbers stay up to date (at most one try a minute)
    _ensureRunning() {
        if (this._pid()) return;
        if (readText('stopped') !== null) return;   // the user chose "Thoát"
        const now = GLib.get_monotonic_time();
        if (now - this._lastSpawn < 60 * 1e6) return;
        this._lastSpawn = now;
        this._spawn(['--background']);
    }

    signalWidget(sig) {
        const pid = this._pid();
        if (!pid) return false;
        try {
            GLib.spawn_command_line_async(`kill -${sig} ${pid}`);
            return true;
        } catch (e) {
            return false;
        }
    }

    // what = 'settings' opens the settings window, 'term:<id>' an ssh terminal to that server,
    // 'setup:<id>' the SSH key setup for it, 'manage:<id>' its services / containers window;
    // otherwise the widget itself
    openWidget(what = '') {
        try {
            GLib.file_set_contents(GLib.build_filenamev([CFG, 'command']), what);
        } catch (e) {
            console.error(`Server Monitor: ${e}`);
        }
        if (!this.signalWidget('USR1')) this._spawn(what ? [`--${what}`] : []);
    }
}
""",
}


EXT_VERSION = hashlib.sha1(json.dumps(EXT_FILES, sort_keys=True).encode("utf-8")).hexdigest()[:12]
EXT_FILES["extension.js"] = EXT_FILES["extension.js"].replace("@VERSION@", EXT_VERSION)


def gnome_shell_major():
    try:
        out = subprocess.run(["gnome-shell", "--version"], capture_output=True, text=True, timeout=10).stdout
        m = re.search(r"(\d+)", out or "")
        return int(m.group(1)) if m else 0
    except Exception:
        return 0


def shell_settings():
    src = Gio.SettingsSchemaSource.get_default()
    if src is None or src.lookup("org.gnome.shell", True) is None:
        return None
    return Gio.Settings.new("org.gnome.shell")


def write_extension_files():
    EXT_DIR.mkdir(parents=True, exist_ok=True)
    for name, content in EXT_FILES.items():
        p = EXT_DIR / name
        try:
            if p.exists() and p.read_text(encoding="utf-8") == content:
                continue
        except Exception:
            pass
        p.write_text(content, encoding="utf-8")


def top_bar_enabled():
    s = shell_settings()
    return bool(s) and EXT_DIR.exists() and EXT_UUID in s.get_strv("enabled-extensions")


def top_bar_running():
    """True only if GNOME has actually loaded the extension (state ENABLED), e.g. not before re-login."""
    if not top_bar_enabled():
        return False
    try:
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None, "org.gnome.Shell.Extensions",
            "/org/gnome/Shell/Extensions", "org.gnome.Shell.Extensions", None)
        info = proxy.call_sync("GetExtensionInfo", GLib.Variant("(s)", (EXT_UUID,)),
                               Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
        return info.get("state") == 1
    except Exception:
        return False


def raise_window(w):
    """Bring a window up front and focus it. Opened from the top bar while the widget runs hidden,
    GNOME (X11) would otherwise keep it behind the active window: the widget has no recent user
    input, so its focus request looks stale. Asking with the X server's current time fixes that."""
    if w is None:
        return False
    try:
        w.show()
        ts = 0
        gw = w.get_window()
        if gw is not None and type(gw).__name__.startswith("X11"):
            try:
                gi.require_version("GdkX11", "3.0")
                from gi.repository import GdkX11
                ts = GdkX11.x11_get_server_time(gw)
            except Exception:
                ts = 0
        if ts:
            w.present_with_time(ts)
        else:
            w.present()
    except Exception:
        pass
    return False


def work_area_height():
    """Usable height of the primary monitor (without the top bar / dock), in GTK pixels."""
    try:
        disp = Gdk.Display.get_default()
        mon = disp.get_primary_monitor() or disp.get_monitor(0)
        return mon.get_workarea().height
    except Exception:
        return 700

def no_wheel_values(root):
    """GTK changes a number box / drop-down when the mouse wheel passes over it. In the settings
    window the wheel must scroll the window instead: skip the control's own handler and let the
    event go on to the scrolled window around it."""
    def stop(w, _ev):
        w.stop_emission_by_name("scroll-event")
        return False

    def walk(w):
        if isinstance(w, (Gtk.SpinButton, Gtk.ComboBox)) and not getattr(w, "_no_wheel", False):
            w._no_wheel = True
            w.connect("scroll-event", stop)
        if isinstance(w, Gtk.Container):
            for c in w.get_children():
                walk(c)
    if root is not None:
        walk(root)

def smooth_wheel(sw, step=56):
    """GTK 3 moves a scrolled area by one big jump per mouse-wheel notch. Glide there instead
    (about 0.14 s, ease-out); quick notches add up. Touchpads already scroll smoothly: left to GTK."""
    st = {"target": None, "start": 0.0, "t0": 0, "tick": 0}

    def tick(_w, _clock):
        adj = sw.get_vadjustment()
        t = min(1.0, (GLib.get_monotonic_time() - st["t0"]) / 140000)
        e = 1 - (1 - t) ** 3
        adj.set_value(st["start"] + (st["target"] - st["start"]) * e)
        if t >= 1:
            st["target"], st["tick"] = None, 0
            return False
        return True

    def on_scroll(_w, ev):
        dev = ev.get_source_device()
        if dev is not None and dev.get_source() == Gdk.InputSource.TOUCHPAD:
            return False
        if ev.direction == Gdk.ScrollDirection.UP:
            d = -step
        elif ev.direction == Gdk.ScrollDirection.DOWN:
            d = step
        elif ev.direction == Gdk.ScrollDirection.SMOOTH:
            ok, _dx, dy = ev.get_scroll_deltas()
            if not ok or dy == 0:
                return False
            d = dy * step
        else:
            return False
        # X11 can report one notch twice (a smooth and an emulated step, same timestamp)
        if ev.time and ev.time == st.get("time"):
            return True
        st["time"] = ev.time
        adj = sw.get_vadjustment()
        hi = adj.get_upper() - adj.get_page_size()
        if hi <= adj.get_lower():
            return False   # nothing to scroll
        base = st["target"] if st["target"] is not None else adj.get_value()
        st["target"] = max(adj.get_lower(), min(hi, base + d))
        st["start"], st["t0"] = adj.get_value(), GLib.get_monotonic_time()
        if not st["tick"]:
            st["tick"] = sw.add_tick_callback(tick)
        return True

    sw.add_events(Gdk.EventMask.SCROLL_MASK | Gdk.EventMask.SMOOTH_SCROLL_MASK)
    sw.connect("scroll-event", on_scroll)
    return sw

def raise_new_windows(before):
    for w in Gtk.Window.list_toplevels():
        if (w.get_visible() and id(w) not in before
                and w.get_window_type() == Gtk.WindowType.TOPLEVEL):
            raise_window(w)
    return False


def top_bar_error():
    """The error GNOME recorded when loading the extension (state ERROR), or ""."""
    try:
        proxy = Gio.DBusProxy.new_for_bus_sync(
            Gio.BusType.SESSION, Gio.DBusProxyFlags.NONE, None, "org.gnome.Shell.Extensions",
            "/org/gnome/Shell/Extensions", "org.gnome.Shell.Extensions", None)
        info = proxy.call_sync("GetExtensionInfo", GLib.Variant("(s)", (EXT_UUID,)),
                               Gio.DBusCallFlags.NONE, 2000, None).unpack()[0]
        return str(info.get("error") or "") if info.get("state") == 3 else ""
    except Exception:
        return ""


# shared by Claude Usage Widget and Server Monitor Widget: when one restarted GNOME Shell
SHELL_RESTART_STAMP = Path.home() / ".cache" / "gnome-widgets-shell-restart"

# ---- Wayland -> X11 -------------------------------------------------------------------------
# On Wayland GNOME cannot reload the top-bar code without a re-login, and windows cannot place
# themselves (dragging / keep-on-screen). Switch this user's login session to X11 once, through
# AccountsService (the same setting as the gear on the login screen: no password, only this
# user), then offer to log out. Shared by both widgets, so only the first one asks.
X11_SWITCH_STAMP = Path.home() / ".cache" / "gnome-widgets-x11-switched"


def xorg_session_name():
    for name in ("ubuntu-xorg", "gnome-xorg"):
        for d in ("/usr/share/xsessions", "/usr/local/share/xsessions"):
            if os.path.exists(os.path.join(d, name + ".desktop")):
                return name
    return None


def switch_login_to_x11():
    """Returns None on success, else an error message."""
    name = xorg_session_name()
    if not name:
        return "máy này không có phiên X11 (Xorg)"
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        path = bus.call_sync("org.freedesktop.Accounts", "/org/freedesktop/Accounts", "org.freedesktop.Accounts",
                             "FindUserById", GLib.Variant("(x)", (os.getuid(),)), GLib.VariantType("(o)"),
                             Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
    except Exception as e:
        return f"không gọi được AccountsService ({e})"
    ok, err = False, ""
    for method, value in (("SetSession", name), ("SetSessionType", "x11"), ("SetXSession", name)):
        try:
            bus.call_sync("org.freedesktop.Accounts", path, "org.freedesktop.Accounts.User", method,
                          GLib.Variant("(s)", (value,)), None,
                          Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION, 60000, None)
            if method != "SetSessionType":
                ok = True
        except Exception as e:
            err = str(e)
    return None if ok else f"không đổi được phiên đăng nhập ({err})"


def maybe_switch_to_x11(w):
    if TEST_HOME or os.environ.get("XDG_SESSION_TYPE", "").lower() != "wayland":
        return False
    if X11_SWITCH_STAMP.exists():
        return False   # done once already (or the user went back to Wayland on purpose)
    if switch_login_to_x11():
        return False   # no X11 session on this machine: the widget still works on Wayland
    try:
        X11_SWITCH_STAMP.parent.mkdir(parents=True, exist_ok=True)
        X11_SWITCH_STAMP.write_text(str(int(time.time())), encoding="utf-8")
    except OSError:
        pass
    d = Gtk.MessageDialog(transient_for=w.dialog_parent(), modal=True, message_type=Gtk.MessageType.INFO,
                          buttons=Gtk.ButtonsType.NONE,
                          text="Đã chuyển máy sang phiên X11 để widget và thanh trên cùng chạy đầy đủ.")
    d.format_secondary_text("Thay đổi có hiệu lực sau khi đăng xuất rồi đăng nhập lại. "
                            "GNOME sẽ hỏi xác nhận trước khi đăng xuất, kịp lưu việc đang làm.")
    d.add_buttons("Để sau", Gtk.ResponseType.CANCEL, "Đăng xuất ngay", Gtk.ResponseType.OK)
    d.set_default_response(Gtk.ResponseType.OK)
    d.set_keep_above(True)
    d.set_position(Gtk.WindowPosition.CENTER)
    d.connect("map", lambda x: GLib.idle_add(raise_window, x))
    resp = d.run()
    d.destroy()
    if resp == Gtk.ResponseType.OK:
        try:
            subprocess.Popen(["gnome-session-quit", "--logout"], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            pass
    return False


def set_top_bar(on):
    """Returns None on success, else an error message."""
    s = shell_settings()
    if s is None:
        return "Không tìm thấy GNOME Shell trên máy này."
    if on:
        if gnome_shell_major() < 45:
            return "Cần Ubuntu 24.04 trở lên (GNOME 45+)."
        if s.get_boolean("disable-user-extensions"):
            return ("Tiện ích GNOME đang bị tắt chung trên máy. Mở app Extensions (Tiện ích mở rộng), "
                    "bật công tắc trên cùng rồi thử lại.")
        write_extension_files()
        enabled = [u for u in s.get_strv("enabled-extensions") if u != EXT_UUID] + [EXT_UUID]
        s.set_strv("enabled-extensions", enabled)
        s.set_strv("disabled-extensions", [u for u in s.get_strv("disabled-extensions") if u != EXT_UUID])
    else:
        s.set_strv("enabled-extensions", [u for u in s.get_strv("enabled-extensions") if u != EXT_UUID])
    Gio.Settings.sync()
    return None


def top_bar_needs_reload():
    """Enabled, but GNOME has not loaded this version of the extension: first install, or the
    widget was updated (GNOME keeps running the old code until the shell restarts). The extension
    writes its VERSION into ext-loaded whenever GNOME enables it."""
    if not top_bar_enabled():
        return False
    try:
        loaded = (CFG_DIR / "ext-loaded").read_text(encoding="utf-8").strip()
    except OSError:
        loaded = ""
    return loaded != EXT_VERSION


def restart_gnome_shell():
    """X11 only. GNOME Shell loads new extension code only when it restarts; on X11 that is
    Alt+F2, r, Enter (windows stay open). Sends exactly those keys with XTest, but types "r"
    only once the shell's run dialog holds the keyboard, so nothing lands in another window.
    Returns None on success, else an error message."""
    if os.environ.get("XDG_SESSION_TYPE", "").lower() != "x11":
        return "wayland"
    # the run dialog must exist and still be on Alt+F2, or the keys would do something else
    src = Gio.SettingsSchemaSource.get_default()
    if src and src.lookup("org.gnome.desktop.lockdown", True) and \
            Gio.Settings.new("org.gnome.desktop.lockdown").get_boolean("disable-command-line"):
        return "hộp thoại Alt+F2 bị tắt trên máy này"
    if src and src.lookup("org.gnome.desktop.wm.keybindings", True):
        keys = Gio.Settings.new("org.gnome.desktop.wm.keybindings").get_strv("panel-run-dialog")
        if not any(k.replace(" ", "").lower() in ("<alt>f2", "<mod1>f2") for k in keys):
            return "phím tắt Alt+F2 đã bị đổi"
    import ctypes
    import ctypes.util
    try:
        x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        xt = ctypes.CDLL(ctypes.util.find_library("Xtst") or "libXtst.so.6")
    except OSError:
        return "thiếu thư viện X11/XTest"
    vp, ul = ctypes.c_void_p, ctypes.c_ulong
    x11.XOpenDisplay.restype, x11.XOpenDisplay.argtypes = vp, [ctypes.c_char_p]
    x11.XDefaultRootWindow.restype, x11.XDefaultRootWindow.argtypes = ul, [vp]
    x11.XKeysymToKeycode.restype, x11.XKeysymToKeycode.argtypes = ctypes.c_ubyte, [vp, ul]
    x11.XGrabKeyboard.restype = ctypes.c_int
    x11.XGrabKeyboard.argtypes = [vp, ul, ctypes.c_int, ctypes.c_int, ctypes.c_int, ul]
    x11.XUngrabKeyboard.argtypes = [vp, ul]
    x11.XSync.argtypes = [vp, ctypes.c_int]
    x11.XCloseDisplay.argtypes = [vp]
    xt.XTestFakeKeyEvent.argtypes = [vp, ctypes.c_uint, ctypes.c_int, ul]
    d = x11.XOpenDisplay(None)
    if not d:
        return "không mở được màn hình X11"
    try:
        root = x11.XDefaultRootWindow(d)
        ALT_L, F2, KEY_R, RETURN = 0xFFE9, 0xFFBF, 0x72, 0xFF0D
        codes = {s: x11.XKeysymToKeycode(d, s) for s in (ALT_L, F2, KEY_R, RETURN)}
        if not all(codes.values()):
            return "bàn phím hiện tại thiếu phím cần dùng"   # keycode 0 would be an X error

        def key(sym, down):
            xt.XTestFakeKeyEvent(d, codes[sym], 1 if down else 0, 0)
            x11.XSync(d, 0)

        def tap(sym):
            key(sym, True)
            key(sym, False)

        def shell_has_keyboard():
            # a modal GNOME dialog grabs the keyboard, so our own grab attempt fails
            r = x11.XGrabKeyboard(d, root, 0, 1, 1, 0)
            if r == 0:
                x11.XUngrabKeyboard(d, 0)
                x11.XSync(d, 0)
            return r == 1   # AlreadyGrabbed

        if shell_has_keyboard():
            return "đang có hộp thoại khác mở"
        key(ALT_L, True)
        tap(F2)
        key(ALT_L, False)
        # probe rarely: our probe briefly grabs the keyboard and could stop the dialog's own grab
        for _ in range(4):
            time.sleep(0.6)
            if shell_has_keyboard():
                break
        else:
            return "không mở được hộp thoại Alt+F2"
        time.sleep(0.3)
        tap(KEY_R)
        time.sleep(0.15)
        tap(RETURN)
        return None
    finally:
        x11.XCloseDisplay(d)


# ======================================================================================
# Colours / formatting / files
# ======================================================================================
def rgba(s):
    s = s.lstrip("#")
    a = 1.0
    if len(s) == 8:
        a = int(s[0:2], 16) / 255
        s = s[2:]
    return (int(s[0:2], 16) / 255, int(s[2:4], 16) / 255, int(s[4:6], 16) / 255, a)


C_BG, C_BORDER = rgba("#F0262624"), rgba("#30FFFFFF")
C_TITLE, C_DIM, C_FAINT = rgba("#A6FFFFFF"), rgba("#80FFFFFF"), rgba("#66FFFFFF")
C_WHITE, C_TEXT, C_TRACK = rgba("#FFFFFFFF"), rgba("#CCFFFFFF"), rgba("#33FFFFFF")
C_SEP, C_HOVER, C_HOVER_X = rgba("#20FFFFFF"), rgba("#30FFFFFF"), rgba("#40E5484D")
C_BLUE, C_YELLOW, C_RED = rgba("#FF4A8FE7"), rgba("#FFF2B84B"), rgba("#FFE5484D")
C_GREEN, C_GREY = rgba("#FF3FB950"), rgba("#FF8B8B89")
C_CPU, C_RAM, C_RX, C_TX = rgba("#FF4A90E2"), rgba("#FFA06CD5"), rgba("#FF3FB950"), rgba("#FFD29922")
GIB = 1024 ** 3


def bar_color(p, thr):
    """blue < 75 <= yellow < threshold <= red"""
    return C_RED if p >= thr else C_YELLOW if p >= 75 else C_BLUE


def iso_utc(ts):
    if not ts:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def fmt_size(used, total):
    if total >= 1024 * GIB:
        return f"{used / 1024 / GIB:.1f}/{total / 1024 / GIB:.1f} TB"
    if total >= 100 * GIB:
        return f"{round(used / GIB)}/{round(total / GIB)} GB"
    return f"{used / GIB:.1f}/{total / GIB:.1f} GB"


def fmt_rate(b):
    units = ["B/s", "KB/s", "MB/s", "GB/s"]
    i = 0
    b = max(0.0, float(b or 0))
    while b >= 1024 and i < len(units) - 1:
        b /= 1024
        i += 1
    return (f"{b:.1f}" if i > 0 and b < 10 else f"{round(b)}") + " " + units[i]


def fmt_uptime(sec):
    sec = int(sec or 0)
    d, h, m = sec // 86400, (sec % 86400) // 3600, (sec % 3600) // 60
    if d:
        return f"{d} ngày {h} giờ"
    if h:
        return f"{h} giờ {m} phút"
    return f"{m} phút"


def age_text(seconds):
    s = max(0, int(seconds))
    if s < 5:
        return "vừa xong"
    if s < 60:
        return f"{s} giây trước"
    if s < 3600:
        return f"{s // 60} phút trước"
    if s < 86400:
        return f"{s // 3600} giờ trước"
    return f"{s // 86400} ngày trước"


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except Exception:
        return default


def write_json(path, data, compact=False):
    """Settings / status files of the widget itself."""
    try:
        CFG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(path) + ".tmp")
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) if compact else \
            json.dumps(data, ensure_ascii=False, indent=2)
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


# ======================================================================================
# Collecting over SSH
# ======================================================================================
# Sent on ssh's stdin to "sh -s" (LF line endings). __SERVICES__ / __DOCKER__ are filled in per server.
SCRIPT = r"""LC_ALL=C; export LC_ALL
s() { head -n1 /proc/stat; grep ':' /proc/net/dev; }
echo "@host"; hostname
echo "@os"; ( . /etc/os-release 2>/dev/null; echo "${PRETTY_NAME:-Linux}" )
echo "@cpus"; nproc 2>/dev/null || grep -c ^processor /proc/cpuinfo
echo "@uptime"; cut -d' ' -f1 /proc/uptime
echo "@load"; cut -d' ' -f1-3 /proc/loadavg
echo "@mem"; grep -E '^(MemTotal|MemAvailable|SwapTotal|SwapFree):' /proc/meminfo
echo "@s1"; s
sleep 1
echo "@s2"; s
echo "@disk"; timeout 5 df -P -k -T 2>/dev/null </dev/null | awk 'NR>1 && $2 !~ /^(tmpfs|devtmpfs|squashfs|overlay|efivarfs|ramfs|nsfs|autofs)$/ && $2 !~ /^fuse/ {m=$7; for(i=8;i<=NF;i++) m=m" "$i; print m"|"$3"|"$4}'
echo "@services"
for x in __SERVICES__; do printf '%s|%s\n' "$x" "$(systemctl is-active "$x" 2>/dev/null </dev/null)"; done
echo "@docker"
if [ "__DOCKER__" = 1 ]; then
  if command -v docker >/dev/null 2>&1; then
    f='{{.Names}}|{{.State}}|{{.Status}}'
    docker ps -a --format "$f" 2>/dev/null </dev/null || sudo -n docker ps -a --format "$f" 2>/dev/null </dev/null || echo '!noperm'
  else echo '!none'; fi
fi
echo "@end"
"""

HOST_RX = re.compile(r"^[A-Za-z0-9._:%\[\]-]+$")
USER_RX = re.compile(r"^[^\s:/'\"]+$")
ID_RX = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
CONTAINER_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")      # used with fullmatch
SERVICE_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._:-]*")


def service_names(text):
    out = []
    for x in (text or "").split():
        x = re.sub(r"[^A-Za-z0-9@._:-]", "", x)
        if x:
            out.append(x)
    return out


def build_script(p):
    script = SCRIPT.replace("__SERVICES__", " ".join(service_names(p["services"])))
    script = script.replace("__DOCKER__", "1" if p["docker"] else "0")
    return script.replace("\r", "")


def target_error(p):
    host, user = p["host"], p["user"]
    if not host:
        return "Chưa nhập Host"
    if host.startswith("-") or not HOST_RX.match(host):
        return "Host không hợp lệ"
    if user and (user.startswith("-") or not USER_RX.match(user)):
        return "User không hợp lệ"
    return None


def ssh_target(p):
    return f"{p['user']}@{p['host']}" if p["user"] else p["host"]


def key_path(p):
    if not p["key"]:
        return None
    k = os.path.expanduser(p["key"])
    return k[:-4] if k.endswith(".pub") else k   # the private key, even if the .pub file was picked


def ssh_command(p):
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=5",
           "-o", "ServerAliveCountMax=2", "-o", "StrictHostKeyChecking=accept-new",
           # ignore ~/.ssh/config settings that would hang or break a one-shot "sh -s"
           "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "RemoteCommand=none",
           "-o", "RequestTTY=no", "-o", "ClearAllForwardings=yes", "-p", str(p["port"])]
    if p["key"]:
        cmd += ["-i", key_path(p)]
    return cmd + [ssh_target(p), "sh", "-s"]


def classify_error(stderr, rc, timed_out):
    """(kind, message) from ssh's stderr."""
    lines = [x.strip() for x in (stderr or "").replace("\r", "").split("\n") if x.strip()]
    text = "\n".join(lines)
    if timed_out:
        return "offline", "Không kết nối được: quá thời gian chờ"
    if "Host key verification failed" in text or "REMOTE HOST IDENTIFICATION HAS CHANGED" in text:
        return "hostkey", "Khoá máy chủ đã thay đổi — kiểm tra rồi xoá dòng cũ trong known_hosts"
    if "Permission denied" in text:
        return "auth", "Chưa đăng nhập bằng SSH key"
    for pat, why in (("Could not resolve hostname", "không tìm thấy tên máy"),
                     ("Connection refused", "máy chủ từ chối kết nối"),
                     ("timed out", "quá thời gian chờ"),
                     ("No route to host", "không có đường tới máy"),
                     ("Network is unreachable", "mạng không truy cập được")):
        if pat in text:
            return "offline", "Không kết nối được: " + why
    return "error", (lines[-1] if lines else f"ssh thoát với mã {rc}")


SECTION_RX = re.compile(r"^@([a-z0-9]+)$")


def _stat(lines):
    """(cpu (total, idle+iowait) or None, rx bytes, tx bytes) from one @s1/@s2 block."""
    cpu, rx, tx = None, 0, 0
    for line in lines:
        if line.startswith("cpu"):
            try:
                nums = [int(x) for x in line.split()[1:9]]
            except ValueError:
                continue
            nums += [0] * (8 - len(nums))
            cpu = (sum(nums), nums[3] + nums[4])
        elif ":" in line:
            name, rest = line.split(":", 1)
            if name.strip() == "lo":
                continue
            v = rest.split()
            if len(v) >= 9:
                try:
                    rx += int(v[0])
                    tx += int(v[8])
                except ValueError:
                    pass
    return cpu, rx, tx


def parse_output(text, docker_enabled):
    """Script output -> data dict. Raises ValueError when the output is incomplete."""
    sec, cur = {}, None
    for line in text.replace("\r", "").split("\n"):
        m = SECTION_RX.match(line.strip())
        if m:
            cur = m.group(1)
            sec.setdefault(cur, [])
        elif cur is not None and line.strip():
            sec[cur].append(line.rstrip())
    if "end" not in sec:
        raise ValueError("Kết quả không đầy đủ")

    def first(name, default=""):
        v = sec.get(name) or []
        return v[0].strip() if v else default

    def num(s, default=0.0):
        try:
            v = float(s)
        except (TypeError, ValueError, OverflowError):
            return default
        return v if math.isfinite(v) else default   # never let NaN / Infinity reach the JSON files

    d = {"host": first("host"), "os": first("os", "Linux")}
    d["cpus"] = int(num(first("cpus"), 0))
    d["uptime"] = num(first("uptime").split()[0] if first("uptime") else 0)
    d["load"] = [num(x) for x in first("load").split()[:3]]

    mem = {}
    for line in sec.get("mem", []):
        k, _, v = line.partition(":")
        try:
            mem[k.strip()] = int(v.split()[0]) * 1024
        except (ValueError, IndexError):
            pass
    total = mem.get("MemTotal", 0)
    used = max(0, total - mem.get("MemAvailable", 0)) if total else 0
    d["mem"] = {"total": total, "used": used, "pct": round(used / total * 100, 1) if total else 0}
    stotal = mem.get("SwapTotal", 0)
    d["swap"] = {"total": stotal, "used": max(0, stotal - mem.get("SwapFree", 0))}

    c1, rx1, tx1 = _stat(sec.get("s1", []))
    c2, rx2, tx2 = _stat(sec.get("s2", []))
    cpu = 0.0
    if c1 and c2 and c2[0] > c1[0]:
        cpu = 100.0 * (1 - (c2[1] - c1[1]) / (c2[0] - c1[0]))
    d["cpu"] = round(max(0.0, min(100.0, cpu)), 1)
    d["rx"], d["tx"] = max(0, rx2 - rx1), max(0, tx2 - tx1)   # over the script's 1 s sleep

    disks, seen = [], set()
    for line in sec.get("disk", []):
        parts = line.rsplit("|", 2)
        if len(parts) != 3:
            continue
        mount = parts[0]
        try:
            t, u = int(parts[1]) * 1024, int(parts[2]) * 1024
        except ValueError:
            continue
        if t < GIB or mount in seen:
            continue
        seen.add(mount)
        disks.append({"mount": mount, "total": t, "used": u, "pct": round(u / t * 100, 1)})
    disks.sort(key=lambda k: (k["mount"] != "/", -k["pct"]))
    d["disks"] = disks[:4]

    services = []
    for line in sec.get("services", []):
        name, _, state = line.partition("|")
        if name:
            services.append({"name": name, "state": state.strip()})
    d["services"] = services

    dk = None
    if docker_enabled:
        lines = sec.get("docker", [])
        if "!none" in lines:
            dk = None
        elif "!noperm" in lines:
            dk = {"error": "Không có quyền đọc Docker (thêm user vào nhóm docker)"}
        else:
            cts = []
            for line in lines:
                p = line.split("|", 2)
                if len(p) >= 2 and p[0]:
                    cts.append({"name": p[0], "state": p[1], "status": p[2] if len(p) > 2 else ""})
            dk = {"containers": cts}
    d["docker"] = dk
    return d


def collect(p):
    """Runs in a worker thread. Returns {"data", "error", "kind"}; never touches GTK."""
    err = target_error(p)
    if err:
        return {"data": None, "error": err, "kind": "error"}
    if FAKE_OUTPUT:
        path = Path(FAKE_OUTPUT) / f"{p['id']}.txt"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return {"data": None, "error": "Không kết nối được: không có dữ liệu giả lập", "kind": "offline"}
        # test files may simulate an ssh failure: first line "!rc N", the rest is stderr
        if text.startswith("!rc "):
            first, _, rest = text.partition("\n")
            kind, msg = classify_error(rest, first[4:].strip(), False)
            return {"data": None, "error": msg, "kind": kind}
        out, stderr, rc, timed_out = text, "", 0, False
    else:
        try:
            proc = subprocess.Popen(ssh_command(p), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True)
        except FileNotFoundError:
            return {"data": None, "error": "Máy chưa có ssh (cài gói openssh-client)", "kind": "error"}
        timed_out = False
        try:
            ob, eb = proc.communicate(build_script(p).encode("utf-8"), timeout=SSH_TIMEOUT)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)   # ssh and its ProxyCommand children
            except OSError:
                proc.kill()
            try:
                ob, eb = proc.communicate(timeout=5)
            except Exception:
                ob, eb = b"", b""
        out = ob.decode("utf-8", "replace")
        stderr = eb.decode("utf-8", "replace")
        rc = proc.returncode
    if "@end" in out:
        try:
            return {"data": parse_output(out, p["docker"]), "error": None, "kind": None}
        except ValueError as e:
            return {"data": None, "error": str(e), "kind": "error"}
    if rc != 0 or timed_out:
        kind, msg = classify_error(stderr, rc, timed_out)
        return {"data": None, "error": msg, "kind": kind}
    return {"data": None, "error": "Kết quả không đầy đủ", "kind": "error"}


# ======================================================================================
# Terminals / notifications
# ======================================================================================
def launch_in_terminal(run):
    env = {k: v for k, v in os.environ.items() if not (_GDK_SET_BY_US and k == "GDK_BACKEND")}
    for cmd in (["gnome-terminal", "--"] + run,
                ["ptyxis", "--"] + run,
                ["kgx", "--"] + run,
                ["x-terminal-emulator", "-e", " ".join(shlex.quote(x) for x in run)],
                ["konsole", "-e"] + run,
                ["xfce4-terminal", "-x"] + run,
                ["xterm", "-e"] + run):
        if shutil.which(cmd[0]):
            subprocess.Popen(cmd, start_new_session=True, env=env, cwd=str(Path.home()))
            return True
    return False


# Creates the key if needed, then copies the public key to the server (asks the server password once).
SETUP_SCRIPT = r'''key="$1"; port="$2"; target="$3"
printf '\033]0;%s\007' "Thiết lập SSH key - $target"
echo "== Thiết lập SSH key cho $target =="
if [ ! -f "$key" ]; then
  mkdir -p "$(dirname "$key")" && chmod 700 "$(dirname "$key")"
  echo "Tạo SSH key mới: $key"
  ssh-keygen -q -t ed25519 -N "" -f "$key" || { echo "Không tạo được SSH key."; read -r -p "Nhấn Enter để đóng " _; exit 1; }
fi
if [ ! -f "$key.pub" ]; then
  ssh-keygen -y -f "$key" > "$key.pub" || { echo "Không đọc được khoá $key."; read -r -p "Nhấn Enter để đóng " _; exit 1; }
fi
echo "Nhập mật khẩu của $target khi được hỏi (chỉ cần 1 lần)."
if command -v ssh-copy-id >/dev/null 2>&1; then
  ssh-copy-id -o StrictHostKeyChecking=accept-new -i "$key.pub" -p "$port" "$target"
else
  ssh -o StrictHostKeyChecking=accept-new -p "$port" "$target" 'umask 077; mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys' < "$key.pub"
fi
rc=$?
echo
if [ $rc -eq 0 ]; then echo "Xong. Widget sẽ tự kết nối lại."; else echo "Chưa thành công (mã lỗi $rc). Kiểm tra mật khẩu / Host / User rồi thử lại."; fi
read -r -p "Nhấn Enter để đóng " _
'''


# Manage window actions: run on the server through "ssh -t" in a terminal, so sudo can ask for the
# password and the user sees the result. NAME / ACTION are validated before they are put in.
REMOTE_ACTIONS = {
    # RXNAME = NAME with "." escaped, for docker's regex name filter only
    ("container", "act"): "echo '== docker ACTION NAME'; (docker ACTION NAME || sudo docker ACTION NAME) && "
                          "(docker ps -a --filter 'name=^/RXNAME$' --format '{{.Names}}: {{.Status}}' 2>/dev/null || "
                          "sudo docker ps -a --filter 'name=^/RXNAME$' --format '{{.Names}}: {{.Status}}'); "
                          "echo; printf '%s' 'Nhấn Enter để đóng…'; read _",
    ("container", "log"): "if docker info >/dev/null 2>&1; then docker logs --tail 100 -f NAME 2>&1; "
                          "else sudo docker logs --tail 100 -f NAME; fi",
    ("service", "act"): "echo '== systemctl ACTION NAME'; sudo systemctl ACTION NAME; "
                        "systemctl status NAME --no-pager -n 10; echo; printf '%s' 'Nhấn Enter để đóng…'; read _",
    ("service", "log"): "if [ \"$(id -u)\" = 0 ] || id -nG | grep -qw -e adm -e systemd-journal; then "
                        "journalctl -u NAME -n 100 -f --no-pager; else sudo journalctl -u NAME -n 100 -f --no-pager; fi",
}
ACTION_WORDS = {"start": "Chạy", "stop": "Dừng", "restart": "Khởi động lại", "log": "Log"}

# $1 = terminal title, the rest = the ssh command; keeps the terminal open when ssh itself failed
ACTION_WRAPPER = r'''printf '\033]0;%s\007' "$1"; shift
"$@"; rc=$?
if [ $rc -ne 0 ] && [ $rc -ne 130 ]; then
  echo; echo "Lệnh kết thúc với mã $rc."; read -r -p "Nhấn Enter để đóng " _
fi
'''


def remote_action(kind, name, action):
    """The ssh remote command; always run by POSIX sh, whatever the user's login shell is."""
    tpl = REMOTE_ACTIONS[(kind, "log" if action == "log" else "act")]
    # one pass, so a name that itself contains "NAME" / "ACTION" is not substituted again
    subst = {"RXNAME": name.replace(".", "\\."), "NAME": name, "ACTION": action}
    cmd = re.sub(r"RXNAME|NAME|ACTION", lambda m: subst[m.group(0)], tpl)
    return "sh -c " + shlex.quote(cmd)


def send_notification(title, body):
    icon = str(ICON_FILE) if ICON_FILE.exists() else "utilities-system-monitor"
    if shutil.which("notify-send"):
        try:
            subprocess.Popen(["notify-send", "-a", "Server Monitor", "-i", icon, title, body],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return
        except Exception:
            pass
    # no notify-send: the freedesktop notification service directly (works without a GApplication)
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync("org.freedesktop.Notifications", "/org/freedesktop/Notifications",
                      "org.freedesktop.Notifications", "Notify",
                      GLib.Variant("(susssasa{sv}i)", ("Server Monitor", 0, icon, title, body, [], {}, -1)),
                      None, Gio.DBusCallFlags.NONE, 2000, None)
    except Exception:
        pass


# ======================================================================================
# Servers
# ======================================================================================
def new_id():
    return "srv-" + uuid.uuid4().hex[:8]


class Server:
    def __init__(self, d=None):
        d = d or {}
        sid = str(d.get("Id") or "")
        self.id = sid if ID_RX.match(sid) else new_id()
        self.name = str(d.get("Name") or "")
        self.host = str(d.get("Host") or "").strip()
        try:
            self.port = max(1, min(65535, int(d.get("Port") or 22)))
        except (TypeError, ValueError):
            self.port = 22
        self.user = str(d.get("User") or "").strip()
        self.key = str(d.get("Key") or "").strip()
        self.services = str(d.get("Services") or "")
        self.docker = bool(d.get("Docker", True))
        self.fetching = False
        self.recheck_id = None
        self.burst_id = None
        self.history = []   # [t, cpu %, ram %, rx B/s, tx B/s] of the last 60 minutes
        self.reset()

    def reset(self):
        """Forget results (the connection settings changed); results still in flight are dropped."""
        self.gen = getattr(self, "gen", 0) + 1
        self.fetching = False
        self.data = None
        self.error = None
        self.kind = None
        self.fetched_at = None
        self.checked_at = None
        self.fails = 0
        self.cpu_high = 0
        self.active = getattr(self, "active", {})   # problem key -> message; kept across edits so alerts are not re-sent
        self.prev_running = None   # running container names in the previous check
        self.stopped = set()       # containers that were running and stopped since

    def params(self):
        return {"id": self.id, "host": self.host, "port": self.port, "user": self.user,
                "key": self.key, "services": self.services, "docker": self.docker}

    @property
    def display(self):
        return self.name or self.host or "Server mới"

    @property
    def target(self):
        return ssh_target(self.params()) if self.host else ""

    def to_json(self):
        return {"Id": self.id, "Name": self.name, "Host": self.host, "Port": self.port, "User": self.user,
                "Key": self.key, "Services": self.services, "Docker": self.docker}


def status_path(sid):
    return CFG_DIR / f"status-{sid}.json"


def history_path(sid):
    return CFG_DIR / f"history-{sid}.json"


def load_history(sid):
    rows = read_json(history_path(sid), [])
    cutoff = time.time() - HISTORY_SECONDS
    out = []
    if isinstance(rows, list):
        for r in rows:
            if not isinstance(r, list) or len(r) < 5:
                continue
            try:
                v = [float(x) for x in r[:5]]
                if not all(math.isfinite(x) for x in v) or v[0] < cutoff:
                    continue
                out.append([int(v[0]), v[1], v[2], int(v[3]), int(v[4])])
            except (TypeError, ValueError, OverflowError):
                continue
    out.sort(key=lambda r: r[0])
    return out


def valid_data(d):
    """A cached data dict from status-<id>.json has the shape parse_output makes."""
    try:
        float(d["cpu"])
        int(d["mem"]["total"]), float(d["mem"]["pct"]), int(d["mem"]["used"])
        float(d["uptime"]), float(d["rx"]), float(d["tx"])
        for k in d["disks"]:
            str(k["mount"]), float(k["pct"]), int(k["used"]), int(k["total"])
        for x in d["services"]:
            str(x["name"]), str(x["state"])
        dk = d.get("docker")
        return dk is None or isinstance(dk, dict) and (
            "error" in dk or all("name" in c and "state" in c for c in dk["containers"]))
    except Exception:
        return False


# ======================================================================================
# Widget
# ======================================================================================
# ======================================================================================
# Updates from GitHub Releases
# ======================================================================================
def version_tuple(v):
    """"v1.2.0" / "1.2" / "0.0.0-dev" -> (1, 2, 0) for comparing."""
    nums = re.findall(r"\d+", str(v or "").split("-", 1)[0])[:3]
    return tuple(int(n) for n in nums) + (0,) * (3 - len(nums))


def updates_enabled():
    return bool(GITHUB_REPO) or bool(UPDATE_FEED)


SHA_LINE_RX = re.compile(r"^\s*sha256\s+(\S+)\s+([0-9a-fA-F]{64})\s*$")


def fetch_latest_release():
    """The newest GitHub release as {version, notes, page, url, size, sha256}. Raises on errors.
    Only GitHub is contacted, with no token or user data."""
    if UPDATE_FEED:
        with open(UPDATE_FEED, encoding="utf-8") as f:
            rel = json.load(f)
    else:
        req = urllib.request.Request(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                                     headers={"User-Agent": f"{UPDATE_ASSET}/{APP_VERSION}",
                                              "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=15, context=ssl.create_default_context()) as r:
            rel = json.loads(r.read().decode("utf-8"))
    if not isinstance(rel, dict) or not rel.get("tag_name"):
        raise ValueError("phản hồi không hợp lệ")
    body = str(rel.get("body") or "").replace("\r", "")
    sha, notes = "", []
    for line in body.split("\n"):
        m = SHA_LINE_RX.match(line)
        if m:
            if m.group(1) == UPDATE_ASSET:
                sha = m.group(2).lower()
        else:
            notes.append(line)
    asset = next((a for a in (rel.get("assets") or []) if isinstance(a, dict) and a.get("name") == UPDATE_ASSET), {})
    try:
        size = int(asset.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    return {"version": str(rel["tag_name"]).strip().lstrip("vV"),
            "notes": "\n".join(notes).strip(),
            "page": str(rel.get("html_url") or (f"https://github.com/{GITHUB_REPO}/releases/latest" if GITHUB_REPO else "")),
            "url": str(asset.get("browser_download_url") or ""), "size": size, "sha256": sha}


def download_update(info, progress):
    """Download the new program next to this one, check it and swap it in (runs in a thread;
    progress(percent) is called from it). Returns None, or (error text, folder not writable)."""
    url = info.get("url") or ""
    if not url:
        return "Bản phát hành này chưa có file cho Ubuntu.", False
    if not info.get("sha256"):
        return "Bản phát hành thiếu mã kiểm tra, hãy tải thủ công.", False
    if not (url.startswith("https://") or (UPDATE_FEED and url.startswith("file:"))):
        return "Địa chỉ tải không hợp lệ.", False
    folder = os.path.dirname(INSTALL_PATH)
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        pass
    if not os.access(folder, os.W_OK):
        return f"Không ghi được vào thư mục {folder}. Hãy tải bản mới thủ công.", True
    tmp = INSTALL_PATH + ".new"
    h, got, last = hashlib.sha256(), 0, -1
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"{UPDATE_ASSET}/{APP_VERSION}"})
        ctx = ssl.create_default_context() if url.startswith("https://") else None
        with urllib.request.urlopen(req, timeout=30, context=ctx) as r, open(tmp, "wb") as f:
            total = info.get("size") or int(r.headers.get("Content-Length") or 0)
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if got > 200 * 1024 * 1024:
                    raise ValueError("file quá lớn")
                pct = min(99, got * 100 // total) if total else -1
                if pct != last:
                    last = pct
                    progress(pct)
        if info.get("size") and got != info["size"]:
            raise ValueError("file tải về không đủ dung lượng")
        if h.hexdigest() != info["sha256"]:
            raise ValueError("mã kiểm tra không khớp")
        os.chmod(tmp, 0o755)
        os.replace(tmp, INSTALL_PATH)
    except PermissionError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return f"Không ghi được vào thư mục {folder}. Hãy tải bản mới thủ công.", True
    except Exception as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return f"Không cập nhật được: {e}", False
    return None


def open_url(url):
    if not url:
        return
    try:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception:
        pass

class Widget(Gtk.Window):
    def __init__(self):
        super().__init__(title="Server Monitor")
        saved = read_json(SETTINGS_FILE, {}) or {}
        if not isinstance(saved, dict):
            saved = {}

        def pick(key, default, ok):
            v = saved.get(key, default)
            return v if ok(v) else default
        self.settings = {"x": saved.get("x"), "y": saved.get("y"),
                         "topmost": bool(saved.get("topmost", True)), "collapsed": bool(saved.get("collapsed", False)),
                         "scale": saved.get("scale", 1.0),
                         # grid of the expanded view (and the top-bar popup): 0 = automatic, else 1-4 columns
                         "columns": pick("columns", 0, lambda v: type(v) is int and v in COLUMN_CHOICES),
                         "interval": pick("interval", 30, lambda v: v in INTERVALS),
                         "cpu": pick("cpu", 90, lambda v: isinstance(v, int) and 50 <= v <= 99),
                         "ram": pick("ram", 90, lambda v: isinstance(v, int) and 50 <= v <= 99),
                         "disk": pick("disk", 90, lambda v: isinstance(v, int) and 50 <= v <= 99),
                         "notify": bool(saved.get("notify", True))}
        self.servers = []
        ids = set()
        for d in saved.get("servers") or []:
            if isinstance(d, dict):
                s = Server(d)
                if s.id in ids:
                    s.id = new_id()
                ids.add(s.id)
                self.servers.append(s)
                s.history = load_history(s.id)
                # show the last known numbers until the first check finishes
                old = read_json(status_path(s.id))
                if isinstance(old, dict) and valid_data(old.get("data")):
                    s.data = old["data"]
                    s.fetched_at = parse_iso_ts(old.get("fetchedAt"))
        self.save_settings()   # the top-bar extension reads the server list from this file

        self.hover = None
        self.hits = {}      # name -> (x, y, w, h)
        self.tips = []      # (rect, tooltip)
        self.chart_hits = []   # (rect, server): hover shows the nearest sample
        self.manage_wins = {}  # server id -> ManageWindow
        self._save_id = None
        self._check_id = None
        self._applying = False
        self.settings_win = None
        self.settings_cols_combo = None
        self.settings_status = {}
        self._host_entries = {}
        self.scroller = None   # Gtk.ScrolledWindow around the drawing, only while it is taller than the screen

        self.set_decorated(False)
        self.set_resizable(False)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_app_paintable(True)
        visual = self.get_screen().get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        self.set_keep_above(bool(self.settings["topmost"]))
        self.stick()

        self.area = Gtk.DrawingArea()
        self.area.set_size_request(WIDTH, 200)
        self.add(self.area)
        self.area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.POINTER_MOTION_MASK
                             | Gdk.EventMask.LEAVE_NOTIFY_MASK | Gdk.EventMask.SCROLL_MASK
                             | Gdk.EventMask.SMOOTH_SCROLL_MASK)
        self.area.connect("draw", self.on_draw)
        self.area.connect("button-press-event", self.on_press)
        self.area.connect("motion-notify-event", self.on_motion)
        self.area.connect("leave-notify-event", self.on_leave)
        self.area.set_has_tooltip(True)
        self.area.connect("query-tooltip", self.on_tooltip)
        self.connect("configure-event", self.on_configure)
        self.connect("destroy", Gtk.main_quit)

        display = self.get_screen().get_display()
        primary = (display.get_primary_monitor() or display.get_monitor(0)).get_workarea()
        x, y = self.settings.get("x"), self.settings.get("y")
        if x is None or y is None:
            x, y = primary.x + primary.width - WIDTH - 20, primary.y + 20
        else:
            # keep the saved position inside the usable area of its monitor (below the top bar,
            # on screen), so the widget can never get stuck where it cannot be clicked
            x, y = int(x), int(y)
            mon = display.get_monitor_at_point(x + 20, y + 10) or display.get_monitor(0)
            r = mon.get_workarea()
            x = max(r.x, min(x, r.x + r.width - 120))
            y = max(r.y, min(y, r.y + r.height - 40))
        self.move(x, y)

        self.build_menu()
        self.init_updates()
        self.ensure_app_menu()
        self.clean_status_files()
        for s in self.servers:
            self.write_server_status(s)
        GLib.timeout_add_seconds(5, self.on_tick)     # "Cập nhật … trước" stays current
        self.restart_check_timer()
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, self.on_show_signal)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR2, self.on_reload_signal)
        self.check_all()

    # ----- settings / position -----
    def save_settings(self):
        d = dict(self.settings)
        d["servers"] = [s.to_json() for s in self.servers]
        write_json(SETTINGS_FILE, d)

    def on_configure(self, _w, ev):
        x, y = self.get_position()
        self.settings["x"], self.settings["y"] = x, y
        if self._save_id:
            GLib.source_remove(self._save_id)
        self._save_id = GLib.timeout_add(600, self._delayed_save)
        return False

    def _delayed_save(self):
        self._save_id = None
        self.save_settings()
        return False

    @property
    def interval(self):
        return self.settings["interval"]

    def thresholds(self):
        return {"cpu": self.settings["cpu"], "ram": self.settings["ram"], "disk": self.settings["disk"]}

    # ----- menu -----
    def build_menu(self):
        self.menu = Gtk.Menu()
        it = Gtk.MenuItem(label="Kiểm tra lại ngay")
        it.connect("activate", lambda *_: self.check_all())
        self.menu.append(it)
        it = Gtk.MenuItem(label="Cài đặt server…")
        it.connect("activate", lambda *_: self.open_settings())
        self.menu.append(it)
        self.mi_top = Gtk.CheckMenuItem(label="Luôn nổi trên cùng")
        self.mi_top.set_active(bool(self.settings["topmost"]))
        self.mi_top.connect("toggled", self.on_toggle_top)
        size_menu = Gtk.Menu()
        self.size_items = []
        for v in SCALES:
            item = Gtk.CheckMenuItem(label=scale_text(v))
            item.set_draw_as_radio(True)
            item.set_active(abs(v - self.scale) < 0.001)
            item.connect("toggled", self.on_size_item, v)
            size_menu.append(item)
            self.size_items.append((item, v))
        mi_size = Gtk.MenuItem(label="Kích thước hiển thị")
        mi_size.set_submenu(size_menu)
        self.menu.append(mi_size)
        cols_menu = Gtk.Menu()
        self.column_items = []
        for c in COLUMN_CHOICES:
            item = Gtk.CheckMenuItem(label=columns_text(c))
            item.set_draw_as_radio(True)
            item.set_active(c == self.settings["columns"])
            item.connect("toggled", self.on_columns_item, c)
            cols_menu.append(item)
            self.column_items.append((item, c))
        mi_cols = Gtk.MenuItem(label="Bố cục")
        mi_cols.set_submenu(cols_menu)
        self.menu.append(mi_cols)
        self.menu.append(self.mi_top)
        self.mi_auto = Gtk.CheckMenuItem(label="Tự chạy khi đăng nhập")
        self.mi_auto.set_active(AUTOSTART_ENTRY.exists())
        self.mi_auto.connect("toggled", self.on_toggle_autostart)
        self.menu.append(self.mi_auto)
        it = Gtk.MenuItem(label="Thêm vào menu ứng dụng")
        it.connect("activate", lambda *_: self.add_app_menu())
        self.menu.append(it)
        self.mi_bar = Gtk.CheckMenuItem(label="Hiện server trên thanh trên cùng")
        self.mi_bar.set_active(top_bar_enabled())
        self.mi_bar.connect("toggled", self.on_toggle_bar)
        self.menu.append(self.mi_bar)
        self.mi_reload_bar = Gtk.MenuItem(label="Nạp lại thanh trên cùng")
        self.mi_reload_bar.set_tooltip_text("Dùng khi trạng thái trên thanh trên cùng hiển thị chưa đúng hoặc chưa cập nhật giao diện mới.")
        self.mi_reload_bar.connect("activate", lambda *_: self.reload_top_bar())
        self.menu.append(self.mi_reload_bar)
        self.menu.connect("show", lambda *_: self.mi_reload_bar.set_visible(top_bar_enabled()))
        self.menu.append(Gtk.SeparatorMenuItem())
        self.mi_update = Gtk.MenuItem(label="Cập nhật…")
        self.mi_update.connect("activate", lambda *_: self.open_update_dialog())
        self.menu.append(self.mi_update)
        it = Gtk.MenuItem(label="Kiểm tra cập nhật")
        it.connect("activate", lambda *_: self.check_updates(manual=True))
        self.menu.append(it)
        self.menu.append(Gtk.SeparatorMenuItem())
        it = Gtk.MenuItem(label="Thoát")
        it.connect("activate", lambda *_: self.quit_widget())
        self.menu.append(it)
        it = Gtk.MenuItem(label=f"Phiên bản {APP_VERSION}")
        it.set_sensitive(False)
        self.menu.append(it)
        self.menu.connect("show", self.on_menu_show_update)
        self.menu.show_all()

    @staticmethod
    def write_icon():
        try:
            ICON_FILE.parent.mkdir(parents=True, exist_ok=True)
            if not ICON_FILE.exists() or ICON_FILE.read_text(encoding="utf-8") != ICON_SVG:
                ICON_FILE.write_text(ICON_SVG, encoding="utf-8")
        except Exception:
            pass

    @classmethod
    def desktop_entry(cls):
        cls.write_icon()
        return ("[Desktop Entry]\nType=Application\nName=Server Monitor Widget\n"
                "Comment=Theo dõi tình trạng server Linux qua SSH trên desktop\n"
                f'Exec={PYTHON} "{SELF_PATH}"\nIcon={ICON_FILE}\nTerminal=false\nCategories=Utility;System;Monitor;\n')

    def info(self, text, parent=None):
        d = Gtk.MessageDialog(transient_for=parent or self.dialog_parent(), modal=True, message_type=Gtk.MessageType.INFO,
                              buttons=Gtk.ButtonsType.OK, text=text)
        d.set_keep_above(True)
        d.set_position(Gtk.WindowPosition.CENTER)
        d.connect("map", lambda w: GLib.idle_add(raise_window, w))
        d.run()
        d.destroy()

    def ensure_app_menu(self):
        """GNOME Files does not run scripts on double-click, so register the widget as an app
        (Activities / app grid, can be pinned to the dock). Also fixes the entry if the file moved."""
        if TEST_HOME:
            return
        try:
            os.chmod(SELF_PATH, os.stat(SELF_PATH).st_mode | 0o111)
        except Exception:
            pass
        try:
            entry = self.desktop_entry()
            if not APPS_ENTRY.exists() or APPS_ENTRY.read_text(encoding="utf-8") != entry:
                APPS_ENTRY.parent.mkdir(parents=True, exist_ok=True)
                APPS_ENTRY.write_text(entry, encoding="utf-8")
            if AUTOSTART_ENTRY.exists() and AUTOSTART_ENTRY.read_text(encoding="utf-8") != entry:
                AUTOSTART_ENTRY.write_text(entry, encoding="utf-8")
        except Exception:
            pass
        # for the top-bar extension: where to start the widget from, and keep its files current
        try:
            (CFG_DIR / "launcher").write_text(SELF_PATH + "\n", encoding="utf-8")
            if EXT_DIR.exists():
                write_extension_files()
        except Exception:
            pass

    def quit_widget(self):
        if top_bar_enabled():
            # tell the top-bar extension not to start the widget again until the user opens it
            try:
                (CFG_DIR / "stopped").write_text("1", encoding="utf-8")
            except Exception:
                pass
        self.destroy()

    def on_toggle_bar(self, item):
        on = item.get_active()
        try:
            err = set_top_bar(on)
        except Exception as e:
            err = str(e)
        if err:
            item.handler_block_by_func(self.on_toggle_bar)
            item.set_active(not on)
            item.handler_unblock_by_func(self.on_toggle_bar)
            self.info("Không bật được: " + err if on else "Không tắt được: " + err)
            return
        if on:
            # give GNOME a moment to act on the setting before asking whether it loaded the code
            GLib.timeout_add(1000, self.check_top_bar, True)

    @staticmethod
    def is_x11():
        return os.environ.get("XDG_SESSION_TYPE", "").lower() == "x11"

    def check_top_bar(self, just_enabled=False):
        """GNOME has not loaded the current top-bar code yet (first install, or the widget was updated)."""
        if self._applying or not top_bar_needs_reload():
            return False
        if not self.is_x11():
            if not X11_SWITCH_STAMP.exists() and xorg_session_name():
                return False   # maybe_switch_to_x11 moves this user to X11 and offers to log out
            self.info("Để server hiện trên thanh trên cùng: đăng xuất rồi đăng nhập lại 1 lần "
                      "(máy đang dùng phiên Wayland nên không tự áp dụng được).")
            return False
        head = ("Bấm OK để hiện server lên thanh trên cùng." if just_enabled
                else "Tiện ích Server Monitor trên thanh trên cùng vừa được cập nhật. Bấm OK để áp dụng.")
        self.info(head + "\nThanh trên cùng sẽ nháy khoảng 1 giây, các cửa sổ vẫn giữ nguyên.\n\n"
                  "Khi đã hiện trên thanh: bấm ✕ chỉ ẩn widget, server vẫn được theo dõi. "
                  "Mở lại widget: bấm vào server trên thanh → Mở widget. Tắt hẳn: chuột phải → Thoát.")
        GLib.timeout_add(400, self.apply_top_bar)
        self._applying = True
        return False

    def reload_top_bar(self):
        if self._applying:
            return
        if not self.is_x11():
            self.info("Máy đang dùng phiên Wayland: đăng xuất rồi đăng nhập lại để nạp lại thanh trên cùng.")
            return
        try:
            write_extension_files()
        except Exception:
            pass
        self.info("Bấm OK để nạp lại thanh trên cùng (thanh nháy khoảng 1 giây, các cửa sổ vẫn giữ nguyên).")
        self._applying = True
        GLib.timeout_add(400, self.apply_top_bar)

    def apply_top_bar(self):
        self._applying = True

        def work():
            # one GNOME restart reloads every extension: if the other widget (Claude Usage /
            # Server Monitor) just restarted it, don't press Alt+F2 again, only wait for it
            try:
                recent = time.time() - SHELL_RESTART_STAMP.stat().st_mtime < 45
            except OSError:
                recent = False
            if recent:
                err = None
            else:
                try:
                    SHELL_RESTART_STAMP.parent.mkdir(parents=True, exist_ok=True)
                    SHELL_RESTART_STAMP.write_text(str(os.getpid()), encoding="utf-8")
                except OSError:
                    pass
                try:
                    err = restart_gnome_shell()
                except Exception as e:
                    err = str(e)
            GLib.idle_add(self.on_top_bar_applied, err)
        threading.Thread(target=work, daemon=True).start()
        return False

    def on_top_bar_applied(self, err):
        if err:
            self._applying = False
            self.info(f"Chưa tự áp dụng được ({err}).\n"
                      "Đăng xuất rồi đăng nhập lại 1 lần là server sẽ hiện trên thanh trên cùng.")
            return False

        # GNOME takes a few seconds to come back (longer on a slow machine / VM): poll up to 40 s
        tries = {"n": 0}

        def verify():
            tries["n"] += 1
            if not top_bar_needs_reload() and top_bar_running():
                self._applying = False
                return False
            if tries["n"] < 20:
                return True
            self._applying = False
            err = top_bar_error()
            if err:
                self.info("Tiện ích trên thanh trên cùng bị lỗi khi nạp:\n" + err[:400] +
                          "\n\nHãy chụp màn hình thông báo này gửi người phát triển.")
            else:
                self.info("Thanh trên cùng chưa nạp được tiện ích.\n"
                          "Chuột phải widget → \"Nạp lại thanh trên cùng\", hoặc đăng xuất rồi đăng nhập lại 1 lần.")
            return False
        GLib.timeout_add_seconds(2, verify)
        return False

    def add_app_menu(self):
        try:
            APPS_ENTRY.parent.mkdir(parents=True, exist_ok=True)
            APPS_ENTRY.write_text(self.desktop_entry(), encoding="utf-8")
            self.info("Đã thêm \"Server Monitor Widget\" vào menu ứng dụng.\n"
                      "Widget đã tự cài vào ~/.local/share/server-monitor-widget, file vừa tải về có thể xoá.")
        except Exception as e:
            self.info(f"Không thêm được: {e}")

    def on_toggle_autostart(self, item):
        try:
            if item.get_active():
                AUTOSTART_ENTRY.parent.mkdir(parents=True, exist_ok=True)
                AUTOSTART_ENTRY.write_text(self.desktop_entry(), encoding="utf-8")
            elif AUTOSTART_ENTRY.exists():
                AUTOSTART_ENTRY.unlink()
        except Exception as e:
            self.info(f"Không đổi được: {e}")

    def on_toggle_top(self, item):
        self.settings["topmost"] = item.get_active()
        self.set_keep_above(self.settings["topmost"])
        self.save_settings()

    # ----- updates (GitHub Releases) -----
    def init_updates(self):
        self.update_info = None       # newer release found, or None
        self.update_notified = None   # version already announced in this run
        self.update_dialog = None
        self.update_busy = False
        st = read_json(UPDATE_STATE_FILE, {}) or {}
        self.update_snooze = st if isinstance(st, dict) else {}
        self.write_update_status()
        if updates_enabled():
            GLib.timeout_add_seconds(30, self.on_update_tick, True)

    def on_update_tick(self, first=False):
        self.check_updates()
        if first:
            GLib.timeout_add_seconds(UPDATE_EVERY_SEC, self.on_update_tick)
            return False
        return True

    def update_snoozed(self):
        info = getattr(self, "update_info", None)
        if not info:
            return False
        st = getattr(self, "update_snooze", {}) or {}
        try:
            until = float(st.get("snoozeUntil") or 0)
        except (TypeError, ValueError):
            until = 0
        return st.get("snoozeVersion") == info["version"] and until > time.time()

    def update_available(self):
        """The new version shown on the banner and the top bar (None if none, or "Để sau")."""
        info = getattr(self, "update_info", None)
        return info["version"] if info and not self.update_snoozed() else None

    def on_menu_show_update(self, *_):
        info = getattr(self, "update_info", None)
        self.mi_update.set_visible(bool(info))
        if info:
            self.mi_update.get_child().set_markup(
                f"<b>Cập nhật lên {GLib.markup_escape_text(info['version'])}…</b>")

    def check_updates(self, manual=False):
        if not updates_enabled():
            if manual:
                self.info("Bản này chưa gắn với GitHub nên không kiểm tra cập nhật được.")
            return

        def work():
            try:
                res, err = fetch_latest_release(), None
            except Exception as e:
                res, err = None, str(e) or e.__class__.__name__
            GLib.idle_add(self.on_update_checked, res, err, manual)
        threading.Thread(target=work, daemon=True).start()

    def on_update_checked(self, res, err, manual):
        if err or not res:
            if manual:
                self.info(f"Không kiểm tra được bản mới: {err or 'không có dữ liệu'}")
            return False
        newer = version_tuple(res["version"]) > version_tuple(APP_VERSION)
        if not self.update_busy:
            self.update_info = res if newer else None
        self.write_update_status()
        self.area.queue_draw()
        if not newer:
            if manual:
                self.info(f"Đang dùng bản mới nhất ({APP_VERSION}).")
            return False
        if manual:
            self.open_update_dialog()
        elif not self.update_snoozed() and self.update_notified != res["version"]:
            self.update_notified = res["version"]
            send_notification(f"{APP_TITLE}: có bản mới {res['version']}", "Bấm Cập nhật trên widget để cài.")
        return False

    def open_update_dialog(self):
        if not getattr(self, "update_info", None):
            self.check_updates(manual=True)   # opens this dialog again once a newer version is found
            return False
        if self.update_dialog:
            raise_window(self.update_dialog)
            return False
        info = self.update_info
        d = Gtk.Dialog(title=f"Cập nhật {APP_TITLE}", transient_for=self.dialog_parent(), modal=False)
        d.set_default_size(440, -1)
        d.set_keep_above(True)
        box = d.get_content_area()
        box.set_spacing(10)
        box.set_border_width(14)
        head = Gtk.Label(xalign=0)
        head.set_line_wrap(True)
        head.set_markup(f"<b>Cập nhật {GLib.markup_escape_text(APP_TITLE)} từ {GLib.markup_escape_text(APP_VERSION)} "
                        f"lên {GLib.markup_escape_text(info['version'])}?</b>")
        box.pack_start(head, False, False, 0)
        if info["notes"]:
            tv = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
            tv.get_buffer().set_text(info["notes"][:6000])
            sc = Gtk.ScrolledWindow()
            smooth_wheel(sc)
            sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            sc.set_shadow_type(Gtk.ShadowType.IN)
            sc.set_min_content_height(60)
            sc.set_max_content_height(220)   # about 12 lines, then it scrolls
            sc.set_propagate_natural_height(True)
            sc.add(tv)
            box.pack_start(sc, True, True, 0)
        status = Gtk.Label(xalign=0)
        status.set_line_wrap(True)
        box.pack_start(status, False, False, 0)
        page_btn = d.add_button("Mở trang tải", 1)
        d.add_button("Để sau", Gtk.ResponseType.CANCEL)
        ok = d.add_button("Cập nhật", Gtk.ResponseType.OK)
        ok.get_style_context().add_class("suggested-action")
        d.set_default_response(Gtk.ResponseType.OK)
        d.connect("response", self.on_update_response)
        d.connect("destroy", self.on_update_dialog_destroy)
        d.show_all()
        page_btn.hide()
        GLib.idle_add(raise_window, d)
        self.update_dialog, self.update_status, self.update_page_btn = d, status, page_btn
        return False

    def on_update_dialog_destroy(self, d):
        if self.update_dialog is d:
            self.update_dialog = None

    def on_update_response(self, d, resp):
        if resp == 1:
            open_url((self.update_info or {}).get("page"))
            return
        if resp == Gtk.ResponseType.OK:
            if self.update_busy or not self.update_info:
                return
            self.update_busy = True
            d.set_response_sensitive(Gtk.ResponseType.OK, False)
            d.set_response_sensitive(Gtk.ResponseType.CANCEL, False)
            self.update_status.set_text("Đang tải…")
            info = dict(self.update_info)

            def work():
                err = download_update(info, lambda p: GLib.idle_add(self.on_update_progress, p))
                GLib.idle_add(self.on_update_downloaded, err, info["version"])
            threading.Thread(target=work, daemon=True).start()
            return
        if self.update_busy:
            return   # downloading: the dialog stays until it is done
        if resp == Gtk.ResponseType.CANCEL and self.update_info:
            # "Để sau": no banner, top-bar item or notification for this version for 24 hours
            self.update_snooze = {"snoozeVersion": self.update_info["version"], "snoozeUntil": int(time.time()) + 86400}
            write_json(UPDATE_STATE_FILE, self.update_snooze)
            self.write_update_status()
            self.area.queue_draw()
        d.destroy()

    def on_update_progress(self, pct):
        if self.update_dialog and self.update_busy:
            self.update_status.set_text(f"Đang tải… {pct} %" if pct >= 0 else "Đang tải…")
        return False

    def on_update_downloaded(self, err, version):
        self.update_busy = False
        if err:
            text, not_writable = err
            if self.update_dialog:
                self.update_status.set_markup(f'<span foreground="#E5484D">{GLib.markup_escape_text(text)}</span>')
                self.update_dialog.set_response_sensitive(Gtk.ResponseType.OK, not not_writable)
                self.update_dialog.set_response_sensitive(Gtk.ResponseType.CANCEL, True)
                self.update_page_btn.show()
            else:
                self.info(text)
            return False
        if self.update_dialog:
            self.update_status.set_text(f"Đã cài bản {version}, đang khởi động lại…")
        # the new program waits for this one to exit, then takes over (same window state)
        args = [PYTHON, INSTALL_PATH, "--updated", f"--wait-pid={os.getpid()}"]
        if not self.get_visible():
            args.append("--background")
        try:
            subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except Exception as e:
            self.info(f"Đã cài bản mới nhưng không khởi động lại được ({e}). Hãy mở lại widget.")
            return False
        GLib.timeout_add(400, self._exit_for_update)
        return False

    def _exit_for_update(self):
        self.destroy()   # not quit_widget(): the top bar must not treat this as "Thoát"
        return False

    def draw_update_banner(self, cr, y, W, pad):
        v = self.update_available()
        if not v:
            return y
        h = 24
        cr.set_source_rgba(0.29, 0.56, 0.91, 0.34 if self.hover == "update" else 0.20)
        self.rounded(cr, pad, y, W - 2 * pad, h, 7)
        cr.fill()
        self.text(cr, f"⬆ Có bản mới {v} — Cập nhật", pad + 10, y, 11.5, (1, 1, 1, 1), bold=True,
                  maxw=W - 2 * pad - 20, vcenter_h=h)
        self.hits["update"] = (pad, y, W - 2 * pad, h)
        self.tips.append(((pad, y, W - 2 * pad, h), f"Bấm để cập nhật từ {APP_VERSION} lên {v}"))
        return y + h + 10

    def draw_update_dot(self, cr, x, y):
        v = self.update_available()
        if not v:
            return
        cr.set_source_rgba(0.29, 0.56, 0.91, 1)
        cr.arc(x, y, 3.5, 0, 2 * math.pi)
        cr.fill()
        self.hits["update"] = (x - 8, y - 8, 16, 16)
        self.tips.append(((x - 8, y - 8, 16, 16), f"Có bản mới {v} — bấm để cập nhật"))
    def write_update_status(self):
        """app.json for the top bar: this version and the update it may offer."""
        st = {"version": APP_VERSION, "update": self.update_available()}
        if read_json(CFG_DIR / "app.json") != st:
            write_json(CFG_DIR / "app.json", st)
    def dialog_parent(self):
        # a hidden parent (widget closed to the top bar) would keep dialogs from showing up front
        for w in (self.settings_win, self):
            if w is not None and w.get_visible():
                return w
        return None

    # ----- checking -----
    def on_tick(self):
        self.area.queue_draw()
        self.refresh_settings_status()
        for w in list(self.manage_wins.values()):
            w.update_header()
        return True

    def restart_check_timer(self):
        if self._check_id:
            GLib.source_remove(self._check_id)
        self._check_id = GLib.timeout_add_seconds(self.interval, self.on_check_tick)

    def on_check_tick(self):
        self.check_all()
        return True

    def check_all(self):
        for s in list(self.servers):
            self.start_check(s)

    def start_check(self, s):
        if s.fetching or not s.host:
            return
        s.fetching = True
        gen, params = s.gen, s.params()
        self.area.queue_draw()

        def work():
            try:
                res = collect(params)
            except Exception as e:
                res = {"data": None, "error": f"Lỗi: {e}", "kind": "error"}
            GLib.idle_add(self.on_checked, s, gen, res)

        threading.Thread(target=work, daemon=True).start()

    def on_checked(self, s, gen, res):
        if s not in self.servers or gen != s.gen:
            return False   # removed, or its connection settings changed meanwhile
        s.fetching = False
        now = time.time()
        s.checked_at = now
        data = res.get("data")
        if data is None:
            s.error, s.kind = res.get("error") or "Lỗi", res.get("kind") or "error"
            s.fails += 1
        else:
            s.error = s.kind = None
            s.fails = 0
            cts = (data.get("docker") or {}).get("containers")
            if cts is None:
                s.prev_running, s.stopped = None, set()
            else:
                running = {c["name"] for c in cts if c.get("state") == "running"}
                present = {c["name"] for c in cts}
                newly = (s.prev_running - running) if s.prev_running is not None else set()
                # stays "stopped" until it runs again or is removed; one removed just now counts once
                s.stopped = {n for n in (s.stopped | newly) if n not in running and (n in present or n in newly)}
                s.prev_running = running
            s.data = data
            s.fetched_at = now
            self.add_history(s, now, data)
        self.evaluate_alerts(s, data is not None)
        self.write_server_status(s)
        self.area.queue_draw()
        self.refresh_settings_status()
        self.refresh_manage(s)
        return False

    @staticmethod
    def add_history(s, now, d):
        ram = d["mem"]["pct"] if d["mem"]["total"] else 0.0
        v = [float(d["cpu"]), float(ram), float(d["rx"]), float(d["tx"])]
        if all(math.isfinite(x) for x in v):
            s.history.append([int(now), round(v[0], 1), round(v[1], 1), int(v[2]), int(v[3])])
        cutoff = now - HISTORY_SECONDS
        s.history = [r for r in s.history if r[0] >= cutoff]
        write_json(history_path(s.id), s.history, compact=True)

    def evaluate_alerts(self, s, ok):
        """Notify on the transition into a problem, and once when everything is fine again."""
        if not ok:
            # metrics are unknown while the server is unreachable: keep the last known problems
            problems = {k: v for k, v in s.active.items() if k not in ("offline", "auth", "hostkey")}
            if s.kind in ("auth", "hostkey"):
                problems[s.kind] = s.error
            elif s.fails >= 2:
                problems["offline"] = "Mất kết nối" if s.kind == "offline" else f"Lỗi kết nối: {s.error}"
            else:
                return   # one failed check: wait for the next one before deciding
        else:
            d, th = s.data, self.thresholds()
            problems = {}
            s.cpu_high = s.cpu_high + 1 if d["cpu"] >= th["cpu"] else 0
            if s.cpu_high >= 2:
                problems["cpu"] = f"CPU {d['cpu']:.0f}%"
            if d["mem"]["total"] and d["mem"]["pct"] >= th["ram"]:
                problems["ram"] = f"RAM {d['mem']['pct']:.0f}%"
            for k in d["disks"]:
                if k["pct"] >= th["disk"]:
                    problems["disk:" + k["mount"]] = f"Disk {k['mount']} {k['pct']:.0f}%"
            for x in d["services"]:
                if x["state"] != "active":
                    problems["svc:" + x["name"]] = f"Service {x['name']}: {x['state'] or 'không chạy'}"
            for n in sorted(s.stopped):
                problems["ct:" + n] = f"Container {n} đã dừng"
        new = [msg for k, msg in problems.items() if k not in s.active]
        if self.settings["notify"]:
            if new:
                send_notification(f"Server Monitor: {s.display}", ", ".join(new))
            elif s.active and not problems:
                send_notification(f"Server Monitor: {s.display}", "Đã ổn trở lại")
        s.active = problems

    # ----- state shown in the widget and the top bar -----
    @staticmethod
    def services_down(s):
        return any(x.get("state") != "active" for x in ((s.data or {}).get("services") or []))

    def problem(self, s):
        """Red "!" ring: offline / any error, a service down, or a container that stopped."""
        return bool(s.error) or self.services_down(s) or bool(s.stopped)

    def ring_info(self, s):
        """(value, level) for the collapsed ring: max(CPU, RAM, worst disk)."""
        d = s.data
        if not d:
            return None, "none"
        th = self.thresholds()
        ram = d["mem"]["pct"] if d["mem"]["total"] else 0
        disk = max([k["pct"] for k in d["disks"]] or [0])
        value = max(d["cpu"], ram, disk)
        crit = d["cpu"] >= th["cpu"] or ram >= th["ram"] or disk >= th["disk"]
        return value, ("crit" if crit else "warn" if value >= 75 else "ok")

    def dot_state(self, s):
        if s.error or (s.data and (self.problem(s) or s.active or self.ring_info(s)[1] == "crit")):
            return "red"
        if s.data and s.checked_at:
            return "green"
        return "grey"

    def write_server_status(self, s):
        """status-<id>.json for the top-bar extension."""
        value, level = self.ring_info(s)
        st = {"id": s.id, "name": s.display, "target": s.target,
              "checkedAt": iso_utc(s.checked_at), "fetchedAt": iso_utc(s.fetched_at),
              "error": s.error, "errorKind": s.kind, "missingHost": not s.host,
              "interval": self.interval, "thresholds": self.thresholds(),
              "dot": self.dot_state(s), "problem": self.problem(s), "ring": value, "level": level,
              "stopped": sorted(s.stopped), "data": s.data, "history": s.history}
        if read_json(status_path(s.id)) != st:
            write_json(status_path(s.id), st)

    def clean_status_files(self):
        keep = {status_path(s.id).name for s in self.servers} | {history_path(s.id).name for s in self.servers}
        try:
            for p in list(CFG_DIR.glob("status-*.json")) + list(CFG_DIR.glob("history-*.json")):
                if p.name not in keep:
                    p.unlink()
        except Exception:
            pass

    # signals from the top-bar extension
    def on_show_signal(self):
        # the top bar writes what to open into "command" before signalling
        cmd_file = CFG_DIR / "command"
        try:
            cmd = cmd_file.read_text(encoding="utf-8").strip()
            cmd_file.unlink()
        except OSError:
            cmd = ""
        before = {id(w) for w in Gtk.Window.list_toplevels() if w.get_visible()}
        # windows this opens must come up front (see raise_window)
        GLib.timeout_add(150, raise_new_windows, before)
        try:
            self.run_command(cmd)
        except Exception as e:
            import traceback
            try:
                with open(CFG_DIR / "error.log", "a", encoding="utf-8") as f:
                    f.write(f"--- {datetime.now().isoformat(timespec='seconds')} command {cmd!r}\n{traceback.format_exc()}\n")
            except OSError:
                pass
            self.info(f"Không mở được ({cmd}): {e}\nChi tiết: {CFG_DIR / 'error.log'}")
        return True

    def run_command(self, cmd):
        if cmd == "settings":
            self.open_settings()
        elif cmd == "update":
            self.open_update_dialog()
        elif cmd.startswith("term:"):
            self.open_terminal_for(cmd[5:])
        elif cmd.startswith("setup:"):
            s = self.server_by_id(cmd[6:])
            if s:
                self.setup_key(s)
        elif cmd.startswith("manage:"):
            s = self.server_by_id(cmd[7:])
            if s:
                self.open_manage(s)
        else:
            self.show_all()
            raise_window(self)
        return False

    def server_by_id(self, sid):
        return next((s for s in self.servers if s.id == sid), None)

    def open_terminal_for(self, sid):
        s = self.server_by_id(sid)
        if s:
            self.open_ssh(s)
        return False

    def on_reload_signal(self):
        self.check_all()
        return True

    # ----- ssh terminal / key setup -----
    def open_ssh(self, s):
        err = target_error(s.params())
        if err:
            self.info(f"{s.display}: {err}. Bấm ⚙ để cài đặt server.")
            return
        run = ["ssh"]
        if s.port != 22:
            run += ["-p", str(s.port)]
        if s.key:
            run += ["-i", key_path(s.params())]
        run.append(s.target)
        if not launch_in_terminal(run):
            self.info("Không tìm thấy Terminal. Hãy mở Terminal và chạy:\n  " + " ".join(shlex.quote(x) for x in run))

    def setup_key(self, s):
        err = target_error(s.params())
        if err:
            self.info(f"{s.display}: {err}. Nhập Host / User trong cài đặt trước.")
            return
        key = key_path(s.params()) or str(Path.home() / ".ssh" / "id_ed25519")
        if key.endswith(".pub"):
            key = key[:-4]
        run = ["bash", "-c", SETUP_SCRIPT, "server-monitor-setup", key, str(s.port), s.target]
        if not launch_in_terminal(run):
            self.info("Không tìm thấy Terminal. Hãy mở Terminal và chạy:\n  "
                      f"ssh-copy-id -i {shlex.quote(key + '.pub')} -p {s.port} {shlex.quote(s.target)}",
                      self.settings_win)
            return
        # re-check this server every 3 s for a minute, so it connects as soon as the key is in place
        self.start_burst(s, 60, stop_when_ok=True)

    def start_burst(self, s, seconds, stop_when_ok=False):
        """Re-check one server every 3 s for a while (after key setup, or a start/stop action)."""
        if s.burst_id:
            GLib.source_remove(s.burst_id)
        until, started = time.time() + seconds, time.time()

        def burst():
            if s not in self.servers or time.time() > until or \
                    (stop_when_ok and s.error is None and s.fetched_at and s.fetched_at > started):
                s.burst_id = None
                return False
            self.start_check(s)
            return True
        s.burst_id = GLib.timeout_add_seconds(3, burst)

    # ----- manage window: services / containers -----
    def open_manage(self, s):
        w = self.manage_wins.get(s.id)
        if w is None:
            w = self.manage_wins[s.id] = ManageWindow(self, s)
        else:
            w.refresh()
        raise_window(w)
        return False

    def refresh_manage(self, s):
        w = self.manage_wins.get(s.id)
        if w is not None:
            w.refresh()

    def confirm(self, text, parent=None):
        d = Gtk.MessageDialog(transient_for=parent or self.dialog_parent(), modal=True,
                              message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.NONE, text=text)
        d.add_buttons("Huỷ", Gtk.ResponseType.CANCEL, "Đồng ý", Gtk.ResponseType.OK)
        d.set_default_response(Gtk.ResponseType.CANCEL)
        ok = d.run() == Gtk.ResponseType.OK
        d.destroy()
        return ok

    def server_action(self, s, kind, name, action, parent=None):
        """kind: container | service; action: start | stop | restart | log."""
        rx = CONTAINER_RX if kind == "container" else SERVICE_RX
        if action not in ACTION_WORDS or not rx.fullmatch(name or ""):
            self.info(f"Tên không hợp lệ: {name}", parent)
            return
        what = "container" if kind == "container" else "service"
        if action in ("stop", "restart") and not self.confirm(
                f"{ACTION_WORDS[action]} {what} {name} trên {s.display}?", parent):
            return
        if FAKE_OUTPUT:
            # tests: record the action instead of connecting to a server
            try:
                CFG_DIR.mkdir(parents=True, exist_ok=True)
                with open(CFG_DIR / "actions.log", "a", encoding="utf-8") as f:
                    f.write(f"{action}|{s.id}|{kind}|{name}\n")
            except OSError:
                pass
        else:
            err = target_error(s.params())
            if err:
                self.info(f"{s.display}: {err}. Bấm ⚙ để cài đặt server.", parent)
                return
            ssh = ["ssh", "-t", "-o", "RemoteCommand=none"]
            if s.port != 22:
                ssh += ["-p", str(s.port)]
            if s.key:
                ssh += ["-i", key_path(s.params())]
            ssh += [s.target, remote_action(kind, name, action)]
            if action == "log":
                title = f"{s.display}: Log {name} — Ctrl+C để thoát - Server Monitor Widget"
            else:
                title = f"{s.display}: {ACTION_WORDS[action]} {name} - Server Monitor Widget"
            run = ["bash", "-c", ACTION_WRAPPER, "server-monitor-action", title] + ssh
            if not launch_in_terminal(run):
                self.info("Không tìm thấy Terminal. Hãy mở Terminal và chạy:\n  "
                          + " ".join(shlex.quote(x) for x in ssh), parent)
                return
        if action != "log":
            self.start_burst(s, 45)   # the manage window updates on its own as the state changes

    # ----- server management -----
    def add_server(self):
        s = Server({"Port": 22, "Docker": True})
        self.servers.append(s)
        self.save_settings()
        self.write_server_status(s)
        self.area.queue_draw()
        if self.settings_win is None:
            self.open_settings()
        else:
            self.rebuild_settings()
        entry = getattr(self, "_host_entries", {}).get(s)
        if entry:
            entry.grab_focus()

    def remove_server(self, s):
        d = Gtk.MessageDialog(transient_for=self.dialog_parent(), modal=True,
                              message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.YES_NO,
                              text=f"Xoá {s.display} khỏi danh sách theo dõi?")
        d.format_secondary_text("Widget chỉ ngừng theo dõi server này, không thay đổi gì trên server.")
        ok = d.run() == Gtk.ResponseType.YES
        d.destroy()
        if not ok or s not in self.servers:
            return
        self.servers.remove(s)
        for sid in (s.recheck_id, s.burst_id):
            if sid:
                GLib.source_remove(sid)
        s.recheck_id = s.burst_id = None
        for p in (status_path(s.id), history_path(s.id)):
            try:
                p.unlink()
            except OSError:
                pass
        w = self.manage_wins.pop(s.id, None)
        if w is not None:
            w.destroy()
        self.save_settings()
        self.area.queue_draw()
        self.rebuild_settings()

    def move_server(self, s, delta):
        if s not in self.servers:
            return
        i = self.servers.index(s)
        j = i + delta
        if not 0 <= j < len(self.servers):
            return
        self.servers.insert(j, self.servers.pop(i))
        self.save_settings()
        self.area.queue_draw()
        self.rebuild_settings()

    def server_edited(self, s, connection):
        """A field changed in the settings window: save at once; re-check shortly after typing stops."""
        self.save_settings()
        if connection:
            s.reset()
            if s.recheck_id:
                GLib.source_remove(s.recheck_id)

            def recheck():
                s.recheck_id = None
                if s in self.servers:
                    self.start_check(s)
                return False
            s.recheck_id = GLib.timeout_add(1500, recheck)
        self.write_server_status(s)
        self.area.queue_draw()
        self.refresh_settings_status()
        self.refresh_manage(s)

    def set_option(self, key, value):
        if self.settings.get(key) == value:
            return
        self.settings[key] = value
        self.save_settings()
        if key == "interval":
            self.restart_check_timer()
        for s in self.servers:
            self.write_server_status(s)
        self.area.queue_draw()

    def server_status(self, s):
        """(text, colour) of the status line."""
        if not s.host:
            return "Chưa nhập Host: bấm ⚙ để cài đặt", C_YELLOW
        if s.error:
            return s.error, C_RED
        if not s.fetched_at:
            return ("Đang kiểm tra…" if s.fetching else "Chưa kiểm tra"), C_FAINT
        age = time.time() - s.fetched_at
        return f"Cập nhật {age_text(age)}", (C_YELLOW if age > 3 * self.interval else C_FAINT)

    # ----- settings window -----
    def open_settings(self):
        if self.settings_win is not None:
            raise_window(self.settings_win)
            return
        w = Gtk.Window(title="Cài đặt server - Server Monitor Widget")
        w.set_default_size(720, -1)
        w.set_resizable(True)   # drag the edges; the server list scrolls when it is made shorter
        w.set_keep_above(True)
        w.set_position(Gtk.WindowPosition.CENTER)
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        # everything but the bottom buttons scrolls when the screen is too short for it
        body_scroll = Gtk.ScrolledWindow()
        smooth_wheel(body_scroll)
        body_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        body_scroll.set_propagate_natural_height(True)
        body_scroll.set_max_content_height(max(260, work_area_height() - 150))
        body_scroll.set_min_content_height(160)
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_border_width(16)
        title = Gtk.Label(xalign=0)
        title.set_markup("<b><big>Server đang theo dõi</big></b>")
        root.pack_start(title, False, False, 0)
        intro = Gtk.Label(label="Kết nối bằng SSH key (không lưu mật khẩu), chỉ đọc số liệu, không cài gì lên server. "
                                "Chưa có key: bấm \"Thiết lập SSH key\".", xalign=0)
        intro.set_line_wrap(True)
        intro.set_max_width_chars(90)
        root.pack_start(intro, False, False, 0)

        self.settings_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.pack_start(self.settings_list, False, False, 4)

        root.pack_start(Gtk.Separator(), False, False, 4)
        # two label + control pairs per row
        grid = Gtk.Grid(column_spacing=10, row_spacing=8)

        def put(text, ctl, col, row):
            lbl = Gtk.Label(label=text, xalign=0)
            lbl.set_hexpand(True)
            grid.attach(lbl, col * 2, row, 1, 1)
            grid.attach(ctl, col * 2 + 1, row, 1, 1)
            if col == 0:
                ctl.set_margin_end(14)

        combo = Gtk.ComboBoxText()
        for v in INTERVALS:
            combo.append_text("1 phút" if v == 60 else f"{v} giây")
        combo.set_active(INTERVALS.index(self.interval))
        combo.connect("changed", lambda c: c.get_active() >= 0 and self.set_option("interval", INTERVALS[c.get_active()]))
        put("Kiểm tra mỗi", combo, 0, 0)

        size = Gtk.ComboBoxText()
        for v in SCALES:
            size.append_text(scale_text(v))
        idx = next((i for i, v in enumerate(SCALES) if abs(v - self.scale) < 0.001), -1)
        if idx >= 0:
            size.set_active(idx)
        size.connect("changed", lambda c: c.get_active() >= 0 and self.set_scale(SCALES[c.get_active()]))
        put("Kích thước widget", size, 1, 0)

        spins = {}
        for key in ("cpu", "ram", "disk"):
            spin = Gtk.SpinButton.new_with_range(50, 99, 1)
            spin.set_value(self.settings[key])
            spin.connect("value-changed", lambda sp, k=key: self.set_option(k, int(sp.get_value())))
            spins[key] = spin
        put("Cảnh báo CPU ≥ %", spins["cpu"], 0, 1)

        cols = Gtk.ComboBoxText()
        for c in COLUMN_CHOICES:
            cols.append_text(columns_text(c))
        cols.set_active(COLUMN_CHOICES.index(self.settings["columns"]))
        cols.connect("changed", lambda c: c.get_active() >= 0 and self.set_columns(COLUMN_CHOICES[c.get_active()]))
        cols.set_tooltip_text("Số cột server khi mở rộng widget")
        self.settings_cols_combo = cols
        put("Bố cục", cols, 1, 1)
        put("Cảnh báo RAM ≥ %", spins["ram"], 0, 2)
        put("Cảnh báo disk ≥ %", spins["disk"], 1, 2)
        root.pack_start(grid, False, False, 0)

        checks = Gtk.Box(spacing=24)
        notify = Gtk.CheckButton(label="Thông báo khi có sự cố")
        notify.set_tooltip_text("Mất kết nối, CPU/RAM/disk vượt ngưỡng, dịch vụ không chạy, container dừng; "
                                "và 1 thông báo khi đã ổn trở lại.")
        notify.set_active(bool(self.settings["notify"]))
        notify.connect("toggled", lambda c: self.set_option("notify", c.get_active()))
        checks.pack_start(notify, False, False, 0)

        bar = Gtk.CheckButton(label="Hiện trên thanh trên cùng của Ubuntu")
        bar.set_tooltip_text("Lần đầu bật có thể cần đăng xuất rồi đăng nhập lại. Cần Ubuntu 24.04 trở lên.")
        bar.set_active(self.mi_bar.get_active())

        def on_bar(b):
            # same as the right-click menu item (which shows errors and reverts itself)
            if b.get_active() != self.mi_bar.get_active():
                self.mi_bar.set_active(b.get_active())
            if b.get_active() != self.mi_bar.get_active():
                b.set_active(self.mi_bar.get_active())
        bar.connect("toggled", on_bar)
        checks.pack_start(bar, False, False, 0)
        root.pack_start(checks, False, False, 0)

        body_scroll.add(root)
        outer.pack_start(body_scroll, True, True, 0)
        outer.pack_start(Gtk.Separator(), False, False, 0)
        foot = Gtk.Box(spacing=8)
        foot.set_border_width(12)
        b = Gtk.Button(label="+ Thêm server")
        b.connect("clicked", lambda *_: self.add_server())
        foot.pack_start(b, False, False, 4)
        done = Gtk.Button(label="Xong")
        done.connect("clicked", lambda *_: w.destroy())
        foot.pack_end(done, False, False, 4)
        outer.pack_start(foot, False, False, 0)
        root = outer
        w.add(root)
        w.connect("destroy", self._on_settings_closed)
        self.settings_win = w
        self.rebuild_settings()
        w.show_all()

    def _on_settings_closed(self, *_):
        self.settings_win = None
        self.settings_cols_combo = None
        self.settings_status = {}
        self._host_entries = {}

    def rebuild_settings(self):
        if self.settings_win is None:
            return
        for c in self.settings_list.get_children():
            self.settings_list.remove(c)
        self.settings_status = {}
        self._host_entries = {}
        if not self.servers:
            self.settings_list.pack_start(Gtk.Label(label="Chưa có server nào. Bấm \"+ Thêm server\" bên dưới.", xalign=0),
                                          False, False, 0)
        for s in self.servers:
            self.settings_list.pack_start(self.server_row(s), False, False, 0)
        self.settings_list.show_all()
        no_wheel_values(self.settings_win)

    def server_row(self, s):
        frame = Gtk.Frame()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_border_width(10)

        top = Gtk.Box(spacing=6)
        name = Gtk.Entry()
        name.set_text(s.name)
        name.set_placeholder_text("Tên hiển thị (tuỳ chọn), ví dụ: web1")
        name.set_hexpand(True)

        def on_name(e):
            s.name = e.get_text().strip()
            self.server_edited(s, False)
        name.connect("changed", on_name)
        top.pack_start(name, True, True, 0)
        b_setup = Gtk.Button(label="Thiết lập SSH key")
        b_setup.set_tooltip_text("Tạo SSH key (nếu chưa có) và chép lên server; chỉ cần nhập mật khẩu server 1 lần.")
        b_setup.connect("clicked", lambda *_: self.setup_key(s))
        top.pack_start(b_setup, False, False, 0)
        b_ssh = Gtk.Button(label="Mở SSH")
        b_ssh.connect("clicked", lambda *_: self.open_ssh(s))
        top.pack_start(b_ssh, False, False, 0)
        b_del = Gtk.Button(label="Xoá")
        b_del.get_style_context().add_class("destructive-action")
        b_del.connect("clicked", lambda *_: self.remove_server(s))
        top.pack_start(b_del, False, False, 0)
        # change the order (widget and top bar follow it)
        idx = self.servers.index(s) if s in self.servers else 0
        for label, delta, tip, off in (("▲", -1, "Chuyển lên trên", idx <= 0),
                                       ("▼", 1, "Chuyển xuống dưới", idx >= len(self.servers) - 1)):
            b_mv = Gtk.Button(label=label)
            b_mv.set_tooltip_text(tip)
            b_mv.set_sensitive(not off)
            b_mv.connect("clicked", lambda _b, d=delta: self.move_server(s, d))
            top.pack_start(b_mv, False, False, 0)
        box.pack_start(top, False, False, 0)

        grid = Gtk.Grid(column_spacing=8, row_spacing=6)

        def entry(text, placeholder, setter, width=None):
            e = Gtk.Entry()
            e.set_text(text)
            e.set_placeholder_text(placeholder)
            e.set_hexpand(width is None)
            if width:
                e.set_width_chars(width)

            def changed(x):
                setter(x.get_text().strip())
                self.server_edited(s, True)
            e.connect("changed", changed)
            return e

        grid.attach(Gtk.Label(label="Host", xalign=0), 0, 0, 1, 1)
        def set_host(v):
            if v != s.host and s.history:
                s.history = []   # another machine: its charts start over
                write_json(history_path(s.id), [], compact=True)
            s.host = v
        host = entry(s.host, "IP hoặc tên máy", set_host)
        self._host_entries[s] = host
        grid.attach(host, 1, 0, 1, 1)
        grid.attach(Gtk.Label(label="Port", xalign=0), 2, 0, 1, 1)
        port = Gtk.SpinButton.new_with_range(1, 65535, 1)
        port.set_value(s.port)

        def on_port(sp):
            if s.port != int(sp.get_value()):
                s.port = int(sp.get_value())
                self.server_edited(s, True)
        port.connect("value-changed", on_port)
        grid.attach(port, 3, 0, 1, 1)
        grid.attach(Gtk.Label(label="User", xalign=0), 4, 0, 1, 1)
        grid.attach(entry(s.user, "ví dụ: ubuntu", lambda v: setattr(s, "user", v), 12), 5, 0, 1, 1)

        grid.attach(Gtk.Label(label="SSH key", xalign=0), 0, 1, 1, 1)
        key_row = Gtk.Box(spacing=4)
        key = entry(s.key, "để trống: ~/.ssh/id_ed25519 hoặc key mặc định", lambda v: setattr(s, "key", v))
        key_row.pack_start(key, True, True, 0)
        pick = Gtk.Button(label="Chọn…")
        pick.connect("clicked", lambda *_: self.pick_key(key))
        key_row.pack_start(pick, False, False, 0)
        grid.attach(key_row, 1, 1, 5, 1)

        grid.attach(Gtk.Label(label="Services", xalign=0), 0, 2, 1, 1)
        grid.attach(entry(s.services, "dịch vụ systemd cần theo dõi, ví dụ: nginx mysql (tuỳ chọn)",
                          lambda v: setattr(s, "services", v)), 1, 2, 5, 1)
        box.pack_start(grid, False, False, 0)

        bottom = Gtk.Box(spacing=12)
        dock = Gtk.CheckButton(label="Docker")
        dock.set_tooltip_text("Đếm container Docker đang chạy / đã dừng")
        dock.set_active(s.docker)

        def on_docker(c):
            s.docker = c.get_active()
            self.server_edited(s, True)
        dock.connect("toggled", on_docker)
        bottom.pack_start(dock, False, False, 0)
        status = Gtk.Label(xalign=0)
        status.set_line_wrap(True)
        status.set_max_width_chars(70)
        self.settings_status[s] = status
        self._set_status_label(s, status)
        bottom.pack_start(status, True, True, 0)
        box.pack_start(bottom, False, False, 0)
        frame.add(box)
        return frame

    def pick_key(self, entry):
        d = Gtk.FileChooserDialog(title="Chọn SSH private key", transient_for=self.settings_win,
                                  action=Gtk.FileChooserAction.OPEN)
        d.add_buttons("Huỷ", Gtk.ResponseType.CANCEL, "Chọn", Gtk.ResponseType.OK)
        d.set_show_hidden(True)
        ssh_dir = Path.home() / ".ssh"
        if ssh_dir.is_dir():
            d.set_current_folder(str(ssh_dir))
        if d.run() == Gtk.ResponseType.OK and d.get_filename():
            entry.set_text(d.get_filename())
        d.destroy()

    def _set_status_label(self, s, label):
        text, col = self.server_status(s)
        hexcol = "#%02X%02X%02X" % tuple(int(c * 255) for c in col[:3])
        if col is C_FAINT:
            label.set_text(text)
        else:
            label.set_markup(f'<span foreground="{hexcol}">{GLib.markup_escape_text(text)}</span>')

    def refresh_settings_status(self):
        for s, label in list(self.settings_status.items()):
            self._set_status_label(s, label)

    # ----- input -----
    def hit(self, x, y):
        x, y = x / self.scale, y / self.scale
        for name, (rx, ry, rw, rh) in self.hits.items():
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                return name
        return None

    def on_press(self, _w, ev):
        if ev.button == 3:
            self.menu.popup_at_pointer(ev)
            return True
        if ev.button != 1 or ev.type != Gdk.EventType.BUTTON_PRESS:
            return True
        name = self.hit(ev.x, ev.y)
        if name == "close":
            if top_bar_running():
                self.hide()   # keep running for the top bar; menu "Thoát" quits
            else:
                self.destroy()
        elif name == "reload":
            self.check_all()
        elif name == "settings":
            self.open_settings()
        elif name == "update":
            self.open_update_dialog()
        elif name == "add":
            self.add_server()
        elif name and name.startswith("term:"):
            self.open_terminal_for(name[5:])
        elif name and name.startswith("setup:"):
            s = self.server_by_id(name[6:])
            if s:
                self.setup_key(s)
        elif name and name.startswith("manage:"):
            s = self.server_by_id(name[7:].split("#", 1)[0])
            if s:
                self.open_manage(s)
        elif name == "min":
            self.settings["collapsed"] = not self.settings["collapsed"]
            self.save_settings()
            self.area.queue_draw()
        else:
            self.begin_move_drag(ev.button, int(ev.x_root), int(ev.y_root), ev.time)
        return True

    def on_motion(self, _w, ev):
        name = self.hit(ev.x, ev.y)
        if name != self.hover:
            self.hover = name
            win = self.area.get_window()
            if win:
                cur = Gdk.Cursor.new_from_name(win.get_display(), "pointer") if name else None
                win.set_cursor(cur)
            self.area.queue_draw()
        return False

    def on_leave(self, *_):
        if self.hover:
            self.hover = None
            self.area.queue_draw()
        return False

    def on_tooltip(self, _w, x, y, _kb, tooltip):
        tips = {"close": "Tắt widget", "min": "Thu nhỏ / mở rộng", "reload": "Kiểm tra lại ngay",
                "settings": "Cài đặt server"}
        name = self.hit(x, y)
        if name in tips:
            tooltip.set_text(tips[name])
            return True
        ox = x
        x, y = x / self.scale, y / self.scale
        for (rx, ry, rw, rh), s in self.chart_hits:
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                tip = self.chart_tip(s, (x - rx) / rw if rw else 1)
                if not tip:
                    return False
                tooltip.set_text(tip)
                # a 1 px wide tip area: GTK asks again as soon as the pointer moves sideways
                area = Gdk.Rectangle()
                area.x, area.y = int(ox), int(ry * self.scale)
                area.width, area.height = 1, max(1, int(rh * self.scale))
                tooltip.set_tip_area(area)
                return True
        for (rx, ry, rw, rh), tip in self.tips:
            if rx <= x <= rx + rw and ry <= y <= ry + rh:
                tooltip.set_text(tip)
                return True
        return False

    # ----- drawing helpers -----
    def layout(self, cr, text, size, bold=False, maxw=None):
        lay = PangoCairo.create_layout(cr)
        fd = Pango.FontDescription("Sans")
        fd.set_absolute_size(size * Pango.SCALE)
        if bold:
            fd.set_weight(Pango.Weight.SEMIBOLD)
        lay.set_font_description(fd)
        lay.set_text(text, -1)
        if maxw is not None:
            lay.set_width(int(max(1, maxw) * Pango.SCALE))
            lay.set_ellipsize(Pango.EllipsizeMode.END)
        return lay

    def text(self, cr, text, x, y, size, color, bold=False, maxw=None, right=False, vcenter_h=None):
        lay = self.layout(cr, text, size, bold, maxw)
        w, h = lay.get_pixel_size()
        if right:
            x -= w
        if vcenter_h is not None:
            y += (vcenter_h - h) / 2
        cr.set_source_rgba(*color)
        cr.move_to(x, y)
        PangoCairo.show_layout(cr, lay)
        return w, h

    def measure(self, cr, text, size, bold=False):
        return self.layout(cr, text, size, bold).get_pixel_size()

    @staticmethod
    def rounded(cr, x, y, w, h, r):
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def button(self, cr, name, icon, x, y, size=11):
        self.hits[name] = (x, y, 20, 20)
        if self.hover == name:
            cr.set_source_rgba(*(C_HOVER_X if name == "close" else C_HOVER))
            self.rounded(cr, x, y, 20, 20, 4)
            cr.fill()
        busy = any(s.fetching for s in self.servers)
        alpha = 0.35 if (name == "reload" and busy) else 1.0
        col = (C_TITLE[0], C_TITLE[1], C_TITLE[2], 0.7 * alpha)
        w, h = self.measure(cr, icon, size)
        self.text(cr, icon, x + (20 - w) / 2, y + (20 - h) / 2, size, col)

    def pill(self, cr, name, label, x, y, color, hover_color):
        tw, th = self.measure(cr, label, 12, True)
        bw, bh = tw + 24, 28
        self.hits[name] = (x, y, bw, bh)
        cr.set_source_rgba(*rgba(hover_color if self.hover == name else color))
        self.rounded(cr, x, y, bw, bh, 6)
        cr.fill()
        self.text(cr, label, x + 12, y + (bh - th) / 2, 12, C_WHITE, bold=True)
        return bh

    def ring(self, cr, x, y, pct, color, label):
        size, st = 26.0, 3.0
        r, cx, cy = (size - st) / 2, x + size / 2, y + size / 2
        cr.set_line_width(st)
        cr.set_source_rgba(*C_TRACK)
        cr.new_sub_path()
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.stroke()
        p = max(0.0, min(100.0, pct))
        if p > 0:
            cr.set_source_rgba(*color)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.new_sub_path()
            cr.arc(cx, cy, r, -math.pi / 2, -math.pi / 2 + p / 100 * 2 * math.pi)
            cr.stroke()
        w, h = self.measure(cr, label, 9, True)
        self.text(cr, label, cx - w / 2, cy - h / 2, 9, C_WHITE, True)

    @staticmethod
    def dot(cr, cx, cy, r, color):
        cr.set_source_rgba(*color)
        cr.new_sub_path()
        cr.arc(cx, cy, r, 0, 2 * math.pi)
        cr.fill()

    # ----- draw -----
    def on_draw(self, _w, cr):
        self.hits, self.tips, self.chart_hits = {}, [], []
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        collapsed = self.settings["collapsed"] and bool(self.servers)
        s = self.scale
        cr.scale(s, s)   # everything below is drawn in unscaled units
        # content is drawn into a group first, so the card behind it can be sized to fit
        cr.push_group()
        w, h = self.draw_collapsed(cr) if collapsed else self.draw_expanded(cr)
        content = cr.pop_group()
        self.card(cr, w, h)
        cr.set_source(content)
        cr.paint()
        sw, sh = int(math.ceil(w * s)), int(math.ceil(h * s))
        cur_w, cur_h = self.area.get_allocated_width(), self.area.get_allocated_height()
        if (sw, sh) != (cur_w, cur_h):
            GLib.idle_add(self.apply_size, sw, sh)
        return False

    @property
    def scale(self):
        try:
            return max(0.5, min(2.5, float(self.settings.get("scale") or 1.0)))
        except (TypeError, ValueError):
            return 1.0

    def set_scale(self, s):
        if abs(s - self.scale) < 0.001:
            return
        self.settings["scale"] = s
        for item, v in self.size_items:
            item.handler_block_by_func(self.on_size_item)
            item.set_active(abs(v - s) < 0.001)
            item.handler_unblock_by_func(self.on_size_item)
        self.save_settings()
        self.area.queue_draw()

    def on_size_item(self, item, value):
        if item.get_active():
            self.set_scale(value)
        elif abs(value - self.scale) < 0.001:
            item.set_active(True)   # keep the current size ticked

    # ----- grid of the expanded view -----
    def set_columns(self, c):
        if c not in COLUMN_CHOICES or c == self.settings["columns"]:
            return
        self.settings["columns"] = c   # saved to settings.json: the top-bar popup uses the same grid
        for item, v in self.column_items:
            item.handler_block_by_func(self.on_columns_item)
            item.set_active(v == c)
            item.handler_unblock_by_func(self.on_columns_item)
        if self.settings_cols_combo is not None and self.settings_cols_combo.get_active() != COLUMN_CHOICES.index(c):
            self.settings_cols_combo.set_active(COLUMN_CHOICES.index(c))
        self.save_settings()
        self.area.queue_draw()

    def on_columns_item(self, item, value):
        if item.get_active():
            self.set_columns(value)
        elif value == self.settings["columns"]:
            item.set_active(True)   # keep the current choice ticked

    def work_area(self):
        """Usable area (below the top bar) of the monitor the widget is on."""
        display = self.get_screen().get_display()
        win = self.get_window()
        mon = (display.get_monitor_at_window(win) if win else None) or display.get_primary_monitor() \
            or display.get_monitor(0)
        return mon.get_workarea()

    def grid_columns(self):
        """Server columns: the setting (0 = automatic), never more than the servers, and never wider than
        95 % of the screen at the current display size."""
        n = len(self.servers)
        if n <= 1:
            return 1
        cols = self.settings["columns"] or auto_columns(n)
        try:
            avail = self.work_area().width * 0.95 / self.scale
            card = WIDTH - 32
            fit = int((avail - 32 + GRID_GAP) // (card + GRID_GAP))
        except Exception:
            fit = cols
        return max(1, min(cols, n, fit))

    def _ensure_scroller(self, on):
        """Put the drawing in a scrolled window while it is taller than the screen, and take it out again."""
        if on == (self.scroller is not None):
            return
        if on:
            self.remove(self.area)
            sc = Gtk.ScrolledWindow()
            smooth_wheel(sc)
            sc.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            sc.set_shadow_type(Gtk.ShadowType.NONE)
            sc.get_style_context().add_class("smw-scroll")
            sc.add(self.area)   # wrapped in a Gtk.Viewport
            vp = self.area.get_parent()
            if isinstance(vp, Gtk.Viewport):
                vp.set_shadow_type(Gtk.ShadowType.NONE)
            css = Gtk.CssProvider()
            css.load_from_data(b"scrolledwindow.smw-scroll, scrolledwindow.smw-scroll viewport "
                               b"{ background-color: transparent; background-image: none; border: none; }")
            for wdg in (sc, vp):
                if wdg is not None:
                    wdg.get_style_context().add_provider(css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            self.add(sc)
            self.scroller = sc
            sc.show_all()
        else:
            sc, self.scroller = self.scroller, None
            vp = self.area.get_parent()
            vp.remove(self.area)
            self.remove(sc)
            sc.destroy()
            self.add(self.area)
            self.area.show()

    def apply_size(self, w, h):
        try:
            wa = self.work_area()
        except Exception:
            wa = None
        cap = int(wa.height * 0.88) if wa else h
        self._ensure_scroller(h > cap)
        self.area.set_size_request(w, h)
        if self.scroller is not None:
            vh = min(h, cap)
            self.scroller.set_max_content_height(-1)   # GTK warns when min > max, even for a moment
            self.scroller.set_min_content_height(vh)
            self.scroller.set_max_content_height(vh)
            self.scroller.set_min_content_width(w)
            self.resize(w, vh)
        else:
            self.resize(w, h)
        # a grid that got wider must not run off the right / bottom edge of the screen
        if wa:
            x, y = self.get_position()
            nx = max(wa.x, min(x, wa.x + wa.width - w))
            ny = max(wa.y, min(y, wa.y + wa.height - min(h, cap)))
            if (nx, ny) != (x, y):
                self.move(nx, ny)
        return False

    def card(self, cr, w, h):
        self.rounded(cr, 0.5, 0.5, w - 1, h - 1, 12)
        cr.set_source_rgba(*C_BG)
        cr.fill_preserve()
        cr.set_source_rgba(*C_BORDER)
        cr.set_line_width(1)
        cr.stroke()

    def draw_expanded(self, cr):
        pad = 16
        cols = self.grid_columns()
        cw = WIDTH - 2 * pad   # one server card, as wide as the single-column widget's content
        W = 2 * pad + cols * cw + (cols - 1) * GRID_GAP
        y = 12
        bx_close = W - pad - 14
        bx_min = bx_close - 24
        bx_reload = bx_min - 24
        bx_settings = bx_reload - 26
        self.text(cr, "Server status", pad, y, 12.5, C_TITLE, maxw=bx_settings - pad - 8, vcenter_h=20)
        self.button(cr, "settings", "⚙", bx_settings, y, 13)
        self.button(cr, "reload", "⟳", bx_reload, y, 13)
        self.button(cr, "min", "—", bx_min, y)
        self.button(cr, "close", "✕", bx_close, y)
        y += 32
        y = self.draw_update_banner(cr, y, W, pad)

        if not self.servers:
            self.text(cr, "Chưa có server nào.", pad, y, 12, C_TITLE)
            y += 20
            y += self.pill(cr, "add", "+ Thêm server", pad, y + 4, "#FF2EA043", "#FF3FB950") + 4
        # servers in rows of `cols` cards, top-aligned; the separator line goes between rows only
        for r in range(0, len(self.servers), cols):
            if r > 0:
                cr.set_source_rgba(*C_SEP)
                cr.rectangle(pad, y + 8, W - 2 * pad, 1)
                cr.fill()
                y += 21
            bottom = y
            for j, s in enumerate(self.servers[r:r + cols]):
                bottom = max(bottom, self.draw_card_at(cr, s, y, j * (cw + GRID_GAP), pad))
            y = bottom
        return W, y + 14

    def draw_card_at(self, cr, s, y, off, pad):
        """Draw one server card shifted `off` px to the right (a grid column): it is drawn as in the
        single-column widget, and the click / tooltip areas it adds are moved by the same amount."""
        keys = set(self.hits)
        n_tips, n_charts = len(self.tips), len(self.chart_hits)
        cr.save()
        cr.translate(off, 0)
        try:
            end = self.draw_server(cr, s, y, WIDTH, pad)
        finally:
            cr.restore()
        if off:
            for k in set(self.hits) - keys:
                x0, y0, w0, h0 = self.hits[k]
                self.hits[k] = (x0 + off, y0, w0, h0)
            self.tips[n_tips:] = [((x0 + off, y0, w0, h0), t) for (x0, y0, w0, h0), t in self.tips[n_tips:]]
            self.chart_hits[n_charts:] = [((x0 + off, y0, w0, h0), t)
                                          for (x0, y0, w0, h0), t in self.chart_hits[n_charts:]]
        return end

    def bar_row(self, cr, label, pct, rtext, thr, y, W, pad):
        pw, _ = self.text(cr, f"{pct:.0f}%", W - pad, y, 12, C_TITLE, right=True)
        rw = 0
        if rtext:
            rw, _ = self.text(cr, rtext, W - pad - pw - 8, y + 1, 11, C_DIM, right=True)
        self.text(cr, label, pad, y, 12.5, C_WHITE, bold=True, maxw=W - pad - pw - 8 - rw - 8 - pad)
        bar_w = W - 2 * pad
        by = y + 17 + 5
        cr.set_source_rgba(*C_TRACK)
        self.rounded(cr, pad, by, bar_w, 4, 2)
        cr.fill()
        fill = max(0.0, min(100.0, pct)) / 100 * bar_w
        if fill >= 4:
            cr.set_source_rgba(*bar_color(pct, thr))
            self.rounded(cr, pad, by, fill, 4, 2)
            cr.fill()
        return y + 17 + 5 + 4 + 10

    def draw_server(self, cr, s, y, W, pad):
        # header: ● name  user@host ............ >_
        right = W - pad
        self.button(cr, "term:" + s.id, ">_", right - 20, y - 2, 10)
        self.tips.append(((right - 20, y - 2, 20, 20), "Mở SSH tới " + (s.target or s.display)))
        right -= 24
        self.button(cr, "manage:" + s.id, "☰", right - 20, y - 2, 11)
        self.tips.append(((right - 20, y - 2, 20, 20), "Quản lý dịch vụ và container"))
        right -= 26
        state = self.dot_state(s)
        self.dot(cr, pad + 4, y + 8, 4, C_GREEN if state == "green" else C_RED if state == "red" else C_GREY)
        nw, _ = self.text(cr, s.display, pad + 14, y, 12, C_WHITE, bold=True,
                          maxw=min(180, right - pad - 14), vcenter_h=16)
        room = right - (pad + 14 + nw + 8)
        if s.target and s.target != s.display and room > 30:
            self.text(cr, s.target, pad + 14 + nw + 8, y + 1, 10.5, C_DIM, maxw=room, vcenter_h=16)
        y += 16 + 9

        d = s.data
        if d:
            th = self.thresholds()
            load = f"{d['load'][0]:.2f}" if d.get("load") else "?"
            y = self.bar_row(cr, "CPU", d["cpu"], f"load {load} · {d.get('cpus') or '?'} CPU", th["cpu"], y, W, pad)
            if d["mem"]["total"]:
                y = self.bar_row(cr, "RAM", d["mem"]["pct"], fmt_size(d["mem"]["used"], d["mem"]["total"]),
                                 th["ram"], y, W, pad)
            for k in d["disks"]:
                y = self.bar_row(cr, f"Disk {k['mount']}", k["pct"], fmt_size(k["used"], k["total"]),
                                 th["disk"], y, W, pad)
            y = self.draw_charts(cr, s, y - 2, W, pad)
            line = f"↓ {fmt_rate(d['rx'])}  ↑ {fmt_rate(d['tx'])} · Uptime {fmt_uptime(d['uptime'])}"
            if d.get("os"):
                line += " · " + d["os"]
            _, lh = self.text(cr, line, pad, y, 10.5, C_DIM, maxw=W - 2 * pad)
            self.tips.append(((pad, y, W - 2 * pad, lh), line + (f"\nHostname: {d['host']}" if d.get("host") else "")))
            y += max(lh, 14) + 3

            if d["services"]:
                x = pad
                for svc in d["services"]:
                    tw, th_ = self.measure(cr, svc["name"], 10.5)
                    cw = 10 + tw + 12
                    if x + cw > W - pad and x > pad:
                        x = pad
                        y += 17
                    ok = svc["state"] == "active"
                    self.dot(cr, x + 3, y + 7.5, 3, C_GREEN if ok else C_RED)
                    self.text(cr, svc["name"], x + 10, y, 10.5, C_TEXT if ok else C_RED, maxw=W - pad - x - 10)
                    self.tips.append(((x, y, cw, 15), f"Service {svc['name']}: {svc['state'] or 'không chạy'}"
                                                      "\nBấm để quản lý"))
                    self.hits[f"manage:{s.id}#svc:{svc['name']}"] = (x, y, cw, 15)
                    x += cw
                y += 17

            dk = d.get("docker")
            if dk is not None:
                if dk.get("error"):
                    _, lh = self.text(cr, dk["error"], pad, y, 10.5, C_RED, maxw=W - 2 * pad)
                    tip = dk["error"]
                else:
                    cts = dk.get("containers") or []
                    down = [c["name"] for c in cts if c.get("state") != "running"]
                    main = "Docker: 0 container" if not cts else f"Docker: {len(cts) - len(down)}/{len(cts)} đang chạy"
                    mw, lh = self.text(cr, main, pad, y, 10.5, C_TEXT)
                    tip = main
                    if down:
                        names = ", ".join(down[:4]) + (f" +{len(down) - 4}" if len(down) > 4 else "")
                        self.text(cr, "· " + names, pad + mw + 6, y, 10.5, C_RED, maxw=W - pad - (pad + mw + 6))
                        tip = "\n".join(f"{c['name']}: {c.get('status') or c.get('state')}" for c in cts
                                        if c.get("state") != "running")
                self.tips.append(((pad, y, W - 2 * pad, max(lh, 14)), tip + "\nBấm để quản lý container"))
                self.hits[f"manage:{s.id}#docker"] = (pad, y, W - 2 * pad, max(lh, 14))
                y += max(lh, 14) + 3

        st, scol = self.server_status(s)
        _, sh = self.text(cr, st, pad, y, 10, scol, maxw=W - 2 * pad)
        y += max(sh, 13)
        if s.kind == "auth":
            y += 8 + self.pill(cr, "setup:" + s.id, "Thiết lập SSH key", pad, y + 8, "#FF2EA043", "#FF3FB950")
        return y

    # ----- history charts -----
    @staticmethod
    def segments(rows, gap):
        """Split where two samples are more than `gap` s apart (failed checks): lines break there."""
        segs, cur = [], []
        for r in rows:
            if cur and r[0] - cur[-1][0] > gap:
                segs.append(cur)
                cur = []
            cur.append(r)
        if cur:
            segs.append(cur)
        return segs

    @staticmethod
    def chart_frame(cr, x, y, w, h, grid50):
        cr.set_source_rgba(1, 1, 1, 0.04)
        Widget.rounded(cr, x, y, w, h, 3)
        cr.fill()
        if grid50:
            cr.set_source_rgba(1, 1, 1, 0.08)
            cr.rectangle(x, y + round(h / 2), w, 1)
            cr.fill()
        cr.set_source_rgba(1, 1, 1, 0.15)
        cr.rectangle(x, y + h - 1, w, 1)
        cr.fill()

    @staticmethod
    def series(cr, segs, t0, x, y, w, h, idx, maxv, color, fill_alpha=0.0):
        def px(r):
            return x + (r[0] - t0) / HISTORY_SECONDS * w, \
                y + h - 1 - max(0.0, min(1.0, r[idx] / maxv)) * (h - 2)
        for seg in segs:
            pts = [px(r) for r in seg]
            if len(pts) == 1:
                Widget.dot(cr, pts[0][0], pts[0][1], 1.5, color)
                continue
            if fill_alpha:
                cr.new_path()
                cr.move_to(pts[0][0], y + h - 1)
                for p in pts:
                    cr.line_to(*p)
                cr.line_to(pts[-1][0], y + h - 1)
                cr.close_path()
                cr.set_source_rgba(color[0], color[1], color[2], fill_alpha)
                cr.fill()
            cr.new_path()
            cr.move_to(*pts[0])
            for p in pts[1:]:
                cr.line_to(*p)
            cr.set_source_rgba(*color)
            cr.set_line_width(1.5)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.stroke()

    def draw_charts(self, cr, s, y, W, pad):
        """CPU/RAM and network over the last 60 minutes, x axis fixed to now-60 min … now."""
        now = time.time()
        t0 = now - HISTORY_SECONDS
        rows = [r for r in s.history if r[0] >= t0]
        segs = self.segments(rows, 3 * self.interval)
        cw = W - 2 * pad
        empty = len(rows) < 2

        # CPU · RAM, fixed 0-100 %
        self.text(cr, "CPU · RAM — 60 phút", pad, y, 9.5, C_DIM)
        x = W - pad
        lw, _ = self.text(cr, "RAM", x, y, 9.5, C_DIM, right=True)
        x -= lw + 4
        self.dot(cr, x - 3, y + 6.5, 3, C_RAM)
        x -= 6 + 10
        lw, _ = self.text(cr, "CPU", x, y, 9.5, C_DIM, right=True)
        x -= lw + 4
        self.dot(cr, x - 3, y + 6.5, 3, C_CPU)
        y += 15
        h1 = 34
        self.chart_frame(cr, pad, y, cw, h1, True)
        if empty:
            tw, th = self.measure(cr, "Đang thu thập dữ liệu…", 9.5)
            self.text(cr, "Đang thu thập dữ liệu…", pad + (cw - tw) / 2, y + (h1 - th) / 2, 9.5, C_FAINT)
        else:
            self.series(cr, segs, t0, pad, y, cw, h1, 1, 100.0, C_CPU, 0.15)
            self.series(cr, segs, t0, pad, y, cw, h1, 2, 100.0, C_RAM)
            self.chart_hits.append(((pad, y, cw, h1), s))
        y += h1 + 6

        # network, auto scale (at least 10 KB/s so idle servers do not look busy)
        peak = max([max(r[3], r[4]) for r in rows] or [0])
        nw, _ = self.text(cr, "Mạng", pad, y, 9.5, C_DIM)
        aw, _ = self.text(cr, "↓", pad + nw + 6, y, 9.5, C_RX)
        self.text(cr, "↑", pad + nw + 6 + aw + 4, y, 9.5, C_TX)
        if rows:
            self.text(cr, f"đỉnh {fmt_rate(peak)}", W - pad, y, 9.5, C_DIM, right=True)
        y += 15
        h2 = 26
        self.chart_frame(cr, pad, y, cw, h2, False)
        if not empty:
            maxv = float(max(peak, 10240))
            self.series(cr, segs, t0, pad, y, cw, h2, 3, maxv, C_RX)
            self.series(cr, segs, t0, pad, y, cw, h2, 4, maxv, C_TX)
            self.chart_hits.append(((pad, y, cw, h2), s))
        y += h2 + 2
        self.text(cr, "-60 phút", pad, y, 9, C_FAINT)
        self.text(cr, "bây giờ", W - pad, y, 9, C_FAINT, right=True)
        return y + 16

    @staticmethod
    def chart_tip(s, frac):
        """Tooltip of the sample nearest to the pointer (frac = 0 … 1 across the chart)."""
        now = time.time()
        t = now - HISTORY_SECONDS + max(0.0, min(1.0, frac)) * HISTORY_SECONDS
        rows = [r for r in s.history if r[0] >= now - HISTORY_SECONDS]
        if not rows:
            return None
        r = min(rows, key=lambda r: abs(r[0] - t))
        when = datetime.fromtimestamp(r[0]).strftime("%H:%M")
        return f"{when} · CPU {r[1]:.0f}% · RAM {r[2]:.0f}% · ↓{fmt_rate(r[3])} ↑{fmt_rate(r[4])}"

    @staticmethod
    def short_name(s):
        n = s.display
        return n if len(n) <= 12 else n[:11] + "…"

    def draw_collapsed(self, cr):
        H = 36
        title = "Servers"
        tw, _ = self.measure(cr, title, 12.5)
        rings = []
        for s in self.servers:
            value, level = self.ring_info(s)
            tip = s.display + (f" · {s.target}" if s.target and s.target != s.display else "")
            if self.problem(s):
                ring = (100, C_RED, "!")
            elif value is None:
                ring = (0, C_BLUE, "–")
            else:
                ring = (value, C_RED if level == "crit" else C_YELLOW if level == "warn" else C_BLUE, f"{value:.0f}")
            if s.error:
                tip += "\n" + s.error
            if s.data:
                d = s.data
                tip += f"\nCPU {d['cpu']:.0f}%"
                if d["mem"]["total"]:
                    tip += f" · RAM {d['mem']['pct']:.0f}%"
                for k in d["disks"]:
                    tip += f"\nDisk {k['mount']} {k['pct']:.0f}%"
                down = [x["name"] for x in d["services"] if x["state"] != "active"]
                if down:
                    tip += "\nService không chạy: " + ", ".join(down)
            if s.stopped:
                tip += "\nContainer đã dừng: " + ", ".join(sorted(s.stopped))
            rings.append((ring, self.short_name(s), tip))
        widths = [26 + 5 + self.measure(cr, r[1], 11)[0] + 8 for r in rings]
        W = 14 + tw + 10 + sum(widths) + 4 + 26 + 24 + 20 + 6
        y = 8
        self.text(cr, title, 14, y, 12.5, C_TITLE, vcenter_h=20)
        self.draw_update_dot(cr, 14 + tw + 5, y + 4)
        x = 14 + tw + 10
        for ((pct, col, lbl), short, tip), wdt in zip(rings, widths):
            self.ring(cr, x, (H - 26) / 2, pct, col, lbl)
            self.text(cr, short, x + 31, y, 11, C_TEXT, vcenter_h=20)
            self.tips.append(((x, 0, wdt, H), tip))
            x += wdt
        x += 4
        self.button(cr, "reload", "⟳", x, y, 13)
        self.button(cr, "min", "▢", x + 26, y)
        self.button(cr, "close", "✕", x + 50, y)
        return W, H


# ======================================================================================
# Manage window: services and containers of one server, with start / stop / restart / log
# ======================================================================================
class ManageWindow(Gtk.Window):
    def __init__(self, widget, s):
        super().__init__(title="Server Monitor Widget")
        self.app, self.s = widget, s
        self.filter = "all"        # all | running | stopped (Docker list)
        self.ct_scroll = None
        self._pending = None
        self.set_default_size(600, -1)
        self.set_keep_above(True)
        self.set_position(Gtk.WindowPosition.CENTER)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_border_width(16)
        head = Gtk.Box(spacing=10)
        self.title_lbl = Gtk.Label(xalign=0)
        head.pack_start(self.title_lbl, False, False, 0)
        self.target_lbl = Gtk.Label(xalign=0)
        self.target_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        head.pack_start(self.target_lbl, True, True, 0)
        b = Gtk.Button(label="⟳ Kiểm tra lại")
        b.connect("clicked", lambda *_: widget.start_check(s))
        head.pack_end(b, False, False, 0)
        root.pack_start(head, False, False, 0)
        self.status_lbl = Gtk.Label(xalign=0)
        self.status_lbl.set_line_wrap(True)
        self.status_lbl.set_max_width_chars(80)
        root.pack_start(self.status_lbl, False, False, 0)
        root.pack_start(Gtk.Separator(), False, False, 2)

        self.content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.pack_start(self.content, True, True, 0)

        done = Gtk.Button(label="Đóng")
        done.connect("clicked", lambda *_: self.destroy())
        row = Gtk.Box()
        row.pack_end(done, False, False, 0)
        root.pack_start(row, False, False, 4)
        self.add(root)
        self.connect("destroy", self.on_destroy)
        self.refresh()
        self.show_all()

    def on_destroy(self, *_):
        if self.app.manage_wins.get(self.s.id) is self:
            del self.app.manage_wins[self.s.id]
        if self._pending:
            GLib.source_remove(self._pending)
            self._pending = None

    def update_header(self):
        s = self.s
        self.set_title(f"Quản lý {s.display} - Server Monitor Widget")
        self.title_lbl.set_markup(f"<b><big>{GLib.markup_escape_text(s.display)}</big></b>")
        self.target_lbl.set_markup(f'<span foreground="#888888">{GLib.markup_escape_text(s.target)}</span>')
        self.app._set_status_label(s, self.status_lbl)

    @staticmethod
    def section(text):
        lbl = Gtk.Label(xalign=0)
        lbl.set_markup(f"<b>{GLib.markup_escape_text(text)}</b>")
        return lbl

    def row(self, kind, name, ok, state):
        box = Gtk.Box(spacing=8)
        dot = Gtk.Label()
        dot.set_markup(f'<span foreground="{"#3FB950" if ok else "#E5484D"}">●</span>')
        box.pack_start(dot, False, False, 0)
        nm = Gtk.Label(label=name, xalign=0)
        nm.set_ellipsize(Pango.EllipsizeMode.END)
        nm.set_max_width_chars(24)
        nm.set_tooltip_text(name)
        box.pack_start(nm, False, False, 0)
        st = Gtk.Label(xalign=0)
        st.set_markup(f'<span foreground="#888888">{GLib.markup_escape_text(state)}</span>')
        st.set_ellipsize(Pango.EllipsizeMode.END)
        st.set_max_width_chars(26)
        st.set_tooltip_text(state)
        box.pack_start(st, True, True, 0)
        for label, action in (("Khởi động lại", "restart"), ("Dừng" if ok else "Chạy", "stop" if ok else "start"),
                              ("Log", "log")):
            b = Gtk.Button(label=label)
            b.connect("clicked", lambda _b, a=action: self.app.server_action(self.s, kind, name, a, self))
            box.pack_start(b, False, False, 0)
        return box

    def set_filter(self, button, value):
        if button.get_active() and self.filter != value:
            self.filter = value
            # rebuild after the toggle handler returns (it destroys this very button)
            if not self._pending:
                self._pending = GLib.idle_add(self._rebuild_idle)

    def _rebuild_idle(self):
        self._pending = None
        self.refresh()
        return False

    def signature(self):
        d = self.s.data or {}
        dk = d.get("docker")
        return json.dumps([self.s.error, bool(self.s.data), self.s.fetching and not self.s.data,
                           d.get("services"), dk, self.filter], sort_keys=True, default=str)

    def refresh(self):
        s = self.s
        self.update_header()
        # rebuild the rows only when something shown changed: a rebuild every few seconds would
        # destroy the button under the pointer
        sig = self.signature()
        if sig == getattr(self, "_sig", None):
            return
        self._sig = sig
        adj = self.ct_scroll.get_vadjustment() if self.ct_scroll is not None else None
        keep = adj.get_value() if adj is not None else 0
        self.ct_scroll = None
        for c in self.content.get_children():
            c.destroy()
        d = s.data
        if not d:
            msg = s.error or ("Đang kiểm tra…" if s.fetching else "Chưa có dữ liệu của server này.")
            lbl = Gtk.Label(label=msg, xalign=0)
            lbl.set_line_wrap(True)
            self.content.pack_start(lbl, False, False, 0)
            self.content.show_all()
            return

        services = d.get("services") or []
        if services:
            self.content.pack_start(self.section("Dịch vụ"), False, False, 0)
            for x in services:
                ok = x.get("state") == "active"
                self.content.pack_start(self.row("service", x["name"], ok, x.get("state") or "không chạy"),
                                        False, False, 0)

        dk = d.get("docker")
        if dk is not None:
            if services:
                self.content.pack_start(Gtk.Separator(), False, False, 4)
            self.content.pack_start(self.section("Docker"), False, False, 0)
            if dk.get("error"):
                err = Gtk.Label(xalign=0)
                err.set_markup(f'<span foreground="#E5484D">{GLib.markup_escape_text(dk["error"])}</span>')
                err.set_line_wrap(True)
                self.content.pack_start(err, False, False, 0)
            else:
                cts = dk.get("containers") or []
                running = [c for c in cts if c.get("state") == "running"]
                stopped = [c for c in cts if c.get("state") != "running"]
                bar = Gtk.Box(spacing=0)
                bar.get_style_context().add_class("linked")
                group = None
                for value, text in (("all", f"Tất cả ({len(cts)})"), ("running", f"Đang chạy ({len(running)})"),
                                    ("stopped", f"Đã dừng ({len(stopped)})")):
                    rb = Gtk.RadioButton.new_with_label_from_widget(group, text)
                    group = group or rb
                    rb.set_mode(False)   # looks like a toggle button
                    rb.set_active(self.filter == value)
                    rb.connect("toggled", self.set_filter, value)
                    bar.pack_start(rb, False, False, 0)
                self.content.pack_start(bar, False, False, 0)
                shown = cts if self.filter == "all" else running if self.filter == "running" else stopped
                shown = sorted(shown, key=lambda c: (c.get("state") == "running", c["name"].lower()))
                lst = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
                if not shown:
                    lst.pack_start(Gtk.Label(label="Không có container nào.", xalign=0), False, False, 0)
                for c in shown:
                    lst.pack_start(self.row("container", c["name"], c.get("state") == "running",
                                            c.get("status") or c.get("state") or ""), False, False, 0)
                scroll = Gtk.ScrolledWindow()
                smooth_wheel(scroll)
                scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
                scroll.set_propagate_natural_height(True)
                scroll.set_max_content_height(self.max_list_height())
                scroll.add(lst)
                self.content.pack_start(scroll, True, True, 0)
                self.ct_scroll = scroll
                if keep:
                    def restore():
                        # same place in the list after a refresh (unless rebuilt / closed meanwhile)
                        if self.ct_scroll is scroll:
                            a = scroll.get_vadjustment()
                            if a is not None:
                                a.set_value(keep)
                        return False
                    # after the new list has its size, or the value would be clamped to 0
                    GLib.timeout_add(80, restore)

        if not services and dk is None:
            lbl = Gtk.Label(label="Server này chưa có dịch vụ hay Docker để quản lý. "
                                  "Thêm tên dịch vụ / bật Docker trong ⚙ Cài đặt.", xalign=0)
            lbl.set_line_wrap(True)
            self.content.pack_start(lbl, False, False, 0)
        self.content.show_all()

    def max_list_height(self):
        try:
            display = self.get_screen().get_display()
            mon = display.get_primary_monitor() or display.get_monitor(0)
            return max(200, int(mon.get_workarea().height * 0.6))
        except Exception:
            return 480


VERSION_FILE = CFG_DIR / "widget.version"


def own_version():
    """Fingerprint of this program file, so a newly copied build can tell an older one is running."""
    try:
        with open(SELF_PATH, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()[:12]
    except OSError:
        return "?"


def is_widget_process(pid):
    try:
        args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    names = {os.path.basename(SELF_PATH).encode(), b"ServerMonitorWidget", b"server_monitor_widget.py"}
    return any(os.path.basename(a) in names for a in args if a)


def take_over(lock, my_version):
    """Another copy holds the lock. Same build: show its window and return False (we exit).
    Older build (or unknown): stop it and return True once we hold the lock, so double-clicking
    a freshly unzipped copy simply replaces the old one."""
    pid = 0
    for _ in range(20):   # its pid appears only once it has finished starting
        lock.seek(0)
        try:
            pid = int(lock.read().strip() or 0)
        except ValueError:
            pid = 0
        if pid:
            break
        time.sleep(0.1)
    if not pid or not is_widget_process(pid):
        return False
    try:
        running = VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        running = ""
    if running == my_version:
        try:
            os.kill(pid, signal.SIGUSR1)   # show the hidden window
        except OSError:
            pass
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    for i in range(50):
        time.sleep(0.1)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if i == 30 and is_widget_process(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
    return False


def install_self():
    """Started from somewhere else (a download / an unzipped folder): copy this file to INSTALL_PATH
    and continue from there. Returns only if nothing needed doing or the copy failed."""
    try:
        if os.path.realpath(SELF_PATH) == os.path.realpath(INSTALL_PATH) or not os.path.isfile(SELF_PATH):
            return
        os.makedirs(os.path.dirname(INSTALL_PATH), exist_ok=True)
        tmp = INSTALL_PATH + ".new"
        shutil.copyfile(SELF_PATH, tmp)
        os.chmod(tmp, 0o755)
        os.replace(tmp, INSTALL_PATH)
    except OSError:
        return   # keep running from where it is
    os.execv(PYTHON, [PYTHON, INSTALL_PATH] + sys.argv[1:])


def main():
    install_self()
    # --background: started hidden by the top-bar extension, only keeps the numbers up to date
    args = sys.argv[1:]
    background = "--background" in args
    CFG_DIR.mkdir(parents=True, exist_ok=True)
    my_version = own_version()
    lock = open(LOCK_FILE, "a+")   # "a+": a second instance must not wipe the pid before failing
    # --wait-pid=N: started by an older copy that just installed this update and is exiting
    waiting = any(x.startswith("--wait-pid=") for x in sys.argv[1:])
    got = False
    for i in range(150 if waiting else 1):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
            break
        except OSError:
            if waiting:
                time.sleep(0.1)
    if not got:
        # an update hands over even when hidden: the old copy may not have exited in time
        if (background and not waiting) or not take_over(lock, my_version):
            sys.exit(0)
    try:
        VERSION_FILE.write_text(my_version, encoding="utf-8")
    except OSError:
        pass
    # drop the previous run's pid at once; publish ours only after the signal handlers exist
    # (installed in Widget.__init__), since SIGUSR1/2 would otherwise terminate us
    lock.seek(0)
    lock.truncate()
    lock.flush()
    if not background:
        try:
            (CFG_DIR / "stopped").unlink()   # opened by the user: the top bar may restart it again
        except OSError:
            pass
    w = Widget()
    lock.write(str(os.getpid()))
    lock.flush()
    # started by the top bar to open something (it was not running): do just that, stay hidden
    cmd = next((x[2:] for x in args if x.startswith(("--term:", "--setup:", "--manage:")) or x in ("--settings", "--update")), None)
    if cmd:
        try:
            (CFG_DIR / "command").unlink()
        except OSError:
            pass
        GLib.idle_add(w.run_command, cmd)
        if cmd == "settings":
            GLib.timeout_add(2500, w.check_top_bar)
    elif not background:
        w.show_all()
        GLib.timeout_add(2500, w.check_top_bar)
    GLib.timeout_add_seconds(4, maybe_switch_to_x11, w)
    if "--updated" in sys.argv[1:]:
        GLib.timeout_add_seconds(2, lambda: send_notification(APP_TITLE, f"Đã cập nhật lên {APP_VERSION}.") or False)
        if background:
            # hidden (top bar in use): still offer to load the updated top-bar code
            GLib.timeout_add(2500, w.check_top_bar)
    try:
        Gtk.main()
    finally:
        lock.seek(0)
        lock.truncate()
        lock.flush()


if __name__ == "__main__":
    main()
