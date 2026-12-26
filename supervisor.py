"""Run and monitor the Dafeiyu services configured in data/config.yaml."""

import argparse
import errno
import json
import logging
import math
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

import yaml


ROOT = Path(__file__).resolve().parent
BACKOFF = (2, 5, 15, 30)
WINDOWS = os.name == "nt"
LOG = logging.getLogger("supervisor")
HTTP = build_opener(ProxyHandler({}))

if WINDOWS:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class JobLimits(ctypes.Structure):
        _fields_ = [
            ("per_process_time", ctypes.c_int64), ("per_job_time", ctypes.c_int64),
            ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
            ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
            ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
            ("scheduling", wintypes.DWORD),
        ]

    class ExtendedJobLimits(ctypes.Structure):
        _fields_ = [
            ("basic", JobLimits), ("io", ctypes.c_uint64 * 6),
            ("memory", ctypes.c_size_t * 4),
        ]

    class MemoryCounters(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("faults", wintypes.DWORD),
            ("peak_working_set", ctypes.c_size_t), ("working_set", ctypes.c_size_t),
            ("other", ctypes.c_size_t * 6),
        ]

    KERNEL = ctypes.WinDLL("kernel32", use_last_error=True)
    KERNEL.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    KERNEL.CreateJobObjectW.restype = wintypes.HANDLE
    KERNEL.SetInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    )
    KERNEL.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    KERNEL.CloseHandle.argtypes = (wintypes.HANDLE,)
    MEMORY_INFO = ctypes.WinDLL("psapi", use_last_error=True).GetProcessMemoryInfo
    MEMORY_INFO.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD)

    def windows_job(process):
        handle = KERNEL.CreateJobObjectW(None, None)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedJobLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not (
            KERNEL.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))
            and KERNEL.AssignProcessToJobObject(handle, int(process._handle))
        ):
            error = ctypes.WinError(ctypes.get_last_error())
            KERNEL.CloseHandle(handle)
            raise error
        return handle

else:
    import fcntl


def rss_mb(process):
    if WINDOWS:
        counters = MemoryCounters()
        counters.size = ctypes.sizeof(counters)
        if MEMORY_INFO(int(process._handle), ctypes.byref(counters), counters.size):
            return round(counters.working_set / 1024**2, 2)
        return None
    try:
        for line in Path(f"/proc/{process.pid}/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024, 2)
    except OSError:
        if sys.platform == "darwin":
            try:
                rss = subprocess.check_output(["ps", "-o", "rss=", "-p", str(process.pid)], timeout=1)
                return round(int(rss.strip()) / 1024, 2)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
    return None


def replace_file(path, content):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        file.write(content)
    try:
        # Windows readers may briefly hold a handle without delete sharing.
        for attempt in range(5):
            try:
                temporary.replace(path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.025)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def acquire_run_lock(data_dir):
    # Keep the lock inode stable across launches. The visible PID is a separate file.
    with (data_dir / "supervisor.pid.lock").open("a+b") as lock:
        try:
            if WINDOWS:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise BlockingIOError("supervisor is already running") from exc
            raise
        yield


class ManagedService:
    def __init__(self, name, config, root, stable_reset=60, max_backoff=30):
        self.name = name
        self.config = config
        self.root = root
        self.enabled = bool(config.get("enabled", name == "core"))
        self.wanted = self.enabled
        self.status = "stopped" if self.enabled else "disabled"
        self.process = None
        self.job = None
        self.started = 0.0
        self.next_start = 0.0
        self.restarts = 0
        self.attempts = 0
        self.failures = 0
        self.stable_reset = stable_reset
        self.max_backoff = max_backoff
        self.health_ok = None
        self.health_failures = 0
        self.last_error = None

    def tick(self, now):
        if not self.wanted:
            return
        if self.process is None:
            if now >= self.next_start:
                self.start(now)
            return
        if (code := self.process.poll()) is not None:
            self.fail(now, f"process exited with code {code}")
            return

        if url := self.config.get("health_url"):
            try:
                with HTTP.open(url, timeout=2) as response:
                    if not 200 <= response.status < 300:
                        raise URLError(f"HTTP {response.status}")
            except (OSError, ValueError) as exc:
                self.health_failures += 1
                self.health_ok = False
                self.last_error = f"health probe failed: {exc}"
                if self.status == "starting" and now - self.started < self.config.get("startup_grace_sec", 10):
                    return
                self.status = "unhealthy"
                if self.health_failures >= 2:
                    self.fail(now, self.last_error, health_ok=False)
                return
            self.health_ok = True
            self.health_failures = 0
            self.last_error = None
            self.status = "running"

        if now - self.started >= self.stable_reset:
            self.failures = 0

    def start(self, now):
        try:
            command = self.config.get("cmd") or []
            if not isinstance(command, list) or not command or not all(isinstance(arg, str) for arg in command):
                raise ValueError("cmd must be a nonempty list of strings")
            if command[0].lower() in {"python", "python.exe"}:
                command = [sys.executable, *command[1:]]
            flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}
            self.process = subprocess.Popen(
                command, cwd=self.root / (self.config.get("cwd") or "."),
                stdin=subprocess.DEVNULL, **flags,
            )
            if WINDOWS:
                try:
                    self.job = windows_job(self.process)
                except OSError:
                    if self.process.poll() is None:
                        self.process.kill()
                        self.process.wait(timeout=5)
                        raise
        except (OSError, ValueError) as exc:
            self.fail(now, str(exc))
            return

        self.restarts += bool(self.attempts)
        self.attempts += 1
        self.started = now
        self.last_error = None
        self.health_ok = None
        self.health_failures = 0
        self.status = "starting" if self.config.get("health_url") else "running"
        LOG.info("%s started (PID %s)", self.name, self.process.pid)

    def fail(self, now, error, health_ok=None):
        self.stop()
        delay = min(BACKOFF[min(self.failures, len(BACKOFF) - 1)], self.max_backoff)
        self.failures += 1
        self.next_start = now + delay
        self.status = "backoff"
        self.health_ok = health_ok
        self.last_error = error
        LOG.warning("%s: %s; retry in %gs", self.name, error, delay)

    def stop(self):
        process = self.process
        if process is not None:
            if WINDOWS:
                if process.poll() is None:
                    try:
                        process.send_signal(signal.CTRL_BREAK_EVENT)
                        process.wait(timeout=2)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                if self.job:
                    KERNEL.CloseHandle(self.job)
                    self.job = None
                elif process.poll() is None:
                    process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        process.poll()
                        os.killpg(process.pid, 0)
                        time.sleep(0.025)
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait(timeout=5)
            self.process = None
        self.started = 0.0
        self.health_ok = None
        self.status = "stopped" if self.enabled or self.wanted else "disabled"

    def snapshot(self, now):
        return {
            "enabled": self.enabled,
            "status": self.status,
            "pid": self.process.pid if self.process is not None else None,
            "uptime_sec": round(max(0, now - self.started), 2) if self.process is not None else 0,
            "restarts": self.restarts,
            "rss_mb": rss_mb(self.process) if self.process is not None else None,
            "last_error": self.last_error,
            "health_ok": self.health_ok,
            "webui_url": self.config.get("webui_url", ""),
        }


class Supervisor:
    def __init__(self, data_dir, root=ROOT):
        self.data_dir = data_dir
        config = yaml.safe_load((data_dir / "config.yaml").read_text(encoding="utf-8-sig"))
        config = config.get("supervisor", {})
        self.interval = float(config.get("poll_interval_sec", 3))
        self.normal_memory_limit_mb = float(config.get("normal_memory_limit_mb", 2048))
        if not math.isfinite(self.normal_memory_limit_mb) or self.normal_memory_limit_mb <= 0:
            raise ValueError("supervisor memory limit must be positive and finite")
        self.allow_login_memory_override = config.get("allow_login_memory_override", True) is True
        self._memory_alert = False
        stable_reset = float(config.get("stable_reset_sec", 60))
        max_backoff = float(config.get("max_backoff_sec", 30))
        if not all(math.isfinite(value) and value > 0 for value in (self.interval, stable_reset, max_backoff)):
            raise ValueError("supervisor timing settings must be positive and finite")
        services = config.get("services", {})
        self.services = {
            name: ManagedService(name, services.get(name, {}), root, stable_reset, min(max_backoff, 30))
            for name in ("core", "neronet", "astrbot")
        }
        self.command_path = data_dir / "supervisor_cmd.json"
        self.pid_path = data_dir / "supervisor.pid"
        self.started_at = datetime.now(UTC).isoformat()
        self.shutdown = Event()

    def write_state(self):
        now = time.monotonic()
        services = {name: service.snapshot(now) for name, service in self.services.items()}
        total_rss_mb = round(sum(service["rss_mb"] or 0 for service in services.values()), 2)
        try:
            login = json.loads((self.data_dir / "login_session.json").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            login = {}
        login_override = (
            self.allow_login_memory_override and isinstance(login, dict)
            and login.get("active") is True and login.get("memory_override") is True
        )
        memory_alert = not login_override and total_rss_mb > self.normal_memory_limit_mb
        if memory_alert and not self._memory_alert:
            LOG.warning("Managed RSS %.2f MB exceeds the %.2f MB memory limit",
                        total_rss_mb, self.normal_memory_limit_mb)
        self._memory_alert = memory_alert
        state = {
            "root_pid": os.getpid(),
            "started_at": self.started_at,
            "services": services,
            "memory_limit_mb": None if login_override else self.normal_memory_limit_mb,
            "login_memory_override": login_override,
            "total_rss_mb": total_rss_mb,
            "memory_alert": memory_alert,
        }
        replace_file(self.data_dir / "supervisor_state.json", json.dumps(state, ensure_ascii=False))

    def poll_command(self):
        claimed = self.command_path.with_suffix(".processing")
        try:
            if not claimed.exists():
                self.command_path.replace(claimed)
        except (FileNotFoundError, PermissionError):
            return
        try:
            payload = json.loads(claimed.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("command must be a JSON object")
            action = payload.get("command") or payload.get("action")
            if action == "shutdown_all":
                self.shutdown.set()
            elif action in ("start_service", "stop_service", "restart_service"):
                name = payload.get("service")
                if not isinstance(name, str) or name not in self.services:
                    raise ValueError("unknown service")
                service = self.services[name]
                if action != "start_service":
                    service.stop()
                service.wanted = action != "stop_service"
                if service.wanted:
                    service.next_start = 0
                    service.failures = 0
                    service.tick(time.monotonic())
                else:
                    service.status = "stopped"
                LOG.info("%s: %s", action, name)
            else:
                raise ValueError("unknown supervisor command")
        except (ValueError, UnicodeError) as exc:
            LOG.warning("Ignored supervisor command: %s", exc)
        finally:
            claimed.unlink(missing_ok=True)

    def run(self):
        with acquire_run_lock(self.data_dir):
            def request_shutdown(*_):
                self.shutdown.set()

            signals = (signal.SIGINT, signal.SIGTERM)
            if WINDOWS:
                signals += (signal.SIGBREAK,)
            previous = {sig: signal.signal(sig, request_shutdown) for sig in signals}
            try:
                replace_file(self.pid_path, str(os.getpid()))
                while not self.shutdown.is_set():
                    self.poll_command()
                    if self.shutdown.is_set():
                        break
                    for service in self.services.values():
                        if self.shutdown.is_set():
                            break
                        service.tick(time.monotonic())
                    self.write_state()
                    self.shutdown.wait(self.interval)
            finally:
                try:
                    for service in reversed(tuple(self.services.values())):
                        try:
                            service.stop()
                        except (OSError, subprocess.SubprocessError):
                            LOG.exception("Could not stop %s", service.name)
                    self.write_state()
                finally:
                    self.pid_path.unlink(missing_ok=True)
                    for sig, handler in previous.items():
                        signal.signal(sig, handler)


def stop_supervisor(data_dir):
    pid_path = data_dir / "supervisor.pid"
    if not pid_path.exists():
        print("Supervisor is not running.")
        return
    try:
        with acquire_run_lock(data_dir):
            pid_path.unlink(missing_ok=True)
            print("Supervisor is not running.")
            return
    except BlockingIOError:
        pass

    try:
        pid = pid_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    replace_file(data_dir / "supervisor_cmd.json", json.dumps({"command": "shutdown_all"}))
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            if pid_path.read_text(encoding="utf-8") != pid:
                return
        except FileNotFoundError:
            return
        time.sleep(0.1)
    raise TimeoutError("supervisor did not acknowledge shutdown within 30 seconds")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--stop", action="store_true", help="request graceful shutdown")
    actions.add_argument("--status", action="store_true", help="print the last supervisor state")
    args = parser.parse_args()
    data_dir = (ROOT / (os.environ.get("DAFEIYU_DATA_DIR") or "data")).resolve()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.stop:
            stop_supervisor(data_dir)
        elif args.status:
            state_path = data_dir / "supervisor_state.json"
            print(state_path.read_text(encoding="utf-8") if state_path.is_file() else "{}")
        else:
            Supervisor(data_dir).run()
    except (OSError, TypeError, ValueError, AttributeError, yaml.YAMLError) as exc:
        LOG.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
