"""Overseer CLI. The Overseer session drives everything through this file."""
import argparse
import json
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

import drift as D
import gh_snapshot as G
import inbox as I
import render as V
import rules as R
import signals as X
import state as S
import worktrees as W
from report import parse_report
from config import CFG
from roster import notify as _osascript_notify

FIRED = []  # tests replace notify and collect here


def notify(title, text):
    _osascript_notify(title, text)


INTRO_TEXT = """INTRO from the Overseer ({me}). I track every session working on {repo}, keep the dashboard, relay numbered rules, and poke stalled sessions. I may tell you to STOP only for a written rule; everything else is advice.
FIRST: invoke the skill `{skill_name}` with the Skill tool — it is in your skill listing now — and follow it. If the listing does not show it yet, read {skill}. Rules: {rules}. Dashboard: {dir}/dashboard.html.
Reply now with a report in this exact shape (first line verbatim with your own name from ListAgents):
OVERSEER REPORT <your-session-name>
role: planner|dev|pr-minder|review-minder|task | theme: <topic> | driver: loop/<N>m|goal|manual | mode: auto|other
prs: {prs_shape}; ...   (or: none)
status: working|waiting-human: <question>|waiting-review|idle
rules: <the version on the Version: line of the rules file>
From now on send me that report whenever your status or PR list changes, BEFORE you ask {human} anything (status waiting-human), before you stop a loop, and when I PING you."""


def _prs_shape():
    # without a gating bot there are no rounds to report, and only the threads count is checked
    return ("#<n> round <r> <k>-threads hold|no-hold <free text>" if CFG.get("gating_bot")
            else "#<n> <k>-threads <free text>")


class Paths:
    def __init__(self, d):
        self.dir = Path(d)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state = self.dir / "state.json"
        self.inbox = self.dir / "inbox.db"
        # The two append-only logs live in logs/.  Claude Code shows the human a diff whenever a file
        # the session has Read changes on disk; keeping these out of the files a session opens keeps
        # that console quiet.  Only ovsr.py writes them; query them through Bash, not Read.
        self.logs = self.dir / "logs"
        self.log = self.logs / "reports.log"
        self.decisions = self.logs / "decisions.log"
        self._migrate_logs()

    def _migrate_logs(self):
        """One-time move of logs an older install kept at the top of the directory."""
        for name in ("reports.log", "decisions.log"):
            old, new = self.dir / name, self.logs / name
            if old.exists() and not new.exists():
                self.logs.mkdir(parents=True, exist_ok=True)
                old.rename(new)
        self.roster = self.dir / "roster.json"
        rf = CFG.get("rules_file")
        self.rules = (Path(rf) if Path(rf).is_absolute() else self.dir.parent / rf) if rf else (self.dir.parent / "docs" / "rules.md")
        self.skill = self.dir.parent / "skills" / CFG["skill_name"] / "SKILL.md"
        self.html = self.dir / "dashboard.html"


def _rules_text(p):
    return p.rules.read_text() if p.rules.exists() else ""


def _rules_in_file(p):
    return R.info(_rules_text(p))["version"]


def _rule_actions(p, state, me):
    """One RULE per session behind the rules file's version, once per version: the changes since
    the version it acknowledged, or a full reread after a reset."""
    text = _rules_text(p)
    version = R.info(text)["version"]
    state["rules_version"] = version          # the file is the source of truth, even after a hand edit
    out = []
    for name, row in state["sessions"].items():
        if name == me or not S.is_live(state, name) or row["last_report"] is None:
            continue                          # a session that never reported gets the INTRO, which names the file
        if row.get("rules_sent") == version:
            continue
        msg = R.message(text, row.get("rules_ack"), p.rules)
        if msg:
            row["rules_sent"] = version
            out.append({"type": "RULE", "session": name, "pr": None, "kind": "rules", "reason": msg, "ladder": None})
    return out


def _load(p):
    try:
        if not p.state.exists():      # a fresh install starts at its own rules file, not the origin team's count
            return {**S.load_state(p.state), "rules_version": _rules_in_file(p)}
        return S.load_state(p.state)
    except json.JSONDecodeError:
        return S.rebuild_from_log(p.log)


ROSTER_MAX_AGE_MIN = 5


def _live_roster():
    import roster as R
    return R.read_roster()


def _roster(p):
    if p.roster.exists():
        try:
            data = json.loads(p.roster.read_text())
            age = S.parse_iso(S.now_iso()) - S.parse_iso(data["ts"])
            if age.total_seconds() <= ROSTER_MAX_AGE_MIN * 60:
                return data.get("sessions", [])
        except (ValueError, KeyError):
            pass                      # torn write or old shape: fall through to a live read
    return _live_roster()


def _render(p, state):
    roster = None
    if p.roster.exists():
        try:
            roster = json.loads(p.roster.read_text()).get("sessions")
        except ValueError:
            roster = None
    S.write_atomic(p.html, V.render(state, roster, S.now_iso()))


def refresh_worktrees(state, now):
    """Never fails the tick: a broken scan is shown on the dashboard instead."""
    try:
        W.refresh(state, now, G.branch_prs)
    except Exception as e:
        prev = state.get("worktrees") or {"rows": []}
        state["worktrees"] = {**prev, "errors": [f"scan failed: {e}"]}


def _notify_new(state):
    for item in state["attention"]:
        if item.get("notified"):
            continue
        if item["kind"] == "waiting":        # watch.sh already notified this one
            item["notified"] = True
            continue
        notify("Overseer", f"{item['session']}: {item['what']}")
        item["notified"] = True


def _finish(p, state):
    """Save, sync the inbox, render. Returns the count of unread inbox replies (0 if the inbox is unreadable):
    the inbox is optional, so a broken inbox.db costs one stderr line, never the command or the render."""
    _notify_new(state)
    S.save_state(state, p.state)
    unread = 0
    try:
        conn = I.connect(p.inbox)
        try:
            I.sync(conn, {i["id"] for i in state["attention"]}, S.now_iso())
            unread = I.unconsumed_count(conn)
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as e:
        print(f"inbox sync failed: {e}", file=sys.stderr)
    _render(p, state)
    return unread


def cmd_report(p, a):
    raw = sys.stdin.read()
    now = S.now_iso()
    report = parse_report(raw)
    S.append_log(p.log, a.from_ or (report["session"] if report else None), raw, now)
    error = None
    if not report:
        error = "not in OVERSEER REPORT schema"
    elif a.from_ and a.from_ != report["session"]:
        error = f"report names {report['session']} but came from {a.from_}; not applied"
    elif report["status"] is not None and report["status"] not in S.SESSION_STATUSES:
        error = f"unknown status {report['status']!r}; expected one of {sorted(S.SESSION_STATUSES)}"
    if error:
        print(json.dumps({"ok": False, "session": a.from_, "new_attention": [], "error": error}))
        return 2
    state = _load(p)
    new = S.apply_report(state, report, now)
    for number in report["prs"] or ():
        row = state["prs"][str(number)]
        if row.get("rounds") is not None:
            row["drift"] = G.compute_drift(row)
    _finish(p, state)
    print(json.dumps({"ok": True, "session": report["session"], "new_attention": new, "error": None}))
    return 0


_ABSENT = object()


def _read_github(p, now):
    """The slow part of a tick, run without the lock on a private copy of the state.  Returns what GitHub
    changed: per-PR field updates, the worktree table, and the snapshot's errors."""
    work = _load(p)
    before = {k: dict(v) for k, v in work["prs"].items()}
    res = G.snapshot(work, G.scope_numbers(work), now=now)
    refresh_worktrees(work, now)
    changes = {}
    for k, row in work["prs"].items():
        # A PR first seen by this snapshot is diffed against a blank row, not {}: otherwise its default
        # owner=None rides along and wipes a claim a report filed while GitHub was being read.
        old = before.get(k) or S._pr_row()
        diff = {f: v for f, v in row.items() if old.get(f, _ABSENT) != v}
        if diff or k not in before:
            changes[k] = diff
    return res, changes, work.get("worktrees"), work.get("updated")


def _merge_github(state, changes, worktrees, updated):
    """Lay GitHub's results over a freshly loaded state, so reports filed meanwhile survive."""
    for k, diff in changes.items():
        row = S.pr(state, int(k))
        row.update(diff)
        if "drift" in diff:
            row["drift"] = G.compute_drift(row)     # recompute against owner beliefs that may have just changed
    if worktrees is not None:
        state["worktrees"] = worktrees
    if updated:
        state["updated"] = updated


def cmd_tick(p, a):
    now = S.now_iso()
    gh_errors = {}
    fresh = False
    if not a.no_gh:
        res, changes, worktrees, updated = _read_github(p, now)
        gh_errors = {str(k): v for k, v in res["errors"].items()}
        fresh = True
    with S.locked(p.state):
        state = _load(p)
        if fresh:
            _merge_github(state, changes, worktrees, updated)
        return _tick_locked(p, a, state, now, gh_errors, fresh)


def _tick_locked(p, a, state, now, gh_errors, fresh):
    if a.session:
        state["overseer"]["session"] = a.session
        me = S.session(state, a.session)
        me.update(role="overseer", status="working", last_report=now, rules_ack=state["rules_version"],
                  theme=me["theme"] or f"all {CFG['repo']} sessions", driver=me["driver"] or "loop")
        S.write_atomic(p.dir / "OVERSEER", a.session + "\n")   # one line, grep-proof: who the Overseer is right now
    new = S.apply_roster(state, _roster(p), now)
    new += S.raise_orphans(state, now, fresh=fresh)   # after the snapshot: a dropped PR that merged raises nothing
    actions = X.compute_actions(state, now)
    new += X.apply_actions(state, actions, now)
    actions += _rule_actions(p, state, a.session or state["overseer"].get("session"))
    drift_started = _drift_tick(p, state, actions, now)
    new += _drift_collect(state, now)
    retired = S.retire_due(state, now)
    S.refresh_lgtm_text(state, now)
    settled = S.clear_settled_manual(state)
    ov = state["overseer"]
    ov["tick"] = (ov.get("tick") or 0) + 1
    ov["last_tick"] = now              # the inbox page's "last tick"; "updated" moves on every report too
    if a.next_wake:
        ov["next_wake"] = a.next_wake
    unread = _finish(p, state)
    summary = []
    if new:
        summary.append("needs you: " + "; ".join(f"{i['session']} {i['what']}" for i in new))
    sends = [x for x in actions if x["type"] != "ATTENTION"]
    if sends:
        summary.append("to send: " + ", ".join(f"{x['type']} {x['session']}" for x in sends))
    if gh_errors:
        summary.append("gh errors: " + ", ".join(gh_errors))
    if retired:
        summary.append("retired: " + ", ".join(retired))
    if settled:
        summary.append("cleared: " + ", ".join(f"{i['kind']} #{i['pr']} ({i['pr_state'].lower()})" for i in settled))
    if drift_started:
        summary.append("drift review started: " + ", ".join(f"#{n}" for n in drift_started))
    wt = (state.get("worktrees") or {}).get("rows") or []
    cleanup = sum(1 for r in wt if r["status"] in ("cleanup", "missing"))
    wt_part = f", {cleanup} worktree{'s' if cleanup != 1 else ''} to clean up" if cleanup else ""
    # A wake note can be missed; unread replies ride the tick line so the next tick catches them.
    unread_part = f", {unread} unread inbox repl{'y' if unread == 1 else 'ies'}" if unread else ""
    summary.append(f"tick {ov['tick']}, {len(state['attention'])} open attention{wt_part}{unread_part}, "
                   f"next wake {ov.get('next_wake') or 'unset'}")
    summary = summary[:4] + summary[-1:] if len(summary) > 5 else summary   # the tick line always survives the cap
    print(json.dumps({"actions": actions, "new_attention": new, "gh_errors": gh_errors, "summary": summary}, indent=1))
    return 0


def _drift_tick(p, state, actions, now):
    """Every drift-check ATTENTION starts a headless drift review of that PR (once per head)."""
    started = []
    for x in actions:
        if x["type"] == "ATTENTION" and x.get("kind") in ("drift-check", "cap-hold") and x.get("pr") is not None:
            rounds = (state["prs"].get(str(x["pr"])) or {}).get("rounds")
            if D.launch(state, x["pr"], rounds, G.ROUND_CAP, p.dir / "drift", now):
                started.append(x["pr"])
    return started


def _drift_collect(state, now):
    """A finished drift review becomes an attention item that names its verdict and file."""
    new = []
    for pr, run in D.collect(state):
        owner = (state["prs"].get(str(pr)) or {}).get("owner") or "-"
        what = f"drift review of #{pr}: {run.get('verdict') or 'no verdict line (read the file)'}; {run['path']}"
        item = S.add_attention(state, owner, "drift-review", pr, what, now)
        if item:
            item["manual"] = True      # a report for the human to read, not a fact the sweep can overtake
            new.append(item)
    return new


def cmd_drift(p, a):
    """Start a drift review by hand (re-runs even if one already ran for this head)."""
    state = _load(p)
    now = S.now_iso()
    (state.get("drift_runs") or {}).pop(str(a.pr), None)
    rounds = (state["prs"].get(str(a.pr)) or {}).get("rounds")
    run = D.launch(state, a.pr, rounds, G.ROUND_CAP, p.dir / "drift", now)
    _finish(p, state)
    print(json.dumps({"pr": a.pr, "path": run["path"] if run else None}))
    return 0 if run else 1


def cmd_sent(p, a):
    state = _load(p)
    row = S.session(state, a.session)
    row["last_poke"] = S.now_iso()      # the ladder was already advanced by the tick that listed the PING
    _finish(p, state)
    return 0


def cmd_assign(p, a):
    state = _load(p)
    pr = S.pr(state, a.pr)
    previous = pr["owner"]
    S.hand_off(state, a.pr, a.session)
    pr["hazards"] = a.hazards
    S.session(state, a.session)
    _finish(p, state)
    print(f"ASSIGN #{a.pr} to you from the Overseer. Previous owner: {previous or 'none'}. Hazards: {a.hazards or 'none recorded'}. "
          f"Reply with a report listing #{a.pr}.")
    return 0


def cmd_retire(p, a):
    state = _load(p)
    ok = S.retire(state, a.session, S.now_iso())
    _finish(p, state)
    return 0 if ok else 1


def cmd_clear(p, a):
    state = _load(p)
    if getattr(a, "snooze", False):
        parts = a.id.rsplit(":", 2)          # <session>:<kind>:<pr>
        if len(parts) == 3 and parts[2].isdigit():
            S.snooze(state, parts[0], parts[1], int(parts[2]))
            ok = True
        else:
            ok = False
    else:
        ok = S.clear_attention(state, a.id)
    _finish(p, state)
    return 0 if ok else 1


def cmd_attention(p, a):
    """A judgment item the Overseer opens by hand (drift check, policy orphan). Notifies once like any other."""
    state = _load(p)
    pr = int(a.pr) if a.pr not in (None, "-", "") else None
    item = S.add_attention(state, a.session, a.kind, pr, a.what, S.now_iso())
    if item:
        item["manual"] = True          # judgment, not a fact: S.sweep never drops it
    _finish(p, state)
    return 0 if item else 1


DECISION_TEXT = ("DECISION from {human} via the Overseer, on {scope}. Verbatim: \"{quote}\" "
                 "This is the human's own word (rule 13): act on it as you would on an instruction typed in your session, "
                 "including outward-facing steps it names. Reply with a report when done.")


def cmd_decision(p, a):
    """Relay a decision the human made in the Overseer's session, quoted verbatim, and log it."""
    now = S.now_iso()
    p.decisions.parent.mkdir(parents=True, exist_ok=True)
    with p.decisions.open("a") as f:
        f.write(json.dumps({"ts": now, "to": a.session, "pr": a.pr, "quote": a.quote}) + "\n")
    scope = f"#{a.pr}" if a.pr not in (None, "-", "") else "your current work"
    print(DECISION_TEXT.format(human=CFG["human"], scope=scope, quote=a.quote))
    return 0


RULE_VERBS = ("add", "edit", "retire", "reset", "show")


def cmd_rule(p, a):
    args = list(a.args)
    # `rule "<text>"` is the old spelling of add; a rule whose whole text is a verb needs `rule add "<verb>"`
    verb = args.pop(0) if args[0] in RULE_VERBS else "add"
    text = _rules_text(p)
    date = S.now_iso()[:10]
    try:
        if verb == "show":
            since = int(args[0]) if args else None
            print(R.message(text, since, p.rules) or f"current: v{R.info(text)['version']}")
            return 0
        if verb == "add" and len(args) == 1:
            text, n, version, change = R.add(text, args[0], date)
        elif verb == "edit" and len(args) == 2:
            text, version, change = R.edit(text, int(args[0]), args[1], date)
        elif verb == "retire" and len(args) == 2:
            text, version, change = R.retire(text, int(args[0]), args[1], date)
        elif verb == "reset" and len(args) == 2:
            text, version, change = R.reset(text, Path(args[0]).read_text(), date, args[1])
        else:
            print("usage: rule add TEXT | edit N TEXT | retire N REASON | reset FILE NOTE | show [SINCE]", file=sys.stderr)
            return 2
    except KeyError as e:
        print(f"no rule {e.args[0]} in {p.rules}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"{e}; nothing written", file=sys.stderr)
        return 2
    p.rules.parent.mkdir(parents=True, exist_ok=True)
    S.write_atomic(p.rules, text)
    state = _load(p)
    state["rules_version"] = version
    _finish(p, state)
    print(f"RULES v{version}: {change}\nThe next tick sends each session behind v{version} what changed since its own version.")
    return 0


def cmd_intro(p, a):
    state = _load(p)
    S.session(state, a.session)["last_poke"] = S.now_iso()
    _finish(p, state)
    print(INTRO_TEXT.format(me=state["overseer"].get("session") or "this session", dir=p.dir, repo=CFG["repo"],
                            human=CFG["human"], skill=p.skill, skill_name=CFG["skill_name"],
                            rules=p.rules, prs_shape=_prs_shape()))
    return 0


def cmd_rebuild(p, a):
    state = S.rebuild_from_log(p.log)
    _finish(p, state)
    return 0


def verify_remote(reply, sig, port):
    """Ask the inbox server whether it signed this reply. None means the server could not be reached."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/internal/verify",
                                 data=json.dumps({"reply": reply, "sig": sig}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=2) as resp:
            raw = resp.read()
    except OSError:  # URLError and timeouts are OSErrors
        return None
    try:
        d = json.loads(raw)
    except ValueError:
        return False  # something answered, but not the inbox server
    return isinstance(d, dict) and d.get("valid") is True


def _inbox_port(p):
    """The port `server.py serve` wrote at startup; the configured one when no server left a file."""
    try:
        return int((p.dir / "inbox.port").read_text().strip())
    except (OSError, ValueError):
        return CFG["inbox_port"]


def cmd_ask(p, a):
    try:
        rec = json.loads(sys.stdin.read())
        if not isinstance(rec, dict):
            raise ValueError("expected one JSON object")
    except ValueError as e:
        print(f"invalid JSON: {e}", file=sys.stderr)
        return 2
    if rec.get("repo") == CFG["repo"]:
        rec["repo"] = None                 # the configured repo is the default; store only a different one
    errs = I.validate_ask(rec)
    if errs:
        for e in errs:
            print(e, file=sys.stderr)
        return 2
    aid = rec.get("attention_id")
    if aid and aid not in {i["id"] for i in _load(p)["attention"]}:
        # sync would close it as overtaken at the next write: refuse it now instead
        print(f"no such attention item: {aid}", file=sys.stderr)
        return 2
    conn = I.connect(p.inbox)
    try:
        n = I.create_item(conn, rec, S.now_iso())
    finally:
        conn.close()
    print(I.display_id(n))
    return 0


def _item_line(i):
    ident = i["id"] if i.get("bare") else I.display_id(i["id"])
    who = " ".join(x for x in (i.get("session"), f"#{i['pr']}" if i.get("pr") else None) if x)
    tail = "  [answered]" if i.get("status") == "answered" else ""
    return f"{ident}  {i['type']}  {who}  {i['summary']}{tail}"


def _item_text(i):
    out = [f"{I.display_id(i['id'])}  {i['type']}  [{i['status']}]  {i['summary']}"]
    if i.get("session"):
        out.append(f"session: {i['session']}")
    if i.get("pr"):
        out.append(f"PR: #{i['pr']}")
    if i.get("body"):
        out += ["", i["body"].rstrip()]
    if i["options"]:
        out += ["", "Options:"]
        for o in i["options"]:
            mark = "  (recommended)" if o["label"] == i.get("recommended") else ""
            out.append(f"  {o['label']}  {o['text']}{mark}")
        if i.get("recommended_why"):
            out.append(f"  why {i['recommended']}: {i['recommended_why']}")
    if i["commands"]:
        out += ["", "Commands:"]
        for n, c in enumerate(i["commands"], 1):
            out.append(f"  {n}. {c['cmd']}")
            if c.get("expect"):
                out.append(f"     expect: {c['expect']}")
            out.append(f"     why: {c['why_human']}")
    if i["replies"]:
        out += ["", "Replies:"]
        for r in i["replies"]:
            out += _reply_lines(r)
    if i.get("closed_reason"):
        out += ["", f"closed: {i['closed_reason']}"]
    return "\n".join(out)


RUN_TAIL_LINES = 10    # `replies` hands the full record over once; this view keeps the gist


def _reply_lines(r):
    """One reply as `inbox <id>` shows it: option label with the text the human saw, a run's step,
    command, result and last output lines, else the reply text."""
    head = f"  {r['ts']}  {r['kind']}"
    run = r.get("run") if isinstance(r.get("run"), dict) else None
    if run:
        result = "timed out" if run.get("timed_out") else f"exit {run.get('exit_code')}"
        lines = [f"{head}  step {run.get('step')}: {run.get('cmd')}  ({result})"]
        if run.get("note"):
            lines.append(f"      note: {run['note']}")
        tail = (run.get("tail") or "").rstrip("\n").splitlines()[-RUN_TAIL_LINES:]
        lines += [f"      | {t}" for t in tail]
        return lines
    text = r.get("text") or ""
    what = f"{r['option']}: {text}" if r.get("option") and text else (r.get("option") or text)
    first, *rest = what.splitlines() or [""]
    return [f"{head}  {first}".rstrip()] + [f"      {t}" for t in rest]


def cmd_inbox(p, a):
    conn = I.connect(p.inbox)
    try:
        if a.id:
            n = I.parse_id(a.id)
            item = I.get_item(conn, n) if n is not None else None
            if item is None:
                print(f"no such item: {a.id}", file=sys.stderr)
                return 1
            print(_item_text(item))
            return 0
        items = I.merge_attention(I.list_items(conn), _load(p)["attention"])
    finally:
        conn.close()
    for i in items:
        print(_item_line(i))
    return 0


_REPLY_ROW_KEYS = ("id", "item_id", "ts", "kind", "option", "text", "run", "context")


def cmd_replies(p, a):
    conn = I.connect(p.inbox)
    verified, unverified = [], []
    port = _inbox_port(p)
    try:
        rows = I.unconsumed(conn)
        for r in rows:
            ctx = r.get("context")
            # Who the answer is for comes from the signed context (the item as the human saw it), not the
            # items row, which any local process can edit. The join is only for rows written without one,
            # and a context that is there but isn't an object is never trusted (nor sent to be verified).
            bad_ctx = ctx is not None and not isinstance(ctx, dict)
            ok = False if bad_ctx else verify_remote({k: r[k] for k in _REPLY_ROW_KEYS}, r["sig"], port)
            about = ctx if isinstance(ctx, dict) else r
            entry = {"item": I.display_id(r["item_id"]), "type": about.get("type"), "summary": about.get("summary"),
                     "session": about.get("session"), "pr": about.get("pr"), "kind": r["kind"],
                     "option": r["option"], "text": r["text"], "run": r["run"], "ts": r["ts"]}
            if bad_ctx:
                entry.update(type=None, summary=None, session=None, pr=None,
                             why="its signed context was altered (not an object)")
                unverified.append(entry)
            elif ok:
                verified.append(entry)
            else:
                entry["why"] = ("not vouched for by the running server (restarted, forged, or already relayed once)" if ok is False
                                else "server not running")
                unverified.append(entry)
        I.mark_consumed(conn, [r["id"] for r in rows])
    finally:
        conn.close()
    print(json.dumps({"verified": verified, "unverified": unverified}))
    return 0


def _clear_waits_naming(p, n, open_ids):
    """A waiting row whose text names only items now closed ("I-11 (rec B)") would surface as a bare inbox
    notice the moment I-11 closes, repeating a question already answered. Drop such rows when the item
    closes; a session that is still waiting raises it again with its next report."""
    state = _load(p)                     # main() already holds the state lock around close
    before = len(state["attention"])
    state["attention"] = [
        i for i in state["attention"]
        if not (i["kind"] == "waiting-human" and not i.get("manual")
                and n in (named := {int(m) for m in re.findall(r"\bI-(\d+)\b", i.get("what") or "")})
                and not (named & open_ids))]
    if len(state["attention"]) != before:
        _finish(p, state)


def cmd_close(p, a):
    if a.reason not in I.CLOSE_REASONS:
        print(f"reason must be one of: {', '.join(I.CLOSE_REASONS)}", file=sys.stderr)
        return 2
    n = I.parse_id(a.id)
    conn = I.connect(p.inbox)
    try:
        item = I.get_item(conn, n) if n is not None else None
        if item is None:
            print(f"no such item: {a.id}", file=sys.stderr)
            return 1
        if not I.close_item(conn, n, a.reason, S.now_iso()):
            print(f"already closed: {I.display_id(n)} ({item.get('closed_reason') or 'closed'})", file=sys.stderr)
            return 1
        aid = item.get("attention_id")
        # Two asks from one session share its waiting attention id. Clearing it while another ask
        # still stands on it makes the next sync close that one as overtaken, unanswered.
        open_items = I.list_items(conn)
        shared = bool(aid) and any(o.get("attention_id") == aid for o in open_items)
        open_ids = {o["id"] for o in open_items if o.get("status", "open") != "closed"}
    finally:
        conn.close()
    if a.reason != "overtaken":
        _clear_waits_naming(p, n, open_ids)
    # Closing the ask settles the attention item it stands for, or the bare item would reappear in the inbox.
    # overtaken means the attention item is already gone.
    if aid and a.reason != "overtaken" and not shared:
        state = _load(p)
        parts = aid.split(":")
        if item.get("type") == "lgtm" and a.reason == "done" and len(parts) == 3 \
                and parts[1] == "lgtm-wanted" and parts[2].isdigit():
            # A done lgtm is approved, but the session's next report can still name it before it sees the
            # label, and the sweep only drops the row once a tick reads the lgtm, so a stale stand-in
            # reappears. Snooze until the next push instead, which is also when a fresh lgtm would be wanted.
            S.snooze(state, parts[0], parts[1], int(parts[2]))
            _finish(p, state)
        elif S.clear_attention(state, aid):
            _finish(p, state)
    return 0


def _protect_dash_ids(argv):
    """`clear -:morning:-` failed: argparse reads an id starting with "-" as an option (issue #5). Attention
    ids for items with no session start with "-:", so put "--" before such an id unless one is there already."""
    if not argv or "clear" not in argv or "--" in argv:
        return argv
    i = argv.index("clear")
    return argv[:i + 1] + [x for x in argv[i + 1:] if x.startswith("--")] + ["--"] + \
        [x for x in argv[i + 1:] if not x.startswith("--")]


def main(argv=None):
    argv = _protect_dash_ids(list(sys.argv[1:] if argv is None else argv))
    ap = argparse.ArgumentParser(prog="ovsr")
    ap.add_argument("--dir", default=str(Path(__file__).parent))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("report"); s.add_argument("--from", dest="from_"); s.set_defaults(fn=cmd_report)
    s = sub.add_parser("tick"); s.add_argument("--no-gh", action="store_true"); s.add_argument("--session"); s.add_argument("--next-wake"); s.set_defaults(fn=cmd_tick)
    s = sub.add_parser("sent"); s.add_argument("type"); s.add_argument("session"); s.set_defaults(fn=cmd_sent)
    s = sub.add_parser("assign"); s.add_argument("pr", type=int); s.add_argument("session"); s.add_argument("--hazards"); s.set_defaults(fn=cmd_assign)
    s = sub.add_parser("retire"); s.add_argument("session"); s.set_defaults(fn=cmd_retire)
    s = sub.add_parser("clear"); s.add_argument("id")
    s.add_argument("--snooze", action="store_true", help="keep the item quiet until the PR's head changes")
    s.set_defaults(fn=cmd_clear)
    s = sub.add_parser("rule", help="add TEXT | edit N TEXT | retire N REASON | reset FILE NOTE | show [SINCE]")
    s.add_argument("args", nargs="+"); s.set_defaults(fn=cmd_rule)
    s = sub.add_parser("attention"); s.add_argument("session"); s.add_argument("kind"); s.add_argument("pr"); s.add_argument("what"); s.set_defaults(fn=cmd_attention)
    s = sub.add_parser("decision"); s.add_argument("session"); s.add_argument("pr"); s.add_argument("quote"); s.set_defaults(fn=cmd_decision)
    s = sub.add_parser("intro"); s.add_argument("session"); s.set_defaults(fn=cmd_intro)
    s = sub.add_parser("rebuild"); s.set_defaults(fn=cmd_rebuild)
    s = sub.add_parser("drift"); s.add_argument("pr", type=int); s.set_defaults(fn=cmd_drift)
    s = sub.add_parser("ask"); s.set_defaults(fn=cmd_ask)
    s = sub.add_parser("inbox"); s.add_argument("id", nargs="?"); s.set_defaults(fn=cmd_inbox)
    s = sub.add_parser("replies"); s.set_defaults(fn=cmd_replies)
    s = sub.add_parser("close"); s.add_argument("id"); s.add_argument("reason"); s.set_defaults(fn=cmd_close)
    a = ap.parse_args(argv)
    p = Paths(a.dir)
    if a.fn in (cmd_tick, cmd_decision):     # tick locks only around its writes; decision never touches state
        return a.fn(p, a)
    if a.fn is cmd_inbox:                    # read-only
        return a.fn(p, a)
    with S.locked(p.state):
        return a.fn(p, a)



if __name__ == "__main__":
    sys.exit(main())
