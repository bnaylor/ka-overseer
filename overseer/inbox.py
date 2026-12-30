"""The inbox: what the Overseer needs the human to decide, kept in sqlite.

Items are asks (decision, lgtm, veto, notice, command); replies are the human's answers, signed so the Overseer
can tell them from anything a session might type; runs are the commands the inbox ran on the human's behalf."""
import hashlib
import hmac
import json
import re
import sqlite3

from state import parse_iso

TYPES = ("decision", "lgtm", "veto", "notice", "command")
OVERTAKABLE = ("notice", "lgtm")   # the only types sync may close when their attention item clears
REPLY_KINDS = ("option", "text", "ack", "veto", "approve", "run")
CLOSE_REASONS = ("done", "overtaken", "expired", "superseded")
REPO_RE = re.compile(r"[\w.-]+/[\w.-]+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT, updated TEXT, type TEXT,
    session TEXT, pr INTEGER, summary TEXT, body TEXT, options TEXT, recommended TEXT, recommended_why TEXT,
    commands TEXT, expires TEXT, attention_id TEXT, source TEXT, status TEXT, closed_reason TEXT);
CREATE TABLE IF NOT EXISTS replies(id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER, ts TEXT, kind TEXT,
    option TEXT, text TEXT, run TEXT, sig TEXT, consumed INTEGER DEFAULT 0, context TEXT);
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER, step INTEGER, cmd TEXT,
    started TEXT, finished TEXT, exit_code INTEGER, output_tail TEXT, sent INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS lgtm_cache(pr INTEGER, head TEXT, summary TEXT, ts TEXT, PRIMARY KEY (pr, head));
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v INTEGER);
CREATE INDEX IF NOT EXISTS items_status ON items(status);
CREATE INDEX IF NOT EXISTS replies_item ON replies(item_id);
CREATE INDEX IF NOT EXISTS replies_consumed ON replies(consumed);
CREATE INDEX IF NOT EXISTS runs_item ON runs(item_id);
"""

_JSON_FIELDS = ("options", "commands")
_BAD_PHRASES = (r"\bQ\d+\b", r"\bI-\d+\b", r"\bsee above\b", r"\bas discussed\b", r"\bas before\b",
                r"\bper (?:my|our) earlier\b")


class ClosedItem(Exception):
    pass


def connect(path):
    # check_same_thread off: the web server hands one connection to its request threads.
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(replies)")}
    if "context" not in cols:  # databases made before replies carried the item they answer
        conn.execute("ALTER TABLE replies ADD COLUMN context TEXT")
    if "repo" not in {r["name"] for r in conn.execute("PRAGMA table_info(items)")}:
        # the PR's repo when it isn't the configured one; NULL means the configured repo
        conn.execute("ALTER TABLE items ADD COLUMN repo TEXT")
    conn.commit()
    return conn


def display_id(n):
    return f"I-{n}"


def parse_id(s):
    m = re.fullmatch(r"(?:I-)?(\d+)", str(s).strip())
    return int(m.group(1)) if m else None


def _bump(conn):
    conn.execute("INSERT INTO meta(k, v) VALUES('rev', 1) ON CONFLICT(k) DO UPDATE SET v = v + 1")


def rev(conn):
    row = conn.execute("SELECT v FROM meta WHERE k = 'rev'").fetchone()
    return row["v"] if row else 0


def validate_ask(rec):
    errs = []
    typ = rec.get("type")
    if typ not in TYPES:
        errs.append(f"type must be one of {', '.join(TYPES)}")
    summary = rec.get("summary") or ""
    body = rec.get("body") or ""
    if not summary.strip():
        errs.append("summary is required")
    elif "\n" in summary or "\r" in summary:
        errs.append("summary must be a single line")
    elif len(summary) > 140:
        errs.append("summary must be at most 140 characters")
    if not _has_background(body):
        errs.append("body needs a '## Background' section with at least one line of text")

    options = rec.get("options") or []
    labels = []
    for i, o in enumerate(options, 1):
        label = (o.get("label") or "").strip() if isinstance(o, dict) else ""
        text = (o.get("text") or "").strip() if isinstance(o, dict) else ""
        if not label or not text:
            errs.append(f"option {i} needs a non-empty label and text")
        labels.append(label)
    if len(set(labels)) != len(labels):
        errs.append("option labels must be unique")
    if typ == "decision" and len(options) < 2:
        errs.append("a decision needs at least 2 options")
    rec_label = rec.get("recommended")
    if rec_label:
        if rec_label not in labels:
            errs.append("recommended must be one of the option labels")
        if not (rec.get("recommended_why") or "").strip():
            errs.append("recommended needs a non-empty recommended_why")

    repo = rec.get("repo")
    if repo is not None and not (isinstance(repo, str) and REPO_RE.fullmatch(repo)):
        errs.append("repo must be owner/name")

    commands = rec.get("commands") or []
    if typ == "command" and not commands:
        errs.append("a command item needs at least 1 command")
    for i, c in enumerate(commands, 1):
        if not isinstance(c, dict) or not (c.get("cmd") or "").strip():
            errs.append(f"command {i} needs a non-empty cmd")
        elif not (c.get("why_human") or "").strip():
            errs.append(f"command {i} needs a non-empty why_human")

    if typ == "veto":
        exp = rec.get("expires")
        if not exp:
            errs.append("a veto needs expires")
        else:
            try:
                aware = parse_iso(exp).tzinfo is not None
            except (ValueError, AttributeError):
                aware = False
            if not aware:
                errs.append("expires must be an ISO time with a Z or UTC offset")

    for field, text in (("summary", summary), ("body", body)):
        for pat in _BAD_PHRASES:
            m = re.search(pat, text, re.I)
            if m:
                errs.append(f"{field} must stand alone; remove the reference '{m.group(0)}'")
    return errs


def _has_background(body):
    lines = body.splitlines()
    for i, line in enumerate(lines):
        if re.fullmatch(r"##\s*Background\s*", line, re.I):
            for nxt in lines[i + 1:]:
                if nxt.startswith("##"):
                    break
                if nxt.strip():
                    return True
    return False


def _decode(row):
    d = dict(row)
    for f in _JSON_FIELDS:
        if f in d:
            d[f] = json.loads(d[f]) if d[f] else []
    return d


def _decode_reply(row):
    d = dict(row)
    for f in ("run", "context"):
        if isinstance(d.get(f), str):
            d[f] = json.loads(d[f])
    return d


def create_item(conn, rec, now, *, validate=True, source="ask"):
    if validate:
        errs = validate_ask(rec)
        if errs:
            raise ValueError("; ".join(errs))
    cur = conn.execute(
        "INSERT INTO items(created, updated, type, session, pr, summary, body, options, recommended,"
        " recommended_why, commands, expires, attention_id, source, status, repo)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?)",
        (now, now, rec.get("type"), rec.get("session"), rec.get("pr"), rec.get("summary"), rec.get("body") or "",
         json.dumps(rec.get("options") or []), rec.get("recommended"), rec.get("recommended_why"),
         json.dumps(rec.get("commands") or []), rec.get("expires"), rec.get("attention_id"), source,
         rec.get("repo") or None))
    _bump(conn)
    conn.commit()
    return cur.lastrowid


def get_item(conn, n):
    row = conn.execute("SELECT * FROM items WHERE id = ?", (n,)).fetchone()
    if row is None:
        return None
    item = _decode(row)
    item["replies"] = [_decode_reply(r) for r in
                       conn.execute("SELECT * FROM replies WHERE item_id = ? ORDER BY id", (n,))]
    # Later runs of a step overwrite earlier ones, so the dict holds the latest per step.
    item["runs"] = {r["step"]: dict(r) for r in
                    conn.execute("SELECT * FROM runs WHERE item_id = ? ORDER BY id", (n,))}
    return item


def list_items(conn, statuses=("open", "answered")):
    marks = ",".join("?" * len(statuses))
    rows = conn.execute(f"SELECT * FROM items WHERE status IN ({marks}) ORDER BY id DESC", tuple(statuses))
    return [_decode(r) for r in rows]


def _reply_answers(item, kind, run):
    """Whether a reply moves an open item to "answered". A run of a command step does so only when it is the
    item's last step and it succeeded: an earlier step, or a failed or timed-out one, leaves the item in the
    human's waiting list, where the remaining steps are still to be run."""
    if kind != "run" or not isinstance(run, dict):
        return True
    try:
        steps = len(json.loads(item["commands"] or "[]"))
    except (TypeError, ValueError):
        steps = 0
    ok = run.get("exit_code") == 0 and not run.get("timed_out")
    return ok and (steps == 0 or run.get("step") == steps)


def add_reply(conn, n, kind, now, *, option=None, text=None, run=None, key=None, context=None,
              allow_closed=False):
    """With key, the row is signed in the same transaction as the insert: no reader ever sees it unsigned.
    context is the item as the human saw it (type, session, pr, summary, attention_id); it is signed too.
    allow_closed records a follow-up on a closed item without reopening it."""
    item = conn.execute("SELECT status, commands FROM items WHERE id = ?", (n,)).fetchone()
    if item is None:
        raise KeyError(n)
    if item["status"] == "closed" and not allow_closed:
        raise ClosedItem(display_id(n))
    answers = _reply_answers(item, kind, run)
    try:
        cur = conn.execute("INSERT INTO replies(item_id, ts, kind, option, text, run, context) VALUES(?,?,?,?,?,?,?)",
                           (n, now, kind, option, text, None if run is None else json.dumps(run),
                            None if context is None else json.dumps(context)))
        rid = cur.lastrowid
        if key is not None:
            row = _decode_reply(conn.execute("SELECT * FROM replies WHERE id = ?", (rid,)).fetchone())
            conn.execute("UPDATE replies SET sig = ? WHERE id = ?", (sign(key, row), rid))
        if answers:
            conn.execute("UPDATE items SET status = 'answered', updated = ? WHERE id = ? AND status = 'open'",
                         (now, n))
        else:
            conn.execute("UPDATE items SET updated = ? WHERE id = ?", (now, n))
        _bump(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return _decode_reply(conn.execute("SELECT * FROM replies WHERE id = ?", (rid,)).fetchone())


def set_sig(conn, reply_id, sig):
    conn.execute("UPDATE replies SET sig = ? WHERE id = ?", (sig, reply_id))
    _bump(conn)
    conn.commit()


def reply_payload(reply):
    """The signed bytes: every field exactly as the reader will use it. `run` and `context` are signed as
    decoded (rows read back are decoded the same way), and a string there is signed as a string, never
    decoded once more: a value re-encoded in the db must not verify as the object it wraps."""
    body = {k: reply.get(k) for k in ("id", "item_id", "ts", "kind", "option", "text", "run", "context")}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def sign(key, reply):
    return hmac.new(key, reply_payload(reply), hashlib.sha256).hexdigest()


def verify(key, reply, sig):
    return hmac.compare_digest(sign(key, reply), sig or "")


def unconsumed(conn):
    rows = conn.execute(
        "SELECT r.*, i.type, i.summary, i.session, i.pr FROM replies r JOIN items i ON i.id = r.item_id"
        " WHERE r.consumed = 0 ORDER BY r.id")
    return [_decode_reply(r) for r in rows]


def unconsumed_count(conn):
    """len(unconsumed(conn)) without decoding the rows."""
    return conn.execute("SELECT COUNT(*) FROM replies r JOIN items i ON i.id = r.item_id"
                        " WHERE r.consumed = 0").fetchone()[0]


def mark_consumed(conn, ids):
    if not ids:
        return
    conn.executemany("UPDATE replies SET consumed = 1 WHERE id = ?", [(i,) for i in ids])
    _bump(conn)
    conn.commit()


def close_item(conn, n, reason, now):
    cur = conn.execute("UPDATE items SET status = 'closed', closed_reason = ?, updated = ?"
                       " WHERE id = ? AND status != 'closed'", (reason, now, n))
    if cur.rowcount:
        _bump(conn)
    conn.commit()
    return bool(cur.rowcount)


def sync(conn, attention_ids, now):
    """Close what no longer needs the human: items past their time, and notices or lgtm asks whose attention
    item cleared. A decision, command or veto is never overtaken this way: a session's waiting row clears
    whenever it reports another status (working, waiting-review), and that closed asks no one had answered.
    Those close only when answered, expired or by hand."""
    closed = []
    now_dt = parse_iso(now)
    for row in conn.execute("SELECT id, type, expires, attention_id FROM items WHERE status != 'closed'").fetchall():
        reason = None
        try:
            lapsed = bool(row["expires"]) and parse_iso(row["expires"]) <= now_dt
        except (ValueError, TypeError, AttributeError):
            lapsed = False  # a malformed or naive time must not stop the other rows from closing
        if lapsed:
            reason = "expired"
        elif row["attention_id"] and row["attention_id"] not in attention_ids and row["type"] in OVERTAKABLE:
            reason = "overtaken"
        if reason and close_item(conn, row["id"], reason, now):
            closed.append(row["id"])
    return closed


def record_run(conn, n, step, cmd, now):
    cur = conn.execute("INSERT INTO runs(item_id, step, cmd, started) VALUES(?,?,?,?)", (n, step, cmd, now))
    _bump(conn)
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id, exit_code, output_tail, now):
    conn.execute("UPDATE runs SET finished = ?, exit_code = ?, output_tail = ? WHERE id = ?",
                 (now, exit_code, output_tail, run_id))
    _bump(conn)
    conn.commit()


def mark_run_sent(conn, run_id):
    conn.execute("UPDATE runs SET sent = 1 WHERE id = ?", (run_id,))
    _bump(conn)
    conn.commit()


def merge_attention(items, attention):
    """The listed items plus a bare stand-in for each attention item no listed item links to.

    An attention item is also covered, and gets no stand-in, when its text names a listed item ("I-123")
    or when it is an lgtm-wanted row for a PR that already has a listed lgtm item: sessions often post the
    ask themselves and then report "waiting on the human: I-123", which would otherwise show the human twice.
    A waiting-on-the-human row is also covered while its session has an open listed item: that item is the
    actionable form of the same wait, and the bare notice would only duplicate it. The same goes for an open
    listed item on the PR the wait names (a planner often files the ask for its dev's PR).

    A waiting-on-the-human row with no question text ("waiting on the human", the fallback) gets no stand-in at
    all: there is nothing for the human to act on, so it stays on the dashboard for the Overseer to chase."""
    linked = {i.get("attention_id") for i in items if i.get("attention_id")}
    listed_ids = {i["id"] for i in items if isinstance(i.get("id"), int)}
    lgtm_prs = {i.get("pr") for i in items if i.get("type") == "lgtm" and i.get("pr") and not i.get("repo")}
    live = [i for i in items if i.get("status", "open") == "open" and not i.get("bare")]
    open_sessions = {i.get("session") for i in live if i.get("session")}
    open_prs = {i.get("pr") for i in live if i.get("pr") and not i.get("repo")}   # attention PRs are this repo's
    out = list(items)
    for a in attention:
        if a["id"] in linked:
            continue
        named = {int(m) for m in re.findall(r"\bI-(\d+)\b", a.get("what") or "")}
        if named & listed_ids:
            continue
        if a.get("kind") == "lgtm-wanted" and a.get("pr") in lgtm_prs:
            continue
        if a.get("kind") == "waiting-human":
            if a.get("session") in open_sessions or (a.get("pr") and a.get("pr") in open_prs):
                continue
            if (a.get("what") or "").strip().lower() in ("", "waiting on the human"):
                continue
        out.append(stand_in(a))
    return out


def stand_in(a):
    """The bare inbox item shown for one attention row."""
    return {"id": "A:" + a["id"], "type": "lgtm" if a.get("kind") == "lgtm-wanted" else "notice",
            "summary": a.get("what"), "session": a.get("session"), "pr": a.get("pr"), "body": "",
            "bare": True, "status": "open", "since": a.get("since")}


def cache_get(conn, pr, head):
    row = conn.execute("SELECT summary FROM lgtm_cache WHERE pr = ? AND head = ?", (pr, head)).fetchone()
    return row["summary"] if row else None


def cache_put(conn, pr, head, summary, now):
    conn.execute("INSERT OR REPLACE INTO lgtm_cache(pr, head, summary, ts) VALUES(?,?,?,?)",
                 (pr, head, summary, now))
    _bump(conn)
    conn.commit()
