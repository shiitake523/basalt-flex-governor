"""Windows Job Object lifecycle coupling, PID watcher, and exit code 86 diagnostics."""
from __future__ import annotations

import ctypes
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from basalt_flex_governor.sensors import HostSample

EXIT_CODE_RAM_GROW_FAULT = 86
_ENGINE_LOG_CHUNK_BYTES = 256 * 1024
RAM_GROW_FAULT_RE = re.compile(r"RAM_GROW_FAULT\s+stage=([^\s]+)\s+code=(-?\d+)")
ENGINE_LOG_LINE_RE = re.compile(r"^\[server\]\s+engine log:\s+(.+?)\s*$")
ENGINE_EXITED_86_RE = re.compile(r"the engine exited \(code 86\)")

# Win32 constants
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_WAIT_TIMEOUT = 0x00000102
_STILL_ACTIVE = 259


@dataclass(frozen=True)
class RamGrowFaultInfo:
    """Parsed RAM_GROW_FAULT diagnostic emitted by basalt-flex on stderr."""

    stage: str
    code: int
    line: str


def parse_ram_grow_fault(line: str) -> RamGrowFaultInfo | None:
    """Parse a log/stderr line for `RAM_GROW_FAULT stage=... code=...`."""
    match = RAM_GROW_FAULT_RE.search(line)
    if not match:
        return None
    return RamGrowFaultInfo(stage=match.group(1), code=int(match.group(2)), line=line.strip())


def parse_engine_log_path(line: str) -> str | None:
    """Parse `[server] engine log: <PATH>` emitted by basalt-flex server."""
    match = ENGINE_LOG_LINE_RE.search(line)
    if not match:
        return None
    path = match.group(1).strip()
    return path if path else None


def parse_engine_exited_86(line: str) -> bool:
    """Return True when basalt-flex server reports `the engine exited (code 86)`."""
    return ENGINE_EXITED_86_RE.search(line) is not None


def inspect_engine_log_for_fault(
    path: str | Path,
    start_offset: int = 0,
    max_bytes: int = 8192,
) -> RamGrowFaultInfo | None:
    """Inspect up to `max_bytes` at the tail of `path` after `start_offset` for `RAM_GROW_FAULT`."""
    if not path or max_bytes <= 0:
        return None
    try:
        with open(path, "rb") as fp:
            fp.seek(0, os.SEEK_END)
            size = fp.tell()
            eff_start = max(0, int(start_offset))
            if size <= eff_start:
                return None
            read_pos = max(eff_start, size - int(max_bytes))
            fp.seek(read_pos, os.SEEK_SET)
            raw = fp.read(size - read_pos)
    except OSError:
        return None

    text = raw.decode("utf-8", errors="replace")
    found: RamGrowFaultInfo | None = None
    for line in text.splitlines():
        parsed = parse_ram_grow_fault(line)
        if parsed is not None:
            found = parsed
    return found


def build_exit_86_event(
    *,
    exit_code: int | None,
    fault_info: RamGrowFaultInfo | None,
    last_grow_ticket: dict[str, Any] | None,
    last_host_sample: HostSample | None,
) -> dict[str, Any]:
    """Structured event payload for JSONL logging of exit code 86 / RAM_GROW_FAULT."""
    return {
        "exit_code": exit_code,
        "fault_stage": fault_info.stage if fault_info else None,
        "fault_code": fault_info.code if fault_info else None,
        "fault_line": fault_info.line if fault_info else None,
        "last_grow_ticket": dict(last_grow_ticket) if last_grow_ticket else None,
        "last_host_sample": last_host_sample.to_summary() if last_host_sample else None,
        "auto_restart": False,
        "explanation": (
            "basalt-flex exited fail-closed (exit 86 / RAM_GROW_FAULT) after detecting a DMA or "
            "synchronization contract violation to prevent memory corruption."
        ),
    }


def format_exit_86_diagnostic(
    *,
    exit_code: int | None,
    fault_info: RamGrowFaultInfo | None,
    last_grow_ticket: dict[str, Any] | None,
    last_host_sample: HostSample | None,
) -> str:
    """Format a high-visibility diagnostic message for exit code 86 / RAM_GROW_FAULT."""
    lines = [
        "[governor] CRITICAL: basalt-flex terminated via fail-closed RAM_GROW_FAULT (exit code 86).",
        "[governor] Cause: the engine detected a DMA/synchronization contract violation and retired "
        "immediately via std::_Exit(86) by design to prevent memory corruption.",
    ]
    if fault_info is not None:
        lines.append(f"[governor] Detected fault: stage={fault_info.stage} code={fault_info.code}")
    else:
        lines.append(f"[governor] Process exit code: {exit_code} (no RAM_GROW_FAULT stderr line captured)")

    if last_grow_ticket:
        lines.append(
            "[governor] Last /v1/ram/grow ticket: "
            f"engine_id={last_grow_ticket.get('engine_id')} "
            f"request_epoch={last_grow_ticket.get('request_epoch')} "
            f"slot_epoch={last_grow_ticket.get('slot_epoch')} "
            f"delta_mib={last_grow_ticket.get('delta_mib')}"
        )
    else:
        lines.append("[governor] Last /v1/ram/grow ticket: none sent by governor")

    if last_host_sample is not None:
        s = last_host_sample.to_summary()
        lines.append(
            "[governor] Last host sensors: "
            f"ram_free={s['ram_free_mib']} MiB, commit_free={s['commit_free_mib']} MiB, "
            f"vram_free={s['vram_free_mib']} MiB ({s['vram_source']})"
        )
    lines.append("[governor] Action: governor will NOT auto-restart the engine and is exiting with code 86.")
    return "\n".join(lines)


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _get_kernel32() -> Any:
    if sys.platform != "win32":
        raise OSError("Windows Job Object and Win32 process APIs require Windows")
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k32.CreateJobObjectW.restype = ctypes.c_void_p

    k32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    k32.SetInformationJobObject.restype = ctypes.c_int

    k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.AssignProcessToJobObject.restype = ctypes.c_int

    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.OpenProcess.restype = ctypes.c_void_p

    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.WaitForSingleObject.restype = ctypes.c_uint32

    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    k32.GetExitCodeProcess.restype = ctypes.c_int

    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    return k32


class WindowsJobObject:
    """Windows Job Object configured with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""

    def __init__(self) -> None:
        self._k32 = _get_kernel32()
        handle = self._k32.CreateJobObjectW(None, None)
        if not handle:
            err = ctypes.get_last_error()
            raise OSError(f"CreateJobObjectW failed (Win32 error {err})")
        self._handle: int | None = int(handle)
        try:
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = self._k32.SetInformationJobObject(
                ctypes.c_void_p(self._handle),
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                err = ctypes.get_last_error()
                raise OSError(f"SetInformationJobObject(KILL_ON_JOB_CLOSE) failed (Win32 error {err})")
        except Exception:
            self.close()
            raise

    @property
    def handle(self) -> int | None:
        return self._handle

    def assign_process_handle(self, proc_handle: int) -> None:
        if self._handle is None:
            raise OSError("Job Object is already closed")
        ok = self._k32.AssignProcessToJobObject(ctypes.c_void_p(self._handle), ctypes.c_void_p(int(proc_handle)))
        if not ok:
            err = ctypes.get_last_error()
            raise OSError(f"AssignProcessToJobObject failed (Win32 error {err})")

    def assign_pid(self, pid: int) -> None:
        proc_handle = self._k32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, 0, int(pid))
        if not proc_handle:
            err = ctypes.get_last_error()
            raise OSError(f"OpenProcess({pid}) for job assignment failed (Win32 error {err})")
        try:
            self.assign_process_handle(int(proc_handle))
        finally:
            self._k32.CloseHandle(ctypes.c_void_p(proc_handle))

    def close(self) -> None:
        if self._handle is not None:
            h = self._handle
            self._handle = None
            self._k32.CloseHandle(ctypes.c_void_p(h))

    def __enter__(self) -> WindowsJobObject:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


class ManagedProcess:
    """Child process wrapper bound to a Windows Job Object with stderr fault monitoring."""

    def __init__(
        self,
        cmd: Sequence[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        on_stdout_line: Callable[[str], None] | None = None,
        on_stderr_line: Callable[[str], None] | None = None,
        forward_output: bool = True,
        secret: str | None = None,
        ready: threading.Event | None = None,
    ) -> None:
        if not cmd:
            raise ValueError("child command must not be empty")
        self._secret = secret
        self.ready = ready if ready is not None else threading.Event()
        self._on_stdout_line = on_stdout_line
        self._on_stderr_line = on_stderr_line
        self._forward_output = forward_output
        self._lock = threading.Lock()
        self._fault_info: RamGrowFaultInfo | None = None
        self._engine_exited_86: bool = False
        self._log_fault: RamGrowFaultInfo | None = None
        self._engine_log_path: str | None = None
        self._engine_log_start = 0
        self._log_identity: tuple[int, int] | None = None
        self._log_unknown = False
        self._job: WindowsJobObject | None = None
        self._threads: list[threading.Thread] = []

        if sys.platform == "win32":
            self._job = WindowsJobObject()

        try:
            if self._job is not None:
                from basalt_flex_governor.win_native import SuspendedChild
                self.proc = SuspendedChild(list(cmd), cwd, env, self._job.assign_process_handle)
            else:
                self.proc = subprocess.Popen(
                    cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", errors="replace",
                    start_new_session=True,
                )
            self._start_readers()
        except BaseException:
            if self._job is not None:
                self._job.close()
            if hasattr(self, "proc"):
                self.terminate_tree()
                for stream in (self.proc.stdout, self.proc.stderr):
                    if stream:
                        stream.close()
            raise

    def _record_line_signals(self, line: str) -> None:
        parsed_fault = parse_ram_grow_fault(line)
        exited_86 = parse_engine_exited_86(line)
        log_path = parse_engine_log_path(line)

        if parsed_fault is not None or exited_86:
            with self._lock:
                if parsed_fault is not None:
                    self._fault_info = parsed_fault
                if exited_86:
                    self._engine_exited_86 = True

        if log_path is not None:
            with self._lock:
                if self._engine_log_path == log_path:
                    return
                self._engine_log_path = log_path
                self._engine_log_start = 0
                self._log_identity = None
                self._log_unknown = False
                try:
                    stat = os.stat(log_path)
                except FileNotFoundError:
                    pass
                except OSError:
                    self._log_unknown = True
                else:
                    self._engine_log_start = stat.st_size
                    self._log_identity = (stat.st_dev, stat.st_ino)

    def _start_readers(self) -> None:
        def _pump(stream: Any, is_stderr: bool) -> None:
            if stream is None:
                return
            try:
                for line in stream:
                    self._record_line_signals(line)
                    cb = self._on_stderr_line if is_stderr else self._on_stdout_line
                    if cb is not None:
                        try:
                            cb(line)
                        except Exception:
                            pass
                    if self._forward_output:
                        target = sys.stderr if is_stderr else sys.stdout
                        try:
                            target.write(line.replace(self._secret, "***") if self._secret else line)
                            target.flush()
                        except (OSError, ValueError):
                            pass
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        for stream, is_err, name in (
            (self.proc.stdout, False, "gov-child-stdout"),
            (self.proc.stderr, True, "gov-child-stderr"),
        ):
            t = threading.Thread(target=_pump, args=(stream, is_err), name=name, daemon=True)
            t.start()
            self._threads.append(t)

    @property
    def pid(self) -> int:
        return int(self.proc.pid)

    @property
    def fault_info(self) -> RamGrowFaultInfo | None:
        with self._lock:
            return self._fault_info

    @property
    def engine_exited_86(self) -> bool:
        with self._lock:
            return self._engine_exited_86

    @property
    def engine_log_info(self) -> tuple[str | None, int]:
        with self._lock:
            return self._engine_log_path, self._engine_log_start

    def check_engine_log_fault(self) -> RamGrowFaultInfo | None:
        """Check the tracked engine.log after its captured start offset for RAM_GROW_FAULT."""
        with self._lock:
            if self._log_fault or not self._engine_log_path:
                return self._log_fault
            path = self._engine_log_path
            try:
                with open(path, "rb") as fp:
                    stat = os.fstat(fp.fileno())
                    identity = (stat.st_dev, stat.st_ino)
                    offset = self._engine_log_start
                    if self._log_unknown:
                        offset = stat.st_size  # establish a safe baseline after a failed stat
                        self._log_unknown = False
                    elif self._log_identity != identity or stat.st_size < offset:
                        if self._log_identity is not None and self._log_identity != identity:
                            # Only inspect .1 if it is exactly our previous file.
                            try:
                                with open(path + ".1", "rb") as old:
                                    prior = os.fstat(old.fileno())
                                    if (prior.st_dev, prior.st_ino) == self._log_identity:
                                        old_off = offset
                                        while old_off < prior.st_size and self._log_fault is None:
                                            next_off = self._scan_tail(old, old_off, prior.st_size, final=True)
                                            if next_off <= old_off:
                                                break
                                            old_off = next_off
                            except OSError:
                                pass
                        offset = 0
                    self._log_identity = identity
                    self._engine_log_start = self._scan_tail(fp, offset, stat.st_size)
            except OSError:
                pass
            return self._log_fault

    def _scan_tail(self, stream: Any, offset: int, size: int, *, final: bool = False) -> int:
        """Scan up to 256 KiB from `offset`, advancing the cursor to the last complete line."""
        if size <= offset:
            return offset
        to_read = min(size - offset, _ENGINE_LOG_CHUNK_BYTES)
        stream.seek(offset)
        raw = stream.read(to_read)
        if not raw:
            return offset
        if final:
            complete = raw
            tail = b""
            new_offset = offset + len(raw)
        else:
            last_nl = raw.rfind(b"\n")
            if last_nl != -1:
                complete = raw[: last_nl + 1]
                tail = raw[last_nl + 1 :]
                new_offset = offset + last_nl + 1
            elif len(raw) >= _ENGINE_LOG_CHUNK_BYTES:
                complete = raw
                tail = b""
                new_offset = offset + len(raw)
            else:
                complete = b""
                tail = raw
                new_offset = offset
        if complete:
            for line in complete.decode("utf-8", "replace").splitlines():
                fault = parse_ram_grow_fault(line)
                if fault:
                    self._log_fault = self._fault_info = fault
        if self._log_fault is None and tail:
            for line in tail.decode("utf-8", "replace").splitlines():
                fault = parse_ram_grow_fault(line)
                if fault:
                    self._log_fault = self._fault_info = fault
        return new_offset

    def detect_output_fault(self) -> tuple[bool, RamGrowFaultInfo | None]:
        """A forwarded line supplies context. Only a server exit report confirms the code."""
        with self._lock:
            fault = self._fault_info
            exited_86 = self._engine_exited_86
        if not exited_86:
            return False, None
        if fault is None:
            fault = self.check_engine_log_fault()
        return True, fault

    def poll(self) -> int | None:
        return self.proc.poll()

    def wait(self, timeout: float | None = None) -> int:
        rc = self.proc.wait(timeout=timeout)
        self._join_readers(timeout=1.0)
        return rc

    def _join_readers(self, timeout: float = 1.0) -> None:
        deadline = time.monotonic() + timeout
        for t in self._threads:
            rem = max(0.0, deadline - time.monotonic())
            t.join(timeout=rem)

    def terminate_tree(self, grace_s: float = 3.0) -> int | None:
        """Attempt graceful shutdown first, then force-terminate the entire process tree."""
        if self.proc.poll() is None:
            if sys.platform == "win32":
                if grace_s > 0:
                    ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
                    sent_graceful = False
                    if ctrl_break is not None:
                        try:
                            os.kill(self.pid, ctrl_break)
                            sent_graceful = True
                        except OSError:
                            pass
                    if sent_graceful:
                        try:
                            self.proc.wait(timeout=min(grace_s, 3.0))
                        except subprocess.TimeoutExpired:
                            pass
                if self.proc.poll() is None:
                    try:
                        self.proc.terminate()
                    except OSError:
                        pass
                    try:
                        self.proc.wait(timeout=min(max(grace_s, 0.5), 2.0))
                    except subprocess.TimeoutExpired:
                        pass
            else:
                if grace_s > 0:
                    killpg = getattr(os, "killpg", None)
                    if killpg is not None:
                        try:
                            killpg(self.pid, signal.SIGTERM)
                        except (ProcessLookupError, PermissionError, OSError):
                            try:
                                self.proc.terminate()
                            except OSError:
                                pass
                    else:
                        try:
                            self.proc.terminate()
                        except OSError:
                            pass
                    try:
                        self.proc.wait(timeout=grace_s)
                    except subprocess.TimeoutExpired:
                        pass
        if self._job is not None:
            self._job.close()
        elif sys.platform != "win32":
            killpg = getattr(os, "killpg", None)
            sigkill = getattr(signal, "SIGKILL", None)
            if killpg is not None and sigkill is not None:
                try:
                    killpg(self.pid, sigkill)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        if self.proc.poll() is None:
            try:
                self.proc.kill()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        self._join_readers(timeout=1.0)
        return self.proc.poll()

    def close(self) -> None:
        if self._job is not None:
            self._job.close()
        if self.proc.poll() is None:
            try:
                self.proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        self._join_readers(timeout=1.0)


class PidWatcher:
    """Read-only PID exit monitor for `attach` mode (never terminates the watched process)."""

    def __init__(self, pid: int) -> None:
        if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= 0xffffffff:
            raise ValueError(f"pid must be a positive integer, got {pid!r}")
        self.pid = pid
        self._lock = threading.Lock()
        self._k32 = _get_kernel32()
        handle = self._k32.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            raise OSError(f"OpenProcess({pid}) failed (Win32 error {err}); process may not exist")
        self._handle: int | None = int(handle)

    def is_alive(self) -> bool:
        with self._lock:
            return self._handle is not None and self._k32.WaitForSingleObject(
                ctypes.c_void_p(self._handle), 0
            ) == _WAIT_TIMEOUT

    def exit_code(self) -> int | None:
        with self._lock:
            if self._handle is None:
                return None
            code = ctypes.c_uint32(0)
            ok = self._k32.GetExitCodeProcess(ctypes.c_void_p(self._handle), ctypes.byref(code))
            if not ok:
                return None
            val = int(code.value)
            return None if val == _STILL_ACTIVE else val

    def close(self) -> None:
        with self._lock:
            if self._handle is not None:
                h = self._handle
                self._handle = None
                self._k32.CloseHandle(ctypes.c_void_p(h))

    def __enter__(self) -> PidWatcher:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
