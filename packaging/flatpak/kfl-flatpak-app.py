#!/usr/bin/env python3
"""Single-instance GTK controller for Tuxleaf.

Why this exists inside Flatpak:
1. Flatpak runs each invocation in a private PID namespace: when PID 1 exits, the kernel
   kills any detached background processes (including the paused Android emulator). Keeping
   this Gio.Application resident via hold() + the XDG Background portal lets Android stay
   paused in RAM between opens (~1 s reopen) while forwarding subsequent launches, desktop
   actions, and CLI commands (--status, --stop, --diagnostics, --verify) into the same
   running sandbox instance over D-Bus. Paused Android still holds 2-3 GB, so it's never
   left there unseen: Kindle's icon sits in the desktop's tray while Android is loaded (Quit
   Kindle frees it). On smaller systems Android stops on close. Otherwise it stops after 15 idle minutes or under memory
   pressure, including on desktops without a tray. The "quit" action stops Android
   cleanly first; GNOME's Background Apps list uses it.
2. Compositor CLI tools (hyprctl, swaymsg, kscreen-doctor, xrdb) aren't reachable inside
   the sandbox, so monitor scale is read natively via GDK4 (or, where the compositor hides
   xdg-output from sandboxed apps, measured once per monitor layout with a 1×1 window).
"""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

APP_NAME = "Tuxleaf"
SETUP_SIZE = (580, 420)
ATTRIBUTION = "An independent project by Andrew Behery. Unaffiliated with Amazon."
APP_ID = os.environ.get("FLATPAK_ID") or "io.github.andrew_behery.Tuxleaf"
SHARE_DIR = os.environ.get("KFL_SHARE_DIR") or (
    "/app/share/tuxleaf"
    if os.path.isdir("/app/share/tuxleaf")
    else os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
)
KINDLE_BIN = os.path.join(SHARE_DIR, "tuxleaf")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
STATELESS_FLAGS = {"--version", "-V", "--help", "-h"}
SYNC_CLI_FLAGS = {"--status", "--diagnostics", "--verify", "--density"}


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def _ensure_flatpak_state_dir() -> None:
    """Older Flatpak (< 1.15) doesn't set XDG_STATE_HOME; keep state under XDG_DATA_HOME."""
    if os.environ.get("FLATPAK_ID") and not os.environ.get("XDG_STATE_HOME"):
        data_home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
        os.environ["XDG_STATE_HOME"] = os.path.join(data_home, "state")


SCALE_FILE = "display-scale.json"


def _monitor_layout(disp) -> str:
    """The monitors as GDK sees them without xdg-output (connector, size, whole-number scale):
    a scale measured for one layout is kept until the layout changes."""
    mons = disp.get_monitors()
    parts = []
    for i in range(mons.get_n_items()):
        m = mons.get_item(i)
        g = m.get_geometry()
        parts.append(f"{m.get_connector() or i}:{g.width}x{g.height}@{m.get_scale_factor()}")
    return ";".join(parts)


def _measured_scale(layout: str) -> float | None:
    try:
        with open(os.path.join(_state_dir(), SCALE_FILE), encoding="utf-8") as f:
            data = json.load(f)
        scale = float(data["scale"])
        if data.get("monitors") == layout and 0.5 <= scale <= 8:
            return scale
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _save_measured_scale(layout: str, scale: float) -> None:
    path = os.path.join(_state_dir(), SCALE_FILE)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"monitors": layout, "scale": round(scale, 4)}, f)
        os.replace(path + ".tmp", path)
    except OSError:
        pass


def _measure_scale_async(callback) -> None:
    """Learn the desktop's scale from a 1×1 window shown for a moment, then call callback(scale or
    None) on the main loop. A window gets its real (fractional) scale through the
    wp-fractional-scale protocol even where xdg-output is hidden. The window can't be resized, so
    tiling compositors float it instead of rearranging the others."""
    from gi.repository import GLib, Gtk

    win = Gtk.Window(title=APP_NAME, decorated=False, resizable=False, default_width=1, default_height=1)
    done = False

    def finish(scale: float | None) -> bool:
        nonlocal done
        if not done:
            done = True
            win.destroy()
            callback(scale if scale and scale > 0 else None)
        return False

    def check(*_args) -> None:
        surface = win.get_surface()
        scale = surface.get_scale() if surface is not None else 0
        if scale and abs(scale - round(scale)) > 1e-3:
            finish(scale)

    def on_map(_win) -> None:
        surface = win.get_surface()
        surface.connect("notify::scale", check)
        check()
        # A whole-number scale gets no fractional update: take it once the window has settled.
        GLib.timeout_add(400, lambda: finish(surface.get_scale()))

    win.connect("map", on_map)
    GLib.timeout_add(3000, lambda: finish(None))  # never shown
    win.present()


def _smallest_screen_px(mons) -> str:
    """The smallest width and height among the monitors, in real pixels ("WxH"), or "": a sign-in
    page that fits it fits wherever a floating desktop opens Kindle's window (KINDLE_SCREEN_PX,
    see sign_in_size in lib.sh). GDK's geometry is in its own units (logical on Wayland), times
    the scale it divided by."""
    sizes = []
    for i in range(mons.get_n_items()):
        m = mons.get_item(i)
        g = m.get_geometry()
        sc = m.get_scale() if hasattr(m, "get_scale") else m.get_scale_factor()
        if g.width > 0 and g.height > 0 and sc and sc > 0:
            sizes.append((int(g.width * sc + 0.5), int(g.height * sc + 0.5)))
    if not sizes:
        return ""
    return f"{min(w for w, _ in sizes)}x{min(h for _, h in sizes)}"


def _detect_display_env() -> dict[str, str]:
    return _display_env_and_layout()[0]


def _display_env_and_layout() -> tuple[dict[str, str], str | None]:
    """How big to draw Kindle, asked of GDK4 (main thread only), as environment for `kindle`, and
    the monitor layout whose scale still has to be measured (see _measure_scale_async), if any.

    KINDLE_DISPLAY_SCALE: the desktop's scale factor, from GDK. Kindle's window is in real pixels
    (the Flatpak's scrcpy is built with scrcpy's own fix, scrcpy-physical-pixels.patch), so
    `kindle` sets Android's density to 160 × this scale. Hyprland hides the xdg-output
    protocol from Flatpak apps, so there GDK sees only each output's whole-number scale (2 for
    1.6), and the scale measured by a window is used instead (2 until it has been measured). On
    X11 it's GDK's whole-number window scale or Xft.dpi / 96 (how KDE, Xfce and Cinnamon scale),
    whichever is larger.
    """
    env: dict[str, str] = {}
    if not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        return env, None
    try:
        import gi

        gi.require_version("Gdk", "4.0")
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, Gtk

        try:
            gi.require_version("GdkWayland", "4.0")
            from gi.repository import GdkWayland
        except (ImportError, ValueError):
            GdkWayland = None
        if not Gtk.is_initialized():
            Gtk.init()
        disp = Gdk.Display.get_default()
        if not disp:
            return env, None
        wayland = GdkWayland is not None and isinstance(disp, GdkWayland.WaylandDisplay)
        query = getattr(GdkWayland.WaylandDisplay, "query_registry", None) if wayland else None
        if wayland and query is None:
            # The display was wrapped before GdkWayland was loaded, so PyGObject has no methods
            # for it: leave it to display_scale in lib.sh (a new process).
            return env, None
        mons = disp.get_monitors()
        if mons.get_n_items() <= 0:
            return env, None
        mon = mons.get_item(0)
        to_measure = None
        if wayland and not query(disp, "zxdg_output_manager_v1"):
            layout = _monitor_layout(disp)
            sc = _measured_scale(layout)
            if sc is None:
                sc = mon.get_scale_factor()
                to_measure = layout
        else:
            sc = mon.get_scale() if hasattr(mon, "get_scale") else mon.get_scale_factor()
        if not wayland:
            settings = Gtk.Settings.get_default()
            dpi = settings.get_property("gtk-xft-dpi") if settings else 0
            if dpi and dpi > 0:
                sc = max(sc or 1, round(dpi / 1024 / 96, 3))
        if sc and sc > 0:
            env["KINDLE_DISPLAY_SCALE"] = f"{sc:g}"
        screen = _smallest_screen_px(mons)
        if screen:
            env["KINDLE_SCREEN_PX"] = screen
        return env, to_measure
    except Exception:
        pass
    return env, None


def _state_dir() -> str:
    base = os.environ.get("XDG_STATE_HOME")
    if not base:
        if os.environ.get("FLATPAK_ID"):
            base = os.path.join(
                os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
                "state",
            )
        else:
            base = os.path.expanduser("~/.local/state")
    return os.path.join(base, "tuxleaf")


def _data_dir() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "tuxleaf")


# The first item is the default. Only validated values ever reach the launcher. The keys are what
# preferences.json stores; the labels say what each choice does, for people who never heard of
# Android or memory modes.
CHOICES = {
    "startup": {"library": "Library", "continue": "Current book", "home": "Home"},
    "theme": {"system": "Match desktop", "light": "Light", "dark": "Dark"},
    "scale": {str(n): f"{n}%" for n in (100, 80, 90, 110, 125, 150)},
    "memory": {"auto": "Automatic", "instant": "Keep ready until you quit",
               "lightweight": "Free memory right away"},
    "graphics": {"auto": "Graphics card", "software": "Processor"},
    "fps": {"60": "Smooth (60 fps)", "30": "Power saver (30 fps)"},
}
MEMORY_DETAILS = {
    "auto": "Keep the reader ready for up to 15 minutes when there is enough memory.",
    "instant": "Keep 2–3 GB in use for a quick return until you quit.",
    "lightweight": "Stop Android when the window closes.",
}


def _nvidia_driver_version() -> str:
    """The NVIDIA kernel driver's version ("620.85.02"), or "" without one."""
    try:
        with open("/proc/driver/nvidia/version", encoding="utf-8", errors="replace") as f:
            line = f.readline()
    except OSError:
        return ""
    match = re.search(r"\s(\d+\.\d+(?:\.\d+)?)\s", line)
    return match[1] if match else ""


def _nvidia_gl_missing() -> str:
    """Inside Flatpak, the NVIDIA driver version when Flatpak has no GL extension built for it
    (org.freedesktop.Platform.GL.nvidia-<version>), else "". Without it the NVIDIA card can't
    draw for any Flatpak app; `flatpak update` installs the matching one."""
    if not os.environ.get("FLATPAK_ID"):
        return ""
    version = _nvidia_driver_version()
    gl_dir = os.environ.get("KFL_GL_DIR", "/usr/lib/x86_64-linux-gnu/GL")
    try:
        if any(name.startswith("nvidia-") for name in os.listdir(gl_dir)):
            return ""
    except OSError:
        pass
    return version


def _software_rendering() -> bool:
    """Did Android's last start draw on the processor? (emulator.log's renderer line)"""
    try:
        with open(os.path.join(_state_dir(), "emulator.log"), encoding="utf-8", errors="replace") as f:
            renderers = re.findall(r"OpenGL ES Translator \((.*)\)$", f.read(), re.MULTILINE)
    except OSError:
        return False
    return bool(renderers) and bool(re.search("SwiftShader|llvmpipe|lavapipe", renderers[-1]))


def _graphics_problem(graphics: str = "auto") -> str:
    """One line saying why Kindle is drawing on the processor and how to fix it, when that's
    something the person can fix: an NVIDIA driver update Flatpak hasn't caught up with. Nothing
    when they chose the processor themselves (graphics = the "graphics" preference)."""
    if graphics != "auto" or os.environ.get("KINDLE_EMULATOR_GPU"):
        return ""
    version = _nvidia_gl_missing()
    if not version or not _software_rendering():
        return ""
    return (f"Flatpak doesn’t have the graphics driver for NVIDIA {version} yet, so Kindle draws "
            "on the processor, which makes it slower. Run “flatpak update” in a terminal, then "
            "quit Kindle and open it again.")


def _load_notices() -> dict:
    """One-time messages already shown (notices.json): {"nvidia_gl": "620.85.02"}."""
    try:
        with open(os.path.join(_state_dir(), "notices.json"), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_notices(notices: dict) -> None:
    directory = _state_dir()
    try:
        os.makedirs(directory, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as f:
            json.dump(notices, f)
        os.replace(f.name, os.path.join(directory, "notices.json"))
    except OSError:
        pass  # at worst a tip shows again


def _load_preferences() -> dict[str, str]:
    try:
        with open(os.path.join(_state_dir(), "preferences.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    prefs = {}
    for key, options in CHOICES.items():
        value = data.get(key) if isinstance(data, dict) else None
        prefs[key] = value if isinstance(value, str) and value in options else next(iter(options))
    return prefs


def _save_preferences(prefs: dict[str, str]) -> None:
    directory = _state_dir()
    os.makedirs(directory, exist_ok=True)
    f = tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False)
    try:
        with f:
            json.dump(prefs, f)
        os.replace(f.name, os.path.join(directory, "preferences.json"))
    except OSError:
        os.unlink(f.name)
        raise


def _preference_env(prefs: dict[str, str]) -> dict[str, str]:
    env = {
        "KINDLE_STARTUP": prefs["startup"],
        "KINDLE_THEME": prefs["theme"],
        "KINDLE_UI_SCALE": prefs["scale"],
        "KINDLE_MAX_FPS": prefs["fps"],
    }
    if prefs["graphics"] == "software":
        env["KINDLE_EMULATOR_GPU"] = "swangle_indirect"
    return env


def _control_sock_path() -> str:
    """Shared per-app socket visible to all Flatpak sandbox instances of this App ID."""
    rt = os.environ.get("XDG_RUNTIME_DIR")
    if rt and os.environ.get("FLATPAK_ID"):
        d = os.path.join(rt, "app", os.environ["FLATPAK_ID"])
        if os.path.isdir(d):
            return os.path.join(d, "control.sock")
    d = _state_dir()
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "control.sock")


def _send_sock_msg(conn: socket.socket, msg: dict) -> None:
    try:
        conn.sendall((json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8"))
    except OSError:
        pass


def _try_forward_to_primary(args: list[str]) -> int | None:
    """If a primary instance is already running, forward args over control.sock and stream output."""
    path = _control_sock_path()
    if not os.path.exists(path):
        return None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
    except OSError:
        sock.close()
        return None

    try:
        req = {"args": args, "scale": os.environ.get("KINDLE_DISPLAY_SCALE", "")}
        sock.sendall((json.dumps(req, separators=(",", ":")) + "\n").encode("utf-8"))
        rc = 0
        with sock.makefile("r", encoding="utf-8", errors="replace") as reader:
            for line in reader:
                line = line.strip()
                if not line:
                    continue
                msg = json.loads(line)
                kind = msg.get("t")
                if kind == "out":
                    sys.stdout.write(msg.get("d", ""))
                    sys.stdout.flush()
                elif kind == "err":
                    sys.stderr.write(msg.get("d", ""))
                    sys.stderr.flush()
                elif kind == "exit":
                    rc = int(msg.get("code", 0))
                    break
        return rc
    except Exception:
        return None
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _read_state() -> dict[str, str]:
    state: dict[str, str] = {}
    path = os.path.join(_state_dir(), "state")
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if "=" in line:
                    k, v = line.split("=", 1)
                    state[k] = v
    except OSError:
        pass
    return state


def needs_setup() -> bool:
    """The same check as needs_setup in `kindle`: setup finished, emulator and virtual device there."""
    state = _read_state()
    if not state.get("command"):
        return True
    emu = os.path.join(_data_dir(), "sdk", "emulator", "emulator")
    avd = os.path.join(_data_dir(), "avd", "Kindle.avd", "config.ini")
    return not (os.access(emu, os.X_OK) and os.path.isfile(avd))


def android_is_alive() -> bool:
    try:
        out = subprocess.check_output(
            [KINDLE_BIN, "--status"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        )
        return "RUNNING" in out or "FROZEN" in out
    except Exception:
        return False


def _portal_request_background(reason: str) -> None:
    """Ask xdg-desktop-portal to allow keeping the paused emulator in the background."""
    try:
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        token = f"kfl_bg_{os.getpid()}"
        opts = {
            "handle_token": GLib.Variant("s", token),
            "reason": GLib.Variant("s", reason),
            "autostart": GLib.Variant("b", False),
        }
        bus.call(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.Background",
            "RequestBackground",
            GLib.Variant("(sa{sv})", ("", opts)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
            None,
        )
    except Exception:
        pass


def _portal_set_status(message: str) -> None:
    """Update the desktop's background-app status text (portal v2+, best-effort)."""
    try:
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call(
            "org.freedesktop.portal.Desktop",
            "/org/freedesktop/portal/desktop",
            "org.freedesktop.portal.Background",
            "SetStatus",
            GLib.Variant("(a{sv})", ({"message": GLib.Variant("s", message)},)),
            None,
            Gio.DBusCallFlags.NONE,
            3000,
            None,
            None,
        )
    except Exception:
        pass


# --- Tray icon ---------------------------------------------------------------------------------
# Kindle's icon in the desktop's tray (KDE, Cinnamon, XFCE, Ubuntu's GNOME, Omarchy, waybar...)
# while Android is loaded, with Open Kindle, Preferences and Quit Kindle. It's a StatusNotifierItem
# with a com.canonical.dbusmenu menu, on a D-Bus connection of its own, so closing that
# connection takes the icon out of every tray at once. The idle policy is independent of the tray.

SNI_WATCHER = "org.kde.StatusNotifierWatcher"
SNI_IFACE = "org.kde.StatusNotifierItem"
SNI_PATH = "/StatusNotifierItem"
MENU_IFACE = "com.canonical.dbusmenu"
MENU_PATH = "/MenuBar"
IDLE_STOP_MINUTES = 15  # KINDLE_IDLE_STOP_MINUTES overrides; 0 = never

TRAY_OPEN, TRAY_QUIT, TRAY_PREFERENCES = 1, 3, 4
TRAY_MENU: tuple[tuple[int, dict], ...] = (
    (TRAY_OPEN, {"label": "Open Kindle"}),
    (TRAY_PREFERENCES, {"label": "Preferences"}),
    (2, {"type": "separator"}),
    (TRAY_QUIT, {"label": "Quit Kindle"}),
)

SNI_XML = """<node>
 <interface name="org.kde.StatusNotifierItem">
  <property name="Category" type="s" access="read"/>
  <property name="Id" type="s" access="read"/>
  <property name="Title" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="WindowId" type="i" access="read"/>
  <property name="IconName" type="s" access="read"/>
  <property name="IconPixmap" type="a(iiay)" access="read"/>
  <property name="OverlayIconName" type="s" access="read"/>
  <property name="AttentionIconName" type="s" access="read"/>
  <property name="AttentionMovieName" type="s" access="read"/>
  <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
  <property name="ItemIsMenu" type="b" access="read"/>
  <property name="Menu" type="o" access="read"/>
  <property name="IconThemePath" type="s" access="read"/>
  <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
  <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
  <signal name="NewTitle"/>
  <signal name="NewIcon"/>
  <signal name="NewToolTip"/>
  <signal name="NewStatus"><arg name="status" type="s"/></signal>
 </interface>
 <interface name="com.canonical.dbusmenu">
  <property name="Version" type="u" access="read"/>
  <property name="TextDirection" type="s" access="read"/>
  <property name="Status" type="s" access="read"/>
  <property name="IconThemePath" type="as" access="read"/>
  <method name="GetLayout">
   <arg name="parentId" type="i" direction="in"/><arg name="recursionDepth" type="i" direction="in"/>
   <arg name="propertyNames" type="as" direction="in"/>
   <arg name="revision" type="u" direction="out"/><arg name="layout" type="(ia{sv}av)" direction="out"/>
  </method>
  <method name="GetGroupProperties">
   <arg name="ids" type="ai" direction="in"/><arg name="propertyNames" type="as" direction="in"/>
   <arg name="properties" type="a(ia{sv})" direction="out"/>
  </method>
  <method name="GetProperty">
   <arg name="id" type="i" direction="in"/><arg name="name" type="s" direction="in"/>
   <arg name="value" type="v" direction="out"/>
  </method>
  <method name="Event">
   <arg name="id" type="i" direction="in"/><arg name="eventId" type="s" direction="in"/>
   <arg name="data" type="v" direction="in"/><arg name="timestamp" type="u" direction="in"/>
  </method>
  <method name="EventGroup">
   <arg name="events" type="a(isvu)" direction="in"/><arg name="idErrors" type="ai" direction="out"/>
  </method>
  <method name="AboutToShow">
   <arg name="id" type="i" direction="in"/><arg name="needUpdate" type="b" direction="out"/>
  </method>
  <method name="AboutToShowGroup">
   <arg name="ids" type="ai" direction="in"/>
   <arg name="updatesNeeded" type="ai" direction="out"/><arg name="idErrors" type="ai" direction="out"/>
  </method>
  <signal name="ItemsPropertiesUpdated">
   <arg name="updatedProps" type="a(ia{sv})"/><arg name="removedProps" type="a(ias)"/>
  </signal>
  <signal name="LayoutUpdated"><arg name="revision" type="u"/><arg name="parent" type="i"/></signal>
 </interface>
</node>"""


def _idle_override() -> int | None:
    raw = os.environ.get("KINDLE_IDLE_STOP_MINUTES", "")
    return int(raw) if re.fullmatch(r"[0-9]{1,6}", raw) else None


def _memory_kib() -> tuple[int, int]:
    """Total and available memory reported by Linux, in KiB."""
    with open("/proc/meminfo", encoding="ascii") as f:
        kb = {key: int(value.split()[0]) for key, value in (line.split(":", 1) for line in f)
              if key in ("MemAvailable", "MemTotal")}
    return kb["MemTotal"], kb["MemAvailable"]


def _can_keep_ready() -> bool:
    """A paused emulator retains roughly 2–3 GiB. Decide again on each close."""
    try:
        total, available = _memory_kib()
    except (OSError, KeyError, ValueError, IndexError):
        return False
    gib = 1024 * 1024
    return total > 8 * gib and available >= 2 * gib


def _memory_pressure() -> bool:
    """Only checked while paused. Linux PSI 'some' counts time tasks stalled reclaiming RAM."""
    try:
        total, available = _memory_kib()
        if available < 512 * 1024:
            return True
        if available >= min(total // 10, 2 * 1024 * 1024):
            return False
        with open("/proc/pressure/memory") as f:
            match = re.search(r"^some avg10=([\d.]+)", f.read(), re.MULTILINE)
        return bool(match and float(match[1]) >= 5)
    except (OSError, KeyError, ValueError, IndexError):
        return False  # timed shutdown still works without /proc or PSI


def _menu_props(item_id: int, names: list[str] | tuple = ()) -> dict:
    """A tray menu item's dbusmenu properties (all of them, or just `names`), as GVariants."""
    from gi.repository import GLib

    items = {0: {"children-display": "submenu"}, **dict(TRAY_MENU)}
    return {
        k: GLib.Variant("b" if isinstance(v, bool) else "s", v)
        for k, v in items.get(item_id, {}).items()
        if not names or k in names
    }


def _menu_node(item_id: int, depth: int, names: list[str] | tuple = ()) -> tuple:
    """dbusmenu's (ia{sv}av) layout of `item_id` and, `depth` levels down (-1: all), its children."""
    from gi.repository import GLib

    children = []
    if item_id == 0 and depth != 0:
        children = [GLib.Variant("(ia{sv}av)", _menu_node(i, depth - 1, names)) for i, _ in TRAY_MENU]
    return (item_id, _menu_props(item_id, names), children)


def _rgba_to_argb(width: int, height: int, rowstride: int, rgba: bytes) -> bytes:
    """RGBA rows (GdkPixbuf's layout) as the ARGB32, network byte order a tray icon pixmap is."""
    packed = b"".join(rgba[y * rowstride : y * rowstride + width * 4] for y in range(height))
    argb = bytearray(len(packed))
    argb[0::4], argb[1::4], argb[2::4], argb[3::4] = packed[3::4], packed[0::4], packed[1::4], packed[2::4]
    return bytes(argb)


TRAY_ICON = f"{APP_ID}-symbolic"


def _tray_icon_theme_path() -> str:
    """Where a tray outside the sandbox finds TRAY_ICON when it doesn't search Flatpak's exported
    icons: the directory holding TRAY_ICON.svg directly.

    Points to .../share/icons/hicolor/symbolic/apps rather than .../share/icons: Ubuntu's
    ubuntu-appindicators builds an isolated St.IconTheme rooted solely at IconThemePath, and
    without a hicolor/index.theme inside it, St.IconTheme only finds unthemed icons sitting
    directly inside IconThemePath (otherwise it fails lookup and renders '...' without falling
    back to the system theme or IconPixmap). Placing the SVG directly at IconThemePath works on
    Ubuntu AppIndicators, Mint Cinnamon xapp-sn-watcher, KDE Plasma, and Omarchy alike."""
    if not os.path.isfile(f"/app/share/icons/hicolor/symbolic/apps/{TRAY_ICON}.svg"):
        return ""
    try:
        with open("/.flatpak-info", encoding="utf-8") as f:
            for line in f:
                if line.startswith("app-path="):
                    return os.path.join(
                        line.split("=", 1)[1].strip(), "share", "icons", "hicolor", "symbolic", "apps"
                    )
    except OSError:
        pass
    return ""


def _icon_pixmaps() -> list[tuple[int, int, bytes]]:
    """The full-color app icon at tray sizes, for a tray that finds no icon by name (most find
    TRAY_ICON, the glyph they tint to their panel's color) and for tooltips."""
    for path in (
        f"/app/share/icons/hicolor/scalable/apps/{APP_ID}.svg",
        os.path.join(SHARE_DIR, "packaging", "tuxleaf.svg"),
    ):
        if os.path.isfile(path):
            break
    else:
        return []
    try:
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        out = []
        for size in (22, 32, 48, 64):
            pb = GdkPixbuf.Pixbuf.new_from_file_at_size(path, size, size)
            if not pb.get_has_alpha():
                pb = pb.add_alpha(False, 0, 0, 0)
            w, h = pb.get_width(), pb.get_height()
            out.append((w, h, _rgba_to_argb(w, h, pb.get_rowstride(), pb.get_pixels())))
        return out
    except Exception:
        return []


class _Tray:
    def __init__(self, on_open, on_quit, on_change, on_preferences) -> None:
        self._on_open = on_open
        self._on_preferences = on_preferences
        self._on_quit = on_quit
        self._on_change = on_change  # the icon appeared in or left the tray
        self._conn = None  # the icon's own connection
        self._reg_ids: list[int] = []
        self._watcher = False  # a tray is running
        self._wanted = False
        self._shown = False
        self._tooltip = ""
        self._pixmaps: list[tuple[int, int, bytes]] | None = None
        self._theme_path = _tray_icon_theme_path()
        # The glyph by name only when it's there to be found: a tray that recolors -symbolic icons
        # (Omarchy's paints its color through the icon's alpha) would otherwise fall back to the
        # full-color pixmap, fully opaque, and paint a solid square. Then the app's own icon, as is.
        self._icon_name = TRAY_ICON if self._theme_path else APP_ID
        self._info = None

    @property
    def shown(self) -> bool:
        """Kindle's icon is in a tray right now."""
        return self._shown

    def start(self) -> None:
        from gi.repository import Gio

        Gio.bus_watch_name(
            Gio.BusType.SESSION,
            SNI_WATCHER,
            Gio.BusNameWatcherFlags.NONE,
            lambda *_a: self._set_watcher(True),
            lambda *_a: self._set_watcher(False),
        )

    def show(self, tooltip: str) -> None:
        self._wanted = True
        self.set_tooltip(tooltip)
        if self._watcher and self._conn is None:
            self._register()

    def hide(self) -> None:
        self._wanted = False
        self._drop()

    def set_tooltip(self, text: str) -> None:
        if text == self._tooltip:
            return
        self._tooltip = text
        if self._conn is not None:
            try:
                self._conn.emit_signal(None, SNI_PATH, SNI_IFACE, "NewToolTip", None)
            except Exception:
                pass

    def _set_watcher(self, present: bool) -> None:
        self._watcher = present
        self._drop()  # a new tray needs a new registration; a gone one has no icon
        if present and self._wanted:
            self._register()

    def _register(self) -> None:
        from gi.repository import Gio, GLib

        try:
            if self._info is None:
                self._info = Gio.DBusNodeInfo.new_for_xml(SNI_XML)
            if self._pixmaps is None:
                self._pixmaps = _icon_pixmaps()
            addr = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION, None)
            conn = Gio.DBusConnection.new_for_address_sync(
                addr,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                None,
                None,
            )
            # register_object_with_closures2 (GLib 2.84+) replaces PyGObject's deprecated register_object.
            register = getattr(conn, "register_object_with_closures2", None) or conn.register_object
            for path, iface in ((SNI_PATH, SNI_IFACE), (MENU_PATH, MENU_IFACE)):
                self._reg_ids.append(
                    register(path, self._info.lookup_interface(iface), self._on_call, self._on_get, None)
                )
        except Exception:
            self._reg_ids = []
            return
        self._conn = conn

        def _done(c, res) -> None:
            try:
                c.call_finish(res)
            except Exception:
                if self._conn is c:
                    self._drop()
                return
            if self._conn is c:
                self._shown = True
                self._on_change()

        conn.call(
            SNI_WATCHER,
            "/StatusNotifierWatcher",
            SNI_WATCHER,
            "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (conn.get_unique_name(),)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
            _done,
        )

    def _drop(self) -> None:
        conn, self._conn = self._conn, None
        was_shown, self._shown = self._shown, False
        if conn is not None:
            for reg_id in self._reg_ids:
                conn.unregister_object(reg_id)
            try:
                conn.close_sync(None)
            except Exception:
                pass
        self._reg_ids = []
        if was_shown:
            self._on_change()

    def _on_get(self, _conn, _sender, _path, iface, prop):
        from gi.repository import GLib

        if iface == MENU_IFACE:
            return {
                "Version": GLib.Variant("u", 3),
                "TextDirection": GLib.Variant("s", "ltr"),
                "Status": GLib.Variant("s", "normal"),
                "IconThemePath": GLib.Variant("as", []),
            }.get(prop)
        pixmaps = self._pixmaps or []
        values = {
            "Category": ("s", "ApplicationStatus"),
            "Id": ("s", APP_ID),
            "Title": ("s", APP_NAME),
            "Status": ("s", "Active"),
            "WindowId": ("i", 0),
            "IconName": ("s", self._icon_name),
            "IconPixmap": ("a(iiay)", pixmaps),
            "OverlayIconName": ("s", ""),
            "AttentionIconName": ("s", ""),
            "AttentionMovieName": ("s", ""),
            "ToolTip": ("(sa(iiay)ss)", ("", pixmaps, APP_NAME, self._tooltip)),
            "ItemIsMenu": ("b", False),
            "Menu": ("o", MENU_PATH),
            "IconThemePath": ("s", self._theme_path),
        }
        if prop not in values:
            return None
        sig, value = values[prop]
        return GLib.Variant(sig, value)

    def _clicked(self, item_id: int) -> None:
        from gi.repository import GLib

        if item_id == TRAY_OPEN:
            GLib.idle_add(lambda: self._on_open() and False)
        elif item_id == TRAY_PREFERENCES:
            GLib.idle_add(lambda: self._on_preferences() and False)
        elif item_id == TRAY_QUIT:
            GLib.idle_add(lambda: self._on_quit() and False)

    def _on_call(self, _conn, _sender, _path, iface, method, params, invocation) -> None:
        from gi.repository import GLib

        args = params.unpack()
        if iface == SNI_IFACE:
            if method in ("Activate", "SecondaryActivate"):
                self._clicked(TRAY_OPEN)
            invocation.return_value(None)
            return
        if method == "GetLayout":
            parent, depth, names = args
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (1, _menu_node(parent, depth, names))))
        elif method == "GetGroupProperties":
            ids, names = args
            ids = ids or [0] + [i for i, _ in TRAY_MENU]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", ([(i, _menu_props(i, names)) for i in ids],)))
        elif method == "GetProperty":
            item_id, name = args
            value = _menu_props(item_id, [name]).get(name)
            if value is None:
                invocation.return_dbus_error("com.canonical.dbusmenu.Error", f"no property {name}")
            else:
                invocation.return_value(GLib.Variant("(v)", (value,)))
        elif method == "Event":
            if args[1] == "clicked":
                self._clicked(args[0])
            invocation.return_value(None)
        elif method == "EventGroup":
            for item_id, event_id, _data, _ts in args[0]:
                if event_id == "clicked":
                    self._clicked(item_id)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (False,)))
        elif method == "AboutToShowGroup":
            invocation.return_value(GLib.Variant("(aiai)", ([], [])))
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)


def _build_preferences_window(controller: "KindleFlatpakApp"):
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, GLib, Gtk

    Adw.init()
    Gtk.Window.set_default_icon_name(APP_ID)
    win = Adw.Window(title=f"{APP_NAME} · Preferences", default_width=540, default_height=640)
    view = Adw.ToolbarView()
    view.add_top_bar(Adw.HeaderBar())
    overlay = Adw.ToastOverlay()
    page = Adw.PreferencesPage()
    overlay.set_child(page)
    view.set_content(overlay)
    win.set_content(view)

    def message(text):
        overlay.add_toast(Adw.Toast(title=text))

    def group(title, description=""):
        section = Adw.PreferencesGroup(title=title, description=description)
        page.add(section)
        return section

    def choice(section, key, title, subtitles, override=""):
        options = CHOICES[key]
        values = list(options)
        if key == "scale":
            values.sort(key=int)
        row = Adw.ComboRow(title=title, model=Gtk.StringList.new([options[k] for k in values]))
        current = controller.preferences[key]
        row.set_selected(values.index(current))
        row.set_sensitive(not override)
        row.set_subtitle(override or subtitles.get(current, ""))

        def changed(_row, _prop):
            value = values[row.get_selected()]
            if value == controller.preferences[key]:
                return
            try:
                controller.set_preference(key, value)
            except OSError:
                row.set_selected(values.index(controller.preferences[key]))
                message("Couldn’t save preferences. Check available disk space and permissions.")
                return
            row.set_subtitle(subtitles.get(value, ""))

        row.connect("notify::selected", changed)
        section.add(row)

    def overridden(name):
        return f"Controlled by {name}." if os.environ.get(name) else ""

    reading = group("Reading", "Reopen the reader to apply changes to appearance and size.")
    choice(reading, "startup", "Start in", {
        "library": "Your books.",
        "continue": "The book you were reading (experimental).",
        "home": "Kindle’s Home tab.",
    }, overridden("KINDLE_STARTUP"))
    choice(reading, "theme", "Appearance", {
        "system": "Light or dark, following your desktop.",
    }, overridden("KINDLE_THEME"))
    scale_override = overridden("KINDLE_DENSITY") or overridden("KINDLE_UI_SCALE")
    if _read_state().get("density"):
        scale_override = "Fixed density is set. Run --density reset to use automatic scaling."
    choice(reading, "scale", "Size of text and buttons", {
        "100": "The same size as your other apps.",
    }, scale_override)

    minutes = _idle_override()
    override = "" if minutes is None else "Controlled by KINDLE_IDLE_STOP_MINUTES."
    choice(reading, "memory", "After closing", MEMORY_DETAILS, override)

    performance = group("Performance", "Graphics changes take effect after you quit Kindle "
                        "(Ctrl+Q) and open it again.")
    problem = _graphics_problem(controller.preferences["graphics"])
    if problem:
        warning = Adw.ActionRow(title="Kindle can’t use your graphics card", subtitle=problem)
        warning.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic"))
        copy_button = Gtk.Button(label="Copy command", valign=Gtk.Align.CENTER)

        def copy_command(_button):
            win.get_clipboard().set("flatpak update")
            message("Copied “flatpak update”")

        copy_button.connect("clicked", copy_command)
        warning.add_suffix(copy_button)
        performance.add(warning)
    choice(performance, "graphics", "Draw Kindle with", {
        "auto": "Fastest. Falls back to the processor.",
        "software": "Slower. For a black or flickering window.",
    }, overridden("KINDLE_EMULATOR_GPU"))
    choice(performance, "fps", "Scrolling and page turns", {
        "60": "Smoothest.",
        "30": "Uses less processor time and battery.",
    }, overridden("KINDLE_MAX_FPS"))

    try:
        with open(os.path.join(SHARE_DIR, "VERSION"), encoding="utf-8") as version_file:
            version = version_file.read().strip()
    except OSError:
        version = "development"
    support = group("Help", f"{APP_NAME} {version}\n{ATTRIBUTION}")
    shortcuts = Adw.ExpanderRow(title="Keyboard shortcuts")
    for title, keys in (
        ("Search", "Ctrl+F"), ("Next page", "Page Down or Space"),
        ("Previous page", "Page Up or Shift+Space"), ("Dismiss menu", "Esc"),
        ("Fullscreen", "F11"), ("Copy / Paste", "Ctrl+C / Ctrl+V"),
        ("Preferences", "Ctrl+,"), ("Quit Kindle", "Ctrl+Q"),
    ):
        row = Adw.ActionRow(title=title)
        row.add_suffix(Gtk.Label(label=keys))
        shortcuts.add_row(row)
    support.add(shortcuts)
    diagnostics = Adw.ActionRow(title="Copy diagnostics", activatable=True,
                                subtitle="Includes system details and recent logs. Review before sharing.")
    diagnostics.add_suffix(Gtk.Image(icon_name="edit-copy-symbolic"))
    support.add(diagnostics)

    def copy_diagnostics(_row):
        diagnostics.set_sensitive(False)

        def done(report):
            if not win.get_visible():
                return False
            diagnostics.set_sensitive(True)
            if report:
                win.get_clipboard().set(report)
                message("Diagnostics copied")
            else:
                message("Couldn’t collect diagnostics")
            return False

        def collect():
            try:
                report = subprocess.check_output([KINDLE_BIN, "--diagnostics"],
                                                 env=controller._kindle_env(), text=True, timeout=30)
            except (OSError, subprocess.SubprocessError, UnicodeError):
                report = ""
            GLib.idle_add(done, report)

        threading.Thread(target=collect, daemon=True).start()

    diagnostics.connect("activated", copy_diagnostics)
    return win


def _build_bridge_window(on_close, on_preferences=None):
    """The card shown while Kindle starts (about 20 s on a cold start) or closes only to reopen
    (signed in, or the link to Android dropped): a spinner, a title and a line, and below them
    the way to Preferences, since this is the one screen everyone waits on. Returns
    (window, set_text)."""
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gtk

    Adw.init()  # also after GTK alone was initialized (screen measuring): light/dark, styles
    Gtk.Window.set_default_icon_name(APP_ID)

    win = Adw.Window(title=APP_NAME)
    win.set_default_size(420, 260)
    toolbar_view = Adw.ToolbarView()
    toolbar_view.add_top_bar(Adw.HeaderBar())

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.set_valign(Gtk.Align.CENTER)
    box.set_halign(Gtk.Align.CENTER)
    box.set_margin_start(24)
    box.set_margin_end(24)
    box.set_margin_bottom(24)
    spinner = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner(spinning=True)
    spinner.set_size_request(40, 40)
    box.append(spinner)
    title_lbl = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
    title_lbl.add_css_class("title-2")
    box.append(title_lbl)
    body_lbl = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER)
    body_lbl.add_css_class("dim-label")
    box.append(body_lbl)
    if on_preferences is not None:
        prefs_btn = Gtk.Button(label="Preferences", halign=Gtk.Align.CENTER, margin_top=12)
        prefs_btn.add_css_class("pill")
        prefs_btn.connect("clicked", lambda _b: on_preferences())
        box.append(prefs_btn)
        tip_lbl = Gtk.Label(label="Anytime: Ctrl + , (comma) in Kindle’s window.", wrap=True,
                            justify=Gtk.Justification.CENTER)
        tip_lbl.add_css_class("dim-label")
        tip_lbl.add_css_class("caption")
        box.append(tip_lbl)
    toolbar_view.set_content(box)
    win.set_content(toolbar_view)

    def set_text(title: str, body: str) -> None:
        title_lbl.set_text(title)
        body_lbl.set_text(body)
        body_lbl.set_visible(bool(body))

    win.connect("close-request", lambda _w: on_close() or False)
    return win, set_text


class KindleFlatpakApp:
    def __init__(self) -> None:
        from gi.repository import Gio, GLib

        GLib.set_prgname(APP_ID)
        GLib.set_application_name(APP_NAME)
        flags = Gio.ApplicationFlags.HANDLES_COMMAND_LINE
        self.app = Gio.Application(application_id=APP_ID, flags=flags)
        self.app.connect("startup", self._on_startup)
        self.app.connect("activate", self._on_activate)
        self.app.connect("command-line", self._on_command_line)

        self._stop_clients = []
        self._quit_after_stop = False
        self._force_exit = False
        self._bg_held = False
        self._setup_held = False
        self._measuring_scale = False
        self._window_hint: str | None = None
        self._bridge_win = None  # the card while Kindle's window reopens (see _watch_bridge)
        self._bridge_set_text = None
        self._bridge_text = ""
        self._bridge_dismissed = ""  # a card you closed yourself stays closed
        self._bridge_tick = 0
        self._kindle_proc: subprocess.Popen | None = None
        self._setup_win = None
        self._stopping = False
        self._reopen_after_stop: bool | None = None
        self._ctrl_sock: socket.socket | None = None
        self._ctrl_sock_path = ""
        self._tray: _Tray | None = None
        self.preferences = _load_preferences()
        self._preferences_win = None
        self._paused = False
        self._idle_stop_id = 0
        self._pressure_id = 0
        # Set on the main thread (GTK isn't thread-safe), read by the CLI threads.
        self._display_env: dict[str, str] = {}

    def _kindle_env(self) -> dict[str, str]:
        """Environment for `kindle`: the detected display settings, unless the user set them."""
        return {**self._display_env, **_preference_env(self.preferences), **os.environ}

    def set_preference(self, key: str, value: str) -> None:
        updated = {**self.preferences, key: value}
        _save_preferences(updated)
        self.preferences = updated
        if key == "memory" and self._paused:
            self._cancel_idle_stop()
            self._on_window_closed()

    def open_preferences(self) -> None:
        if self._preferences_win is None:
            self._preferences_win = _build_preferences_window(self)
            self.app.hold()

            def closed(_win):
                self._preferences_win = None
                self.app.release()
                return False

            self._preferences_win.connect("close-request", closed)
        self._preferences_win.present()

    def _start_control_socket(self) -> None:
        path = _control_sock_path()
        try:
            os.unlink(path)
        except OSError:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(path)
            os.chmod(path, 0o600)
            sock.listen(8)
        except OSError:
            sock.close()
            return
        self._ctrl_sock = sock
        self._ctrl_sock_path = path

        def _accept_loop() -> None:
            while True:
                try:
                    conn, _ = sock.accept()
                except OSError:
                    break
                threading.Thread(target=self._handle_control_client, args=(conn,), daemon=True).start()

        threading.Thread(target=_accept_loop, daemon=True).start()

    def _close_control_socket(self) -> None:
        sock = self._ctrl_sock
        self._ctrl_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._ctrl_sock_path:
            try:
                os.unlink(self._ctrl_sock_path)
            except OSError:
                pass
            self._ctrl_sock_path = ""

    def _stream_subprocess_to_conn(self, conn: socket.socket, cmd: list[str]) -> int:
        proc = subprocess.Popen(
            cmd,
            env=self._kindle_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        send_lock = threading.Lock()

        def _pump(stream, kind: str) -> None:
            assert stream is not None
            while True:
                data = stream.read(4096)
                if not data:
                    break
                with send_lock:
                    _send_sock_msg(conn, {"t": kind, "d": data.decode("utf-8", "replace")})

        t_out = threading.Thread(target=_pump, args=(proc.stdout, "out"), daemon=True)
        t_err = threading.Thread(target=_pump, args=(proc.stderr, "err"), daemon=True)
        t_out.start()
        t_err.start()
        rc = proc.wait()
        t_out.join()
        t_err.join()
        return rc

    def _handle_control_client(self, conn: socket.socket) -> None:
        from gi.repository import GLib

        try:
            with conn.makefile("r", encoding="utf-8", errors="replace") as reader:
                first_line = reader.readline()
            if not first_line:
                return
            req = json.loads(first_line)
            args = list(req.get("args") or [])
            scale = req.get("scale") or ""
            if scale and not os.environ.get("KINDLE_DISPLAY_SCALE"):
                os.environ["KINDLE_DISPLAY_SCALE"] = scale

            if not args:
                GLib.idle_add(self.launch_kindle, False)
                _send_sock_msg(conn, {"t": "exit", "code": 0})
                return

            first = args[0]
            if first == "--preferences":
                GLib.idle_add(self.open_preferences)
                _send_sock_msg(conn, {"t": "exit", "code": 0})
                return

            if first == "--sign-in":
                GLib.idle_add(self.launch_kindle, True)
                _send_sock_msg(conn, {"t": "exit", "code": 0})
                return

            if first == "--stop":
                # Serialize requests with tray, desktop and automatic stops. This
                # thread closes its end below; the main loop owns the duplicate.
                GLib.idle_add(self._stop_async, conn.dup())
                return

            if first in SYNC_CLI_FLAGS or first in STATELESS_FLAGS:
                rc = self._stream_subprocess_to_conn(conn, [KINDLE_BIN, *args])
                _send_sock_msg(conn, {"t": "exit", "code": rc})
                return

            _send_sock_msg(conn, {"t": "err", "d": f"Error: unknown option: {first} (try --help)\n"})
            _send_sock_msg(conn, {"t": "exit", "code": 1})
        except Exception as exc:
            _send_sock_msg(conn, {"t": "err", "d": f"Error: {exc}\n"})
            _send_sock_msg(conn, {"t": "exit", "code": 1})
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _on_startup(self, app) -> None:
        from gi.repository import Gio, GLib

        self._display_env = _detect_display_env()
        self._start_control_socket()
        app.connect("shutdown", lambda _a: self._close_control_socket())

        try:
            from gi.repository import GLibUnix

            GLibUnix.signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, self._on_signal)
            GLibUnix.signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, self._on_signal)
        except Exception:
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGTERM, self._on_signal)
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, signal.SIGINT, self._on_signal)

        for name, cb in (
            ("preferences", lambda _a, _p: self.open_preferences()),
            ("sign-in", lambda _a, _p: self.launch_kindle(sign_in=True)),
            ("stop", lambda _a, _p: self._stop_async(cmdline=None)),
            # GNOME's Background Apps close button asks for "quit", and kills the whole sandbox
            # (Android with it, mid-write) when an app has none.
            ("quit", lambda _a, _p: self.quit_clean()),
        ):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            app.add_action(act)

        try:
            self._tray = _Tray(
                on_open=lambda: self.launch_kindle(sign_in=False),
                on_preferences=self.open_preferences,
                on_quit=self.quit_clean,
                on_change=self._on_tray_change,
            )
            self._tray.start()
        except Exception:
            self._tray = None

    def _on_activate(self, _app) -> None:
        self.launch_kindle(sign_in=False)

    def _hold_background(self) -> None:
        if not self._bg_held:
            self.app.hold()
            self._bg_held = True
            _portal_request_background(
                "Keep Android paused in the background so Kindle reopens in about a second."
            )
        if self._tray is not None:
            self._tray.show("Kindle is open")

    def _release_background(self) -> None:
        self._cancel_idle_stop()
        if self._bg_held:
            self._bg_held = False
            self.app.release()
        if self._tray is not None:
            self._tray.hide()

    def _window_open(self) -> bool:
        return self._kindle_proc is not None and self._kindle_proc.poll() is None

    def _on_window_closed(self) -> None:
        """Only arm timers after the reader process exited and Android is still alive."""
        if self._bg_held and not self._stopping and self._setup_win is None and not self._window_open():
            self._paused = True
            self._schedule_idle_stop()

    def _show_notice(self) -> None:
        """Warn once per affected NVIDIA driver version. Ordinary closes are silent."""
        notices = _load_notices()
        problem = _graphics_problem(self.preferences["graphics"])
        version = _nvidia_gl_missing() if problem else ""
        if problem and notices.get("nvidia_gl") != version:
            notices["nvidia_gl"] = version
            title, body = "Kindle could be faster", problem
        else:
            return
        try:
            from gi.repository import Gio

            notification = Gio.Notification.new(title)
            notification.set_body(body)
            notification.set_default_action("app.preferences")
            notification.add_button("Preferences", "app.preferences")
            self.app.send_notification("kfl-notice", notification)
        except Exception:
            return  # not marked as shown: tried again after the next close
        _save_notices(notices)

    def _on_tray_change(self) -> None:
        """The icon appeared in a tray, or its tray went away (a bar restarted, say)."""
        if self._paused:
            self._schedule_idle_stop()

    def _schedule_idle_stop(self) -> None:
        from gi.repository import GLib

        mode = self.preferences["memory"]
        minutes = _idle_override()
        if minutes is None and (mode == "lightweight" or (mode == "auto" and not _can_keep_ready())):
            self._idle_stop()
            return
        if minutes is None:
            minutes = 0 if mode == "instant" else IDLE_STOP_MINUTES
            if minutes and not self._pressure_id:
                self._pressure_id = GLib.timeout_add_seconds(15, self._check_pressure)
        if minutes and not self._idle_stop_id:
            self._idle_stop_id = GLib.timeout_add_seconds(minutes * 60, self._idle_stop)
        msg = (f"Kindle stays ready to reopen for {minutes} min" if minutes else
               "Kindle stays ready to reopen")
        if self._tray is not None and self._tray.shown:
            self._tray.set_tooltip(msg + ". Quit Kindle to free memory now.")
        _portal_set_status(msg)

    def _check_pressure(self) -> bool:
        if self._paused and not _memory_pressure():
            return True
        self._pressure_id = 0
        if self._paused:
            self._stop_idle_android()
        return False

    def _cancel_idle_stop(self) -> None:
        from gi.repository import GLib

        self._paused = False
        if self._idle_stop_id:
            GLib.source_remove(self._idle_stop_id)
            self._idle_stop_id = 0
        if self._pressure_id:
            GLib.source_remove(self._pressure_id)
            self._pressure_id = 0

    def _idle_stop(self) -> bool:
        self._idle_stop_id = 0
        self._stop_idle_android()
        return False

    def _stop_idle_android(self) -> None:
        if self._paused and self._bg_held and not self._stopping and not self._window_open():
            self._stop_async(cmdline=None)

    def quit_clean(self, force_exit: bool = False) -> None:
        """Shut Android down cleanly and exit: the tray's Quit, GNOME's Background Apps, SIGTERM."""
        self._quit_after_stop = True
        self._force_exit |= force_exit
        self._reopen_after_stop = None
        if self._tray is not None:
            self._tray.hide()
        self._stop_async(cmdline=None)

    def _on_signal(self) -> bool:
        self.quit_clean(force_exit=True)
        return False

    def note_setup_window(self, win) -> None:
        """Remember what the setup window, about to close, says about where Kindle opens next.

        Its size, when it isn't the size it asked for (a tiling desktop placed it, or you resized
        it): Kindle's first window opens in the same place, so the sign-in screen is made that
        size and fills it (KINDLE_WINDOW_HINT, see sign_in_size in lib.sh). And its real scale,
        so Kindle needn't measure it with a window of its own (see _measure_scale_async).
        """
        try:
            w, h = win.get_width(), win.get_height()
            # GTK can update the default size after a compositor resize.
            if w > 0 and h > 0 and (w, h) != SETUP_SIZE:
                self._window_hint = f"{w}x{h}"
            _env, layout = _display_env_and_layout()
            surface = win.get_surface()
            scale = surface.get_scale() if surface is not None else 0
            if layout is not None and scale and scale > 0:
                _save_measured_scale(layout, scale)
        except Exception:
            pass

    def launch_kindle(self, sign_in: bool = False, setup_win=None) -> None:
        """Open Kindle's window. setup_win: the setup window that has just finished, which stays
        up until Kindle's window is about to appear and then closes (_close_when_window_starts)."""
        from gi.repository import GLib

        def _drop_setup_win() -> None:
            if setup_win is not None and self._setup_win is setup_win:
                setup_win.close()

        if self._stopping:
            _drop_setup_win()
            # Reopened right after Quit while Android is still powering off (~10 s): don't drop
            # the launch; reopen as soon as the clean shutdown finishes.
            self._reopen_after_stop = bool(self._reopen_after_stop or sign_in)
            return
        if self._setup_win is not None and self._setup_win is not setup_win:
            self._setup_win.present()
            return
        if needs_setup():
            _drop_setup_win()
            print("Tuxleaf is a source snapshot. Runtime setup is not included.", file=sys.stderr)
            return
        if self._window_open():
            _drop_setup_win()
            return

        self._cancel_idle_stop()
        self._hold_background()
        # Again each time: the desktop's scale can change.
        self._display_env, to_measure = _display_env_and_layout()
        if to_measure is not None and not self._measuring_scale:
            self._measuring_scale = True

            def _measured(scale: float | None) -> None:
                if scale is not None:
                    _save_measured_scale(to_measure, scale)
                self._measuring_scale = False
                self.launch_kindle(sign_in=sign_in, setup_win=setup_win)

            _measure_scale_async(_measured)
            return
        if self._measuring_scale:
            _drop_setup_win()
            return
        env = self._kindle_env()
        env["KFL_BRIDGE"] = "1"  # `kindle` asks for the card instead of notifying (see _watch_bridge)
        if setup_win is not None:
            env["KFL_SETUP_HANDOFF"] = "1"
            env["KFL_TILE_TOKEN"] = uuid.uuid4().hex
        if self._window_hint:
            env.setdefault("KINDLE_WINDOW_HINT", self._window_hint)
            self._window_hint = None

        cmd = [KINDLE_BIN] + (["--sign-in"] if sign_in else [])
        _portal_set_status("Kindle is open")
        if self._tray is not None:
            self._tray.set_tooltip("Kindle is open")

        try:
            proc = subprocess.Popen(cmd, env=env)
        except OSError:
            self._release_background()
            raise
        self._kindle_proc = proc

        def _runner() -> None:
            proc.wait()
            alive = android_is_alive()

            def _after() -> bool:
                if self._kindle_proc is not proc:
                    return False  # already reopened during --status
                self._kindle_proc = None
                if self._stopping or self._measuring_scale:
                    return False
                if alive:
                    self._on_window_closed()
                else:
                    self._release_background()
                self._show_notice()
                return False

            GLib.idle_add(_after)

        threading.Thread(target=_runner, daemon=True).start()
        self._watch_bridge()
        if setup_win is not None:
            self._close_when_window_starts(setup_win, proc, env["KFL_TILE_TOKEN"])

    def _watch_bridge(self) -> None:
        """While `kindle` runs: when Kindle's window closes only to reopen, `kindle` writes
        STATE_DIR/bridge (a title, then a line) and removes it as the next window starts. Show a
        card meanwhile, so the window never just vanishes, as if Kindle had crashed."""
        from gi.repository import GLib

        if self._bridge_tick:
            return
        path = os.path.join(_state_dir(), "bridge")
        started = time.monotonic()

        def _tick() -> bool:
            running = self._window_open()
            text = None
            if running:
                try:
                    with open(path, encoding="utf-8") as f:
                        text = f.read().strip()
                except OSError:
                    pass
            if text and not self._bridge_dismissed:
                self._show_bridge(text)
            else:
                self._hide_bridge()
                if not text:
                    self._bridge_dismissed = ""
            if not running and time.monotonic() - started > 3:
                self._bridge_tick = 0
                return False
            return True

        self._bridge_tick = GLib.timeout_add(120, _tick)

    def _show_bridge(self, text: str) -> None:
        if self._bridge_win is None:

            def _closed() -> None:  # you closed the card: Kindle's next window still comes
                self._bridge_dismissed = self._bridge_text
                self._bridge_win = None

            self._bridge_win, self._bridge_set_text = _build_bridge_window(_closed, self.open_preferences)
            self._bridge_text = ""
            self._bridge_win.present()
        if text != self._bridge_text:
            title, _, body = text.partition("\n")
            self._bridge_set_text(title.strip(), body.strip())
            self._bridge_text = text

    def _hide_bridge(self) -> None:
        win, self._bridge_win = self._bridge_win, None
        self._bridge_text = ""
        if win is not None:
            win.destroy()

    def _close_when_window_starts(self, setup_win, proc, token: str) -> None:
        """Release the setup tile before mapping the fixed-size sign-in window.

        A log write used to be treated as a signal that the new window was *about*
        to appear. With buffered output the windows could already share one tile.
        A per-launch marker gives the compositor time to process the unmap first.
        """
        from gi.repository import GLib

        ready = os.path.join(_state_dir(), f"setup-ready-{token}")
        started = time.monotonic()

        def _check() -> bool:
            if proc.poll() is None and not os.path.exists(ready) and time.monotonic() - started < 180:
                return True
            try:
                if self._setup_win is setup_win:
                    display = setup_win.get_display()
                    setup_win.close()
                    display.sync()
            finally:
                try:
                    os.unlink(ready)
                except FileNotFoundError:
                    pass
            return False

        GLib.timeout_add(80, _check)

    def _run_cli_passthrough(self, cmdline, args: list[str]) -> None:
        from gi.repository import GLib

        self.app.hold()
        env = self._kindle_env()

        def _worker() -> None:
            rc = 1
            out = ""
            err = ""
            try:
                res = subprocess.run(
                    [KINDLE_BIN, *args],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                rc = res.returncode
                out = res.stdout
                err = res.stderr
            except Exception as exc:
                err = f"Error: {exc}\n"

            def _done() -> bool:
                if out:
                    cmdline.print_literal(out)
                if err:
                    cmdline.printerr_literal(err)
                cmdline.set_exit_status(rc)
                self.app.release()
                return False

            GLib.idle_add(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _stop_async(self, cmdline) -> None:
        from gi.repository import GLib

        if cmdline is not None:
            self._stop_clients.append(cmdline)
        if self._stopping:
            return
        self._cancel_idle_stop()
        self._stopping = True
        self.app.hold()
        _portal_set_status("Freeing Kindle’s memory…")
        if self._tray is not None:
            self._tray.set_tooltip("Freeing Kindle’s memory…")
        proc, self._kindle_proc = self._kindle_proc, None

        def _worker() -> None:
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    pass
            rc = 0
            out = ""
            err = ""
            try:
                res = subprocess.run(
                    [KINDLE_BIN, "--stop"],
                    env=self._kindle_env(),
                    capture_output=True,
                    text=True,
                    timeout=50,
                )
                rc = res.returncode
                out = res.stdout
                err = res.stderr
            except Exception as exc:
                rc = 1
                err = f"Error: {exc}\n"

            def _done() -> bool:
                for client in self._stop_clients:
                    if isinstance(client, socket.socket):
                        if out:
                            _send_sock_msg(client, {"t": "out", "d": out})
                        if err:
                            _send_sock_msg(client, {"t": "err", "d": err})
                        _send_sock_msg(client, {"t": "exit", "code": rc})
                        client.close()
                    else:
                        if out:
                            client.print_literal(out)
                        if err:
                            client.printerr_literal(err)
                        client.set_exit_status(rc)
                self._stop_clients.clear()
                self._release_background()
                self.app.release()
                reopen = None if self._force_exit else self._reopen_after_stop
                quit_after = self._quit_after_stop
                self._quit_after_stop = False
                self._reopen_after_stop = None
                self._stopping = False
                if reopen is not None:
                    self.launch_kindle(sign_in=reopen)
                elif quit_after:
                    self.app.quit()
                return False

            GLib.idle_add(_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_command_line(self, _app, cmdline) -> int:
        args = cmdline.get_arguments()[1:]
        if not args:
            self.launch_kindle(sign_in=False)
            return 0

        first = args[0]
        if first == "--preferences":
            self.open_preferences()
            return 0

        if first == "--sign-in":
            self.launch_kindle(sign_in=True)
            return 0

        if first == "--stop":
            self._stop_async(cmdline)
            return 0

        if first in SYNC_CLI_FLAGS or first in STATELESS_FLAGS:
            self._run_cli_passthrough(cmdline, args)
            return 0

        cmdline.printerr_literal(f"Error: unknown option: {first} (try --help)\n")
        cmdline.set_exit_status(1)
        return 1

    def run(self, argv: list[str]) -> int:
        return self.app.run(argv)


def main() -> int:
    _ensure_flatpak_state_dir()
    args = sys.argv[1:]

    # Stateless flags: bypass IPC and D-Bus completely.
    if args and args[0] in STATELESS_FLAGS:
        os.execv(KINDLE_BIN, [KINDLE_BIN, *args])

    # If a primary instance is already running in this Flatpak's runtime dir, forward via our
    # private Unix control socket so stdout, stderr, and exit codes stream cleanly across sandboxes.
    if not (args and args[0] == "--gapplication-service"):
        fwd_rc = _try_forward_to_primary(args)
        if fwd_rc is not None:
            return fwd_rc

    # Headless environments (no session D-Bus): run kindle directly.
    if args and args[0] == "--preferences" and not (
        os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        and any(os.environ.get(name) for name in ("WAYLAND_DISPLAY", "DISPLAY", "BROADWAY_DISPLAY"))
    ):
        print("Open Preferences from a desktop session.", file=sys.stderr)
        return 1
    if not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        os.execv(KINDLE_BIN, [KINDLE_BIN, *args])

    return KindleFlatpakApp().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
