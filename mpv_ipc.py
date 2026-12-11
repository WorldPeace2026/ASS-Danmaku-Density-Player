"""Minimal mpv JSON IPC client over named pipe (Windows) / Unix socket."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, List, Optional


def find_mpv_exe(tool_dir: Path) -> Optional[Path]:
    """Locate mpv.exe next to the tool or on PATH."""
    candidates = [
        tool_dir / "mpv" / "mpv.exe",
        tool_dir / "mpv.exe",
    ]
    mpv_root = tool_dir / "mpv"
    if mpv_root.is_dir():
        for p in mpv_root.rglob("mpv.exe"):
            candidates.append(p)
    for c in candidates:
        if c.is_file():
            return c
    for part in os.environ.get("PATH", "").split(os.pathsep):
        p = Path(part) / "mpv.exe"
        if p.is_file():
            return p
    return None


class MpvPlayer:
    """Launch mpv and talk via --input-ipc-server."""

    def __init__(self, mpv_exe: Path) -> None:
        self.mpv_exe = mpv_exe
        self.proc: Optional[subprocess.Popen] = None
        self.ipc_path: Optional[str] = None
        self._req_id = 0
        self._lock = threading.Lock()
        self._sock: Any = None

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(
        self,
        video: Path,
        *,
        danmaku_ass: Optional[Path] = None,
        subtitle_srt: Optional[Path] = None,
        extra_args: Optional[List[str]] = None,
    ) -> None:
        self.stop()
        pipe_name = f"mpv-danmaku-{os.getpid()}-{int(time.time())}"
        if sys.platform == "win32":
            self.ipc_path = rf"\\.\pipe\{pipe_name}"
        else:
            self.ipc_path = str(Path(tempfile.gettempdir()) / f"{pipe_name}.sock")

        args = [
            str(self.mpv_exe),
            "--force-window=yes",
            "--keep-open=yes",
            f"--input-ipc-server={self.ipc_path}",
            "--osc=yes",
            "--idle=no",
        ]
        if danmaku_ass and danmaku_ass.is_file():
            args.append(f"--sub-file={danmaku_ass}")
        if subtitle_srt and subtitle_srt.is_file():
            args.append(f"--sub-file={subtitle_srt}")
        if extra_args:
            args.extend(extra_args)
        args.append(str(video))

        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]

        self.proc = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        self._connect_ipc(timeout=10.0)

    def _connect_ipc(self, timeout: float = 10.0) -> None:
        deadline = time.time() + timeout
        last_err: Optional[Exception] = None
        while time.time() < deadline:
            if not self.running:
                raise RuntimeError("mpv exited before IPC was ready")
            try:
                if sys.platform == "win32":
                    sock = _WinPipeSocket(self.ipc_path or "")
                else:
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    sock.connect(self.ipc_path or "")
                sock.settimeout(2.0)
                self._sock = sock
                return
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                time.sleep(0.15)
        raise RuntimeError(f"Failed to connect mpv IPC: {last_err}")

    def command(self, *cmd: Any) -> Any:
        if self._sock is None:
            raise RuntimeError("mpv IPC not connected")
        with self._lock:
            self._req_id += 1
            req_id = self._req_id
            payload = json.dumps({"command": list(cmd), "request_id": req_id}) + "\n"
            self._sock.sendall(payload.encode("utf-8"))
            buf = b""
            deadline = time.time() + 3.0
            while time.time() < deadline:
                chunk = self._sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if msg.get("request_id") == req_id:
                        if msg.get("error") not in (None, "success"):
                            raise RuntimeError(f"mpv error: {msg.get('error')}")
                        return msg.get("data")
            raise TimeoutError("mpv IPC response timeout")

    def set_property(self, name: str, value: Any) -> None:
        self.command("set_property", name, value)

    def reload_subs(self) -> None:
        """Reload external subtitle files after overwriting on disk."""
        self.command("sub-reload")

    def pause(self, paused: bool = True) -> None:
        self.set_property("pause", paused)

    def stop(self) -> None:
        if self._sock is not None:
            try:
                # Best-effort quit via IPC
                try:
                    self.command("quit")
                except Exception:
                    pass
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None


class _WinPipeSocket:
    """Socket-like wrapper around a Win32 named pipe HANDLE."""

    def __init__(self, pipe_path: str) -> None:
        import ctypes
        from ctypes import wintypes

        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        GENERIC_READ = 0x80000000
        GENERIC_WRITE = 0x40000000
        OPEN_EXISTING = 3

        CreateFileW = self._kernel32.CreateFileW
        CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        CreateFileW.restype = wintypes.HANDLE

        handle = CreateFileW(
            pipe_path,
            GENERIC_READ | GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if handle is None or handle == wintypes.HANDLE(-1).value:
            raise OSError(ctypes.get_last_error(), f"CreateFile failed for {pipe_path}")

        self._handle = handle
        self._timeout = 2.0

        self._ReadFile = self._kernel32.ReadFile
        self._ReadFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        self._ReadFile.restype = wintypes.BOOL

        self._WriteFile = self._kernel32.WriteFile
        self._WriteFile.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        ]
        self._WriteFile.restype = wintypes.BOOL

        self._CloseHandle = self._kernel32.CloseHandle
        self._CloseHandle.argtypes = [wintypes.HANDLE]
        self._CloseHandle.restype = wintypes.BOOL

        self._PeekNamedPipe = self._kernel32.PeekNamedPipe
        self._PeekNamedPipe.argtypes = [
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._PeekNamedPipe.restype = wintypes.BOOL

    def settimeout(self, value: float) -> None:
        self._timeout = value

    def sendall(self, data: bytes) -> None:
        import ctypes
        from ctypes import wintypes

        buf = (ctypes.c_char * len(data)).from_buffer_copy(data)
        written = wintypes.DWORD(0)
        ok = self._WriteFile(self._handle, buf, len(data), ctypes.byref(written), None)
        if not ok:
            raise OSError("WriteFile to mpv pipe failed")

    def recv(self, n: int) -> bytes:
        import ctypes
        from ctypes import wintypes

        deadline = time.time() + self._timeout
        while time.time() < deadline:
            avail = wintypes.DWORD(0)
            self._PeekNamedPipe(
                self._handle, None, 0, None, ctypes.byref(avail), None
            )
            if avail.value > 0:
                size = min(n, avail.value)
                buf = (ctypes.c_char * size)()
                read = wintypes.DWORD(0)
                ok = self._ReadFile(self._handle, buf, size, ctypes.byref(read), None)
                if not ok:
                    raise OSError("ReadFile from mpv pipe failed")
                return bytes(buf[: read.value])
            time.sleep(0.02)
        raise TimeoutError("pipe recv timeout")

    def close(self) -> None:
        try:
            self._CloseHandle(self._handle)
        except Exception:
            pass
