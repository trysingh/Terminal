import os
from urllib.parse import urlparse
import re
import json
import time
import hmac
import uuid
import secrets
import hashlib
import asyncio
import tempfile
import threading
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from dotenv import load_dotenv

from terminal_core import TerminalSession, build_os_banner, format_os_prompt

load_dotenv()
# `X_PLATFORM` is the correct name; `X_PLATOFORM` is a legacy (misspelled) fallback.
X_PLATFORM = os.getenv("X_PLATFORM", os.getenv("X_PLATOFORM", "true")).strip().lower() in (
    "1", "true", "yes", "on"
)

frontend = "index_x_platform.html" if X_PLATFORM else "index.html"

print(f"X_PLATFORM ENABLED: {X_PLATFORM}", frontend)
app = FastAPI(title="Smart Cross-Platform Terminal (Windows & macOS)")

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

REMOTE_DISABLED_MSG = (
    "Remote devices are disabled: set the TERMINAL_ACCESS_TOKEN environment variable "
    "(and restart the server) to enable pairing and the device relay."
)
HEARTBEAT_TIMEOUT = 60  # seconds without any message from an agent => offline
PAIR_CODE_TTL = 600

if not os.getenv("TERMINAL_ACCESS_TOKEN"):
    print(
        "WARNING: TERMINAL_ACCESS_TOKEN is not set. The web terminal is OPEN to anyone who can reach "
        "this port (anyone can run commands on this machine). Remote devices are disabled."
    )


# ==========================================
# AUTH
# ==========================================
def access_token() -> str:
    return os.getenv("TERMINAL_ACCESS_TOKEN", "")


def auth_enabled() -> bool:
    return bool(access_token())


def session_cookie_value() -> str:
    """Cookie value derived from the access token (the raw token is never put in the cookie)."""
    return hmac.new(access_token().encode(), b"smartterminal-session-v1", hashlib.sha256).hexdigest()


def cookie_ok(cookies) -> bool:
    if not auth_enabled():
        return True
    got = cookies.get("st_session", "")
    return hmac.compare_digest(got.encode(), session_cookie_value().encode())


class FailureLimiter:
    """Crude per-key failure rate limiter: `limit` failures per `window` seconds."""

    def __init__(self, limit: int = 10, window: float = 60.0):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque] = defaultdict(deque)

    def _prune(self, key: str):
        q = self.hits[key]
        now = time.monotonic()
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            self.hits.pop(key, None)

    def blocked(self, key: str) -> bool:
        self._prune(key)
        return len(self.hits.get(key, ())) >= self.limit

    def fail(self, key: str):
        self.hits[key].append(time.monotonic())


auth_limiter = FailureLimiter()
pair_limiter = FailureLimiter()


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def api_guard(request: Request, need_remote: bool = False):
    """Returns a JSONResponse to send if the request is not allowed, else None."""
    if not cookie_ok(request.cookies):
        return JSONResponse({"error": "authentication required"}, status_code=401)
    if need_remote and not auth_enabled():
        return JSONResponse({"error": REMOTE_DISABLED_MSG}, status_code=403)
    return None


LOGIN_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="dark">
<title>Smart Terminal - Sign in</title>
<style>body{background:#0c0c0c;color:#ccc;font-family:Consolas,Menlo,monospace;display:flex;min-height:100vh;
align-items:center;justify-content:center;margin:0}form{width:min(92vw,360px)}
input,button{width:100%;box-sizing:border-box;font:inherit;font-size:16px;padding:12px;margin-top:10px;
border-radius:6px;border:1px solid #333;background:#1a1a1a;color:#ccc}button{background:#0078d7;color:#fff;cursor:pointer}
.err{color:#ff5555;margin-top:10px}</style></head><body>
<form method="post" action="/login"><div>Smart Terminal</div>
<input type="password" name="token" placeholder="Access token" autocomplete="current-password" autofocus required>
<button type="submit">Sign in</button>__MSG__</form></body></html>"""


@app.get("/login")
async def login_form(request: Request):
    if not auth_enabled():
        return RedirectResponse("/", status_code=303)
    return HTMLResponse(LOGIN_PAGE.replace("__MSG__", ""))


@app.post("/login")
async def login_submit(request: Request):
    if not auth_enabled():
        return RedirectResponse("/", status_code=303)
    ip = client_ip(request)
    if auth_limiter.blocked(ip):
        return HTMLResponse(LOGIN_PAGE.replace("__MSG__", '<div class="err">Too many attempts. Try again in a minute.</div>'), status_code=429)
    body = (await request.body()).decode("utf-8", "replace")
    token = (parse_qs(body).get("token") or [""])[0]
    if not hmac.compare_digest(token.encode(), access_token().encode()):
        auth_limiter.fail(ip)
        return HTMLResponse(LOGIN_PAGE.replace("__MSG__", '<div class="err">Wrong token.</div>'), status_code=401)
    resp = RedirectResponse("/", status_code=303)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "") == "https"
    resp.set_cookie(
        "st_session", session_cookie_value(), httponly=True, samesite="strict",
        secure=secure, max_age=30 * 24 * 3600, path="/",
    )
    return resp


# ==========================================
# DEVICE STORE (hashes only, atomic writes)
# ==========================================
def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class DeviceStore:
    def __init__(self, directory: Path):
        self.dir = directory
        self.path = directory / "devices.json"
        self.lock = threading.Lock()

    def _load(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save(self, devices: list[dict]):
        self.dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        fd, tmp = tempfile.mkstemp(dir=str(self.dir), prefix=".devices-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(devices, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def create(self, name: str, platform_name: str) -> tuple[dict, str]:
        token = secrets.token_urlsafe(32)
        now = time.time()
        dev = {
            "device_id": uuid.uuid4().hex[:16],
            "name": name,
            "platform_name": platform_name,
            "token_sha256": _hash_token(token),
            "created": now,
            "last_seen": None,
        }
        with self.lock:
            devices = self._load()
            devices.append(dev)
            self._save(devices)
        return dev, token

    def get(self, device_id: str) -> dict | None:
        with self.lock:
            for d in self._load():
                if d.get("device_id") == device_id:
                    return d
        return None

    def verify(self, device_id: str, token: str) -> dict | None:
        dev = self.get(device_id) if isinstance(device_id, str) else None
        expected = dev["token_sha256"] if dev else "0" * 64
        ok = hmac.compare_digest(_hash_token(token if isinstance(token, str) else ""), expected)
        return dev if (dev and ok) else None

    def touch(self, device_id: str):
        with self.lock:
            devices = self._load()
            for d in devices:
                if d.get("device_id") == device_id:
                    d["last_seen"] = time.time()
                    self._save(devices)
                    return

    def list(self) -> list[dict]:
        with self.lock:
            return self._load()

    def delete(self, device_id: str) -> bool:
        with self.lock:
            devices = self._load()
            kept = [d for d in devices if d.get("device_id") != device_id]
            if len(kept) == len(devices):
                return False
            self._save(kept)
            return True


_stores: dict[str, DeviceStore] = {}


def get_store() -> DeviceStore:
    d = os.getenv("TERMINAL_DATA_DIR") or str(Path.home() / ".smartterminal" / "server")
    d = str(Path(d).expanduser())
    if d not in _stores:
        _stores[d] = DeviceStore(Path(d))
    return _stores[d]


# ==========================================
# PAIRING CODES
# ==========================================
PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
pair_codes: dict[str, float] = {}  # normalized code -> expiry (monotonic)


def _norm_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(code).upper())


def new_pair_code() -> str:
    now = time.monotonic()
    for k in [k for k, exp in pair_codes.items() if exp < now]:
        pair_codes.pop(k, None)
    raw = "".join(secrets.choice(PAIR_ALPHABET) for _ in range(8))
    pair_codes[raw] = now + PAIR_CODE_TTL
    return f"{raw[:4]}-{raw[4:]}"


def consume_pair_code(code: str) -> bool:
    exp = pair_codes.pop(_norm_code(code), None)
    return exp is not None and exp >= time.monotonic()


def _clean_text(value, default: str, limit: int) -> str:
    if not isinstance(value, str):
        return default
    value = re.sub(r"[\x00-\x1f\x7f]", "", value).strip()[:limit]
    return value or default


@app.post("/api/pair-codes")
async def api_pair_codes(request: Request):
    blocked = api_guard(request, need_remote=True)
    if blocked:
        return blocked
    return {"code": new_pair_code(), "expires_in": PAIR_CODE_TTL}


@app.post("/pair")
async def pair(request: Request):
    if not auth_enabled():
        return JSONResponse({"error": REMOTE_DISABLED_MSG}, status_code=403)
    ip = client_ip(request)
    if pair_limiter.blocked(ip):
        return JSONResponse({"error": "too many failed attempts, try again in a minute"}, status_code=429)
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        pair_limiter.fail(ip)
        return JSONResponse({"error": "invalid request"}, status_code=400)
    if not consume_pair_code(body.get("code", "")):
        pair_limiter.fail(ip)
        return JSONResponse({"error": "invalid or expired pairing code"}, status_code=403)
    name = _clean_text(body.get("name"), "device", 64)
    plat = _clean_text(body.get("platform_name"), "unknown", 16)
    dev, token = get_store().create(name, plat)
    return {"device_id": dev["device_id"], "token": token, "name": name}


# ==========================================
# AGENT HUB
# ==========================================
class AgentConn:
    def __init__(self, ws: WebSocket, device: dict):
        self.ws = ws
        self.device = device
        self.device_id = device["device_id"]
        self.sessions: dict[str, "RemoteSession"] = {}
        self.info: dict = {}
        self.last_seen = time.monotonic()
        self.lock = asyncio.Lock()
        self.alive = True

    async def send(self, msg: dict) -> bool:
        try:
            async with self.lock:
                await self.ws.send_json(msg)
            return True
        except Exception:
            return False

    async def close(self, code: int = 1000):
        self.alive = False
        try:
            await self.ws.close(code)
        except Exception:
            pass


agents: dict[str, AgentConn] = {}


class RemoteSession:
    """A browser /ws connection bridged to one terminal session on an agent."""

    def __init__(self, conn: AgentConn, browser_send):
        self.conn = conn
        self.sid = uuid.uuid4().hex
        self.browser_send = browser_send
        self.opened = asyncio.Event()

    async def from_agent(self, msg: dict):
        if msg.get("type") == "opened":
            info = msg.get("info") if isinstance(msg.get("info"), dict) else {}
            self.conn.info = info
            await self.browser_send({
                "type": "target",
                "target": self.conn.device_id,
                "name": self.conn.device["name"],
                "platform_name": info.get("platform_name") or self.conn.device.get("platform_name", ""),
                "hostname": info.get("hostname", ""),
                "prompt": info.get("prompt", ""),
                "cwd": info.get("cwd", ""),
            })
            self.opened.set()
            return
        await self.browser_send(msg)

    async def to_agent(self, msg: dict) -> bool:
        return await self.conn.send({**msg, "sid": self.sid})


async def agent_gone(conn: AgentConn):
    for rs in list(conn.sessions.values()):
        await rs.browser_send({"type": "error", "data": "\n[device disconnected]\n"})
        await rs.browser_send({"type": "target_offline"})
    conn.sessions.clear()


@app.websocket("/agent")
async def agent_websocket(ws: WebSocket):
    await ws.accept()
    if not auth_enabled():
        await ws.send_json({"type": "error", "data": REMOTE_DISABLED_MSG})
        await ws.close(4403)
        return
    ip = ws.client.host if ws.client else "?"
    if pair_limiter.blocked(ip):
        await ws.close(4429)
        return
    try:
        hello = await asyncio.wait_for(ws.receive_json(), 15)
    except Exception:
        await ws.close(4400)
        return
    dev = None
    if isinstance(hello, dict) and hello.get("action") == "hello":
        dev = get_store().verify(hello.get("device_id"), hello.get("token"))
    if not dev:
        pair_limiter.fail(ip)
        await ws.send_json({"type": "error", "data": "unknown device or revoked token"})
        await ws.close(4401)
        return

    conn = AgentConn(ws, dev)
    conn.info = hello.get("info") if isinstance(hello.get("info"), dict) else {}
    old = agents.get(conn.device_id)
    agents[conn.device_id] = conn
    if old:
        await agent_gone(old)
        await old.close(4000)
    await asyncio.to_thread(get_store().touch, conn.device_id)
    await conn.send({"type": "hello_ok", "name": dev["name"]})

    try:
        while conn.alive:
            try:
                msg = await asyncio.wait_for(ws.receive_json(), HEARTBEAT_TIMEOUT)
            except asyncio.TimeoutError:
                break
            except ValueError:
                continue
            conn.last_seen = time.monotonic()
            if not isinstance(msg, dict):
                continue
            if msg.get("action") == "ping":
                await conn.send({"type": "pong"})
                continue
            sid = msg.get("sid")
            rs = conn.sessions.get(sid) if isinstance(sid, str) else None
            if rs:
                out = {k: v for k, v in msg.items() if k != "sid"}
                await rs.from_agent(out)
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception:
        pass
    finally:
        conn.alive = False
        if agents.get(conn.device_id) is conn:
            del agents[conn.device_id]
        await agent_gone(conn)
        try:
            await asyncio.to_thread(get_store().touch, conn.device_id)
        except Exception:
            pass
        try:
            await ws.close()
        except Exception:
            pass


def agent_online(device_id: str) -> bool:
    c = agents.get(device_id)
    return bool(c and c.alive and time.monotonic() - c.last_seen < HEARTBEAT_TIMEOUT)


@app.get("/api/devices")
async def api_devices(request: Request):
    blocked = api_guard(request, need_remote=True)
    if blocked:
        return blocked
    out = []
    for d in get_store().list():
        out.append({
            "device_id": d["device_id"],
            "name": d.get("name", ""),
            "platform_name": d.get("platform_name", ""),
            "online": agent_online(d["device_id"]),
            "created": d.get("created"),
            "last_seen": d.get("last_seen"),
        })
    return {"devices": out}


@app.delete("/api/devices/{device_id}")
async def api_delete_device(device_id: str, request: Request):
    blocked = api_guard(request, need_remote=True)
    if blocked:
        return blocked
    if not get_store().delete(device_id):
        return JSONResponse({"error": "no such device"}, status_code=404)
    conn = agents.pop(device_id, None)
    if conn:
        conn.alive = False
        await agent_gone(conn)
        await conn.close(4401)
    return {"ok": True}


# ==========================================
# ROUTES & BROWSER WEBSOCKET
# ==========================================
@app.get("/")
async def get_terminal(request: Request):
    if not cookie_ok(request.cookies):
        return RedirectResponse("/login", status_code=303)
    cwd = os.getcwd()
    os_banner, platform_name = build_os_banner()
    return templates.TemplateResponse(
        request=request,
        name=frontend,
        context={
            "initial_cwd": cwd,
            "initial_prompt": format_os_prompt(cwd),
            "os_banner": os_banner,
            "platform_name": platform_name,
            "remote_enabled": auth_enabled(),
        }
    )


async def safe_send(ws: WebSocket, payload: dict, lock: asyncio.Lock | None = None) -> bool:
    """Send JSON; return False (instead of raising) if the socket is closed/broken."""
    try:
        if lock:
            async with lock:
                await ws.send_json(payload)
        else:
            await ws.send_json(payload)
        return True
    except Exception:
        return False


@app.websocket("/ws")
async def terminal_websocket(ws: WebSocket):
    await ws.accept()
    # Reject cross-site WebSocket hijacking: browser Origin must match Host
    origin = ws.headers.get("origin")
    if origin and urlparse(origin).netloc.lower() != (ws.headers.get("host") or "").lower():
        await ws.close(4403)
        return
    if not cookie_ok(ws.cookies):
        await ws.close(4401)
        return

    target = ws.query_params.get("target") or "local"
    send_lock = asyncio.Lock()

    async def browser_send(payload: dict) -> bool:
        return await safe_send(ws, payload, send_lock)

    async def receive():
        """Next JSON dict from the browser; None = skip (malformed); raises WebSocketDisconnect."""
        try:
            msg = await ws.receive_json()
        except WebSocketDisconnect:
            raise
        except ValueError:
            return None
        except RuntimeError:
            raise WebSocketDisconnect()
        return msg if isinstance(msg, dict) else None

    # ----- remote device target -----
    if target != "local":
        if not auth_enabled():
            await browser_send({"type": "error", "data": REMOTE_DISABLED_MSG})
            await ws.close(4404)
            return
        conn = agents.get(target)
        if not conn or not agent_online(target):
            await browser_send({"type": "error", "data": "[device not found or offline]"})
            await ws.close(4404)
            return
        rs = RemoteSession(conn, browser_send)
        conn.sessions[rs.sid] = rs
        try:
            if not await rs.to_agent({"action": "open"}):
                await browser_send({"type": "error", "data": "\n[device disconnected]\n"})
                await browser_send({"type": "target_offline"})
            while True:
                msg = await receive()
                if msg is None:
                    continue
                if not conn.alive or conn.sessions.get(rs.sid) is not rs:
                    await browser_send({"type": "error", "data": "\n[device disconnected]\n"})
                    await browser_send({"type": "target_offline"})
                    continue
                msg.pop("sid", None)
                await rs.to_agent(msg)
        except WebSocketDisconnect:
            pass
        finally:
            if conn.sessions.pop(rs.sid, None) is not None and conn.alive:
                await conn.send({"sid": rs.sid, "action": "close"})
        return

    # ----- local target -----
    session = TerminalSession(browser_send)
    session.start()
    os_banner, platform_name = build_os_banner()
    info = session.info()
    await browser_send({
        "type": "target",
        "target": "local",
        "name": "server",
        "platform_name": platform_name,
        "hostname": info["hostname"],
        "prompt": info["prompt"],
        "cwd": info["cwd"],
    })
    try:
        while True:
            msg = await receive()
            if msg is None:
                continue
            await session.handle(msg)
    except WebSocketDisconnect:
        pass
    finally:
        session.close()
