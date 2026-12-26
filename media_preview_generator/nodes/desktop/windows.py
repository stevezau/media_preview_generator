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
import uuid
import winreg
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "MediaPreviewGeneratorPlexDbNode"
TASK_NAME = "Media Preview Generator Plex database node ({user})"
TASK_MARKER = "starts-at-boot"
# The windowed node only: PlexDbNode-debug.exe may be a loudness undo under way, which Quit mustn't cut off.
NODE_PROGRAM = "plexdbnode.exe"
MUTEX_NAME = r"Local\MediaPreviewGeneratorNodeTray"

_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_SNAPSHOT_PROCESSES = 0x2
_ERROR_ALREADY_EXISTS = 183
_MB_ICONWARNING = 0x30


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


class _Variant(ctypes.Structure):
    # An empty VARIANT (VT_EMPTY) is all this passes.
    _fields_ = [("vt", wintypes.WORD), ("reserved", wintypes.WORD * 3), ("data", ctypes.c_void_p * 2)]


_CLSID_TASK_SCHEDULER = "0f87369f-a4e5-4cfc-bd3e-73e6154572dd"
_IID_TASK_SERVICE = "2faba4c7-4da9-4013-9697-20cc3fd40f85"
_TASK_STATE_RUNNING = 4
_CLSCTX_INPROC_SERVER = 0x1


def _guid(text: str) -> ctypes.Array:
    return (ctypes.c_char * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _table(interface: ctypes.c_void_p) -> Any:
    """A COM interface's table of methods."""
    return ctypes.cast(interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents


def _call(interface: ctypes.c_void_p, index: int, types: tuple, *arguments: Any) -> None:
    """Call the method at ``index`` of a COM interface's table; OSError when it fails."""
    method = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *types)(_table(interface)[index])
    result = method(interface, *arguments)
    if result < 0:
        raise OSError(f"COM call {index} failed: {result & 0xFFFFFFFF:#010x}")


def _task_state(name: str) -> int:
    """Task Scheduler's own state number for a task, asked over COM: ``schtasks`` only prints it translated."""
    ole32, oleaut32 = ctypes.WinDLL("ole32"), ctypes.WinDLL("oleaut32")
    oleaut32.SysAllocString.restype = ctypes.c_void_p
    oleaut32.SysAllocString.argtypes = (wintypes.LPCWSTR,)
    oleaut32.SysFreeString.argtypes = (ctypes.c_void_p,)
    initialised = ole32.CoInitializeEx(None, 0) >= 0
    interfaces: list[ctypes.c_void_p] = []
    strings: list[int] = []

    def new() -> ctypes.c_void_p:
        interfaces.append(ctypes.c_void_p())
        return interfaces[-1]

    def bstr(text: str) -> int:
        strings.append(oleaut32.SysAllocString(text))
        return strings[-1]

    pointer = ctypes.POINTER(ctypes.c_void_p)
    try:
        service, folder, task = new(), new(), new()
        result = ole32.CoCreateInstance(
            _guid(_CLSID_TASK_SCHEDULER),
            None,
            _CLSCTX_INPROC_SERVER,
            _guid(_IID_TASK_SERVICE),
            ctypes.byref(service),
        )
        if result < 0:
            raise OSError(f"No Task Scheduler: {result & 0xFFFFFFFF:#010x}")
        # ITaskService::Connect (this PC, this user), ::GetFolder, ITaskFolder::GetTask, IRegisteredTask::get_State.
        empty = _Variant()
        _call(service, 10, (_Variant,) * 4, empty, empty, empty, empty)
        _call(service, 7, (ctypes.c_void_p, pointer), bstr("\\"), ctypes.byref(folder))
        _call(folder, 13, (ctypes.c_void_p, pointer), bstr(name), ctypes.byref(task))
        state = ctypes.c_int()
        _call(task, 9, (ctypes.POINTER(ctypes.c_int),), ctypes.byref(state))
        return state.value
    finally:
        release: Callable[..., Any] = ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)
        for interface in reversed(interfaces):
            if interface:
                release(_table(interface)[2])(interface)
        for string in strings:
            oleaut32.SysFreeString(string)
        if initialised:
            ole32.CoUninitialize()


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

    def task_running(self) -> bool | None:
        try:
            state = _task_state(self.task)
        except OSError:
            return None  # hidden from this user (registered from an elevated prompt), or no such task
        return None if state == 0 else state == _TASK_STATE_RUNNING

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
