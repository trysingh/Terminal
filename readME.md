# Smart Cross-Platform Terminal

A FastAPI + WebSocket web terminal with a persistent shell (cmd.exe on Windows, bash on macOS/Linux).

## Install

```
pip install -r requirements.txt
```

## Run

Windows (port 93 is fine):

```
uvicorn main_x_platform:app --reload --host 0.0.0.0 --port 93
```

macOS / Linux (ports below 1024 need root, so use 8093):

```
uvicorn main_x_platform:app --reload --host 0.0.0.0 --port 8093
```

## Configuration

`X_PLATFORM` (env var or `.env`, default `true`) selects the template:
`true` serves `index_x_platform.html`, `false` serves the legacy `index.html`.
The old misspelled `X_PLATOFORM` is still read as a fallback.

## Built-in commands

- `mdview <file>` renders a markdown file
- `cat <file>.md` (POSIX) / `type <file>.md` (Windows) renders a markdown file (absolute paths work; piped or redirected commands go to the shell)
- `mdtext <text>` renders inline markdown on all platforms (`\n` = newline)
- `md <text>` renders inline markdown on macOS/Linux only (on Windows `md` is mkdir)

## Mobile

An on-screen key toolbar provides Tab, Shift+Tab, history up/down arrows, Ctrl+C, Esc and common symbols.
Autocomplete suggestions are tappable. Sound and vibration notifications can be toggled on or off.

## Remote devices (agent + relay)

Drive other machines (a second PC, a Mac mini, a phone running Termux) from the same web UI. Each machine runs a small
client agent that dials **out** to this server; the server relays your browser's terminal session to it.

1. **Enable it** by setting an access token before starting the server (without it, remote devices, pairing and the
   relay are disabled and the local terminal is open to anyone who can reach the port - a warning is printed):

   ```
   export TERMINAL_ACCESS_TOKEN='a-long-random-string'      # Windows: set TERMINAL_ACCESS_TOKEN=...
   uvicorn main_x_platform:app --host 0.0.0.0 --port 8093
   ```

   Browsing to the server then shows a sign-in page (HttpOnly, SameSite=Strict cookie). Optional:
   `TERMINAL_DATA_DIR` (default `~/.smartterminal/server`) holds `devices.json` (device id, name, platform and a
   SHA-256 of each device token; raw tokens are never stored).
2. **Pair**: in the UI tap the machine chip (bottom-left) > **Pair new device**. It shows a single-use code (valid
   10 minutes) and the exact command to run on the other machine.
3. **Run the agent** on that machine (needs `agent.py`, `terminal_core.py` and `pip install websockets`):

   ```
   python agent.py --server https://your-host --pair ABCD-EFGH [--name my-laptop]   # once; saves ~/.smartterminal/agent.json (chmod 600)
   python agent.py                                                                    # connect (auto-reconnects, backoff 1s to 30s)
   python agent.py --forget                                                           # delete the saved pairing
   ```

   The console shows `● connected to ...`, `● remote session active (N)` and `○ disconnected, retrying in Ns`.
4. **Switch machines** from the chip. The chip, a colored left border on the prompt, and the "now on NAME" line show
   which machine you are on (green = this server, purple = a device).
5. **Revoke** a device with the red x next to it in the chip's sheet (or `DELETE /api/devices/{id}`): its agent is
   disconnected immediately and must be re-paired.

**Termux (Android):** `pkg install python git`, `pip install websockets`, copy `agent.py` and `terminal_core.py`, then pair
and run as above. The agent uses `bash` if present, otherwise `sh`. Use `termux-wake-lock` to keep it alive in the background.

**Security notes**

- Anyone who holds the access token (or a valid cookie) can run commands on the server and on every paired device. Treat
  it like an SSH key. Use a long random token.
- Use HTTPS/TLS (e.g. a reverse proxy such as Caddy or nginx; forward WebSocket upgrades) for anything beyond a trusted LAN;
  otherwise the token, cookie and device tokens travel in clear text. With an `https://` server URL the agent uses `wss://`.
- Device tokens are random, stored only as hashes on the server, and revocable at any time. Pairing codes are single use, expire
  after 10 minutes, and failed attempts are rate limited (10/min per IP).
- The agent only makes outbound connections; it opens no listening port. It executes whatever the server relays, so only pair
  it with a server you control.
