"""Lifecycle tests using a temporary AVD, no KVM and no running adb server."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import emulator


class Lifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch("emulator.time.sleep"))
        self.emu = emulator.Emulator(self.root / "sdk", self.root / "avd", "Kindle",
                                     self.root, 5594, "fake-adb")
        self.emu.avd.mkdir(parents=True)
        self.config = self.emu.avd / "config.ini"
        self.config.write_text("hw.ramSize=1024\nhw.cpu.ncore=2\nother=keep\n")
        self.emu._run = Mock(return_value="")
        self.emu._launch = Mock()

    def boot(self, gpu="host"):
        return self.emu.start(180, gpu, 1920, 6, False)

    def test_lock_pid_must_be_the_emulator_not_an_sdk_helper(self):
        emu = self.emu
        (emu.avd / "hardware-qemu.ini.lock").write_text("1742\n")
        with patch.object(Path, "iterdir", return_value=()):
            for program, expected in (("crashpad_handler", None), ("emulator", 1742),
                                      ("qemu/linux-x86_64/qemu-system-x86_64-headless", 1742)):
                with self.subTest(program=program):
                    emu._args = Mock(return_value=[os.fsencode(emu.directory / program), b"-no-window"])
                    self.assertEqual(emu.pid(), expected)
                    self.assertFalse(emu.windowed())

    def test_stale_pid_and_exec_gap(self):
        emu = self.emu
        lock = emu.avd / "hardware-qemu.ini.lock"
        lock.write_text(f"{os.getpid()} \n")
        other = emu.avd / "multiinstance.lock"
        other.touch()
        self.assertIsNone(emu.pid())
        emu.pid = Mock(side_effect=[None, None, None, 234])
        emu._shell = Mock(side_effect=["0", "1"])
        self.assertEqual(self.boot(), "host")
        self.assertFalse(lock.exists() or other.exists())
        self.assertEqual(self.config.read_text(), "hw.ramSize=1920\nhw.cpu.ncore=6\nother=keep\n")
        emu._launch.assert_called_once_with("host", 1920, False)
        self.assertEqual(emu._shell.call_args_list, [call("getprop", "sys.boot_completed")] * 2)

    def test_running_and_frozen(self):
        emu = self.emu
        emu.pid = Mock(return_value=321)
        emu._console = Mock(side_effect=["running", "OK", "stopped", "OK"])
        self.assertEqual(emu.state(), "RUNNING")
        self.assertTrue(emu.pause())
        emu._shell = Mock(return_value="1")
        self.boot()
        self.assertEqual(emu._console.call_args_list, [
            call("avd", "status"), call("avd", "stop"), call("avd", "status"), call("avd", "start")
        ])
        emu._launch.assert_not_called()
        self.assertIn("hw.ramSize=1024", self.config.read_text())

    def test_resume_reports_prior_state_and_wakes_only_when_paused(self):
        for status, expected, calls in (
            ("stopped", "FROZEN", [call("avd", "status"), call("avd", "start")]),
            ("running", "RUNNING", [call("avd", "status")]),
            (None, "STOPPED", []),
        ):
            with self.subTest(expected=expected):
                emu = self.emu
                emu.pid = Mock(return_value=None if status is None else 321)
                emu._console = Mock(side_effect=[status, "OK"])
                self.assertEqual(emu.resume(), expected)
                self.assertEqual(emu._console.call_args_list, calls)
                emu._launch.assert_not_called()

    def test_resume_leaves_a_failed_wake_to_the_connection_check(self):
        emu = self.emu
        emu.pid = Mock(return_value=321)
        emu._console = Mock(side_effect=["stopped", None])
        self.assertEqual(emu.resume(), "FROZEN")

    def test_locks_retry_same_gpu(self):
        for message in ("Running multiple emulators with the same AVD",
                        "Another emulator instance is running", 'Failed to get "write" lock'):
            with self.subTest(message=message):
                emu = self.emu
                emu.pid = Mock(return_value=None)
                emu._shell = Mock(side_effect=["0", "1"])
                emu._launch = Mock(side_effect=lambda *_: emu._note(message))
                self.assertEqual(self.boot(), "host")
                self.assertEqual(emu._launch.call_args_list, [call("host", 1920, False)] * 2)

    def test_persistent_lock_has_bounded_retries(self):
        emu = self.emu
        emu.pid = Mock(return_value=None)
        emu._launch.side_effect = lambda *_: emu._note('Failed to get "write" lock')
        with self.assertRaisesRegex(RuntimeError, "locked"):
            self.boot()
        self.assertEqual(emu._launch.call_count, 5)

    def test_failed_renderer_retries_once_and_waits_for_home(self):
        for message in ("Could not start renderer", "Could not initialize emulated framebuffer"):
            with self.subTest(message=message):
                emu = self.emu
                emu.pid = Mock(side_effect=[None, 123] + [None] * 6)
                emu._kill_unbooted = Mock()
                emu._launch = Mock(side_effect=lambda *_: emu._note(message))
                emu._shell = Mock(side_effect=["0", "1", "FallbackHome", "Launcher"])
                self.assertEqual(self.boot(), "swangle_indirect")
                emu._kill_unbooted.assert_called_once_with(123)
                self.assertEqual(emu._launch.call_args_list, [
                    call("host", 1920, False), call("swangle_indirect", 1920, False)
                ])
                self.assertEqual(emu._shell.call_args_list[-2:], [call("dumpsys", "window", "windows")] * 2)

    def test_forced_gpu_does_not_fall_back(self):
        os.environ["KINDLE_EMULATOR_GPU"] = "host"
        self.emu.pid = Mock(return_value=None)
        with self.assertRaisesRegex(RuntimeError, "exited"):
            self.boot()
        self.emu._launch.assert_called_once()

    def test_boot_timeout(self):
        self.emu.pid = Mock(return_value=None)
        with self.assertRaises(TimeoutError):
            self.emu.start(0, "host", 1920, 6, False)

    def test_native_sign_in_window(self):
        emu = self.emu
        emu.pid = Mock(return_value=None)
        emu._shell = Mock(return_value="1")
        emu.start(30, "host", 1920, 6, True)
        emu._launch.assert_called_once_with("host", 1920, True)
        emu._shell.assert_called_with("wm", "size", "reset")

    def test_gone_during_boot_does_not_restart_after_deadline(self):
        self.emu.pid = Mock(return_value=None)
        with patch("emulator.time.monotonic", side_effect=[0, 9, 11]), self.assertRaises(TimeoutError):
            self.emu.start(10, "host", 1920, 6, False)
        self.emu._launch.assert_called_once()

    def test_detached_launch_options(self):
        emu = self.emu
        del emu._launch
        emu.pid = Mock(return_value=123)
        with patch("emulator.subprocess.Popen") as spawn:
            emu._launch("host", 1920, False)
        args = spawn.call_args.args[0]
        self.assertIn("-no-window", args)
        self.assertIn("-no-snapshot", args)
        self.assertIn("5594,5595", args)
        self.assertEqual(args[-3:], ["-qemu", "-m", "1920"])
        self.assertTrue(spawn.call_args.kwargs["start_new_session"])
        self.assertEqual(spawn.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_paused_shutdown_wakes_before_power_off(self):
        emu = self.emu
        emu.pid = Mock(side_effect=[321, 321, None])
        emu._run.side_effect = ["stopped", "OK", ""]
        emu.stop()
        self.assertEqual(emu._run.call_args_list, [
            call("-s", "emulator-5594", "emu", "avd", "status", timeout=10),
            call("-s", "emulator-5594", "emu", "avd", "start", timeout=10),
            call("-s", "emulator-5594", "shell", "reboot", "-p"),
        ])

    def test_stuck_shutdown_checks_process_before_signal(self):
        for last_pid in (321, 999):
            emu = self.emu
            emu.pid = Mock(side_effect=[321, 321, 321, 321, last_pid])
            with patch("emulator.time.monotonic", side_effect=[0, 30, 40]), patch("emulator.os.kill") as kill:
                emu.stop()
            emu._run.assert_called_with("-s", "emulator-5594", "emu", "kill", timeout=10)
            if last_pid == 321:
                kill.assert_called_once_with(321, signal.SIGTERM)
            else:
                kill.assert_not_called()

    def test_bash_uses_boot_result_for_sticky_gpu_selection(self):
        for result in ("host", "swangle_indirect", "failure"):
            script = """
                source ./lib.sh
                emu_gpu() { echo host; }
                _emulator() { [[ $RESULT != failure ]] && echo "$RESULT"; }
                start_android 60 || exit 3
                state_get emu_gpu_fallback
            """
            run = subprocess.run(["bash", "-c", script], cwd=ROOT, capture_output=True, text=True,
                                 env={"RESULT": result, "HOME": str(self.root),
                                      "XDG_STATE_HOME": str(self.root / result)})
            self.assertEqual(run.returncode, 3 if result == "failure" else 0, run.stderr)
            self.assertEqual(run.stdout.strip(), "1" if result == "swangle_indirect" else "")


if __name__ == "__main__":
    unittest.main()
