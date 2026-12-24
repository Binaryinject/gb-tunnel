"""Watch Gemini desktop window activation and recover Bridge/Pipi tunnel on demand."""
import ctypes
from ctypes import wintypes
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import msvcrt
from pathlib import Path
import socket
import subprocess as sp
import sys
import threading
import time

import httpx
from gemini_bridge.desktop_ui import SingleInstanceGuard
from gemini_bridge.native_host import health

HERE = Path(__file__).resolve().parent
HOME = HERE.parent
PYTHONW = HOME / "install" / "venv" / "Scripts" / "pythonw.exe"
URL = "https://pipi-mcp.196663.xyz"
BRIDGE_PORT = 47646
FRPC_ADMIN_PORT = 17446
PROXY_NAME = "pipi-only"
FRPC_SHA256 = "2963409d1b4cdc60b00b36993fae695b2de2c5bebeafec6fdafc7b2c57094583"

DEBOUNCE_SECONDS = 0.8
HEALTHY_COOLDOWN_SECONDS = 15.0
TIMEOUT_COOLDOWN_SECONDS = 10.0
RECOVERY_COOLDOWN_SECONDS = 25.0
PROBE_TIMEOUT_SECONDS = 6.0

EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_MINIMIZEEND = 0x0017
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ALREADY_EXISTS = 183

LOG = logging.getLogger("bridge-window-watch")
_handler = RotatingFileHandler(
    HERE / "window-watch.log", maxBytes=131072, backupCount=2, encoding="utf-8"
)
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
LOG.addHandler(_handler)
LOG.setLevel(logging.INFO)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WINEVENTPROC = ctypes.WINFUNCTYPE(
    None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
    wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD,
)

user32.GetForegroundWindow.restype = wintypes.HWND
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.SetWinEventHook.argtypes = [
    wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, WINEVENTPROC,
    wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
]
user32.SetWinEventHook.restype = wintypes.HANDLE
user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
user32.UnhookWinEvent.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]

kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

def python_exe() -> str:
    return str(PYTHONW if PYTHONW.exists() else Path(sys.executable))


def listening(port: int) -> bool:
    try:
        with socket.socket() as sock:
            sock.settimeout(0.55)
            return sock.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False


def pipi_enabled() -> bool:
    try:
        prefs = json.loads((HOME / "desktop_prefs.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return (
        prefs.get("mode") == "serve"
        and prefs.get("authMode") == "oauth"
        and prefs.get("origin", "").rstrip("/") == URL
        and prefs.get("port") == BRIDGE_PORT
    )


def local_bridge_ok() -> bool:
    try:
        rt = json.loads((HOME / "runtime.json").read_text(encoding="utf-8-sig"))
        return (
            rt.get("authMode") == "oauth"
            and rt.get("port") == BRIDGE_PORT
            and rt.get("origin") == URL
            and health(HOME)[0] == URL
        )
    except (OSError, ValueError, KeyError):
        return False


def joint_start_busy() -> bool:
    try:
        with (HERE / "joint-start.lock").open("a+b") as lock:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            return False
    except OSError:
        return False


def verify_frpc_bin() -> bool:
    frpc = HERE / "frpc.exe"
    return frpc.is_file() and hashlib.sha256(frpc.read_bytes()).hexdigest() == FRPC_SHA256


def frpc_cmd(action: str, timeout: float = 8.0) -> sp.CompletedProcess:
    return sp.run(
        [str(HERE / "frpc.exe"), action, "-c", str(HERE / "quic.toml"), "--api-timeout", "4s"],
        cwd=HERE, capture_output=True, creationflags=sp.CREATE_NO_WINDOW, timeout=timeout,
    )


def stop_frpc() -> bool:
    if not listening(FRPC_ADMIN_PORT):
        return True
    if not (HERE / "installed").is_file() or not verify_frpc_bin():
        return False
    try:
        if frpc_cmd("status").returncode != 0:
            LOG.warning("frpc status failed; refusing to stop unknown process on port %s.", FRPC_ADMIN_PORT)
            return False
        if frpc_cmd("stop").returncode != 0:
            return False
        for _ in range(12):
            if not listening(FRPC_ADMIN_PORT):
                return True
            time.sleep(0.4)
    except (OSError, sp.SubprocessError) as exc:
        LOG.warning("stop_frpc error: %s", type(exc).__name__)
        return False
    return not listening(FRPC_ADMIN_PORT)


def tunnel_state() -> tuple[str, str]:
    """Return ('stopped' | 'running' | 'degraded', detail)."""
    if not listening(FRPC_ADMIN_PORT):
        return "stopped", "admin port not listening"
    try:
        result = frpc_cmd("status")
    except (OSError, sp.SubprocessError) as exc:
        return "degraded", f"status error: {type(exc).__name__}"
    if result.returncode != 0:
        return "degraded", f"status exit {result.returncode}"
    for line in result.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == PROXY_NAME:
            if parts[1].lower() == "running":
                return "running", f"{PROXY_NAME} running"
            return "degraded", f"{PROXY_NAME} status={parts[1]}"
    return "degraded", f"{PROXY_NAME} missing from status"

def probe_public(timeout: float = PROBE_TIMEOUT_SECONDS) -> tuple[str, str]:
    """Return ('ok' | 'upstream_down' | 'network_error', detail)."""
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            hz = client.get(URL + "/healthz")
            if hz.status_code != 200 or hz.content != b"ready\n":
                return "upstream_down", f"/healthz HTTP {hz.status_code}"
            meta = client.get(URL + "/.well-known/oauth-authorization-server")
            res = client.get(URL + "/.well-known/oauth-protected-resource/mcp")
            mcp = client.post(
                URL + "/mcp", json={},
                headers={"Accept": "application/json, text/event-stream"},
            )
            ok = (
                meta.status_code == 200
                and res.status_code == 200
                and meta.json().get("issuer", "").rstrip("/") == URL
                and res.json().get("resource", "").rstrip("/") == URL + "/mcp"
                and mcp.status_code == 401
            )
            if ok:
                return "ok", "verified"
            return (
                "upstream_down",
                f"oauth={meta.status_code} discovery={res.status_code} mcp={mcp.status_code}",
            )
    except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
        return "network_error", type(exc).__name__
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        return "network_error", type(exc).__name__


def run_helper(args: list[str], timeout: int) -> sp.CompletedProcess:
    return sp.run(
        [python_exe(), "-I", *args], cwd=HERE,
        creationflags=sp.CREATE_NO_WINDOW, capture_output=True, timeout=timeout,
    )


def start_tcp_fallback() -> bool:
    cfg = HERE / "tcp.toml"
    if not cfg.is_file() or not verify_frpc_bin():
        return False
    proc = sp.Popen(
        [str(HERE / "frpc.exe"), "-c", "tcp.toml"], cwd=HERE,
        stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
        creationflags=sp.CREATE_NO_WINDOW,
    )
    for _ in range(16):
        time.sleep(1)
        if proc.poll() is not None:
            return False
        if tunnel_state()[0] == "running":
            return True
    return False


def recover_via_joint_start(stop_stale_tunnel: bool) -> str:
    if stop_stale_tunnel and listening(FRPC_ADMIN_PORT):
        LOG.info("Stopping stale Pipi tunnel (Bridge left untouched).")
        if not stop_frpc():
            LOG.warning("stop_frpc failed; aborting tunnel restart to stay safe.")
            return "recovery_failed"

    LOG.info("Running start_bridge_pipi.pyw --login for recovery.")
    try:
        run_helper([str(HERE / "start_bridge_pipi.pyw"), "--login"], timeout=240)
    except (OSError, sp.SubprocessError) as exc:
        LOG.warning("start_bridge_pipi.pyw failed (%s).", type(exc).__name__)
        return "recovery_failed"

    status, detail = probe_public()
    if status == "ok":
        LOG.info("Recovery succeeded: public endpoint verified.")
        return "recovered"

    if local_bridge_ok() and listening(FRPC_ADMIN_PORT):
        LOG.warning("Public check still failed (%s: %s); trying clean TCP fallback.", status, detail)
        if stop_frpc() and start_tcp_fallback():
            status, detail = probe_public()
            if status == "ok":
                LOG.info("Recovery succeeded via TCP fallback.")
                return "recovered"
    LOG.error("Recovery did not verify public endpoint (%s: %s).", status, detail)
    return "recovery_failed"

def check_and_recover(dry_run: bool = False) -> tuple[str, str]:
    """Inspect local Bridge + Pipi tunnel + public endpoint and recover only what is broken."""
    if not pipi_enabled():
        return "skipped", "Pipi mode not active in desktop_prefs.json"
    if joint_start_busy():
        LOG.info("Joint startup lock is busy; skipping activation check.")
        return "skipped", "joint-start.lock busy"

    bridge_running = SingleInstanceGuard.is_running(HOME)
    bridge_port = listening(BRIDGE_PORT)
    local_ok = local_bridge_ok()

    # Case 1: Bridge completely down -> safe to launch via joint starter.
    if not bridge_running and not bridge_port:
        if dry_run:
            return "would_recover", "local Bridge not running -> start_bridge_pipi.pyw --login"
        LOG.warning("Local Bridge is not running; starting via start_bridge_pipi.pyw --login.")
        outcome = recover_via_joint_start(stop_stale_tunnel=False)
        return outcome, "bridge restarted via joint start"

    # Case 2: Bridge process/port exists but health check failed -> NEVER kill/restart Bridge.
    if not local_ok:
        time.sleep(1.5)
        if not local_bridge_ok():
            LOG.warning(
                "Local Bridge running (guard=%s, port=%s) but local health failed; leaving untouched.",
                bridge_running, bridge_port,
            )
            return "timeout", "local Bridge present but unhealthy; preserved"

    # Case 3: Local Bridge healthy -> inspect tunnel and public endpoint.
    t_state, t_detail = tunnel_state()
    if t_state == "stopped":
        p_status, p_detail = probe_public(timeout=4.0)
        if p_status == "ok":
            return "healthy", "public verified"
        if dry_run:
            return "would_recover", f"tunnel stopped ({t_detail}), public={p_status}:{p_detail}"
        LOG.warning("Pipi tunnel stopped (%s); recovering without restarting Bridge.", t_detail)
        outcome = recover_via_joint_start(stop_stale_tunnel=False)
        return outcome, f"tunnel started ({outcome})"

    p_status, p_detail = probe_public()
    if p_status == "ok":
        return "healthy", "local Bridge and Pipi endpoint verified"

    time.sleep(1.5)
    t_state, t_detail = tunnel_state()
    p_status, p_detail = probe_public()
    if p_status == "ok":
        return "healthy", "verified on retry"

    if t_state == "stopped":
        if dry_run:
            return "would_recover", f"tunnel stopped on retry ({t_detail})"
        LOG.warning("Pipi tunnel stopped on retry; recovering without restarting Bridge.")
        outcome = recover_via_joint_start(stop_stale_tunnel=False)
        return outcome, f"tunnel started ({outcome})"

    if t_state == "degraded":
        if dry_run:
            return "would_recover", f"tunnel degraded ({t_detail}), public={p_status}:{p_detail}"
        LOG.warning("Pipi tunnel degraded (%s, public=%s:%s); recycling frpc only.", t_detail, p_status, p_detail)
        outcome = recover_via_joint_start(stop_stale_tunnel=True)
        return outcome, f"degraded tunnel recycled ({outcome})"

    if p_status == "upstream_down" and local_bridge_ok():
        if dry_run:
            return "would_recover", f"stale tunnel suspected ({p_detail}) while local Bridge healthy"
        LOG.warning("Pipi edge reported upstream failure (%s) while local Bridge healthy; recycling frpc only.", p_detail)
        outcome = recover_via_joint_start(stop_stale_tunnel=True)
        return outcome, f"stale tunnel recycled ({outcome})"

    LOG.warning("Public probe failed (%s: %s) while Bridge and frpc running; preserving active processes.", p_status, p_detail)
    return "timeout", f"public {p_status}:{p_detail}; preserved active processes"

class WindowMatcher:
    """Identify the Gemini desktop main window without holding open handles."""

    def __init__(self):
        self._cache: tuple[int, int, bool] | None = None

    def is_gemini_window(self, hwnd: int, allow_iconic: bool = False) -> bool:
        if not hwnd or not user32.IsWindowVisible(hwnd):
            return False
        if not allow_iconic and user32.IsIconic(hwnd):
            return False
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        hwnd_int, pid_int = int(hwnd), int(pid.value)
        cached = self._cache
        if cached is not None and cached[0] == hwnd_int and cached[1] == pid_int:
            return cached[2]

        match = False
        cls_buf = ctypes.create_unicode_buffer(256)
        if user32.GetClassNameW(hwnd, cls_buf, 256) and cls_buf.value == "Chrome_WidgetWin_1":
            proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
            if proc:
                try:
                    size = wintypes.DWORD(1024)
                    path_buf = ctypes.create_unicode_buffer(size.value)
                    if kernel32.QueryFullProcessImageNameW(proc, 0, path_buf, ctypes.byref(size)):
                        match = Path(path_buf.value).name.lower() == "gemini.exe"
                finally:
                    kernel32.CloseHandle(proc)

        self._cache = (hwnd_int, pid_int, match)
        return match

class ActivationCoordinator:
    """Coalesce rapid window switches and run health checks off the UI hook thread."""

    def __init__(self, matcher: WindowMatcher):
        self._matcher = matcher
        self._cond = threading.Condition()
        self._pending_deadline: float | None = None
        self._last_check_at = 0.0
        self._last_outcome = ""
        self._stop = False
        self._worker = threading.Thread(target=self._run, name="bridge-check-worker", daemon=True)
        self._worker.start()

    def notify_activated(self) -> None:
        with self._cond:
            self._pending_deadline = time.monotonic() + DEBOUNCE_SECONDS
            self._cond.notify()

    def _cooldown_for(self, outcome: str) -> float:
        if outcome == "healthy":
            return HEALTHY_COOLDOWN_SECONDS
        if outcome in ("recovered", "recovery_failed"):
            return RECOVERY_COOLDOWN_SECONDS
        if outcome == "timeout":
            return TIMEOUT_COOLDOWN_SECONDS
        return 3.0

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._stop and self._pending_deadline is None:
                    self._cond.wait()
                if self._stop:
                    return
                wait_for = self._pending_deadline - time.monotonic()
                if wait_for > 0:
                    self._cond.wait(timeout=wait_for)
                    continue
                self._pending_deadline = None
                now = time.monotonic()
                if self._last_check_at and (now - self._last_check_at) < self._cooldown_for(self._last_outcome):
                    continue
            if not self._matcher.is_gemini_window(user32.GetForegroundWindow()):
                continue
            try:
                outcome, detail = check_and_recover(dry_run=False)
                if outcome == "healthy":
                    LOG.info("Gemini activated: healthy (%s).", detail)
                elif outcome != "skipped":
                    LOG.info("Gemini activated: %s (%s).", outcome, detail)
            except Exception as exc:
                outcome = "recovery_failed"
                LOG.error("Activation check error: %s: %s", type(exc).__name__, exc)
            with self._cond:
                self._last_check_at = time.monotonic()
                self._last_outcome = outcome

def acquire_single_instance():
    ctypes.set_last_error(0)
    handle = kernel32.CreateMutexW(None, False, "Local\\GeminiBridgePipiWindowWatch")
    if not handle:
        return None
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return handle


def run_daemon() -> int:
    mutex = acquire_single_instance()
    if not mutex:
        LOG.info("Window watcher already running; exiting duplicate instance.")
        return 0
    matcher = WindowMatcher()
    coordinator = ActivationCoordinator(matcher)
    state = {"was_gemini": matcher.is_gemini_window(user32.GetForegroundWindow())}

    def on_win_event(_hook, event, hwnd, _id_object, _id_child, _event_thread, _event_time):
        try:
            if event == EVENT_SYSTEM_MINIMIZEEND:
                if matcher.is_gemini_window(hwnd, allow_iconic=True):
                    state["was_gemini"] = True
                    coordinator.notify_activated()
                return
            target = user32.GetForegroundWindow() or hwnd
            is_gemini = matcher.is_gemini_window(target)
            if is_gemini and not state["was_gemini"]:
                state["was_gemini"] = True
                coordinator.notify_activated()
            elif not is_gemini:
                state["was_gemini"] = False
        except Exception as exc:
            LOG.error("WinEvent callback error: %s", type(exc).__name__)

    callback = WINEVENTPROC(on_win_event)
    flags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
    fg_hook = user32.SetWinEventHook(
        EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, None, callback, 0, 0, flags
    )
    min_hook = user32.SetWinEventHook(
        EVENT_SYSTEM_MINIMIZEEND, EVENT_SYSTEM_MINIMIZEEND, None, callback, 0, 0, flags
    )
    if not fg_hook:
        LOG.error("SetWinEventHook(EVENT_SYSTEM_FOREGROUND) failed.")
        kernel32.CloseHandle(mutex)
        return 1
    LOG.info("Gemini window activation watcher started (initial_gemini=%s).", state["was_gemini"])
    msg = wintypes.MSG()
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        if fg_hook:
            user32.UnhookWinEvent(fg_hook)
        if min_hook:
            user32.UnhookWinEvent(min_hook)
        kernel32.CloseHandle(mutex)
    return 0


def main() -> int:
    if "--check-once" in sys.argv:
        dry_run = "--dry-run" in sys.argv
        outcome, detail = check_and_recover(dry_run=dry_run)
        print(f"{outcome}: {detail}", flush=True)
        return 0 if outcome in ("healthy", "recovered", "skipped", "would_recover") else 1
    return run_daemon()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        LOG.error("Watcher crashed: %s: %s", type(exc).__name__, exc)
        sys.exit(1)