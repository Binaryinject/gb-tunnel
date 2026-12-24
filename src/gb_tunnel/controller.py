"""Safe Pipi frpc tunnel status monitor, start/stop controller, and watcher helpers.

Operates on the user's pre-installed `%LOCALAPPDATA%\\GeminiBridge\\pipi-tunnel`
directory without reading or printing any certificates, keys, or tokens.
"""

from __future__ import annotations

import logging
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from gb_core.win_proc import hidden_startupinfo, win_creationflags

log = logging.getLogger(__name__)

ADMIN_PORT = 17446
WINDOW_WATCH_MUTEX = "Local\\GeminiBridgePipiWindowWatch"
_SYNCHRONIZE = 0x00100000


def tunnel_dir(state_dir: Path) -> Path:
    return state_dir / "pipi-tunnel"


def watcher_script_path(state_dir: Path) -> Path:
    return tunnel_dir(state_dir) / "watch_gemini_window.pyw"


def is_installed(state_dir: Path) -> bool:
    d = tunnel_dir(state_dir)
    return (d / "installed").is_file() and (d / "frpc.exe").is_file() and (d / "quic.toml").is_file()


def _port_open(port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False


def is_window_watcher_running() -> bool:
    """Zero-overhead Win32 named mutex check for watch_gemini_window.pyw."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenMutexW(_SYNCHRONIZE, False, WINDOW_WATCH_MUTEX)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False


def format_watcher_status_label(installed: bool, running: bool, last_check: str | None = None) -> str:
    if not installed:
        return "窗口监听: 未安装"
    base = f"窗口监听: {'运行中' if running else '未启动'}"
    return f"{base}  ·  {last_check}" if last_check else base


def format_check_outcome(line: str) -> str:
    raw = (line or "").strip()
    if raw.startswith("healthy:"):
        return "链路正常"
    if raw.startswith("would_recover:"):
        return "检测到待恢复"
    if raw.startswith("timeout:"):
        return "探测超时(已保留进程)"
    if raw.startswith("skipped:"):
        return "已跳过"
    if raw.startswith("recovered:"):
        return "已恢复"
    return "检测异常"


class TunnelController:
    """Thread-safe controller with non-blocking cached state for HUD & tray."""

    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self._lock = threading.Lock()
        self._busy = False
        self._state = "unknown"  # online | offline | starting | stopping | missing
        self._last_check = 0.0

    def status(self, *, force: bool = False) -> str:
        with self._lock:
            if self._busy:
                return self._state
            now = time.monotonic()
            if not force and self._state != "unknown" and now - self._last_check < 2.0:
                return self._state
        if not is_installed(self.state_dir):
            st = "missing"
        else:
            st = "online" if _port_open(ADMIN_PORT) else "offline"
        with self._lock:
            if not self._busy:
                self._state = st
                self._last_check = time.monotonic()
            return self._state

    def label_zh(self) -> str:
        st = self.status()
        return {
            "online": "在线",
            "offline": "离线",
            "starting": "启动中…",
            "stopping": "停止中…",
            "missing": "未安装",
        }.get(st, "检测中")

    def start_async(self, mode: str = "quic", on_change=None) -> bool:
        if mode not in ("quic", "tcp"):
            raise ValueError("Tunnel mode must be 'quic' or 'tcp'.")
        if not is_installed(self.state_dir):
            return False
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            self._state = "starting"
        if on_change:
            on_change()

        def _worker() -> None:
            d = tunnel_dir(self.state_dir)
            cfg = f"{mode}.toml"
            try:
                if not (d / cfg).is_file():
                    cfg = "quic.toml"
                if not _port_open(ADMIN_PORT):
                    subprocess.Popen(
                        [str(d / "frpc.exe"), "-c", cfg],
                        cwd=str(d),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        startupinfo=hidden_startupinfo(),
                        creationflags=win_creationflags(),
                    )
                for _ in range(16):
                    time.sleep(0.5)
                    if _port_open(ADMIN_PORT):
                        break
            except Exception:
                log.warning("Failed starting Pipi tunnel", exc_info=True)
            finally:
                final = "online" if _port_open(ADMIN_PORT) else "offline"
                with self._lock:
                    self._busy = False
                    self._state = final
                    self._last_check = time.monotonic()
                if on_change:
                    on_change()

        threading.Thread(target=_worker, name="GbTunnelStart", daemon=True).start()
        return True

    def stop_async(self, on_change=None) -> bool:
        if not is_installed(self.state_dir):
            return False
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            self._state = "stopping"
        if on_change:
            on_change()

        def _worker() -> None:
            d = tunnel_dir(self.state_dir)
            try:
                if _port_open(ADMIN_PORT):
                    subprocess.run(
                        [str(d / "frpc.exe"), "stop", "-c", "quic.toml", "--api-timeout", "4s"],
                        cwd=str(d),
                        capture_output=True,
                        timeout=8,
                        startupinfo=hidden_startupinfo(),
                        creationflags=win_creationflags(),
                    )
                for _ in range(12):
                    if not _port_open(ADMIN_PORT):
                        break
                    time.sleep(0.35)
            except Exception:
                log.warning("Failed stopping Pipi tunnel", exc_info=True)
            finally:
                final = "online" if _port_open(ADMIN_PORT) else "offline"
                with self._lock:
                    self._busy = False
                    self._state = final
                    self._last_check = time.monotonic()
                if on_change:
                    on_change()

        threading.Thread(target=_worker, name="GbTunnelStop", daemon=True).start()
        return True

    def toggle_async(self, on_change=None) -> bool:
        st = self.status(force=True)
        if st == "online":
            return self.stop_async(on_change=on_change)
        if st == "offline":
            return self.start_async("quic", on_change=on_change)
        return False


def format_tunnel_color(status: str, light: bool) -> str:
    if status == "online":
        return "#1d7a4a" if light else "#6fd8a0"
    if status in ("starting", "stopping"):
        return "#9f5900" if light else "#f5c96e"
    return "#c5221f" if light else "#f48c84"
