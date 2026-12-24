"""Start Gemini Bridge desktop app and its Pipi frpc tunnel together on Windows."""
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import msvcrt
from pathlib import Path
import socket
import subprocess as sp
import sys
import time

import httpx
from gemini_bridge.desktop_ui import SingleInstanceGuard
from gemini_bridge.native_host import health

HERE = Path(__file__).resolve().parent
HOME = HERE.parent
URL = "https://pipi-mcp.196663.xyz"
BRIDGE_PORT = 47646
FRPC_ADMIN_PORT = 17446
PROXY_NAME = "pipi-only"
FRPC_SHA256 = "2963409d1b4cdc60b00b36993fae695b2de2c5bebeafec6fdafc7b2c57094583"
AUTO = "--login" in sys.argv

LOG = logging.getLogger("bridge-pipi")
_handler = RotatingFileHandler(
    HERE / "joint-start.log", maxBytes=131072, backupCount=2, encoding="utf-8"
)
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
LOG.addHandler(_handler)
LOG.setLevel(logging.INFO)


def listening(port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.socket() as sock:
            sock.settimeout(timeout)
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


def verify_frpc_bin() -> bool:
    frpc = HERE / "frpc.exe"
    return frpc.is_file() and hashlib.sha256(frpc.read_bytes()).hexdigest() == FRPC_SHA256


def frpc_cmd(action: str, timeout: float = 8.0) -> sp.CompletedProcess:
    return sp.run(
        [str(HERE / "frpc.exe"), action, "-c", "quic.toml", "--api-timeout", "4s"],
        cwd=HERE, capture_output=True, timeout=timeout, creationflags=sp.CREATE_NO_WINDOW,
    )


def frpc_running() -> bool:
    if not listening(FRPC_ADMIN_PORT):
        return False
    try:
        res = frpc_cmd("status")
        if res.returncode != 0:
            return False
        for line in res.stdout.decode("utf-8", errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == PROXY_NAME:
                return parts[1].lower() == "running"
    except (OSError, sp.SubprocessError):
        pass
    return False


def stop_frpc() -> bool:
    if not listening(FRPC_ADMIN_PORT):
        return True
    try:
        if frpc_cmd("stop").returncode != 0:
            return False
        for _ in range(12):
            if not listening(FRPC_ADMIN_PORT):
                return True
            time.sleep(0.4)
    except (OSError, sp.SubprocessError):
        return False
    return not listening(FRPC_ADMIN_PORT)

def check_public(timeout: float = 9.0) -> bool:
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            h = client.get(URL + "/healthz")
            if h.status_code != 200 or h.content != b"ready\n":
                return False
            a = client.get(URL + "/.well-known/oauth-authorization-server")
            b = client.get(URL + "/.well-known/oauth-protected-resource/mcp")
            p = client.post(
                URL + "/mcp", json={},
                headers={"Accept": "application/json, text/event-stream"},
            )
            return (
                a.status_code == b.status_code == 200
                and a.json().get("issuer", "").rstrip("/") == URL
                and b.json().get("resource", "").rstrip("/") == URL + "/mcp"
                and p.status_code == 401
            )
    except (httpx.HTTPError, KeyError, ValueError):
        return False


def ensure_tunnel(mode: str) -> tuple[bool, str]:
    if not (HERE / "installed").is_file():
        LOG.error("Pipi tunnel is not installed in %s.", HERE)
        return False, "missing"
    if not verify_frpc_bin():
        LOG.error("Unexpected frpc.exe hash; refusing to launch.")
        return False, "bad_bin"
    for _ in range(45):
        if local_bridge_ok():
            break
        time.sleep(1)
    if not local_bridge_ok():
        return False, "local_not_ready"
    existing = False
    if listening(FRPC_ADMIN_PORT):
        if not frpc_running():
            return False, "admin_busy"
        existing = True
    else:
        cfg = f"{mode}.toml"
        if not (HERE / cfg).is_file():
            cfg = "quic.toml"
        proc = sp.Popen(
            [str(HERE / "frpc.exe"), "-c", cfg], cwd=HERE,
            stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
            creationflags=sp.CREATE_NO_WINDOW,
        )
        for _ in range(16):
            time.sleep(1)
            if proc.poll() is not None:
                return False, "exited"
            if frpc_running():
                break
        if not frpc_running():
            stop_frpc()
            return False, "not_running"
    for _ in range(3):
        if check_public():
            return True, "existing tunnel" if existing else mode
        time.sleep(2)
    if not existing:
        stop_frpc()
    return False, "verify_failed"

def main() -> int:
    guard = SingleInstanceGuard(HOME)
    with (HERE / "joint-start.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            LOG.info("Startup already in progress; no second launch.")
            if not AUTO and guard.is_running(HOME):
                guard.signal_existing()
            return 0
        LOG.info("Starting via %s", "logon" if AUTO else "desktop")
        if guard.is_running(HOME):
            if not AUTO:
                guard.signal_existing()
        else:
            args = [sys.executable, "-I", "-m", "gemini_bridge.cli", "app"]
            if AUTO:
                args.append("--start-hidden")
            app = sp.Popen(args, cwd=HOME, creationflags=sp.CREATE_NO_WINDOW)
            for _ in range(60):
                if guard.is_running(HOME):
                    break
                if app.poll() is not None:
                    LOG.error("Desktop app exited (code=%s).", app.returncode)
                    return 1
                time.sleep(1)
            else:
                LOG.error("Desktop startup timed out.")
                return 1
        for transport, delay in (("quic", 0), ("quic", 6), ("tcp", 12), ("tcp", 25), ("quic", 45)):
            if delay:
                time.sleep(delay)
            if not guard.is_running(HOME) or not pipi_enabled():
                LOG.info("Bridge closed or Pipi no longer configured; skipping tunnel.")
                return 0
            ok, info = ensure_tunnel(transport)
            if ok:
                LOG.info("Pipi endpoint verified (%s).", info)
                return 0
            LOG.warning("Pipi check failed (%s, reason=%s); see frpc.log.", transport, info)
        LOG.error("Retries exhausted. Check local Bridge and frpc.log.")
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        LOG.error("Launcher failed: %s", type(exc).__name__)
        sys.exit(1)