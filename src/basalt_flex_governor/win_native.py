"""Windows-only native handle ownership for key export and suspended launch."""
from __future__ import annotations

import _winapi as win
import ctypes as ct
import msvcrt
import os
import subprocess
import threading
from contextlib import ExitStack
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPWSTR, LPCWSTR, LPVOID
from pathlib import Path
from typing import Callable

kernel = ct.WinDLL("kernel32", use_last_error=True)
adv = ct.WinDLL("advapi32", use_last_error=True)


class SecurityAttributes(ct.Structure):
    _fields_ = [("length", DWORD), ("descriptor", LPVOID), ("inherit", BOOL)]


def _bind(fn, result, *args):
    fn.restype, fn.argtypes = result, args
    return fn


ptr = ct.POINTER
_open_token = _bind(adv.OpenProcessToken, BOOL, HANDLE, DWORD, ptr(HANDLE))
_token_info = _bind(adv.GetTokenInformation, BOOL, HANDLE, DWORD, LPVOID, DWORD, ptr(DWORD))
_sid_string = _bind(adv.ConvertSidToStringSidW, BOOL, LPVOID, ptr(LPWSTR))
_descriptor = _bind(adv.ConvertStringSecurityDescriptorToSecurityDescriptorW, BOOL,
                    LPCWSTR, DWORD, ptr(LPVOID), ptr(DWORD))
_free = _bind(kernel.LocalFree, LPVOID, LPVOID)
_create = _bind(kernel.CreateFileW, HANDLE, LPCWSTR, DWORD, DWORD, ptr(SecurityAttributes), DWORD, DWORD, HANDLE)
_write = _bind(kernel.WriteFile, BOOL, HANDLE, LPVOID, DWORD, ptr(DWORD), LPVOID)
_resume = _bind(kernel.ResumeThread, DWORD, HANDLE)


def _check(ok):
    if not ok:
        raise ct.WinError(ct.get_last_error())


def current_sid() -> str:
    token, size, sid = HANDLE(), DWORD(), LPWSTR()
    _check(_open_token(win.GetCurrentProcess(), 8, ct.byref(token)))  # TOKEN_QUERY
    try:
        _token_info(token, 1, None, 0, ct.byref(size))  # TokenUser
        _check(size.value)
        buf = ct.create_string_buffer(size.value)
        _check(_token_info(token, 1, buf, size, ct.byref(size)))
        _check(_sid_string(LPVOID.from_buffer(buf), ct.byref(sid)))
        try:
            return sid.value
        finally:
            _free(sid)
    finally:
        win.CloseHandle(token.value)


def create_key(path: Path, data: bytes) -> None:
    sd = LPVOID()
    _check(_descriptor(f"D:P(A;;FA;;;{current_sid()})", 1, ct.byref(sd), None))
    try:
        attrs = SecurityAttributes(ct.sizeof(SecurityAttributes), sd, False)
        handle = _create(str(path), 0x40000000, 0, ct.byref(attrs), 1, 0x80, None)
        if handle == HANDLE(-1).value:
            error = ct.get_last_error()
            if error in (80, 183):
                raise FileExistsError(str(path))
            raise ct.WinError(error)
    finally:
        _free(sd)
    try:
        try:
            written = DWORD()
            _check(_write(handle, data, len(data), ct.byref(written), None))
            if written.value != len(data):
                raise OSError("short key write")
        finally:
            win.CloseHandle(handle)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


class SuspendedChild:
    """CPython's _winapi wraps CreateProcessW and preserves the primary thread handle."""

    def __init__(self, cmd: list[str], cwd: str | None, env: dict | None, assign: Callable[[int], None]):
        self._lock = threading.RLock()
        self.returncode = None
        with ExitStack() as readers, ExitStack() as startup:
            def pipe():
                read, write = win.CreatePipe(None, 0)
                startup.callback(win.CloseHandle, write)
                try:
                    fd = msvcrt.open_osfhandle(read, os.O_RDONLY | os.O_BINARY)
                except BaseException:
                    win.CloseHandle(read)
                    raise
                stream = readers.enter_context(open(fd, encoding="utf-8", errors="replace"))
                os.set_handle_inheritable(read, False)
                os.set_handle_inheritable(write, True)
                return stream, write

            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESTDHANDLES
            self.stdout, si.hStdOutput = pipe()
            self.stderr, si.hStdError = pipe()
            null = startup.enter_context(open(os.devnull, "rb"))
            si.hStdInput = msvcrt.get_osfhandle(null.fileno())
            os.set_handle_inheritable(si.hStdInput, True)
            si.lpAttributeList = {"handle_list": [si.hStdInput, si.hStdOutput, si.hStdError]}
            flags = 0x00000004 | subprocess.CREATE_NEW_PROCESS_GROUP  # CREATE_SUSPENDED
            process, thread, self.pid, _ = win.CreateProcess(
                None, subprocess.list2cmdline(cmd), None, None, True, flags, env, cwd, si
            )
            self._handle = process
            try:
                startup.callback(win.CloseHandle, thread)
                assign(process)
                _check(_resume(thread) == 1)
            except BaseException:
                try:
                    win.TerminateProcess(process, 1)
                    win.WaitForSingleObject(process, win.INFINITE)
                finally:
                    win.CloseHandle(process)
                raise
            readers.pop_all()  # Each pump owns its stream until EOF.

    def poll(self):
        with self._lock:
            if self.returncode is None and win.WaitForSingleObject(self._handle, 0) == 0:
                self.returncode = win.GetExitCodeProcess(self._handle)
                win.CloseHandle(self._handle)
            return self.returncode

    def wait(self, timeout=None):
        with self._lock:
            if self.returncode is None:
                ms = win.INFINITE if timeout is None else max(0, int(timeout * 1000))
                if win.WaitForSingleObject(self._handle, ms) == win.WAIT_TIMEOUT:
                    raise subprocess.TimeoutExpired("child", timeout)
            return self.poll()

    def terminate(self):
        with self._lock:
            if self.poll() is None:
                win.TerminateProcess(self._handle, 1)

    kill = terminate
