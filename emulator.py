"""Android emulator lifecycle shared by the reader, setup, diagnostics and uninstall.

lib.sh supplies hardware choices and the private SDK, AVD and adb environment.
Only this module starts, pauses, resumes or powers off the emulator.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time


LOCK_ERRORS = (
    "Running multiple emulators with the same AVD",
    "Another emulator instance is running",
    'Failed to get "write" lock',
)
RENDER_ERRORS = ("Could not start renderer", "Could not initialize emulated framebuffer")
SOFTWARE = "swangle_indirect"


def renderer(log: str) -> str:
    matches = re.findall(r"Graphics Adapter Android Emulator OpenGL ES Translator \((.*)\)$", log, re.M)
    return matches[-1] if matches else ""


class Emulator:
    def __init__(self, sdk: Path, avd_home: Path, name: str, state: Path, port: int, adb: str):
        self.directory = sdk / "emulator"
        self.avd = avd_home / f"{name}.avd"
        self.name = name
        self.log = state / "emulator.log"
        self.port = port
        self.serial = f"emulator-{port}"
        self.adb = adb

    def _args(self, pid: int) -> list[bytes]:
        try:
            return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            return []

    def pid(self) -> int | None:
        # A stale PID from another Flatpak invocation may now belong to a different
        # process. Only match this install's emulator launcher or its QEMU process.
        prefixes = tuple(os.fsencode(p) + b"/" for p in (self.directory, self.directory.resolve()))

        def matches(pid):
            args = self._args(pid)
            # Crash reporting and other SDK helpers may outlive QEMU.
            return (args and args[0].startswith(prefixes)
                    and os.path.basename(args[0]) in
                    (b"emulator", b"qemu-system-x86_64", b"qemu-system-x86_64-headless"))

        try:
            pid = int((self.avd / "hardware-qemu.ini.lock").read_text().split()[0])
            if pid > 0 and matches(pid):
                return pid
        except (OSError, IndexError, ValueError):
            pass
        # During startup the lock may not exist yet.
        for entry in Path("/proc").iterdir():
            if entry.name.isdecimal() and matches(int(entry.name)):
                return int(entry.name)
        return None

    def windowed(self) -> bool:
        pid = self.pid()
        args = self._args(pid) if pid else []
        return bool(args and args[0] and b"-no-window" not in args)

    def _run(self, *args: str, timeout: float = 5) -> str | None:
        try:
            result = subprocess.run(
                [self.adb, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, timeout=timeout, check=True,
            )
            return result.stdout.decode(errors="replace").strip()
        except (OSError, subprocess.SubprocessError):
            return None

    def _console(self, *args: str) -> str | None:
        return self._run("-s", self.serial, "emu", *args, timeout=10)

    def _shell(self, *args: str) -> str | None:
        return self._run("-s", self.serial, "shell", *args)

    def state(self) -> str:
        if not self.pid():
            return "STOPPED"
        return "FROZEN" if "stopped" in (self._console("avd", "status") or "") else "RUNNING"

    def pause(self) -> bool:
        return not self.pid() or self._console("avd", "stop") is not None

    def wake(self, known_state: str | None = None) -> bool:
        return (known_state or self.state()) != "FROZEN" or self._console("avd", "start") is not None

    def resume(self) -> str:
        """Report the state before waking a paused emulator: one process on a warm reopen.

        A failed wake is left to the caller's adb connection check, which restarts Android."""
        state = self.state()
        self.wake(state)
        return state

    def _signal(self, pid: int, sig: int) -> None:
        if self.pid() == pid:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass

    def stop(self) -> None:
        """Wake before powering down so Android can flush sign-in and reading state."""
        pid = self.pid()
        if not pid:
            return
        started = time.monotonic()
        self.wake()
        self._shell("reboot", "-p")
        requested_exit = False
        while self.pid() == pid:
            elapsed = time.monotonic() - started
            if elapsed >= 40:
                self._signal(pid, signal.SIGTERM)
                return
            if elapsed >= 30 and not requested_exit:
                requested_exit = True
                self._console("kill")
            time.sleep(0.5)

    def _prepare(self, ram: int, cores: int) -> None:
        config = self.avd / "config.ini"
        original = config.read_text()
        updated = original
        for key, value in (("hw.ramSize", ram), ("hw.cpu.ncore", cores)):
            updated = re.sub(rf"^{re.escape(key)}=.*$", f"{key}={value}", updated, flags=re.M)
        if original != updated:
            tmp = config.with_suffix(".ini.tmp")
            tmp.write_text(updated)
            tmp.replace(config)
        # Only reached on cold boot after checking the actual process, never on resume.
        for lock in self.avd.glob("*.lock"):
            if not lock.is_dir():
                lock.unlink(missing_ok=True)
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.write_bytes(b"")

    def _launch(self, gpu: str, ram: int, window: bool) -> None:
        # Snapshots can roll back data after interrupted saves. Keep -qemu -m last
        # or the Android 15 wrapper silently raises guest RAM to 2560 MB.
        args = [str(self.directory / "emulator"), "-avd", self.name, "-memory", str(ram)]
        if not window:
            args.append("-no-window")
        if os.environ.get("KINDLE_AUDIO") != "1":
            args.append("-no-audio")
        args.extend([
            "-no-snapshot", "-no-boot-anim", "-no-metrics", "-crash-report-mode", "never",
            "-no-nested-warnings", "-no-location-ui", "-no-sim", "-no-passive-gps",
            "-netfast", "-skip-adb-auth", "-ports", f"{self.port},{self.port + 1}",
            "-gpu", gpu, "-camera-back", "none", "-camera-front", "none", "-qemu", "-m", str(ram),
        ])
        with self.log.open("ab") as out:
            subprocess.Popen(args, start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=out, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 5
        while not self.pid() and time.monotonic() < deadline:
            time.sleep(0.05)

    def _kill_unbooted(self, pid: int) -> None:
        self._signal(pid, signal.SIGTERM)
        for _ in range(20):
            if self.pid() != pid:
                return
            time.sleep(0.25)
        self._signal(pid, signal.SIGKILL)
        time.sleep(0.5)

    def _log_since(self, offset: int) -> str:
        try:
            with self.log.open("rb") as f:
                f.seek(offset)
                return f.read().decode(errors="replace")
        except FileNotFoundError:
            return ""

    def _note(self, message: str) -> int:
        with self.log.open("ab") as f:
            f.write(f"\n[kindle] {message}\n\n".encode())
            return f.tell()

    def _boot_running(self, gpu: str, offset: int) -> bool:
        pid = self.pid()
        if pid and gpu == "host":
            # A broken host renderer can leave QEMU alive without ever booting.
            log = self._log_since(offset)
            if any(error in log for error in RENDER_ERRORS):
                self._kill_unbooted(pid)
                pid = self.pid()
        if pid:
            return True
        # /proc/<pid>/cmdline is briefly empty during the launcher -> QEMU exec.
        for _ in range(5):
            time.sleep(0.3)
            if self.pid():
                return True
        return False

    def start(self, timeout: int, gpu: str, ram: int, cores: int, window: bool) -> str:
        """Return the GPU mode that successfully booted, including any fallback."""
        deadline = time.monotonic() + timeout
        self._run("start-server", timeout=30)
        initial = self.state()
        cold = initial == "STOPPED"
        if cold:
            self._prepare(ram, cores)
            self._launch(gpu, ram, window)
        elif not self.wake(initial):
            raise RuntimeError("Could not resume Android")

        offset = lock_retries = 0
        while self._shell("getprop", "sys.boot_completed") != "1":
            if time.monotonic() >= deadline:
                raise TimeoutError("Android boot timed out")
            if self._boot_running(gpu, offset):
                time.sleep(0.15)
                continue
            log = self._log_since(offset)
            if any(error in log for error in LOCK_ERRORS):
                if lock_retries >= 4:
                    raise RuntimeError("Android device is still locked")
                lock_retries += 1
                offset = self._note("Android was still shutting down. Retrying startup.")
                time.sleep(3)
            elif gpu == "host" and not os.environ.get("KINDLE_EMULATOR_GPU"):
                offset = self._note("Host GPU rendering failed. Retrying with SwiftShader software rendering.")
                gpu = SOFTWARE
            else:
                raise RuntimeError("Android exited during boot")
            if time.monotonic() >= deadline:
                raise TimeoutError("Android boot timed out")
            self._launch(gpu, ram, window)

        if gpu == "host":
            actual = renderer(self._log_since(offset))
            if re.search("llvmpipe|lavapipe|SwiftShader", actual):
                self._note(f"The GPU was requested, but Android is drawing on the CPU: {actual}")
        if window:
            self._shell("wm", "size", "reset")
        if cold and gpu != "host":
            # On SwiftShader a virtual display opened during Android's home
            # transition can stay blank until resized.
            until = time.monotonic() + 8
            saw_home = False
            while time.monotonic() < until and "FallbackHome" in (self._shell("dumpsys", "window", "windows") or ""):
                saw_home = True
                time.sleep(0.2)
            if saw_home:
                time.sleep(0.25)
        return gpu


def main(action: str, *args: str) -> int:
    env = os.environ
    emu = Emulator(Path(env["ANDROID_SDK_ROOT"]), Path(env["ANDROID_AVD_HOME"]), env["EMU_AVD"],
                   Path(env["STATE_DIR"]), int(env["EMU_CONSOLE_PORT"]), env["KFL_ADB"])
    if action == "state":
        print(emu.state())
    elif action == "resume":
        print(emu.resume())
    elif action == "pid":
        print(emu.pid() or "")
    elif action == "windowed":
        return int(not emu.windowed())
    elif action == "start":
        timeout, gpu, ram, cores = args
        print(emu.start(int(timeout), gpu, int(ram), int(cores), env.get("EMU_WINDOW") == "1"))
    elif action == "stop":
        emu.stop()
    elif action == "pause":
        return int(not emu.pause())
    elif action == "wake":
        return int(not emu.wake(*args))
    else:
        raise ValueError(f"Unknown emulator action: {action}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(*sys.argv[1:]))
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f"Kindle: {error}")
