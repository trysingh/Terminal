#!/usr/bin/env python3
"""Smart Terminal client agent.

Pair once:   python agent.py --server https://host:port --pair CODE [--name NAME]
Then run:    python agent.py
Forget:      python agent.py --forget

The agent dials OUT to the server (no inbound ports needed) and serves one persistent
shell per browser session using the same engine as the server (terminal_core.py).
"""
import argparse
import asyncio
import json
import os
import stat
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from terminal_core import TerminalSession, build_os_banner

CONFIG_PATH = Path(os.path.expanduser("~")) / ".smartterminal" / "agent.json"
PING_INTERVAL = 20
SILENCE_LIMIT = 60  # no message (incl. pong) from the server for this long => reconnect


def log(msg: str):
    print(msg, flush=True)


# ---------------------------------------------------------------- config / pairing
def load_config() -> dict | None:
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if all(cfg.get(k) for k in ("server", "device_id", "token")):
            return cfg
    except (OSError, ValueError):
        pass
    return None


def save_config(cfg: dict):
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    if os.name == "posix":
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, CONFIG_PATH)
    if os.name == "posix":
        os.chmod(CONFIG_PATH, stat.S_IRUSR | stat.S_IWUSR)


def normalize_server(url: str) -> str:
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = "http://" + url
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise SystemExit(f"invalid --server URL: {url}")
    return f"{p.scheme}://{p.netloc}{p.path}".rstrip("/")


def do_pair(server: str, code: str, name: str) -> int:
    server = normalize_server(server)
    body = json.dumps({"code": code, "name": name, "platform_name": build_os_banner()[1]}).encode()
    req = urllib.request.Request(
        server + "/pair", data=body, method="POST", headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # https verified by default
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("error", "")
        except Exception:
            msg = ""
        log(f"pairing failed: HTTP {e.code} {msg}")
        return 1
    except Exception as e:
        log(f"pairing failed: {e}")
        return 1
    save_config({"server": server, "device_id": data["device_id"], "token": data["token"], "name": data.get("name", name)})
    log(f"paired as '{data.get('name', name)}' (device {data['device_id']}); config saved to {CONFIG_PATH}")
    log("now run:  python agent.py")
    return 0


# ---------------------------------------------------------------- agent runtime
class Revoked(Exception):
    pass


class Agent:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.name = cfg.get("name") or "device"
        self.ws = None
        self.sessions: dict[str, dict] = {}
        self.last_recv = time.monotonic()

    def ws_url(self) -> str:
        s = self.cfg["server"]
        return ("wss://" if s.startswith("https://") else "ws://") + s.split("://", 1)[1] + "/agent"

    async def send(self, msg: dict) -> bool:
        try:
            await self.ws.send(json.dumps(msg))
            return True
        except Exception:
            return False

    def report_sessions(self):
        n = len(self.sessions)
        log(f"● remote session active ({n})" if n else "○ no remote sessions")

    async def _worker(self, sid: str, queue: asyncio.Queue, session: TerminalSession):
        while True:
            msg = await queue.get()
            if msg is None:
                return
            try:
                await session.handle(msg)
            except Exception as e:  # keep the session alive
                await session.send({"type": "error", "data": f"[agent error: {e!r}]\n"})

    async def open_session(self, sid: str):
        if sid in self.sessions:
            return

        async def send(msg: dict, _sid=sid) -> bool:
            return await self.send({**msg, "sid": _sid})

        session = TerminalSession(send)
        session.start()
        queue: asyncio.Queue = asyncio.Queue()
        task = asyncio.create_task(self._worker(sid, queue, session))
        self.sessions[sid] = {"session": session, "queue": queue, "task": task}
        await self.send({"sid": sid, "type": "opened", "info": session.info()})
        self.report_sessions()

    def close_session(self, sid: str, report: bool = True):
        entry = self.sessions.pop(sid, None)
        if not entry:
            return
        entry["queue"].put_nowait(None)
        entry["task"].cancel()
        entry["session"].close()
        if report:
            self.report_sessions()

    def close_all(self):
        for sid in list(self.sessions):
            self.close_session(sid, report=False)

    async def _ping_loop(self):
        while True:
            await asyncio.sleep(PING_INTERVAL)
            if not await self.send({"action": "ping"}):
                return

    async def _watchdog(self):
        while True:
            await asyncio.sleep(5)
            if time.monotonic() - self.last_recv > SILENCE_LIMIT:
                await self.ws.close()
                return

    async def run_once(self) -> bool:
        """One connection lifetime. Returns True if we got as far as being authenticated."""
        import websockets

        authed = False
        async with websockets.connect(self.ws_url(), open_timeout=15, ping_interval=None, close_timeout=5) as ws:
            self.ws = ws
            self.last_recv = time.monotonic()
            await ws.send(json.dumps({
                "action": "hello",
                "device_id": self.cfg["device_id"],
                "token": self.cfg["token"],
                "info": TerminalSession(self.send).info(),
            }))
            helpers: list[asyncio.Task] = []
            try:
                async for raw in ws:
                    self.last_recv = time.monotonic()
                    try:
                        msg = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    t = msg.get("type")
                    if t == "hello_ok":
                        authed = True
                        self.name = msg.get("name") or self.name
                        log(f"● connected to {self.cfg['server']} as {self.name}")
                        helpers = [asyncio.create_task(self._ping_loop()), asyncio.create_task(self._watchdog())]
                        continue
                    if t == "pong":
                        continue
                    if t == "error" and not authed:
                        log(f"server refused: {msg.get('data')}")
                        continue
                    sid = msg.get("sid")
                    action = msg.get("action")
                    if not isinstance(sid, str) or not authed:
                        continue
                    if action == "open":
                        await self.open_session(sid)
                    elif action == "close":
                        self.close_session(sid)
                    elif sid in self.sessions:
                        self.sessions[sid]["queue"].put_nowait(msg)
            finally:
                for h in helpers:
                    h.cancel()
                had = bool(self.sessions)
                self.close_all()
                self.ws = None
        code = getattr(ws, "close_code", None)
        if code == 4401:
            raise Revoked()
        if had:
            self.report_sessions()
        return authed

    async def run_forever(self):
        backoff = 1
        while True:
            try:
                authed = await self.run_once()
                if authed:
                    backoff = 1
            except Revoked:
                log("✗ this device was revoked or its token is invalid. Re-pair with:  python agent.py --server URL --pair CODE")
                return 1
            except asyncio.CancelledError:
                raise
            except Exception as e:
                code = getattr(e, "rcvd", None)
                code = getattr(code, "code", None)
                if code == 4401:
                    log("✗ this device was revoked or its token is invalid. Re-pair with:  python agent.py --server URL --pair CODE")
                    return 1
                if code == 4000:
                    log("✗ another agent instance connected with the same pairing; this one is exiting.")
                    return 1
                if os.environ.get("AGENT_DEBUG"):
                    log(f"(error: {e!r})")
            log(f"○ disconnected, retrying in {backoff}s")
            await asyncio.sleep(backoff)
            backoff = min(30, backoff * 2)


def main() -> int:
    ap = argparse.ArgumentParser(description="Smart Terminal client agent")
    ap.add_argument("--server", help="server base URL, e.g. https://host:8093")
    ap.add_argument("--pair", metavar="CODE", help="pairing code shown in the web UI")
    ap.add_argument("--name", help="device name shown in the UI (default: hostname)")
    ap.add_argument("--forget", action="store_true", help="delete the saved pairing and exit")
    args = ap.parse_args()

    if args.forget:
        try:
            CONFIG_PATH.unlink()
            log(f"removed {CONFIG_PATH}")
        except FileNotFoundError:
            log("nothing to forget")
        return 0

    if args.pair:
        if not args.server:
            ap.error("--pair requires --server")
        import socket
        name = args.name or socket.gethostname().split(".")[0] or "device"
        return do_pair(args.server, args.pair, name)

    cfg = load_config()
    if not cfg:
        log("not paired. Run:  python agent.py --server http(s)://host:port --pair CODE")
        return 2
    try:
        import websockets  # noqa: F401
    except ImportError:
        log("missing dependency: pip install websockets")
        return 2
    log(f"Smart Terminal agent for {cfg['server']} (device {cfg['device_id']}). Ctrl+C to quit.")
    try:
        return asyncio.run(Agent(cfg).run_forever()) or 0
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
