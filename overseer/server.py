"""The inbox web server: login, items (with state.json attention merged in), signed replies, a verify
call for ovsr.py, and live updates over server-sent events.

Threat model: agent sessions on this machine run as the same Unix user, can curl this server and can
read and write its files. The defences are the password login (hash read once at startup), the Host
check (DNS rebinding), the per-session CSRF token, the in-memory snapshot of command text, and replies
signed with a key that exists only in this process.

Layout: App holds the state and logic; Handler maps routes to App calls and enforces Host, session and
CSRF before any route runs; make_server binds it (TCP 127.0.0.1 for serving, a unix socket for tests).
"""
import copy
import hmac
import json
import re
import secrets
import socket
import socketserver
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import auth
import inbox
import md
from state import empty_state, iso_from_ts, load_state
from wake import Waker

STATIC_DIR = Path(__file__).with_name("static")
STATIC_FILES = {"index.html": "text/html; charset=utf-8", "login.html": "text/html; charset=utf-8",
                "app.js": "text/javascript; charset=utf-8", "style.css": "text/css; charset=utf-8"}
HUMAN_REPLY_KINDS = ("option", "text", "ack", "veto")  # approve and run replies come only from the server's own flows
MAX_BODY = 64 * 1024
EVENTS_POLL_S = 2
EVENTS_PING_S = 20
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class NoPassword(RuntimeError):
    pass


class BadRequest(ValueError):
    pass


class Changed(Exception):
    """The item in the db no longer matches what the human was shown."""


CONTEXT_FIELDS = ("type", "session", "pr", "summary", "attention_id")


def _shown_fields(item):
    """What the human sees of an item and what a reply is bound to; fixed at first sight. Works for bare
    attention stand-ins too (their empty fields stay empty)."""
    return {"body": item.get("body") or "", "commands": item.get("commands") or [],
            "options": item.get("options") or [], "recommended": item.get("recommended"),
            "recommended_why": item.get("recommended_why"), **{k: item.get(k) for k in CONTEXT_FIELDS}}


# ---------------------------------------------------------------- App: state and logic

class App:
    def __init__(self, dir, cfg, now=time.time):
        self.dir = Path(dir)
        self.cfg = cfg
        self.now = now
        self.port = cfg["inbox_port"]
        self.db_path = self.dir / "inbox.db"
        self.state_path = self.dir / "state.json"
        self.auth_rec = auth.load_auth(self.dir / "inbox-auth.json")  # once: later overwrites have no effect
        if self.auth_rec is None:
            raise NoPassword("run set-password first")
        self.key = secrets.token_bytes(32)
        self.sessions = auth.Sessions(cfg["inbox_session_idle_h"] * 3600)
        self.ratelimit = auth.RateLimit()
        self.snapshots = {}
        self._made = set()  # items this process materialized from attention; only these take A: replies
        self.waker = Waker(cfg["inbox_wake_confirm_s"])
        self.log_requests = True
        self.closing = threading.Event()
        # _lock guards the db connection, sessions, snapshots and the waker; _login_lock serializes
        # logins so concurrent guesses can't slip past the rate limit, without stalling the API on scrypt.
        self._lock = threading.RLock()
        self._login_lock = threading.Lock()
        self._conn = inbox.connect(self.db_path)

    def close(self):
        """Ends the event streams and closes the database; call after the server stops taking requests."""
        self.closing.set()
        with self._lock:
            self._conn.close()

    def _iso(self):
        return iso_from_ts(self.now())

    def _state(self):
        try:
            return load_state(self.state_path)
        except (OSError, ValueError):
            return empty_state()  # a broken file must not take the page down

    # -- login and sessions

    def login(self, password):
        """Returns (sid, csrf); None for a wrong password; raises PermissionError when rate-limited."""
        with self._login_lock:
            now = self.now()
            if not self.ratelimit.allowed(now):
                raise PermissionError("too many attempts")
            if not (isinstance(password, str) and auth.check_password(self.auth_rec, password)):
                self.ratelimit.fail(now)
                return None
            self.ratelimit.reset()
        with self._lock:
            return self.sessions.create(self.now())

    def csrf_for(self, sid):
        if not sid:
            return None
        with self._lock:
            return self.sessions.csrf_for(sid, self.now())

    # -- items

    def shown(self, item):
        """What the human is shown for this item, fixed at first sight (see _shown_fields). Keyed by the
        item number, or by the "A:<id>" ref for a bare attention stand-in. Callers must not mutate it."""
        with self._lock:
            if item["id"] not in self.snapshots:
                self.snapshots[item["id"]] = json.loads(json.dumps(_shown_fields(item)))
            return self.snapshots[item["id"]]

    def snapshot(self, item):
        """The command list as first shown; the run endpoint (Task 8) runs this text, never the db's."""
        return copy.deepcopy(self.shown(item)["commands"])

    def tampered(self, item):
        return _shown_fields(item) != self.shown(item)

    def item_view(self, item):
        v = dict(item)
        v.update(copy.deepcopy(self.shown(item)))  # a copy: nothing the caller does reaches the snapshot
        v["tampered"] = self.tampered(item)
        v["body_html"] = md.render(v["body"])
        if item.get("bare"):
            return v
        v["id"] = inbox.display_id(item["id"])
        if "replies" in v:
            v["replies"] = [{k: val for k, val in r.items() if k != "sig"} for r in v["replies"]]
        return v

    def items(self, state=None):
        attention = (state or self._state())["attention"]
        with self._lock:
            listed = inbox.list_items(self._conn)
        return [self.item_view(i) for i in inbox.merge_attention(listed, attention)]

    def listing(self):
        state = self._state()
        with self._lock:
            rev = inbox.rev(self._conn)
            wake = self.waker.status()
        ov = state["overseer"]
        return {"rev": rev, "repo": self.cfg["repo"], "items": self.items(state), "wake": wake,
                "overseer": {"updated": state.get("updated"), "next_wake": ov.get("next_wake"), "tick": ov.get("tick")}}

    def _attention(self, aid):
        for a in self._state()["attention"]:
            if a.get("id") == aid:
                return a
        return None

    def _linked(self, aid):
        """The open or answered item this server made for this attention id, if any. Rows anyone else wrote
        with the same attention_id are not followed, so a planted item can't capture a reply to the bare one."""
        for i in inbox.list_items(self._conn):
            if i.get("attention_id") == aid and i.get("source") == "attention" and i["id"] in self._made:
                return i["id"]
        return None

    def _resolve(self, ref, materialize=False):
        """Item number for a ref ("I-3", "3", or "A:<attention id>"); KeyError if there is none."""
        if ref.startswith("A:"):
            aid = ref[2:]
            n = self._linked(aid)
            if n is not None:
                return n
            a = self._attention(aid)
            if not materialize or (a is None and ref not in self.snapshots):
                raise KeyError(ref)
            # made from what the human was shown; if state.json's entry has since changed or gone, refuse
            if a is None or self.tampered(inbox.merge_attention([], [a])[0]):
                raise Changed("item changed since shown")
            snap = self.snapshots[ref]
            rec = {"type": snap["type"], "summary": snap["summary"], "session": snap["session"], "pr": snap["pr"],
                   "body": "", "attention_id": aid}
            n = inbox.create_item(self._conn, rec, self._iso(), validate=False, source="attention")
            self._made.add(n)
            return n
        n = inbox.parse_id(ref)
        if n is None:
            raise KeyError(ref)
        return n

    def item(self, ref):
        """One item view with its replies and latest runs; a bare attention stand-in for an unlinked A: ref."""
        with self._lock:
            try:
                n = self._resolve(ref)
            except KeyError:
                if not ref.startswith("A:"):
                    raise
                n = None
            item = inbox.get_item(self._conn, n) if n is not None else None
        if n is None:
            a = self._attention(ref[2:])
            if a is None:
                raise KeyError(ref)
            return self.item_view(inbox.merge_attention([], [a])[0])
        if item is None:
            raise KeyError(ref)
        return self.item_view(item)

    # -- replies

    def reply(self, item_ref, kind, option=None, text=None):
        if kind not in inbox.REPLY_KINDS:
            raise BadRequest(f"unknown kind {kind!r}")
        with self._lock:
            try:
                # a bare attention item has no options, so an option reply must not materialize one
                n = self._resolve(item_ref, materialize=kind != "option")
            except KeyError:
                if kind == "option" and item_ref.startswith("A:") and (
                        self._attention(item_ref[2:]) or item_ref in self.snapshots):
                    raise BadRequest("option is not one of the item's labels")
                raise
            item = inbox.get_item(self._conn, n)
            if item is None:
                raise KeyError(item_ref)
            shown = self.shown(item)
            if kind == "option":
                if self.tampered(item):
                    raise Changed("item changed since shown")
                chosen = next((o for o in shown["options"] if o.get("label") == option), None)
                if chosen is None:
                    raise BadRequest("option is not one of the item's labels")
                # S2: the signed reply carries the option text as shown, not just a label into a mutable row
                note = (text or "").strip()
                text = chosen["text"] + (f"\n\nNote: {text}" if note else "")
            # signed inside the insert's transaction: no reader ever sees this reply unsigned
            # bound to the item as shown, so editing the row's session or PR later can't redirect the answer
            context = {k: shown[k] for k in CONTEXT_FIELDS}
            rec = inbox.add_reply(self._conn, n, kind, self._iso(), option=option, text=text, key=self.key,
                                  context=context)
            self.waker.request(self.now())
        return rec

    def verify(self, reply, sig):
        if not isinstance(reply, dict) or not isinstance(sig, str):
            return False
        try:
            return inbox.verify(self.key, reply, sig)
        except (TypeError, ValueError):
            return False

    # -- live events

    def events_key(self):
        with self._lock:
            rev = inbox.rev(self._conn)
        try:
            mtime = self.state_path.stat().st_mtime_ns
        except OSError:
            mtime = None
        return rev, mtime

    def poll(self):
        """Work done on every events tick: snapshot what's listed (shrinks the tamper window), then wake."""
        attention = self._state()["attention"]
        with self._lock:
            listed = inbox.list_items(self._conn)
        for i in inbox.merge_attention(listed, attention):  # bare stand-ins too
            self.shown(i)
        self.wake_tick()

    def wake_tick(self):
        pass  # Task 8: decide and deliver the wake note


# ---------------------------------------------------------------- Handler: routes and enforcement

ROUTES = []  # (method, compiled path regex, handler method name)


def route(method, pattern):
    def deco(fn):
        ROUTES.append((method, re.compile(pattern + r"\Z"), fn.__name__))
        return fn
    return deco


def make_handler(app):
    class Handler(_Handler):
        pass
    Handler.app = app
    return Handler


class _Handler(BaseHTTPRequestHandler):
    app = None
    server_version = "ovsr-inbox"
    sys_version = ""

    # -- plumbing

    def address_string(self):
        ca = self.client_address
        return ca[0] if isinstance(ca, tuple) and ca else "local"

    def log_message(self, format, *args):
        if self.app.log_requests:
            sys.stderr.write(f"{self.log_date_time_string()} {format % args}\n")

    def _send(self, status, body=b"", ctype="application/json", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in {**SECURITY_HEADERS, **(headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status, obj, headers=None):
        self._send(status, json.dumps(obj).encode(), headers=headers)

    def _read_raw(self):
        """Read the whole (capped) body up front, so an early 403 doesn't cut off a client mid-send."""
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > MAX_BODY:
            self.close_connection = True
            return None
        return self.rfile.read(n)

    def _body(self):
        if self._raw is None:
            raise BadRequest("bad or too large body")
        try:
            obj = json.loads(self._raw or b"{}")
        except ValueError:
            raise BadRequest("invalid JSON")
        if not isinstance(obj, dict):
            raise BadRequest("expected a JSON object")
        return obj

    def _sid(self):
        return auth.parse_cookies(self.headers.get("Cookie")).get("sid")

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        self._raw = self._read_raw() if method == "POST" else b""
        if not auth.host_ok(self.headers.get("Host"), self.app.port):
            return self._json(403, {"error": "bad host"})
        path = urllib.parse.urlsplit(self.path).path
        self.session_csrf = None
        if path.startswith("/api/") and not (method == "POST" and path == "/api/login"):
            self.session_csrf = self.app.csrf_for(self._sid())
            if self.session_csrf is None:
                return self._json(401, {"error": "login required"})
            if method == "POST":
                got = self.headers.get("X-CSRF") or ""
                if not hmac.compare_digest(got.encode(), self.session_csrf.encode()):
                    return self._json(403, {"error": "bad csrf token"})
        for m, rx, name in ROUTES:
            match = rx.match(path)
            if m == method and match:
                args = [urllib.parse.unquote(g) for g in match.groups()]
                try:
                    return getattr(self, name)(*args)
                except BadRequest as e:
                    return self._json(400, {"error": str(e)})
                except KeyError:
                    return self._json(404, {"error": "no such item"})
                except inbox.ClosedItem:
                    return self._json(409, {"error": "item closed"})
                except Changed as e:
                    return self._json(409, {"error": str(e)})
        return self._json(404, {"error": "not found"})

    # -- pages (no session needed except for the inbox itself)

    def _static(self, name):
        self._send(200, (STATIC_DIR / name).read_bytes(), STATIC_FILES[name])

    @route("GET", "/login")
    def page_login(self):
        self._static("login.html")

    @route("GET", "/")
    def page_index(self):
        if self.app.csrf_for(self._sid()) is None:
            return self._send(302, headers={"Location": "/login"}, ctype="text/plain")
        self._static("index.html")

    @route("GET", "/static/([^/]+)")
    def static(self, name):
        if name not in STATIC_FILES:
            return self._json(404, {"error": "not found"})
        self._static(name)

    # -- login (Host checked; no session or CSRF)

    @route("POST", "/api/login")
    def api_login(self):
        try:
            got = self.app.login(self._body().get("password"))
        except PermissionError:
            return self._json(429, {"error": "too many attempts; wait a few minutes"})
        if got is None:
            return self._json(401, {"error": "wrong password"})
        sid, csrf = got
        self._json(200, {"csrf": csrf}, headers={"Set-Cookie": auth.cookie_header(sid)})

    # -- API (session required; POSTs also need X-CSRF; both enforced in _dispatch)

    @route("GET", "/api/session")
    def api_session(self):
        self._json(200, {"csrf": self.session_csrf})

    @route("GET", "/api/items")
    def api_items(self):
        self._json(200, self.app.listing())

    @route("GET", "/api/items/([^/]+)")
    def api_item(self, ref):
        self._json(200, self.app.item(ref))

    @route("POST", "/api/items/([^/]+)/reply")
    def api_reply(self, ref):
        b = self._body()
        kind, option, text = b.get("kind"), b.get("option"), b.get("text")
        if kind not in HUMAN_REPLY_KINDS:
            raise BadRequest("kind must be one of " + ", ".join(HUMAN_REPLY_KINDS))
        if not all(x is None or isinstance(x, str) for x in (option, text)):
            raise BadRequest("option and text must be strings")
        if kind == "text" and not (text or "").strip():
            raise BadRequest("a text reply needs text")
        rec = self.app.reply(ref, kind, option=option if kind == "option" else None, text=text)
        self._json(200, {"reply_id": rec["id"]})

    @route("GET", "/api/events")
    def api_events(self):
        app = self.app
        last = app.events_key()  # baseline before the headers go out, so nothing after them is missed
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        last_ping = time.monotonic()
        try:
            while not app.closing.wait(EVENTS_POLL_S):
                app.poll()
                key = app.events_key()
                if key != last:
                    last = key
                    self.wfile.write(f"event: rev\ndata: {key[0]}\n\n".encode())
                    self.wfile.flush()
                if time.monotonic() - last_ping >= EVENTS_PING_S:
                    last_ping = time.monotonic()
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass  # the page went away
        except sqlite3.ProgrammingError:
            if not app.closing.is_set():  # closed under us during shutdown is expected; anything else is not
                raise

    # -- verify (no login: it can only confirm a signature, never produce one)

    @route("POST", "/internal/verify")
    def internal_verify(self):
        b = self._body()
        self._json(200, {"valid": self.app.verify(b.get("reply"), b.get("sig"))})


# ---------------------------------------------------------------- servers

class _UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def make_server(app, address, family=socket.AF_INET):
    """TCP on 127.0.0.1 only, or a unix socket path (tests)."""
    handler = make_handler(app)
    if family == socket.AF_UNIX:
        return _UnixHTTPServer(address, handler)
    host, port = address
    if host != "127.0.0.1":
        raise ValueError("refusing to listen beyond localhost without TLS")
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    app.port = srv.server_address[1]
    return srv
