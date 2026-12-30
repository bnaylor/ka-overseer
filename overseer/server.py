"""The inbox web server: login, items (with state.json attention merged in), signed replies, a verify
call for ovsr.py, and live updates over server-sent events.

Threat model: agent sessions on this machine run as the same Unix user, can curl this server and can
read and write its files. The defences are the password login (hash read once at startup), the Host
check (DNS rebinding), the per-session CSRF token, the in-memory snapshot of command text, and replies
signed with a key that exists only in this process.

Layout: App holds the state and logic; Handler maps routes to App calls and enforces Host, session and
CSRF before any route runs; make_server binds it (TCP 127.0.0.1 for serving, a unix socket for tests);
main is the serve / set-password CLI.

Actions: command steps run the snapshot text through runner.Runner and stream over SSE; lgtm items get
facts, a cached summary and an approve that acts only on the PR of a live lgtm item as shown; wake_tick
carries out the Waker's decisions (inject, then tmux), from the events loop and a background thread.
"""
import argparse
import copy
import getpass
import hmac
import json
import os
import re
import secrets
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import auth
import config
import inbox
import lgtm
import md
import runner
import wake
from state import empty_state, iso_from_ts, load_state, parse_iso
from wake import Waker

STATIC_DIR = Path(__file__).with_name("static")
STATIC_FILES = {"index.html": "text/html; charset=utf-8", "login.html": "text/html; charset=utf-8",
                "app.js": "text/javascript; charset=utf-8", "style.css": "text/css; charset=utf-8"}
HUMAN_REPLY_KINDS = ("option", "text", "ack", "veto")  # approve and run replies come only from the server's own flows
MAX_BODY = 64 * 1024
EVENTS_POLL_S = 2
EVENTS_PING_S = 20
WAKE_TICK_S = 2          # the background wake loop, so replies wake the Overseer with no page open
RUN_TAIL_CHARS = 4000    # output sent to the Overseer with a run record
CLAUDE_FAILED = "(claude failed:"  # lgtm.summarize's failure text; never cached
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


class Conflict(Exception):
    """409 with this body (a dict, or a message that becomes {"error": ...})."""

    def __init__(self, body):
        super().__init__(body)
        self.body = body if isinstance(body, dict) else {"error": body}


class Upstream(Exception):
    """GitHub (gh) failed: 502."""


CONTEXT_FIELDS = ("type", "session", "pr", "summary", "attention_id")


def _bare_key(ref, since):
    """Snapshot key of one version of a bare attention stand-in."""
    return f"{ref}@{since}"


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
        self._vouched = set()  # reply ids /internal/verify has confirmed; each is confirmed once
        # (pr, head) -> Claude summary. In memory only: a summary written into inbox.db by anyone else
        # must never be shown as the model's. A restart regenerates on the next view.
        self._summaries = {}
        self.waker = Waker(cfg["inbox_wake_confirm_s"])
        self._wake_req = False  # a reply wants a wake; handed to the Waker by wake_tick (set under _lock)
        self._wake_status = self.waker.status()  # copy for listing(), refreshed after each delivery
        self.log_requests = True
        self.closing = threading.Event()
        # _lock guards the db connection, sessions, snapshots, _wake_req and _wake_status; _wake_lock guards
        # the Waker itself and is held across a delivery, so the API never waits on inject or tmux;
        # _login_lock serializes logins so concurrent guesses can't slip past the rate limit, without
        # stalling the API on scrypt.
        self._lock = threading.RLock()
        self._wake_lock = threading.Lock()
        self._login_lock = threading.Lock()
        self._approve_lock = threading.Lock()  # one approve at a time; held across the gh calls, not _lock
        self._conn = inbox.connect(self.db_path)
        self.runner = runner.Runner(cfg["inbox_command_timeout_s"])
        # run_id -> {"run": runner.Run, "item", "step", "cmd", "sent", "settled": Event} for runs this process
        # started. Run records are sent from here, never from the runs table, which anyone can edit.
        self._runs = {}
        self._wake_thread = None

    def close(self):
        """Ends the event streams and the wake loop and closes the database; call after the server stops
        taking requests."""
        self.closing.set()
        if self._wake_thread is not None:
            self._wake_thread.join(10)
        with self._lock:
            self._conn.close()

    def start_waker(self):
        """The background wake loop: replies wake the Overseer even with no page open."""
        def loop():
            while not self.closing.wait(WAKE_TICK_S):
                try:
                    self.wake_tick()
                except Exception:
                    if self.closing.is_set():
                        return
                    traceback.print_exc(file=sys.stderr)
        self._wake_thread = threading.Thread(target=loop, name="inbox-wake", daemon=True)
        self._wake_thread.start()

    def settle_runs(self, timeout):
        """Wait until every run this process started has finished and been recorded (tests, shutdown)."""
        with self._lock:
            pending = [r["settled"] for r in self._runs.values()]
        deadline = time.monotonic() + timeout
        for ev in pending:
            ev.wait(max(0, deadline - time.monotonic()))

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
        item number, or for a bare attention stand-in by its "A:<id>" ref and `since`: a session that asks a
        new question keeps its id but gets a new `since`, and that is a new sighting, not a tampered one.
        Callers must not mutate it."""
        key = _bare_key(item["id"], item.get("since")) if item.get("bare") else item["id"]
        with self._lock:
            if key not in self.snapshots:
                self.snapshots[key] = json.loads(json.dumps(_shown_fields(item)))
            return self.snapshots[key]

    def snapshot(self, item):
        """The command list as first shown; the run endpoint (Task 8) runs this text, never the db's."""
        return copy.deepcopy(self.shown(item)["commands"])

    def tampered(self, item):
        return _shown_fields(item) != self.shown(item)

    def item_view(self, item):
        v = dict(item)
        v.update(copy.deepcopy(self.shown(item)))  # a copy: nothing the caller does reaches the snapshot
        v["tampered"] = self.tampered(item)
        v["body_html"] = md.render(v["body"], item.get("repo") or self.cfg.get("repo"))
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
            wake = dict(self._wake_status)
        ov = state["overseer"]
        return {"rev": rev, "repo": self.cfg["repo"], "items": self.items(state), "wake": wake,
                "overseer": {"updated": state.get("updated"), "last_tick": ov.get("last_tick"),
                             "next_wake": ov.get("next_wake"), "tick": ov.get("tick")}}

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

    def _seen_bare(self, ref):
        return any(k.startswith(ref + "@") for k in self.snapshots)

    def _check_bare_version(self, ref, a, since):
        """Changed unless `a` (the live attention entry for bare `ref`) is the version the human was shown:
        same `since`, a snapshot the server took when it served that version, and no edit since."""
        if (a is None or a.get("since") != since or _bare_key(ref, since) not in self.snapshots
                or self.tampered(inbox.stand_in(a))):
            raise Changed("item changed since shown")

    def _resolve(self, ref, materialize=False, since=None):
        """Item number for a ref ("I-3", "3", or "A:<attention id>"); KeyError if there is none. Materializing
        a bare ref needs the `since` of the version the human was shown."""
        if ref.startswith("A:"):
            aid = ref[2:]
            n = self._linked(aid)
            if n is not None:
                return n
            a = self._attention(aid)
            if not materialize or (a is None and not self._seen_bare(ref)):
                raise KeyError(ref)
            # made from the version the human was shown; if state.json's entry has moved on (a new question,
            # a rewrite) or gone, was edited without moving on, or this version was never served, refuse
            self._check_bare_version(ref, a, since)
            snap = self.snapshots[_bare_key(ref, since)]
            rec = {"type": snap["type"], "summary": snap["summary"], "session": snap["session"], "pr": snap["pr"],
                   "body": "", "attention_id": aid}
            n = inbox.create_item(self._conn, rec, self._iso(), validate=False, source="attention")
            self._made.add(n)
            # the new item is what the human saw, not whatever the row says by the time it's read back
            self.snapshots[n] = {**copy.deepcopy(snap), "attention_id": aid}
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
            return self.item_view(inbox.stand_in(a))
        if item is None:
            raise KeyError(ref)
        return self.item_view(item)

    # -- replies

    def reply(self, item_ref, kind, option=None, text=None, since=None):
        """`since`: for a bare "A:" ref, the `since` of the version the human was shown."""
        if kind not in inbox.REPLY_KINDS:
            raise BadRequest(f"unknown kind {kind!r}")
        with self._lock:
            try:
                # a bare attention item has no options, so an option reply must not materialize one
                n = self._resolve(item_ref, materialize=kind != "option", since=since)
            except KeyError:
                if kind == "option" and item_ref.startswith("A:") and (
                        self._attention(item_ref[2:]) or self._seen_bare(item_ref)):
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
            self._wake_req = True
        return rec

    def verify(self, reply, sig):
        """True once per reply: a reply whose consumed flag was reset in the db is not vouched for again."""
        if not isinstance(reply, dict) or not isinstance(sig, str):
            return False
        try:
            ok = inbox.verify(self.key, reply, sig)
        except (TypeError, ValueError):
            return False
        if not ok:
            return False
        with self._lock:
            if reply.get("id") in self._vouched:
                return False
            self._vouched.add(reply.get("id"))
        return True

    # -- command runs

    def start_run(self, item_ref, step):
        """Run step `step` (1-based) of a command item: the command text as shown, never the db's."""
        if not isinstance(step, int) or isinstance(step, bool):
            raise BadRequest("step must be an integer")
        with self._lock:
            n = self._resolve(item_ref)
            item = inbox.get_item(self._conn, n)
            if item is None:
                raise KeyError(item_ref)
            if item["status"] == "closed":
                raise inbox.ClosedItem(inbox.display_id(n))
            if item["type"] != "command":
                raise BadRequest("not a command item")
            if self.tampered(item):
                raise Changed("command changed since shown")
            cmds = self.snapshot(item)
            if not 1 <= step <= len(cmds):
                raise BadRequest(f"step must be between 1 and {len(cmds)}")
            if step > 1:
                prev = item["runs"].get(step - 1)
                if prev is None or prev["exit_code"] != 0:
                    raise Conflict("previous step has not succeeded")
            key = (n, step)
            if self.runner.running(key):  # starts happen under _lock, so this check can't go stale
                raise Conflict("step is already running")
            cmd = cmds[step - 1]["cmd"]
            run_id = inbox.record_run(self._conn, n, step, cmd, self._iso())
            entry = {"item": n, "step": step, "cmd": cmd, "sent": False, "settled": threading.Event()}
            try:
                entry["run"] = self.runner.start(key, run_id, cmd, self._run_done)
            except runner.AlreadyRunning:
                inbox.finish_run(self._conn, run_id, -1, "", self._iso())
                raise Conflict("step is already running")
            except OSError as e:
                inbox.finish_run(self._conn, run_id, -1, f"could not start: {e}", self._iso())
                raise Conflict(f"could not start: {e}")
            self._runs[run_id] = entry
        return run_id

    def _run_done(self, run):
        """runner's on_done: record the result; a success goes to the Overseer at once. runner swallows
        anything raised here, so failures are reported on stderr instead."""
        try:
            with self._lock:  # also waits out start_run, so the run is registered before it's recorded
                if self.closing.is_set():
                    sys.stderr.write(f"run {run.run_id} finished after shutdown (exit {run.exit_code}); not recorded\n")
                    return
                inbox.finish_run(self._conn, run.run_id, run.exit_code, run.tail(), self._iso())
            if run.exit_code == 0 and not run.timed_out:
                self.send_run(run.run_id, note=None)
        except Exception:
            sys.stderr.write(f"run {run.run_id}: recording the result failed\n")
            traceback.print_exc(file=sys.stderr)
        finally:
            entry = self._runs.get(run.run_id)
            if entry is not None:
                entry["settled"].set()

    def run_for(self, run_id):
        """(live runner.Run or None, runs-table row or None) for streaming."""
        with self._lock:
            entry = self._runs.get(run_id)
            row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if entry is None and row is None:
            raise KeyError(run_id)
        return (entry["run"] if entry else None), (dict(row) if row else None)

    def send_run(self, run_id, note=None):
        """Send a finished run to the Overseer as a signed reply of kind "run", and wake it."""
        with self._lock:
            entry = self._runs.get(run_id)
            if entry is None:
                # the runs table is editable by anyone; only results this process saw are signed and sent
                row = self._conn.execute("SELECT id FROM runs WHERE id = ?", (run_id,)).fetchone()
                if row is None:
                    raise KeyError(run_id)
                raise Conflict("this run is from an earlier server; run it again to send it")
            run = entry["run"]
            if not run.done.is_set():
                raise Conflict("run has not finished")
            item = inbox.get_item(self._conn, entry["item"])
            if item is None:
                raise KeyError(run_id)
            shown = self.shown(item)
            if entry["sent"]:
                # a success is sent on its own the moment it finishes, so a note typed afterwards arrives
                # as a follow-up text reply, even if the Overseer has closed the item since
                if not note:
                    raise Conflict("already sent")
                context = {k: shown[k] for k in CONTEXT_FIELDS}
                rec = inbox.add_reply(self._conn, entry["item"], "text", self._iso(),
                                      text=f"Note on step {entry['step']} (its result was already sent): {note}",
                                      key=self.key, context=context, allow_closed=True)
                self._wake_req = True
                return rec
            record = {"step": entry["step"], "cmd": entry["cmd"], "exit_code": run.exit_code,
                      "timed_out": run.timed_out, "tail": run.tail()[-RUN_TAIL_CHARS:], "note": note}
            context = {k: shown[k] for k in CONTEXT_FIELDS}
            rec = inbox.add_reply(self._conn, entry["item"], "run", self._iso(), run=record, key=self.key,
                                  context=context)
            entry["sent"] = True
            inbox.mark_run_sent(self._conn, run_id)
            self._wake_req = True
        return rec

    # -- lgtm items

    def _lgtm_pr(self, item_ref):
        """The PR of a live lgtm item, as the human was shown it. Bare A: refs are allowed."""
        with self._lock:
            try:
                n = self._resolve(item_ref)
            except KeyError:
                if not item_ref.startswith("A:"):
                    raise
                n = None
            if n is not None:
                item = inbox.get_item(self._conn, n)
                if item is None:
                    raise KeyError(item_ref)
                if item["status"] == "closed":
                    raise inbox.ClosedItem(inbox.display_id(n))
            else:
                a = self._attention(item_ref[2:])
                if a is None:  # swept from state.json: no longer live
                    raise KeyError(item_ref)
                item = inbox.stand_in(a)
            shown = self.shown(item)
            if shown["type"] != "lgtm":
                raise BadRequest("not an lgtm item")
            if self.tampered(item):
                raise Changed("item changed since shown")
        pr = shown["pr"]
        if isinstance(pr, str) and pr.isdigit():
            pr = int(pr)
        if not isinstance(pr, int) or isinstance(pr, bool):
            raise BadRequest("item has no PR")
        if item.get("repo") and item["repo"] != self.cfg["repo"]:
            # approve, facts and the summary all read the configured repo: #N there is a different PR
            raise BadRequest(f"this PR is in {item['repo']}; the approve button only works for {self.cfg['repo']}")
        return pr

    def _lgtm_facts(self, pr):
        """Fresh facts from GitHub: (raw, facts, since, warnings, blockers). Upstream on any gh failure."""
        repo = self.cfg["repo"]
        try:
            raw = lgtm.fetch(pr, repo)
            f = lgtm.facts(raw)
            since = lgtm.since_pending(raw, f, repo)
            pending_comments = 0
            if f["pending"]:
                pending_comments = len(lgtm.gh(f"repos/{repo}/pulls/{pr}/reviews/{f['pending']['id']}/comments",
                                               paginate=True) or [])
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as e:
            raise Upstream(f"fetching #{pr} failed: {e}")
        return raw, f, since, lgtm.warnings(raw, f, since, pending_comments), lgtm.blockers(raw)

    def lgtm_view(self, item_ref):
        raw, f, since, warns, blocks = self._lgtm_facts(self._lgtm_pr(item_ref))
        # head in full: the page sends it back with approve, which refuses if the PR has moved since
        return {"view": lgtm.view(raw, f, since), "warnings": warns, "blockers": blocks, "head": f["head"]}

    def lgtm_summary(self, item_ref):
        pr = self._lgtm_pr(item_ref)
        raw, f, since, _, _ = self._lgtm_facts(pr)
        with self._lock:
            got = self._summaries.get((pr, f["head"]))
        if got is not None:
            return got
        summary = lgtm.summarize(raw, since, self.cfg["lgtm_model"])
        if not summary.startswith(CLAUDE_FAILED):  # a failure is retried next time, never cached
            with self._lock:
                self._summaries[(pr, f["head"])] = summary
        return summary

    def approve(self, item_ref, confirm, head, shown_since=None, note=None):
        """Approve the PR of a live lgtm item as the human, at the head the page showed (`head`, full SHA):
        refuse if the PR has moved since, refuse on blockers, ask again on warnings. For a bare "A:" ref,
        `shown_since` is the version the page showed; refuse before GitHub if the entry has moved on."""
        with self._approve_lock:
            pr = self._lgtm_pr(item_ref)
            if item_ref.startswith("A:"):
                with self._lock:
                    if self._linked(item_ref[2:]) is None:
                        self._check_bare_version(item_ref, self._attention(item_ref[2:]), shown_since)
            raw, f, since, warns, blocks = self._lgtm_facts(pr)
            if f["head"] != head:
                raise Conflict({"error": "PR changed since shown", "head": f["head"]})
            if blocks:
                raise Conflict({"blockers": blocks})
            if warns and not confirm:
                raise Conflict({"needs_confirm": True, "warnings": warns})
            try:
                res = lgtm.approve(pr, self.cfg["repo"], raw["me"], f, self.cfg["lgtm_body"])
            except RuntimeError as e:
                raise Upstream(str(e))
            text = f"approved #{pr} at {res['commit'][:8]}"
            if res["commit"] != res["head"]:
                text += f" (head {res['head'][:8]})"
            if note and note.strip():  # the human's note reaches the Overseer only; the GitHub review body is fixed
                text += f"\n\nNote: {note.strip()}"
            # GitHub has approved by now. If the item closed, or a bare item's attention entry changed or was
            # swept, during the gh calls, that must not read as a refusal: report it approved but unrecorded.
            try:
                rec = self.reply(item_ref, "approve", text=text, since=shown_since)
            except inbox.ClosedItem:
                reason = "item closed"
            except Changed as e:
                reason = str(e)
            except KeyError:
                reason = "item gone"
            else:
                return {"approved": True, "recorded": True, "text": rec["text"], "reply_id": rec["id"]}
            sys.stderr.write(f"approve: {text} on GitHub, but no reply was recorded for {item_ref}: {reason}\n")
            return {"approved": True, "recorded": False, "text": text, "reason": reason}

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
        """Carry out the Waker's decision. Runs once per open event stream per tick and from the background
        loop, so it is idempotent (the Waker rate-limits). _wake_lock is held from decide() through delivery
        to sent(), so two callers can't double-deliver; a caller that finds it held skips this tick. _lock
        is held only to read the replies and take the pending request, never during inject or tmux. A reply
        saved mid-delivery sets _wake_req again, so that delivery's sent() can't clear it unsent."""
        if not self._wake_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                if self.closing.is_set():
                    return
                rows = inbox.unconsumed(self._conn)
                requested, self._wake_req = self._wake_req, False
            oldest = None
            for r in rows:
                try:
                    ts = parse_iso(r["ts"]).timestamp()
                except (TypeError, ValueError, AttributeError):
                    continue
                oldest = ts if oldest is None else min(oldest, ts)
            now = self.now()
            if requested:
                self.waker.request(now)
            path = self.waker.decide(now, oldest, len(rows))
            if path is None:
                return
            body = wake.note(len(rows), inbox.display_id(rows[-1]["item_id"]) if rows else None,
                             time.strftime("%H:%M:%S", time.localtime(now)))
            if path == "inject":
                ok, err = wake.inject(os.path.expanduser(self.cfg["claude_sessions_dir"]),
                                      wake.overseer_name(self.dir), body)
            else:
                ok, err = wake.tmux_send(self.cfg["inbox_tmux_target"], body)
            self.waker.sent(path, ok, now, err)
            status = self.waker.status()
            with self._lock:
                self._wake_status = status
        finally:
            self._wake_lock.release()
        sys.stderr.write(f"wake: {path} {'ok' if ok else 'failed: ' + err} ({body})\n")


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
        if not auth.host_ok(self.headers.get("Host")):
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
                except Conflict as e:
                    return self._json(409, e.body)
                except Upstream as e:
                    return self._json(502, {"error": str(e)})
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
        # login has no CSRF token, and a cross-site form POST to localhost passes the Host check; it can't
        # send JSON without a CORS preflight (never answered), so a page the human visits can't trip the lockout
        if not (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() == "application/json":
            return self._json(415, {"error": "send the password as JSON"})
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
        kind, option, text, since = b.get("kind"), b.get("option"), b.get("text"), b.get("since")
        if kind not in HUMAN_REPLY_KINDS:
            raise BadRequest("kind must be one of " + ", ".join(HUMAN_REPLY_KINDS))
        if not all(x is None or isinstance(x, str) for x in (option, text, since)):
            raise BadRequest("option, text and since must be strings")
        if kind == "text" and not (text or "").strip():
            raise BadRequest("a text reply needs text")
        if ref.startswith("A:") and since is None:
            raise BadRequest("a reply to a bare item needs the since it was shown")
        rec = self.app.reply(ref, kind, option=option if kind == "option" else None, text=text, since=since)
        self._json(200, {"reply_id": rec["id"]})

    @route("POST", "/api/items/([^/]+)/run")
    def api_run(self, ref):
        self._json(200, {"run_id": self.app.start_run(ref, self._body().get("step"))})

    @route("POST", r"/api/runs/(\d+)/send")
    def api_run_send(self, run_id):
        note = self._body().get("note")
        if note is not None and not isinstance(note, str):
            raise BadRequest("note must be a string")
        rec = self.app.send_run(int(run_id), note=(note or "").strip() or None)
        self._json(200, {"reply_id": rec["id"]})

    def _sse_start(self):
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    @route("GET", r"/api/runs/(\d+)/stream")
    def api_run_stream(self, run_id):
        run, row = self.app.run_for(int(run_id))  # KeyError (404) before any headers go out
        self._sse_start()
        try:
            if run is not None:  # started by this process: live, or finished with its output in memory
                for _, chunk in run.follow():
                    self.wfile.write(f"event: out\ndata: {json.dumps(chunk)}\n\n".encode())
                    self.wfile.flush()
                done = {"exit_code": run.exit_code, "timed_out": run.timed_out}
            else:  # from an earlier server: what the runs table kept
                if row["output_tail"]:
                    self.wfile.write(f"event: out\ndata: {json.dumps(row['output_tail'])}\n\n".encode())
                done = {"exit_code": row["exit_code"], "timed_out": False}
            self.wfile.write(f"event: done\ndata: {json.dumps(done)}\n\n".encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass  # the page went away

    @route("GET", "/api/items/([^/]+)/lgtm")
    def api_lgtm(self, ref):
        self._json(200, self.app.lgtm_view(ref))

    @route("GET", "/api/items/([^/]+)/lgtm/summary")
    def api_lgtm_summary(self, ref):
        self._json(200, {"summary": self.app.lgtm_summary(ref)})

    @route("POST", "/api/items/([^/]+)/approve")
    def api_approve(self, ref):
        b = self._body()
        confirm, head, since, note = b.get("confirm", False), b.get("head"), b.get("since"), b.get("note")
        if not isinstance(confirm, bool):
            raise BadRequest("confirm must be true or false")
        if note is not None and not isinstance(note, str):
            raise BadRequest("note must be text")
        if not (isinstance(head, str) and head):
            raise BadRequest("head (the full head SHA shown) is required")
        if ref.startswith("A:") and not isinstance(since, str):
            raise BadRequest("approving a bare item needs the since it was shown")
        self._json(200, self.app.approve(ref, confirm, head, shown_since=since, note=note))

    @route("GET", "/api/events")
    def api_events(self):
        app = self.app
        last = app.events_key()  # baseline before the headers go out, so nothing after them is missed
        self._sse_start()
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


# ---------------------------------------------------------------- CLI

def cmd_set_password(dir):
    """Prompts on the TTY (never an argument), twice; writes the scrypt hash, mode 0600."""
    pw = getpass.getpass("New inbox password: ")
    if not pw:
        sys.stderr.write("empty password; nothing written\n")
        return 1
    if getpass.getpass("Again: ") != pw:
        sys.stderr.write("passwords do not match; nothing written\n")
        return 1
    auth.write_auth(Path(dir) / "inbox-auth.json", auth.hash_password(pw))
    print(f"wrote {Path(dir) / 'inbox-auth.json'}; restart the server for it to take effect")
    return 0


def cmd_serve(dir, host, port):
    if host != "127.0.0.1":
        sys.stderr.write("refusing to listen beyond localhost without TLS\n")
        return 2
    cfg = dict(config.CFG)
    if port is not None:
        cfg["inbox_port"] = port
    try:
        app = App(dir, cfg)
    except NoPassword:
        sys.stderr.write("run set-password first\n")
        return 2
    try:
        httpd = make_server(app, (host, cfg["inbox_port"]))
    except BaseException:
        app.close()
        raise
    app.start_waker()
    # ovsr.py replies asks this port to verify signatures; --port N would otherwise leave it asking the default.
    port_file = Path(dir) / "inbox.port"
    port_file.write_text(f"{app.port}\n")
    print(f"inbox on http://{host}:{app.port}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        app.close()
        try:
            port_file.unlink()
        except OSError:
            pass
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="server.py", description="The Overseer's inbox web server.")
    ap.add_argument("--dir", default=str(Path(__file__).parent), help="where inbox.db, state.json and the auth file live")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("set-password", help="set the login password (prompts twice)")
    s = sub.add_parser("serve", help="serve the inbox on 127.0.0.1")
    s.add_argument("--port", type=int, default=None, help="default: inbox_port from config")
    s.add_argument("--host", default="127.0.0.1", help="only 127.0.0.1 is accepted")
    a = ap.parse_args(argv)
    if a.cmd == "set-password":
        return cmd_set_password(a.dir)
    return cmd_serve(a.dir, a.host, a.port)


if __name__ == "__main__":
    sys.exit(main())
