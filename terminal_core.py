"""Shared terminal engine for the Smart Terminal.

Everything here is written against an abstract async ``send(msg: dict) -> bool``
callback instead of a WebSocket, so the same code can be driven by the web server
(local target) or by the remote client agent (agent.py).
"""
import os
import re
import codecs
import uuid
import signal
import socket
import getpass
import asyncio
import platform
import shutil
import subprocess
from typing import Awaitable, Callable, Optional

SendFn = Callable[[dict], Awaitable[bool]]

IS_WINDOWS = platform.system() == "Windows"
IS_MAC = platform.system() == "Darwin"


def _safe_user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USER") or os.environ.get("USERNAME") or "user"


def _short_host() -> str:
    try:
        return socket.gethostname().split(".")[0] or "host"
    except Exception:
        return "host"


def format_os_prompt(cwd: str, venv_name: str = "") -> str:
    """Formats the prompt authentically for Windows CMD or macOS/Linux."""
    venv_prefix = f"({venv_name}) " if venv_name else ""
    if IS_WINDOWS:
        return f"{venv_prefix}{cwd}>"
    else:
        # Authentic macOS / Linux style prompt
        user = _safe_user()
        host = _short_host()
        home = os.path.expanduser("~")
        display_cwd = cwd
        if display_cwd == home:
            display_cwd = "~"
        elif display_cwd.startswith(home + "/"):
            display_cwd = "~" + display_cwd[len(home):]
        symbol = "%" if IS_MAC else "$"
        return f"{venv_prefix}{user}@{host} {display_cwd} {symbol} "

# ==========================================
# CROSS-PLATFORM TAB AUTOCOMPLETE ENGINE
# ==========================================
def get_tab_completions(text: str, cwd: str) -> dict:
    quote_char = None  # currently open quote char while scanning
    last_space_idx = -1
    for i, ch in enumerate(text):
        if quote_char:
            if ch == quote_char:
                quote_char = None
        elif ch in ('"', "'") and (IS_WINDOWS is False or ch == '"'):
            quote_char = ch
        elif ch == ' ':
            last_space_idx = i

    prefix_cmd = text[: last_space_idx + 1]
    raw_token = text[last_space_idx + 1 :]
    token_quote = raw_token[0] if raw_token[:1] in ('"', "'") and (not IS_WINDOWS or raw_token[0] == '"') else ""
    clean_token = raw_token.strip('"').strip("'")

    empty = {"matches": [], "prefix_cmd": prefix_cmd, "common": ""}
    sep = "\\" if IS_WINDOWS else "/"

    # Support `~` home directory expansion on macOS/Linux
    expanded_token = os.path.expanduser(clean_token) if not IS_WINDOWS else clean_token

    if "\\" in clean_token or "/" in clean_token:
        normalized = clean_token.replace("\\", sep).replace("/", sep)
        dir_part, file_prefix = normalized.rsplit(sep, 1)
        dir_prefix_display = (dir_part + sep) if dir_part else sep

        expanded_dir_part = os.path.expanduser(dir_part) if not IS_WINDOWS else dir_part
        if not IS_WINDOWS and dir_part == "":
            search_dir = "/"
        elif IS_WINDOWS and dir_part.endswith(":"):
            # "C:" alone means "current dir on drive C"; we want the drive root.
            search_dir = dir_part + "\\"
        elif IS_WINDOWS and dir_part == "":
            search_dir = os.path.abspath(os.path.join(cwd, "\\"))
        else:
            search_dir = os.path.abspath(os.path.join(cwd, expanded_dir_part))
    else:
        dir_prefix_display = ""
        file_prefix = expanded_token
        search_dir = cwd

    if not os.path.isdir(search_dir):
        return empty

    try:
        entries = os.listdir(search_dir)
    except Exception:
        return empty

    raw_candidates = []
    for entry in sorted(entries, key=lambda s: s.lower()):
        # Hide dotfiles on macOS/Linux unless the user explicitly typed `.`
        if not IS_WINDOWS and entry.startswith(".") and not file_prefix.startswith("."):
            continue

        if entry.lower().startswith(file_prefix.lower()):
            full_entry_path = os.path.join(search_dir, entry)
            candidate = f"{dir_prefix_display}{entry}"
            if os.path.isdir(full_entry_path):
                candidate += sep
            raw_candidates.append(candidate)

    if not raw_candidates:
        return empty

    # Quote consistently: if the token began with a quote, or any candidate has a space,
    # every candidate is quoted (using the user's quote char when given).
    needs_quote = bool(token_quote) or any(" " in c for c in raw_candidates)
    q = token_quote or '"'
    matches = [f"{q}{c}{q}" for c in raw_candidates] if needs_quote else list(raw_candidates)

    # Longest common prefix (case-insensitive compare, first match's casing)
    first = raw_candidates[0]
    n = len(first)
    for c in raw_candidates[1:]:
        k = 0
        while k < n and k < len(c) and first[k].lower() == c[k].lower():
            k += 1
        n = k
    if len(raw_candidates) == 1:
        common = matches[0]
    else:
        common = (q if needs_quote else "") + first[:n]  # left open so typing can continue

    return {"matches": matches, "prefix_cmd": prefix_cmd, "common": common}

SHELL_META = ("|", ">", "<", "&&")




def find_shell() -> str:
    """bash if available (Linux/macOS/Termux), else sh."""
    return shutil.which("bash") or shutil.which("sh") or "/bin/sh"


def build_os_banner() -> tuple[str, str]:
    """Returns (banner_text, platform_name) where platform_name is windows|mac|linux."""
    if IS_WINDOWS:
        return f"Microsoft Windows [Version {platform.version()}] - SmartTerminal-Persistent", "windows"
    if IS_MAC:
        ver = platform.mac_ver()[0] or platform.release()
        return f"macOS {ver} (Darwin {platform.release()}) - SmartTerminal-Persistent", "mac"
    try:
        name = platform.freedesktop_os_release().get("PRETTY_NAME", "") or platform.platform()
    except Exception:
        name = platform.platform()
    return f"{name} (Linux {platform.release()}) - SmartTerminal-Persistent", "linux"


def prepare_windows_command(cmd: str) -> str:
    """Rewrite `cd X:\\path` into `cd /d X:\\path` so drive changes work."""
    m = re.match(r"^(cd|chdir)\s+(?!/d\b)(\"?[a-zA-Z]:.*)$", cmd, re.IGNORECASE)
    if m:
        return f"cd /d {m.group(2)}"
    return cmd


def _split_holdback(buffer: str, tag: str) -> tuple[str, str]:
    """Split buffer into (safe_to_flush, held) where held is the longest buffer suffix
    that is a proper prefix of `tag` (a marker that may be split across chunks)."""
    for k in range(min(len(tag) - 1, len(buffer)), 0, -1):
        if buffer.endswith(tag[:k]):
            return buffer[:-k], buffer[-k:]
    return buffer, ""


class TerminalSession:
    """One persistent shell, driven through ``handle(message)`` and reporting via ``send``."""

    def __init__(self, send: SendFn, cwd: Optional[str] = None):
        self.send = send
        self.cwd = cwd or os.getcwd()
        self.venv_name = ""
        self.prompt = format_os_prompt(self.cwd)
        self.process: subprocess.Popen | None = None
        self.current_marker: str | None = None
        self.reader_task: asyncio.Task | None = None

        # Clean environment + Unbuffered Python output for interactive scripts
        self.clean_env = os.environ.copy()
        self.clean_env.pop("VIRTUAL_ENV", None)
        self.clean_env.pop("VIRTUAL_ENV_PROMPT", None)
        self.clean_env["PYTHONUNBUFFERED"] = "1"
        self.clean_env["PYTHONIOENCODING"] = "utf-8"
        if not IS_WINDOWS:
            self.clean_env["TERM"] = "dumb"
            self.clean_env["PS1"] = ""
            self.clean_env["PROMPT"] = ""

    # ---------- lifecycle ----------
    def start(self):
        """Start the shell and its stdout reader (must be called with a running event loop)."""
        self.start_shell()
        self.start_reader()

    def info(self) -> dict:
        return {
            "hostname": _short_host(),
            "platform_name": build_os_banner()[1],
            "user": _safe_user(),
            "cwd": self.cwd,
            "prompt": self.prompt,
        }

    def start_shell(self):
        """Starts a persistent shell process (cmd.exe on Windows, bash/sh elsewhere)."""
        if IS_WINDOWS:
            # Passed as a single string so cmd.exe receives the quoted /K payload verbatim
            # (/S makes cmd strip exactly the outer quotes). chcp 65001 => UTF-8 output.
            self.process = subprocess.Popen(
                'cmd.exe /Q /V:ON /S /K "chcp 65001>nul & prompt $S"',
                cwd=self.cwd,
                env=self.clean_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
            )
        else:
            # bash --norc --noprofile for clean non-echoing pipes (supports `source venv/bin/activate`,
            # `cd`, `export`, ...). Falls back to sh (e.g. minimal Termux installs).
            self.process = subprocess.Popen(
                [find_shell(), "--norc", "--noprofile"] if shutil.which("bash") else [find_shell()],
                cwd=self.cwd,
                env=self.clean_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                preexec_fn=os.setsid,  # Creates process group so Ctrl+C kills child tree
                bufsize=0,
            )

    def is_alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start_reader(self):
        """(Re)starts the stdout reader task bound to the current shell process."""
        if self.reader_task and not self.reader_task.done():
            self.reader_task.cancel()
        self.reader_task = asyncio.create_task(self._stdout_reader(self.process))

    def restart_shell(self):
        """Terminates running command tree and restarts the shell at the last known CWD."""
        self._kill_process()
        self.start_shell()

    def _kill_process(self):
        if self.process and self.process.poll() is None:
            try:
                if IS_WINDOWS:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(self.process.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    # Kill entire POSIX process group
                    os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
            except Exception:
                pass
        self.process = None

    def close(self):
        if self.reader_task and not self.reader_task.done():
            self.reader_task.cancel()
        self._kill_process()

    # ---------- helpers ----------
    async def _send_complete(self):
        await self.send({"type": "complete", "cwd": self.cwd, "prompt": self.prompt})

    async def _write(self, data: bytes) -> bool:
        try:
            await asyncio.to_thread(self.process.stdin.write, data)
            await asyncio.to_thread(self.process.stdin.flush)
            return True
        except Exception:
            return False

    # ---------- markdown module ----------
    async def _markdown_module(self, cmd: str) -> bool:
        """Markdown renderer.

        - `mdtext <text>` : inline markdown on every platform
        - `md <text>`     : inline markdown on macOS/Linux only (on Windows `md` is mkdir)
        - `mdview <file>`, `type <file>.md`, `cat <file>.md` : render a markdown file
        """
        cmd_lower = cmd.lower()

        inline_text = None
        if cmd_lower.startswith("mdtext "):
            inline_text = cmd[7:]
        elif not IS_WINDOWS and cmd_lower.startswith("md "):
            inline_text = cmd[3:]
        if inline_text is not None:
            await self.send({"type": "markdown", "data": inline_text.replace("\\n", "\n")})
            await self._send_complete()
            return True

        # Let the real shell handle pipes/redirects/chains (e.g. `cat a.md | grep x`)
        if any(tok in cmd for tok in SHELL_META):
            return False

        prefix_len = 0
        if cmd_lower.startswith("mdview "):
            prefix_len = 7
        elif cmd_lower.startswith("type "):
            prefix_len = 5
        elif cmd_lower.startswith("cat "):
            prefix_len = 4
        if not prefix_len:
            return False

        filename = cmd[prefix_len:].strip().strip('"').strip("'")
        if not filename:
            return False
        if prefix_len != 7 and not filename.lower().endswith(".md"):
            return False  # plain `cat`/`type` of non-markdown goes to the shell

        if not IS_WINDOWS:
            filename = os.path.expanduser(filename)
        filepath = os.path.join(self.cwd, filename)  # absolute paths win over cwd

        if os.path.isfile(filepath):
            try:
                with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
                await self.send({"type": "markdown", "data": content})
            except Exception as e:
                await self.send({"type": "error", "data": f"Error reading file: {repr(e)}\n"})
        else:
            await self.send({"type": "error", "data": f"File not found: {filename}\n"})

        await self._send_complete()
        return True

    # ---------- stdout reader ----------
    async def _stdout_reader(self, proc: subprocess.Popen | None = None):
        """Continuously streams stdout from the persistent shell (Windows or macOS/Linux)."""
        session = self
        send = self.send
        proc = proc or session.process
        if proc is None:
            return
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        buffer = ""
        try:
            while True:
                chunk = await asyncio.to_thread(proc.stdout.read, 256)
                if not chunk:
                    break
                text = decoder.decode(chunk)

                marker = session.current_marker
                if not marker:
                    buffer = ""
                    continue

                buffer += text
                start_tag = f"{marker}_START"
                mid_tag = f"{marker}_MID"
                end_tag = f"{marker}_END"

                if end_tag in buffer:
                    if start_tag in buffer and mid_tag in buffer:
                        before_start, remainder = buffer.split(start_tag, 1)
                        cwd_block, remainder2 = remainder.split(mid_tag, 1)
                        venv_block, _ = remainder2.split(end_tag, 1)

                        clean_output = before_start.lstrip(" ") if IS_WINDOWS else (before_start[:-1] if before_start.endswith("\n") else before_start)
                        if clean_output:
                            if not await send({"type": "stream", "data": clean_output}):
                                return

                        # 1. Extract live post-command CWD
                        candidate_cwd = cwd_block.strip()
                        if candidate_cwd and os.path.isdir(candidate_cwd):
                            session.cwd = candidate_cwd

                        # 2. Extract live VIRTUAL_ENV
                        venv_val = venv_block.strip()
                        session.venv_name = ""
                        if venv_val and venv_val not in ("!VIRTUAL_ENV!", "$VIRTUAL_ENV", "ECHO is off.", "ECHO is on."):
                            session.venv_name = os.path.basename(venv_val.rstrip("\\/"))

                        session.prompt = format_os_prompt(session.cwd, session.venv_name)

                    session.current_marker = None
                    buffer = ""
                    decoder.reset()

                    if not await send({
                        "type": "complete",
                        "cwd": session.cwd,
                        "prompt": session.prompt
                    }):
                        return
                elif start_tag in buffer:
                    # Inside the state block: hold everything until END arrives.
                    continue
                else:
                    # Flush all but a trailing fragment that could be the start of the START tag.
                    to_send, buffer = _split_holdback(buffer, start_tag)
                    if to_send and (to_send.strip(" ") if IS_WINDOWS else to_send):
                        if not await send({"type": "stream", "data": to_send}):
                            return

        except asyncio.CancelledError:
            return
        except Exception:
            pass

        # Loop ended because the shell's stdout closed. If a command was pending, don't hang.
        if session.process is proc and session.current_marker:
            session.current_marker = None
            await send({"type": "error", "data": "\n[shell exited, restarting]\n"})
            await self._send_complete()

    # ---------- message dispatch ----------
    async def handle(self, message: dict):
        if not isinstance(message, dict):
            return
        action = message.get("action")

        # 1. Tab autocomplete
        if action == "autocomplete":
            text = message.get("text", "")
            if not isinstance(text, str):
                return
            result = get_tab_completions(text, self.cwd)
            await self.send({
                "type": "autocomplete",
                "matches": result["matches"],
                "prefix_cmd": result["prefix_cmd"],
                "common": result["common"],
            })
            return

        # 2. Ctrl+C interrupt
        if action == "kill":
            was_running = bool(self.current_marker)
            if was_running or not self.is_alive():
                self.current_marker = None
                if self.reader_task:
                    self.reader_task.cancel()
                self.restart_shell()
                self.start_reader()
                if was_running:
                    await self.send({"type": "error", "data": "^C\n"})
                    await self._send_complete()
            return

        # 3. Interactive STDIN while a command is running
        if action == "stdin":
            if self.is_alive() and self.process.stdin:
                line_ending = "\r\n" if IS_WINDOWS else "\n"
                user_input = (str(message.get("data", "")) + line_ending).encode("utf-8")
                await self._write(user_input)
            return

        # 4. Command execution inside the persistent shell
        if action == "execute":
            cmd = message.get("command", "")
            if not isinstance(cmd, str):
                return
            cmd = cmd.strip()

            if not cmd:
                await self._send_complete()
                return

            if await self._markdown_module(cmd):
                return

            # Shell died (e.g. `exit`)? Bring it back at the last known cwd.
            if not self.is_alive():
                self.restart_shell()
                self.start_reader()

            marker = f"__M_{uuid.uuid4().hex[:12]}__"
            self.current_marker = marker

            if IS_WINDOWS:
                cmd = prepare_windows_command(cmd)
                cmd_lower = cmd.lower()
                is_cd_or_drive = (
                    re.match(r"^(cd|chdir)([\s\\./]|$)", cmd_lower) is not None
                    or re.match(r"^[a-z]:$", cmd_lower) is not None
                )
                first_word = cmd_lower.split()[0] if cmd_lower.split() else ""
                cmd_builtins = {
                    "cd", "chdir", "dir", "echo", "set", "cls", "type", "copy", "del",
                    "md", "mkdir", "rd", "rmdir", "ren", "move", "path", "ver", "vol",
                    "assoc", "ftype", "color", "title", "mklink", "pushd", "popd"
                }

                if is_cd_or_drive and len(cmd) > 3 and cmd.endswith("\\") and not cmd.endswith(":\\"):
                    cmd = cmd.rstrip("\\")

                exec_part = cmd if (is_cd_or_drive or first_word in cmd_builtins) else f"call {cmd}"

                single_line_cmd = (
                    f"@{exec_part} & "
                    f"@prompt $S & "
                    f"@echo {marker}_START& "
                    f"@cd & "
                    f"@echo {marker}_MID& "
                    f"@echo !VIRTUAL_ENV!& "
                    f"@echo {marker}_END\r\n"
                )
            else:
                # macOS / Linux single-line execution + state capture.
                # Also support typing `cd..` as a friendly alias for `cd ..`
                if cmd == "cd..":
                    cmd = "cd .."
                single_line_cmd = (
                    f"{cmd} ; "
                    f'printf "\\n{marker}_START\\n" ; '
                    f"pwd ; "
                    f'printf "{marker}_MID\\n%s\\n{marker}_END\\n" "$VIRTUAL_ENV"\n'
                )

            if not await self._write(single_line_cmd.encode("utf-8")):
                # Broken pipe: restart once and retry
                self.restart_shell()
                self.start_reader()
                self.current_marker = marker
                if not await self._write(single_line_cmd.encode("utf-8")):
                    self.current_marker = None
                    await self.send({"type": "error", "data": "[shell unavailable]\n"})
                    await self._send_complete()
