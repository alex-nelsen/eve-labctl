"""Talking to a node over its EVE-NG telnet console.

EVE's own startup-config feature didn't reach IOL on the host this was
built against (docs/eve-api-notes.md), and Linux/FortiGate templates have none. So labctl
configures nodes the way you would by hand: over the console.

- ios_wait_ready: a fresh IOL boots into "initial configuration dialog?".
  Answer "no", press Return, wait for a Router> or Router# prompt.
- ios_push_config: paste a config, `write memory`, leave config mode.
  Only for nodes labctl created (callers check the state file).
- ios_show: read-only show commands.
- fortios_login / fortios_run: FortiOS CLI over the console, for FortiGates
  labctl created (a factory-fresh unit gets its admin password set at first login).

One console session at a time: someone may have the same console open.
"""
import re
import socket
import time

from netmiko import ConnectHandler

_IAC = re.compile(rb"\xff[\xfb-\xfe].|\xff.")       # telnet negotiation bytes, dropped
_PROMPT = re.compile(r"(^|\n)[\w.\-]+[>#]\s*$")
_IOS_ERROR = re.compile(r"^% (Invalid input|Incomplete command|Ambiguous command|Unknown command).*$", re.M)


class ConfigError(RuntimeError):
    """The device rejected a config line. Nothing was saved."""


def _device(host: str, port: int) -> dict:
    return {"device_type": "cisco_ios_telnet", "host": host, "port": port,
            "username": "", "password": "", "secret": "",
            "fast_cli": False, "conn_timeout": 15, "auth_timeout": 30}


def ios_wait_ready(host: str, port: int, timeout: int = 240) -> str:
    """Wait until the console shows a prompt, dismissing the setup dialog. Returns the prompt line."""
    end = time.time() + timeout
    seen = ""
    while time.time() < end:
        try:
            with socket.create_connection((host, port), timeout=5) as s:
                s.settimeout(2)
                last_poke = 0.0
                while time.time() < end:
                    if time.time() - last_poke > 5:
                        s.sendall(b"\r")
                        last_poke = time.time()
                    try:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        seen = (seen + _IAC.sub(b"", chunk).decode(errors="replace").replace("\r", ""))[-2000:]
                    except socket.timeout:
                        pass
                    tail = seen.rstrip()[-200:]
                    if tail.endswith("[yes/no]:"):
                        s.sendall(b"no\r")
                        seen += "\n"
                        last_poke = time.time()
                    elif "Press RETURN to get started" in tail[-80:]:
                        s.sendall(b"\r")
                        seen += "\n"
                        last_poke = time.time()
                    elif _PROMPT.search(seen.rstrip() + " ") and "[yes/no]" not in tail[-60:]:
                        return seen.rstrip().splitlines()[-1]
        except OSError:
            time.sleep(5)           # console port not open yet
    raise TimeoutError(f"no IOS prompt on {host}:{port} after {timeout}s; last output: {seen[-200:]!r}")


def ios_push_config(host: str, port: int, config_text: str) -> str:
    """Paste a config over the console and save it. Never leaves the console in config mode.
    If IOS rejects any line, nothing is saved and ConfigError says which lines."""
    lines = [l.rstrip() for l in config_text.splitlines()
             if l.strip() and not l.strip().startswith("!") and l.strip() != "end"]
    with ConnectHandler(**_device(host, port)) as conn:
        try:
            if not conn.check_enable_mode():
                conn.enable()
            # A hostname line changes the prompt, so look the prompt up again after pasting.
            out = conn.send_config_set(lines, read_timeout=60, cmd_verify=False, exit_config_mode=False)
            conn.set_base_prompt(pri_prompt_terminator="#", alt_prompt_terminator=">")
            conn.exit_config_mode()
            conn.set_base_prompt()
            errors = _ios_errors(out)
            if errors:
                raise ConfigError("IOS rejected: " + " | ".join(errors) + " (config not saved)")
            out += conn.save_config()
        finally:
            if conn.check_config_mode():
                conn.exit_config_mode()
    return out


def _ios_errors(output: str) -> list[str]:
    """Each '% Invalid input...' with the line just before it (the command IOS refused)."""
    lines = output.splitlines()
    found = []
    for i, line in enumerate(lines):
        if _IOS_ERROR.match(line.strip()):
            cmd = next((lines[j].strip() for j in range(i - 1, -1, -1)
                        if lines[j].strip() and not lines[j].strip().startswith("^")), "?")
            found.append(f"{cmd!r}: {line.strip()}")
    return found


def ios_show(host: str, port: int, commands: list[str]) -> dict[str, str]:
    for cmd in commands:  # checked before connecting
        if not (cmd.startswith("show ") or cmd.startswith("ping ")):
            raise ValueError(f"console checks are read-only (show/ping): {cmd!r}")
    out = {}
    with ConnectHandler(**_device(host, port)) as conn:
        if conn.check_config_mode():
            conn.exit_config_mode()
        if not conn.check_enable_mode():
            conn.enable()
        for cmd in commands:
            out[cmd] = conn.send_command(cmd, read_timeout=60)
    return out


class RawConsole:
    """A plain telnet console session with expect-style waiting, for FortiOS and Linux.

    Text typed with secret=True is never kept in the transcript.
    """

    def __init__(self, host: str, port: int):
        self.sock = socket.create_connection((host, port), timeout=5)
        self.sock.settimeout(1)
        self.buf = ""

    def close(self) -> None:
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def send(self, text: str, secret: bool = False) -> None:
        self.sock.sendall(text.encode() + b"\r")
        if secret:
            self.buf += "\n<secret sent>\n"

    def read(self, seconds: float = 1.0) -> str:
        end = time.time() + seconds
        new = ""
        while time.time() < end:
            try:
                chunk = self.sock.recv(4096)
                if not chunk:
                    break
                new += _IAC.sub(b"", chunk).decode(errors="replace").replace("\r", "")
            except socket.timeout:
                pass
        self.buf += new
        return new

    def expect(self, patterns: list[str], timeout: float = 60, poke: float = 0) -> tuple[int, str]:
        """Wait until the output matches one of the regex patterns. Returns (index, text so far).
        poke > 0 sends Return every `poke` seconds while waiting (wakes a quiet console)."""
        end, last_poke, seen = time.time() + timeout, 0.0, ""
        while time.time() < end:
            if poke and time.time() - last_poke > poke:
                self.sock.sendall(b"\r")
                last_poke = time.time()
            seen += self.read(1.0)
            for i, pat in enumerate(patterns):
                if re.search(pat, seen):
                    return i, seen
        raise TimeoutError(f"none of {patterns} after {timeout}s; last output: {seen[-300:]!r}")


# ---- FortiOS ----
_FOS_PROMPT = r"\n[\w.\-]+ (\([\w.\- ]+\) )?# $"
_FOS_ERROR = re.compile(r"(Command fail\.|command parse error|Unknown action|entry not found|value parse error).*", re.I)


def fortios_login(con: RawConsole, password: str, timeout: float = 420) -> None:
    """Log in as admin. A factory-fresh FortiGate (blank password) forces a new one: `password` is set.
    The password is sent with secret=True, so it never lands in the transcript."""
    i, _ = con.expect([r"login:\s*$", r"# $"], timeout=timeout, poke=20)
    if i == 1:
        return                                   # a session is already logged in
    for attempt in (["", password], [password]):
        con.send("admin")
        con.expect([r"Password:\s*$"], timeout=20)
        con.send(attempt[0], secret=True)
        i, _ = con.expect([r"New Password:\s*$", r"# $", r"Login incorrect"], timeout=30)
        if i == 0:
            con.send(password, secret=True)
            con.expect([r"Confirm Password:\s*$"], timeout=20)
            con.send(password, secret=True)
            i, _ = con.expect([r"# $", r"login:\s*$"], timeout=60)
            if i == 0:
                return
        elif i == 1:
            return
        if len(attempt) == 2:                    # blank failed: the password is already set
            con.expect([r"login:\s*$"], timeout=30, poke=5)
            continue
    raise RuntimeError("FortiGate admin login failed")


def fortios_run(con: RawConsole, lines: list[str], timeout: float = 60, check: bool = True) -> str:
    """Type CLI lines one at a time, waiting for the prompt after each. Raises ConfigError on a
    FortiOS error (check=False: carry on). Output paging is turned off first, so long `get`/`show`
    output comes back whole."""
    out = ""
    for line in ["config system console", "set output standard", "end", *lines]:
        con.send(line)
        _, seen = con.expect([_FOS_PROMPT], timeout=timeout)
        out += seen
        bad = _FOS_ERROR.search(seen)
        if bad and check:
            raise ConfigError(f"FortiOS rejected {line!r}: {bad.group(0)}")
    return out


# ---- Linux ----
_LINUX_PROMPT = r"[$#] $"
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def linux_login(con: RawConsole, user: str, password: str, timeout: float = 300, tries: int = 8) -> None:
    """Log in on a Linux serial console (Return is pressed every 15 s until `login:` shows).
    At first boot the login prompt can come up before cloud-init has made the user, and
    cloud-init's messages can land in the middle of a prompt, so a failed try is repeated."""
    i, _ = con.expect([r"login: $", _LINUX_PROMPT], timeout=timeout, poke=15)
    if i == 1:
        return
    for _ in range(tries):
        con.send(user)
        try:
            con.expect([r"Password: $"], timeout=20)
        except TimeoutError:
            con.expect([r"login: $"], timeout=30, poke=5)
            continue
        con.send(password, secret=True)
        i, _ = con.expect([_LINUX_PROMPT, r"Login incorrect", r"login: $"], timeout=60)
        if i == 0:
            return
        time.sleep(10)
        con.expect([r"login: $"], timeout=60, poke=5)
    raise RuntimeError("Linux console login failed")


def linux_run(con: RawConsole, command: str, timeout: float = 120) -> str:
    """Run one shell command and return its output (without the echoed command and prompt)."""
    marker = "__labctl_done__"
    con.send(f"{command}; echo {marker}")
    _, seen = con.expect([rf"\n{marker}\n.*{_LINUX_PROMPT}"], timeout=timeout)
    body = seen.split(f"; echo {marker}", 1)[-1]
    body = _ANSI.sub("", body.split(f"\n{marker}\n", 1)[0])   # bash's bracketed-paste codes, colours
    return body.strip("\n")
