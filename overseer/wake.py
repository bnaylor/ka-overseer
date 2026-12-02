"""Wake the Overseer when the human replies in the inbox.

Primary path: inject a short note into the Overseer's Claude Code session over its cross-session
peer socket. Fallback: type the note into its tmux pane.

The peer-socket code is vendored (copied, no import) from ~/src/c2c/src/c2c/ferry/:
  registry.py  read_sessions, pid_alive, peer_token_for
  wire.py      build_wrapper, _escape, build_user_message, encode_frames, protocol_ok
  localpeer.py inject (auth frame + user frame, sleep 0.15 after write)
The frame layout must match c2c's byte for byte: wrapper attribute order `from`, `from-name`,
`from-mode`; `"priority": "next"`; `msgV: 1`. This server is not a registered peer.

Waker is pure (no I/O, time is passed in): the server executes its decisions.
"""
import hashlib
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path

# Claude Code drops a note identical to one it got in the last 30 s, so every note names the newest
# reply's item and the time it was sent.
NOTE = "INBOX: {n} new repl{ies} ({where}) - run ovsr.py replies"

FROM_URI = "uds:/dev/null"
FROM_NAME = "overseer-inbox"
PROTOCOL_VERSION = 1

_PID_JSON = re.compile(r"^\d+\.json$")
_TAG = "cross-session-message"
_OPEN = f"<{_TAG}"
_CLOSE = f"</{_TAG}>"


def note(n: int, item: str = None, at: str = "") -> str:
    """item: the newest unconsumed reply's item (I-12); at: the send time (14:03:22)."""
    where = ", ".join(x for x in (item, at) if x) or "-"
    return NOTE.format(n=n, ies="y" if n == 1 else "ies", where=where)


# ---- vendored from c2c ferry/registry.py ----

def pid_alive(pid) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError, OverflowError):
        return False
    return True


def read_sessions(sessions_dir: str, is_alive=pid_alive) -> list:
    out = []
    try:
        names = os.listdir(sessions_dir)
    except OSError:
        return out
    for fn in names:
        if not _PID_JSON.match(fn):
            continue
        try:
            with open(os.path.join(sessions_dir, fn), "r", encoding="utf-8") as f:
                entry = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(entry, dict) or not is_alive(entry.get("pid")):
            continue
        out.append(entry)
    return out


def peer_token_for(entry: dict, sessions_dir: str):
    sock = entry.get("messagingSocketPath")
    pid = entry.get("pid")
    if not sock or pid is None:
        return None
    h = hashlib.sha256(sock.encode()).hexdigest()  # no realpath
    try:
        with open(os.path.join(sessions_dir, f"{pid}.{h}.key"), "r", encoding="utf-8") as f:
            return json.load(f).get("peerToken")
    except (OSError, ValueError, AttributeError):
        return None


# ---- vendored from c2c ferry/wire.py ----

def protocol_ok(entry: dict) -> bool:
    return entry.get("peerProtocol") == PROTOCOL_VERSION


def _escape(body: str) -> str:
    return body.replace(_CLOSE, "<\\" + _CLOSE[1:]).replace(_OPEN, "<\\" + _OPEN[1:])


def build_wrapper(from_uri: str, from_name: str, body: str, from_mode: str = "prompting") -> str:
    attrs = [f'from="{from_uri}"', f'from-name="{from_name}"', f'from-mode="{from_mode}"']
    return f"<{_TAG} {' '.join(attrs)}>\n{_escape(body)}\n</{_TAG}>"


def build_user_message(from_uri: str, from_name: str, body: str, msg_id: str) -> dict:
    return {
        "msgV": 1,
        "msg_id": msg_id,
        "type": "user",
        "message": {"role": "user", "content": build_wrapper(from_uri, from_name, body)},
        "priority": "next",
        "from": from_uri,
    }


def encode_frames(token: str, user_msg: dict) -> bytes:
    auth = json.dumps({"type": "auth", "token": token}, separators=(",", ":"))
    user = json.dumps(user_msg, separators=(",", ":"))
    return (auth + "\n" + user + "\n").encode("utf-8")


# ---- delivery ----

def find_session(sessions_dir: str, name: str, is_alive=pid_alive):
    if not name:  # an unnamed session must never match a missing name
        return None
    live = [s for s in read_sessions(sessions_dir, is_alive)
            if protocol_ok(s) and s.get("name") == name]
    live.sort(key=lambda s: s.get("statusUpdatedAt", 0), reverse=True)
    return live[0] if live else None


def frames(token: str, body: str, msg_id: str) -> bytes:
    return encode_frames(token, build_user_message(FROM_URI, FROM_NAME, body, msg_id))


def inject(sessions_dir: str, name: str, body: str):
    if not name:
        return False, "no overseer name"
    entry = find_session(sessions_dir, name)
    if not entry:
        return False, "no session"
    token = peer_token_for(entry, sessions_dir)
    if not token:
        return False, "no token"
    raw = frames(token, body, f"inbox-{time.time_ns()}")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    try:
        s.connect(entry["messagingSocketPath"])
        s.sendall(raw)
        time.sleep(0.15)  # macOS buffer-flush parity with c2c
    except OSError as e:
        return False, str(e)
    finally:
        s.close()
    return True, ""


def tmux_send(target: str, body: str, run=subprocess.run):
    if not target:
        return False, "no tmux target"
    try:
        run(["tmux", "send-keys", "-t", target, "-l", body], check=True, capture_output=True, timeout=10)
        run(["tmux", "send-keys", "-t", target, "Enter"], check=True, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return True, ""


def overseer_name(dir: Path):
    try:
        lines = (Path(dir) / "OVERSEER").read_text().splitlines()
    except OSError:
        return None
    return lines[0].strip() or None if lines else None


class Waker:
    """Decides when to nudge the Overseer. Pure: the caller does the I/O and reports back."""

    def __init__(self, confirm_s: float, coalesce_s: float = 5):
        self.confirm_s = confirm_s
        self.coalesce_s = coalesce_s
        self._pending = False
        self._last_note = None
        self._last_path = None
        self._last_ok = False
        self._inject_ok = False
        self._tmux_done = False
        self._error = ""
        self._unwoken = False

    def request(self, now) -> None:
        self._pending = True

    def decide(self, now, oldest_unconsumed_ts, count):
        if count == 0:
            self._unwoken = False  # everything was consumed, late or not
        if self._pending and (self._last_note is None or now - self._last_note >= self.coalesce_s):
            return "inject"
        if self._last_path == "inject" and not self._tmux_done:
            if not self._last_ok:
                return "tmux"
            if (count > 0 and oldest_unconsumed_ts is not None
                    and oldest_unconsumed_ts <= self._last_note
                    and now - self._last_note >= self.confirm_s):
                return "tmux"
        return None

    def sent(self, path: str, ok: bool, now, error: str = "") -> None:
        self._last_note = now
        self._last_path = path
        self._last_ok = ok
        self._error = "" if ok else error
        if path == "inject":
            self._pending = False
            self._inject_ok = ok
            self._tmux_done = False
            self._unwoken = False
        else:
            self._tmux_done = True
            self._unwoken = not ok  # tmux only runs after a failed or unconfirmed inject

    def status(self) -> dict:
        return {"path": self._last_path, "ok": self._last_ok, "ts": self._last_note,
                "error": self._error, "unwoken": self._unwoken}
