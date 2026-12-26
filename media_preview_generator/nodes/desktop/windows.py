"""What the icon asks of Windows: the logon entry, the boot task, processes, the one-icon lock and dialogs.

The names here are the installer's (``nodes/windows/_common.ps1``); ``tests/nodes/test_tray_windows_installer.py``
keeps them equal.
"""

from __future__ import annotations

import os
import subprocess  # nosec B404 - schtasks and the node's own logon command
import sys

if sys.platform != "win32":
    raise ImportError("The tray runs on Windows only.")

import ctypes
import socket
import struct
import winreg
from ctypes import wintypes

from .node import LISTENER_NONE, LISTENER_OTHER, LISTENER_OWN, LISTENER_UNREADABLE, listening_pids

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "MediaPreviewGeneratorPlexDbNode"
TASK_NAME = "Media Preview Generator Plex database node ({user})"
TASK_MARKER = "starts-at-boot"
# The windowed node only: PlexDbNode-debug.exe may be a loudness undo under way, which Quit mustn't cut off.
NODE_PROGRAM = "plexdbnode.exe"
# Either may hold the port: the debug one is for watching the node start by hand.
LISTENING_PROGRAMS = (NODE_PROGRAM, "plexdbnode-debug.exe")
MUTEX_NAME = r"Local\MediaPreviewGeneratorNodeTray"

_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_SNAPSHOT_PROCESSES = 0x2
_ERROR_ALREADY_EXISTS = 183
_MB_ICONWARNING = 0x30
_AF_INET = 2
_TCP_TABLE_OWNER_PID_LISTENER = 3
_ERROR_INSUFFICIENT_BUFFER = 122


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
_kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
_kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
_kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
_kernel32.OpenProcess.restype = wintypes.HANDLE
_kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_kernel32.QueryFullProcessImageNameW.argtypes = (
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
)
_kernel32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
_kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
_kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
_kernel32.CreateMutexW.restype = wintypes.HANDLE
_kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)

# Held for the process's life; Windows frees it when the process ends.
_mutex: int | None = None


def first_in_this_session() -> bool:
    """Take the one-icon lock of this sign-in session; False when another icon holds it."""
    global _mutex
    _mutex = _kernel32.CreateMutexW(None, False, MUTEX_NAME)
    return ctypes.get_last_error() != _ERROR_ALREADY_EXISTS


def show_message(title: str, text: str) -> None:
    ctypes.WinDLL("user32").MessageBoxW(None, text, title, _MB_ICONWARNING)


def open_file(path: str) -> None:
    """Open a text file with the user's program for it, else Notepad."""
    try:
        os.startfile(path)  # nosec B606
    except OSError:
        subprocess.Popen([os.path.join(os.environ["SystemRoot"], "notepad.exe"), path])  # nosec B603


def _image_path(pid: int) -> str:
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        found = _kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size))
        return buffer.value if found else ""
    finally:
        _kernel32.CloseHandle(handle)


def _listening_rows() -> list[tuple[str, int, int]]:
    """Every listening IPv4 socket as ``(address, port, pid)`` (GetExtendedTcpTable, which needs no rights)."""
    table = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    table.restype = wintypes.DWORD
    table.argtypes = (
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
        wintypes.ULONG,
        ctypes.c_int,
        wintypes.ULONG,
    )
    size = wintypes.DWORD(0)
    buffer = None
    for _attempt in range(4):  # it can grow between the two calls
        result = table(buffer, ctypes.byref(size), False, _AF_INET, _TCP_TABLE_OWNER_PID_LISTENER, 0)
        if result != _ERROR_INSUFFICIENT_BUFFER:
            break
        buffer = ctypes.create_string_buffer(size.value)
    if result or buffer is None:
        return []
    raw = buffer.raw
    (count,) = struct.unpack_from("<I", raw, 0)
    rows = []
    for index in range(count):
        # MIB_TCPROW_OWNER_PID: state, local address, local port (network order), remote address, port, pid.
        _state, address, port, _remote, _remote_port, pid = struct.unpack_from("<6I", raw, 4 + 24 * index)
        rows.append((socket.inet_ntoa(struct.pack("<I", address)), socket.ntohs(port & 0xFFFF), pid))
    return rows


def _schtasks(*arguments: str) -> str:
    """Run one Task Scheduler command: "" when it worked, else what it said."""
    program = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "schtasks.exe")
    try:
        done = subprocess.run(  # nosec B603 - a fixed program and the installer's task name
            [program, *arguments],
            capture_output=True,
            timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{exc}."
    if done.returncode == 0:
        return ""
    said = done.stderr.decode("oem", errors="replace").strip().removeprefix("ERROR:").strip()
    return said or f"Task Scheduler answered {done.returncode}."


class WindowsSystem:
    """:class:`~.node.System` for the node installed in ``install_dir``."""

    def __init__(self, install_dir: str, user: str) -> None:
        self.install_dir = install_dir
        self.task = TASK_NAME.format(user=user)

    def logon_command(self) -> str | None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                value, _kind = winreg.QueryValueEx(key, RUN_VALUE)
        except OSError:
            return None
        return value if isinstance(value, str) and value.strip() else None

    def has_boot_task(self) -> bool:
        # A task registered from an elevated prompt may be hidden from this user: the installer's marker says it.
        if os.path.exists(os.path.join(self.install_dir, TASK_MARKER)):
            return True
        return not _schtasks("/Query", "/TN", self.task)

    def listener(self, port: int) -> str:
        pids = listening_pids(_listening_rows(), port)
        if not pids:
            return LISTENER_NONE
        folder = os.path.abspath(self.install_dir)
        own = {os.path.normcase(os.path.join(folder, name)) for name in LISTENING_PROGRAMS}
        programs = [os.path.normcase(_image_path(pid)) for pid in pids]
        if all(program in own for program in programs):
            return LISTENER_OWN
        return LISTENER_UNREADABLE if not all(programs) else LISTENER_OTHER

    def own_processes(self) -> list[int]:
        folder = os.path.normcase(os.path.abspath(self.install_dir)) + os.sep
        snapshot = _kernel32.CreateToolhelp32Snapshot(_SNAPSHOT_PROCESSES, 0)
        if snapshot == wintypes.HANDLE(-1).value:
            return []
        found = []
        entry = _ProcessEntry(dwSize=ctypes.sizeof(_ProcessEntry))
        try:
            more = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                if entry.szExeFile.lower() == NODE_PROGRAM:
                    if os.path.normcase(_image_path(entry.th32ProcessID)).startswith(folder):
                        found.append(entry.th32ProcessID)
                more = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        finally:
            _kernel32.CloseHandle(snapshot)
        return found

    def kill(self, pid: int) -> None:
        handle = _kernel32.OpenProcess(_PROCESS_TERMINATE | _SYNCHRONIZE, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if pid in self.own_processes():  # else it ended by itself
                raise ctypes.WinError(error)
            return
        try:
            if not _kernel32.TerminateProcess(handle, 1):
                raise ctypes.WinError(ctypes.get_last_error())
            _kernel32.WaitForSingleObject(handle, 5000)
        finally:
            _kernel32.CloseHandle(handle)

    def spawn(self, command: str) -> None:
        # One string, as Windows runs a Run value: no shell, and the entry's own quoting stands. The reset makes the
        # node a program of its own to PyInstaller, not a child that shares this one's unpacked state.
        subprocess.Popen(  # nosec B603 - the command the installer wrote for this user
            command,
            cwd=self.install_dir,
            env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def run_task(self) -> str:
        return _schtasks("/Run", "/TN", self.task)

    def end_task(self) -> str:
        return _schtasks("/End", "/TN", self.task)
