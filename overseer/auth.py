"""Login primitives for the inbox web server: scrypt password record, in-memory sessions with CSRF
tokens, a failed-login rate limit, and the Host-header check. Pure and stdlib-only.

Threat model: other processes on this machine run as the same user and can read any file we can, so
only a salted scrypt hash is stored (mode 0600) and session cookies live only in server memory."""
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path

_N, _R, _P = 2**14, 8, 1


def _scrypt(pw, salt, n, r, p):
    # maxmem raised: OpenSSL's 32 MiB default is too tight for n=2**14, r=8 on some builds.
    return hashlib.scrypt(pw.encode(), salt=salt, n=n, r=r, p=p, dklen=32, maxmem=128 * 1024 * 1024)


def hash_password(pw):
    salt = secrets.token_bytes(16)
    return {"salt": salt.hex(), "n": _N, "r": _R, "p": _P, "hash": _scrypt(pw, salt, _N, _R, _P).hex()}


def check_password(rec, pw):
    try:
        got = _scrypt(pw, bytes.fromhex(rec["salt"]), rec["n"], rec["r"], rec["p"])
        return hmac.compare_digest(got, bytes.fromhex(rec["hash"]))
    except (KeyError, TypeError, ValueError):
        return False


def write_auth(path, rec):
    """Atomic write, mode 0600 from the moment the file exists (no world-readable window)."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)  # a stale tmp from a crash could carry other bits
        with os.fdopen(fd, "w") as f:
            fd = None
            f.write(json.dumps(rec))
    finally:
        if fd is not None:
            os.close(fd)
    os.replace(tmp, path)


def load_auth(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


class Sessions:
    def __init__(self, idle_s):
        self.idle_s = idle_s
        self._s = {}  # sid -> [csrf, last_seen]

    def create(self, now):
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self._s[sid] = [csrf, now]
        return sid, csrf

    def csrf_for(self, sid, now):
        ent = self._s.get(sid)
        if ent is None:
            return None
        if now - ent[1] > self.idle_s:
            del self._s[sid]
            return None
        ent[1] = now
        return ent[0]

    def drop(self, sid):
        self._s.pop(sid, None)


class RateLimit:
    def __init__(self, max_fails=5, window_s=300):
        self.max_fails, self.window_s = max_fails, window_s
        self._fails = []

    def _prune(self, now):
        self._fails = [t for t in self._fails if now - t < self.window_s]

    def allowed(self, now):
        self._prune(now)
        return len(self._fails) < self.max_fails

    def fail(self, now):
        self._prune(now)
        self._fails.append(now)

    def reset(self):
        self._fails = []


def host_ok(host):
    # The name is what stops DNS rebinding; the port is ignored so an ssh tunnel on another local port works.
    name, sep, port = (host or "").partition(":")
    if sep and not port.isdigit():
        return False
    return name in ("localhost", "127.0.0.1")


def cookie_header(sid):
    return f"sid={sid}; HttpOnly; SameSite=Strict; Path=/"


def parse_cookies(header):
    out = {}
    for part in (header or "").split(";"):
        k, sep, v = part.strip().partition("=")
        if sep and k:
            out[k] = v
    return out
