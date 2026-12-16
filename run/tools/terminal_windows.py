"""Native Windows pseudoconsole. The worker drains output while closing HPCON."""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from contextlib import ExitStack
from functools import cache
import os
import subprocess


class _Startup(c.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
        ("geometry", w.DWORD * 8), ("show", w.WORD), ("reserved_size", w.WORD),
        ("reserved_data", w.LPVOID), ("stdin", w.HANDLE), ("stdout", w.HANDLE),
        ("stderr", w.HANDLE), ("attributes", w.LPVOID),
    ]


class _Process(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


@cache
def _api(name, result, *args):
    func = getattr(c.WinDLL("kernel32", use_last_error=True), name)
    func.argtypes = args
    func.restype = result
    return func


def _check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def _size(cols, rows):
    # COORD is a pair of signed 16-bit integers passed by value.
    return cols | (rows << 16)


def _file(handle, read):
    import msvcrt

    try:
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | (os.O_RDONLY if read else os.O_WRONLY))
    except BaseException:
        _close(handle)
        raise
    return os.fdopen(fd, "rb" if read else "wb", buffering=0)


_close = _api("CloseHandle", w.BOOL, w.HANDLE)


class WindowsTerminal:
    stderr = None
    returncode: int | None = None

    def __init__(self, command: str | list[str], cwd, env, cols, rows):
        self._resources = ExitStack()
        self._console = w.HANDLE()
        with ExitStack() as temp, ExitStack() as resources:
            pipe = _api("CreatePipe", w.BOOL, w.PHANDLE, w.PHANDLE, w.LPVOID, w.DWORD)
            reader, writer = w.HANDLE(), w.HANDLE()
            _check(pipe(c.byref(reader), c.byref(writer), None, 0))
            input_handle = reader.value
            temp.callback(_close, input_handle)
            self.stdin = resources.enter_context(_file(writer.value, False))
            reader, writer = w.HANDLE(), w.HANDLE()
            _check(pipe(c.byref(reader), c.byref(writer), None, 0))
            temp.callback(_close, writer.value)
            self.stdout = resources.enter_context(_file(reader.value, True))
            create = _api("CreatePseudoConsole", w.LONG, w.DWORD, w.HANDLE, w.HANDLE, w.DWORD, w.PHANDLE)
            hr = create(_size(cols, rows), input_handle, writer, 0, c.byref(self._console))
            if hr:
                raise c.WinError(hr)
            resources.callback(self.finish_output)
            size = c.c_size_t()
            init = _api("InitializeProcThreadAttributeList", w.BOOL, w.LPVOID, w.DWORD, w.DWORD, w.LPVOID)
            init(None, 1, 0, c.byref(size))
            buf = c.create_string_buffer(size.value)
            _check(init(buf, 1, 0, c.byref(size)))
            temp.callback(_api("DeleteProcThreadAttributeList", None, w.LPVOID), buf)
            update = _api("UpdateProcThreadAttribute", w.BOOL, w.LPVOID, w.DWORD, c.c_size_t,
                          w.LPVOID, c.c_size_t, w.LPVOID, w.LPVOID)
            _check(update(buf, 0, 0x20016, self._console, c.sizeof(w.HANDLE), None, None))
            startup = _Startup(cb=c.sizeof(_Startup), attributes=c.addressof(buf))
            info = _Process()
            launch = _api("CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, w.LPVOID, w.LPVOID,
                          w.BOOL, w.DWORD, w.LPVOID, w.LPCWSTR, w.LPVOID, w.LPVOID)
            line = command if isinstance(command, str) else subprocess.list2cmdline(command)
            if "\0" in line or any("\0" in key + value for key, value in (env or {}).items()):
                raise ValueError("终端命令和环境变量不能含 NUL")
            block = None if env is None else c.create_unicode_buffer(
                "".join(f"{key}={env[key]}\0" for key in sorted(env, key=str.upper)) + "\0"
            )
            # EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
            # Even with bInheritHandles=False Windows may copy the worker's redirected
            # standard streams. This dedicated worker has no other threads at launch.
            get_std = _api("GetStdHandle", w.HANDLE, w.DWORD)
            set_std = _api("SetStdHandle", w.BOOL, w.DWORD, w.HANDLE)
            with ExitStack() as restore:
                for index in (-10, -11, -12):
                    restore.callback(set_std, index, get_std(index))
                    _check(set_std(index, None))
                _check(launch(None, c.create_unicode_buffer(line), None, None, False, 0x80400,
                              block, str(cwd), c.byref(startup), c.byref(info)))
            _close(info.thread)
            self.pid, self._handle = info.pid, info.process
            resources.callback(_close, info.process)
            self._resources = resources.pop_all()

    def resize(self, cols, rows):
        resize = _api("ResizePseudoConsole", w.LONG, w.HANDLE, w.DWORD)
        hr = resize(self._console, _size(cols, rows))
        if hr:
            raise c.WinError(hr)

    def wait(self, timeout=None):
        if self.returncode is None:
            wait = _api("WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
            result = wait(self._handle, 0xFFFFFFFF if timeout is None else int(timeout * 1000))
            if result == 258:
                raise subprocess.TimeoutExpired("ConPTY", timeout or 0)
            _check(result == 0)
            code = w.DWORD()
            _check(_api("GetExitCodeProcess", w.BOOL, w.HANDLE, w.LPDWORD)(self._handle, c.byref(code)))
            self.returncode = code.value
        return self.returncode

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def kill(self):
        _check(_api("TerminateProcess", w.BOOL, w.HANDLE, w.UINT)(self._handle, 1))

    def finish_output(self):
        if self._console:
            handle, self._console = self._console, w.HANDLE()
            _api("ClosePseudoConsole", None, w.HANDLE)(handle)

    def close(self):
        self._resources.close()
