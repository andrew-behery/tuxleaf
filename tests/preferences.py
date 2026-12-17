"""Controller checks without a desktop, Android or a real memory pressure event."""

import importlib.util
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch, mock_open


path = Path(__file__).resolve().parents[1] / "packaging/flatpak/kfl-flatpak-app.py"
spec = importlib.util.spec_from_file_location("kindle_app", path)
kfl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kfl)


class Preferences(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.dict(os.environ, {"XDG_STATE_HOME": folder.name}, clear=True))
        self.enterContext(patch.object(kfl, "_portal_set_status"))
        self.glib = Mock()
        self.glib.timeout_add_seconds.side_effect = lambda seconds, callback: seconds
        self.enterContext(patch.dict(sys.modules, {"gi.repository": SimpleNamespace(GLib=self.glib)}))
        app = self.app = object.__new__(kfl.KindleFlatpakApp)
        app.preferences = kfl._load_preferences()
        app._display_env = {"KINDLE_DISPLAY_SCALE": "1.6"}
        app._idle_stop_id = app._pressure_id = 0
        app._paused = app._stopping = False
        app._bg_held = True
        app._kindle_proc = app._setup_win = app._tray = None
        app._stop_async = Mock()

    def test_defaults_and_saved_values(self):
        app = self.app
        self.assertEqual(app.preferences["startup"], "library")
        self.assertEqual(app.preferences["memory"], "auto")
        self.assertNotIn("KINDLE_EMULATOR_GPU", app._kindle_env())
        for key, value in (("theme", "dark"), ("startup", "continue"), ("graphics", "software"),
                           ("fps", "30"), ("scale", "125"), ("memory", "instant")):
            app.set_preference(key, value)
        self.assertEqual(kfl._load_preferences(), app.preferences)
        self.assertEqual(app._kindle_env(), {
            "KINDLE_THEME": "dark", "KINDLE_STARTUP": "continue", "KINDLE_UI_SCALE": "125",
            "KINDLE_MAX_FPS": "30", "KINDLE_EMULATOR_GPU": "swangle_indirect",
            "KINDLE_DISPLAY_SCALE": "1.6", "XDG_STATE_HOME": os.environ["XDG_STATE_HOME"],
        })
        os.environ["KINDLE_MAX_FPS"] = "45"
        self.assertEqual(app._kindle_env()["KINDLE_MAX_FPS"], "45")

    def test_invalid_settings(self):
        kfl._save_preferences({"memory": [], "graphics": "unknown", "startup": "home", "fps": 60})
        prefs = kfl._load_preferences()
        self.assertEqual(prefs, {**self.app.preferences, "startup": "home"})
        Path(kfl._state_dir(), "preferences.json").write_text("{")
        self.assertEqual(kfl._load_preferences(), self.app.preferences)
        with patch.object(kfl, "_save_preferences", side_effect=OSError), self.assertRaises(OSError):
            self.app.set_preference("memory", "instant")
        self.assertEqual(self.app.preferences["memory"], "auto")

    def test_smaller_or_busy_computers_stop_on_close(self):
        gib = 1024 * 1024
        for total, available in ((8, 4), (16, 1)):
            with patch.object(kfl, "_memory_kib", return_value=(total*gib, available*gib)):
                self.assertFalse(kfl._can_keep_ready())
        with patch.object(kfl, "_memory_kib", side_effect=OSError):
            self.app._on_window_closed()
        self.app._stop_async.assert_called_once()
        self.assertEqual((self.app._idle_stop_id, self.app._pressure_id), (0, 0))

    def test_old_default_is_automatic(self):
        kfl._save_preferences({"memory": "balanced"})
        self.assertEqual(kfl._load_preferences()["memory"], "auto")

    def test_setup_tile_released_before_acknowledging(self):
        app = self.app
        win = app._setup_win = Mock()
        win.get_width.return_value, win.get_height.return_value = 941, 508
        with patch.object(kfl, "_display_env_and_layout", return_value=({}, None)):
            app.note_setup_window(win)
        self.assertEqual(app._window_hint, "941x508")
        marker = Path(kfl._state_dir()) / "setup-ready-abc"
        marker.parent.mkdir(parents=True, exist_ok=True)
        child = Mock()
        child.poll.return_value = None
        app._close_when_window_starts(win, child, "abc")
        check = self.glib.timeout_add.call_args.args[1]
        self.assertTrue(check())
        win.close.assert_not_called()
        marker.touch()
        win.get_display().sync.side_effect = lambda: self.assertTrue(marker.exists())
        self.assertFalse(check())
        win.close.assert_called_once()
        win.get_display().sync.assert_called_once()
        self.assertFalse(marker.exists())

    @patch.object(kfl, "_memory_kib", return_value=(16 * 1024**2, 2 * 1024**2))
    def test_tray_does_not_reset_deadline(self, _mem):
        app = self.app
        app._on_window_closed()
        self.assertEqual((app._idle_stop_id, app._pressure_id), (900, 15))
        app._tray = Mock(shown=True)
        app._on_tray_change()
        app._tray = None
        app._on_tray_change()
        self.assertEqual(self.glib.timeout_add_seconds.call_count, 2)
        app._cancel_idle_stop()
        self.assertEqual(self.glib.source_remove.call_count, 2)
        app._idle_stop()
        app._stop_async.assert_not_called()

    @patch.object(kfl, "_can_keep_ready", return_value=True)
    def test_modes_while_paused(self, _can_keep):
        app = self.app
        app._on_window_closed()
        app.set_preference("memory", "instant")
        self.assertEqual((app._idle_stop_id, app._pressure_id), (0, 0))
        app._stop_async.assert_not_called()
        app.set_preference("memory", "lightweight")
        app._stop_async.assert_called_once()

    def test_override(self):
        app = self.app
        os.environ["KINDLE_IDLE_STOP_MINUTES"] = "4"
        app._on_window_closed()
        self.assertEqual((app._idle_stop_id, app._pressure_id), (240, 0))
        app._idle_stop()
        app._stop_async.assert_called_once()

    def test_pressure_and_missing_psi(self):
        def pressure(available, psi):
            mem = f"MemTotal: 16000000 kB\nMemAvailable: {available} kB\n"
            files = [mock_open(read_data=mem)(), mock_open(read_data=psi)() if psi else OSError()]
            with patch("builtins.open", side_effect=files):
                return kfl._memory_pressure()

        self.assertTrue(pressure(300000, None))
        self.assertTrue(pressure(800000, "some avg10=6.50 avg60=0.50"))
        self.assertFalse(pressure(800000, "some avg10=0.00"))
        self.assertFalse(pressure(800000, None))
        self.assertFalse(pressure(6000000, "some avg10=10.00"))

    @patch.object(kfl, "_can_keep_ready", return_value=True)
    def test_never_stop_reader_or_setup(self, _can_keep):
        app = self.app
        app._setup_win = Mock()
        app._on_window_closed()
        self.assertFalse(app._paused)
        app._setup_win = None
        app._on_window_closed()
        with patch.object(kfl, "_memory_pressure", return_value=True):
            app._kindle_proc = Mock()
            app._kindle_proc.poll.return_value = None
            app._check_pressure()
            app._stop_async.assert_not_called()
            app._kindle_proc = None
            app._check_pressure()
            app._stop_async.assert_called_once()

    def test_stop_requests_share_a_worker_and_queue_reopen(self):
        app = self.app
        del app._stop_async
        app.app = Mock()
        app._stop_clients = []
        app._quit_after_stop = app._force_exit = False
        app._reopen_after_stop = None
        callbacks = Queue()
        self.glib.idle_add.side_effect = callbacks.put
        one, two = Mock(), Mock()
        with patch.object(kfl.subprocess, "run", return_value=SimpleNamespace(
                returncode=0, stdout="", stderr="")) as stop:
            app._on_window_closed()
            app._idle_stop()
            app._stop_async(one)
            app._stop_async(two)
            self.assertTrue(app._stopping)
            self.assertFalse(app._paused)
            app.launch_kindle(sign_in=True)
            app.launch_kindle()
            with patch.object(app, "launch_kindle") as open_reader:
                callbacks.get(timeout=3)()
                open_reader.assert_called_once_with(sign_in=True)
            self.assertFalse(app._stopping)
            stop.assert_called_once()
        for request in (one, two):
            request.set_exit_status.assert_called_once_with(0)


class Notices(unittest.TestCase):
    """Graphics warning and the one-time tips that point people to Preferences."""

    NV = "NVRM version: NVIDIA UNIX Open Kernel Module for x86_64  620.85.02  Release Build  (builder@)\n"
    SOFT = ("INFO | Graphics Adapter Android Emulator OpenGL ES Translator (ANGLE (Google, Vulkan 1.2.0 "
            "(SwiftShader Device (Subzero) (0x0000C0DE)), SwiftShader driver-5.0.0))\n")
    HOST = "INFO | Graphics Adapter Android Emulator OpenGL ES Translator (NVIDIA GeForce GTX 1660 Ti/PCIe/SSE2)\n"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "GL" / "default").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {
            "XDG_STATE_HOME": str(self.root), "FLATPAK_ID": "io.github.andrew_behery.Tuxleaf",
            "KFL_GL_DIR": str(self.root / "GL"),
        }, clear=True))
        self.state = Path(kfl._state_dir())
        self.state.mkdir(parents=True)
        self.enterContext(patch.object(kfl, "_nvidia_driver_version", return_value="620.85.02"))
        self.gio = Mock()
        self.enterContext(patch.dict(sys.modules, {"gi.repository": SimpleNamespace(Gio=self.gio)}))
        app = self.app = object.__new__(kfl.KindleFlatpakApp)
        app.app = Mock()
        app.preferences = kfl._load_preferences()

    def log(self, text):
        (self.state / "emulator.log").write_text("WARNING | something\n" + text)

    def test_driver_version_parsing(self):
        for line, expected in (
            (self.NV, "620.85.02"),
            ("NVRM version: NVIDIA UNIX x86_64 Kernel Module  550.54.14  Thu Feb 22 01:44:30 UTC 2024\n",
             "550.54.14"),
            ("garbage\n", ""),
        ):
            with self.subTest(line=line), patch("builtins.open", mock_open(read_data=line)):
                self.assertEqual(ORIGINAL_DRIVER_VERSION(), expected)

    def test_missing_extension_needs_software_rendering_to_warn(self):
        self.log(self.SOFT)
        self.assertEqual(kfl._nvidia_gl_missing(), "620.85.02")
        self.assertIn("NVIDIA 620.85.02", kfl._graphics_problem())
        self.assertIn("flatpak update", kfl._graphics_problem())
        self.assertEqual(kfl._graphics_problem("software"), "")  # chose the processor
        self.log(self.HOST)  # a second GPU (Intel/AMD) drew: nothing to fix
        self.assertEqual(kfl._graphics_problem(), "")
        self.log(self.SOFT)
        (self.root / "GL" / "nvidia-620-85-02").mkdir()
        self.assertEqual(kfl._nvidia_gl_missing(), "")
        self.assertEqual(kfl._graphics_problem(), "")

    def test_outside_flatpak_or_without_nvidia(self):
        self.log(self.SOFT)
        with patch.object(kfl, "_nvidia_driver_version", return_value=""):
            self.assertEqual(kfl._graphics_problem(), "")
        del os.environ["FLATPAK_ID"]
        self.assertEqual(kfl._graphics_problem(), "")

    def test_each_notice_once(self):
        app = self.app
        self.log(self.SOFT)
        app._show_notice()  # graphics first, once per driver version
        self.gio.Notification.new.assert_called_once_with("Kindle could be faster")
        app._show_notice()
        app.app.send_notification.assert_called_once()
        with patch.object(kfl, "_nvidia_driver_version", return_value="625.10"):
            app._show_notice()  # a newer driver whose extension is missing again
        self.assertEqual(app.app.send_notification.call_count, 2)

    def test_normal_close_is_silent(self):
        for mode in kfl.CHOICES["memory"]:
            self.app.preferences["memory"] = mode
            self.app._show_notice()
        self.app.app.send_notification.assert_not_called()

    def test_failed_notification_is_tried_again(self):
        app = self.app
        self.log(self.SOFT)
        app.app.send_notification.side_effect = [RuntimeError("no portal"), None]
        app._show_notice()
        app._show_notice()
        self.assertEqual(self.gio.Notification.new.call_args.args, ("Kindle could be faster",))
        self.assertIn("nvidia_gl", kfl._load_notices())


ORIGINAL_DRIVER_VERSION = kfl._nvidia_driver_version


if __name__ == "__main__":
    unittest.main()
