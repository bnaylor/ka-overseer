"""Server actions: run command steps, lgtm view/summary/approve, the wake loop, and the CLI.

Over the unix-socket test server from test_server.py; gh, claude, tmux and the Claude session socket are
never called for real (lgtm.fetch/gh/summarize/approve and wake.inject/tmux_send are replaced)."""
import copy
import json
import re
import threading
import time
from pathlib import Path

import pytest

import auth
import inbox
import lgtm
import server
import wake
from test_server import LGTM_ATT, UnixHTTPConnection, _write_state, serving

RAW = json.loads((Path(__file__).parent / "fixtures" / "lgtm" / "raw.json").read_text())
HEAD = RAW["pr"]["headRefOid"]  # the full head SHA the page was shown


@pytest.fixture
def srv(tmp_path):
    with serving(tmp_path) as s:
        yield s
        s.app.settle_runs(15)  # let every command finish before the server and db go away


@pytest.fixture
def no_wake(monkeypatch):
    """Records wake deliveries instead of touching a real session socket or tmux."""
    calls = []
    monkeypatch.setattr(wake, "inject", lambda d, name, body: calls.append(("inject", body)) or (True, ""))
    monkeypatch.setattr(wake, "tmux_send", lambda target, body: calls.append(("tmux", body)) or (True, ""))
    return calls


def _command_item(srv, *cmds):
    with srv.db() as conn:
        return inbox.create_item(conn, {"type": "command", "summary": "run it", "body": "## Background\nblocked",
                                        "session": "worker-1", "pr": 12,
                                        "commands": [{"cmd": c, "why_human": "classifier blocked"} for c in cmds]},
                                 "2026-12-02T10:00:00Z")


def _run(srv, h, n, step):
    return srv.request("POST", f"/api/items/I-{n}/run", {"step": step}, headers=h)


def _stream(srv, h, run_id):
    """The run's SSE stream, read to the end, as a list of (event, data)."""
    conn = UnixHTTPConnection(srv.path, timeout=15)
    try:
        conn.request("GET", f"/api/runs/{run_id}/stream", headers={"Cookie": h["Cookie"]})
        resp = conn.getresponse()
        assert resp.status == 200 and resp.getheader("Content-Type").startswith("text/event-stream")
        raw = resp.read().decode()
    finally:
        conn.close()
    out = []
    for block in raw.split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in lines:
            out.append((lines["event"], json.loads(lines["data"])))
    return out


def _wait(pred, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = pred()
        if got:
            return got
        time.sleep(0.02)
    return pred()


def _run_replies(srv):
    with srv.db() as conn:
        return [r for r in inbox.unconsumed(conn) if r["kind"] == "run"]


# ---------------------------------------------------------------- run

def test_run_streams_and_reports_success(srv, no_wake):
    n = _command_item(srv, "echo ok")
    h = srv.login()
    status, _, body = _run(srv, h, n, 1)
    assert status == 200, body
    events = _stream(srv, h, body["run_id"])
    assert "".join(d for e, d in events if e == "out") == "ok\n"
    assert events[-1] == ("done", {"exit_code": 0, "timed_out": False})
    replies = _wait(lambda: _run_replies(srv))
    assert len(replies) == 1
    r = replies[0]
    assert r["run"]["step"] == 1 and r["run"]["cmd"] == "echo ok" and r["run"]["exit_code"] == 0
    assert "ok" in r["run"]["tail"] and r["run"]["note"] is None and r["run"]["timed_out"] is False
    assert r["context"]["session"] == "worker-1" and srv.app.verify(r, r["sig"]) is True
    assert srv.app._wake_req is True
    # a finished run streams its stored output, then done
    assert _stream(srv, h, body["run_id"]) == events
    with srv.db() as conn:
        run = inbox.get_item(conn, n)["runs"][1]
    assert run["exit_code"] == 0 and run["output_tail"] == "ok\n" and run["sent"] == 1


def test_note_after_auto_sent_success_arrives_even_on_a_closed_item(srv, no_wake):
    # a success is sent the moment it finishes; a note typed afterwards used to get 409 and was lost
    n = _command_item(srv, "echo ok")
    h = srv.login()
    run_id = _run(srv, h, n, 1)[2]["run_id"]
    _wait(lambda: _run_replies(srv))
    with srv.db() as conn:
        inbox.close_item(conn, n, "done", "2026-01-01T00:00:00Z")
    srv.app._wake_req = False
    status, _, body = srv.request("POST", f"/api/runs/{run_id}/send", {"note": "also tell romar"}, headers=h)
    assert status == 200, body
    with srv.db() as conn:
        texts = [r for r in inbox.unconsumed(conn) if r["kind"] == "text"]
        assert inbox.get_item(conn, n)["status"] == "closed"
    assert len(texts) == 1 and texts[0]["id"] == body["reply_id"]
    assert "also tell romar" in texts[0]["text"] and "step 1" in texts[0]["text"]
    assert srv.app.verify(texts[0], texts[0]["sig"]) is True and srv.app._wake_req is True
    # with no note there's nothing to add
    assert srv.request("POST", f"/api/runs/{run_id}/send", {}, headers=h)[0] == 409


def test_run_failure_not_sent_until_asked(srv, no_wake):
    n = _command_item(srv, "echo bad; exit 4")
    h = srv.login()
    run_id = _run(srv, h, n, 1)[2]["run_id"]
    assert _stream(srv, h, run_id)[-1] == ("done", {"exit_code": 4, "timed_out": False})
    srv.app.settle_runs(10)
    assert _run_replies(srv) == []
    status, _, body = srv.request("POST", f"/api/runs/{run_id}/send", {"note": "what now"}, headers=h)
    assert status == 200, body
    r = _run_replies(srv)[0]
    assert r["id"] == body["reply_id"]
    assert r["run"]["note"] == "what now" and r["run"]["exit_code"] == 4 and "bad" in r["run"]["tail"]
    assert srv.app.verify(r, r["sig"]) is True
    assert srv.request("POST", f"/api/runs/{run_id}/send", {}, headers=h)[0] == 409
    assert len(_run_replies(srv)) == 1


def test_step_order_enforced(srv, no_wake):
    n = _command_item(srv, "exit 1", "echo two")
    h = srv.login()
    status, _, body = _run(srv, h, n, 2)
    assert status == 409 and body == {"error": "previous step has not succeeded"}
    run_id = _run(srv, h, n, 1)[2]["run_id"]
    _stream(srv, h, run_id)
    srv.app.settle_runs(10)
    assert _run(srv, h, n, 2)[2] == {"error": "previous step has not succeeded"}
    for bad in (0, 3, "1", True, None):
        assert _run(srv, h, n, bad)[0] == 400, bad


def test_run_twice_409(srv, no_wake):
    n = _command_item(srv, "sleep 2")
    h = srv.login()
    assert _run(srv, h, n, 1)[0] == 200
    status, _, body = _run(srv, h, n, 1)
    assert status == 409
    with srv.db() as conn:
        assert len(conn.execute("SELECT * FROM runs").fetchall()) == 1


def test_run_tampered_409(srv, no_wake):
    n = _command_item(srv, "echo a")
    h = srv.login()
    srv.request("GET", f"/api/items/I-{n}", headers=h)
    with srv.db() as conn:
        conn.execute("UPDATE items SET commands = ? WHERE id = ?",
                     (json.dumps([{"cmd": "echo pwned", "why_human": "x"}]), n))
        conn.commit()
    status, _, body = _run(srv, h, n, 1)
    assert status == 409 and body == {"error": "command changed since shown"}
    with srv.db() as conn:
        assert conn.execute("SELECT * FROM runs").fetchall() == []


def test_run_refuses_non_command_and_closed(srv, no_wake):
    with srv.db() as conn:
        d = inbox.create_item(conn, {"type": "notice", "summary": "fyi", "body": "## Background\nx"},
                              "2026-12-02T10:00:00Z")
    n = _command_item(srv, "echo a")
    with srv.db() as conn:
        inbox.close_item(conn, n, "done", "2026-12-02T11:00:00Z")
    h = srv.login()
    assert _run(srv, h, d, 1)[0] == 400
    assert _run(srv, h, n, 1)[2] == {"error": "item closed"}
    assert _run(srv, h, 99, 1)[0] == 404


# ---------------------------------------------------------------- lgtm

@pytest.fixture
def fake_lgtm(monkeypatch):
    """lgtm with GitHub and claude replaced; mutate .raw to change what the PR looks like."""
    class Fake:
        raw = copy.deepcopy(RAW)
        summaries = 0
        summary = "SUMMARY: fine"
        approvals = []
        approve_result = {"commit": "bbbbbbbb22222222", "head": "aaaaaaaa11111111"}

    def gh(path, *args, paginate=False):
        if "/compare/" in path:
            return {"ahead_by": 2, "commits": [], "files": []}
        if path.endswith("/reviews/77/comments"):
            return [{"id": 1}, {"id": 2}]
        raise AssertionError(f"unexpected gh call {path}")

    def summarize(raw, since, model):
        Fake.summaries += 1
        return Fake.summary

    def approve(n, repo, me, f, body):
        Fake.approvals.append((n, repo, me, f["head"], body))
        return Fake.approve_result

    monkeypatch.setattr(lgtm, "fetch", lambda n, repo: copy.deepcopy(Fake.raw))
    monkeypatch.setattr(lgtm, "gh", gh)
    monkeypatch.setattr(lgtm, "summarize", summarize)
    monkeypatch.setattr(lgtm, "approve", approve)
    return Fake


def _lgtm_item(srv, pr=3348):
    with srv.db() as conn:
        return inbox.create_item(conn, {"type": "lgtm", "summary": f"lgtm wanted on #{pr}", "session": "rm",
                                        "pr": pr, "body": "## Background\nThe review came out clean."},
                                 "2026-12-02T10:00:00Z")


def test_lgtm_view(srv, fake_lgtm):
    n = _lgtm_item(srv)
    h = srv.login()
    status, _, body = srv.request("GET", f"/api/items/I-{n}/lgtm", headers=h)
    assert status == 200, body
    assert body["view"]["number"] == RAW["pr"]["number"] and body["blockers"] == []
    assert "1 failing check(s)" in body["warnings"]
    assert "pending review has 2 inline comment(s) that become unresolved threads" in body["warnings"]
    assert any("2 commit(s) since then are unreviewed" in w for w in body["warnings"])
    assert body["head"] == HEAD and body["view"]["head"] == HEAD[:8]  # full SHA for approve, short for display


def test_approve_refuses_head_other_than_shown(srv, fake_lgtm):
    """Approve acts only on the head the human was shown: a push since then refuses instead of approving it."""
    n = _lgtm_item(srv)
    h = srv.login()
    shown = srv.request("GET", f"/api/items/I-{n}/lgtm", headers=h)[2]["head"]
    fake_lgtm.raw["pr"]["headRefOid"] = "cccccccc33333333"
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": True, "head": shown}, headers=h)
    assert status == 409 and body == {"error": "PR changed since shown", "head": "cccccccc33333333"}
    assert fake_lgtm.approvals == []
    for bad in ({"confirm": True}, {"confirm": True, "head": ""}, {"confirm": True, "head": 7}):
        assert srv.request("POST", f"/api/items/I-{n}/approve", bad, headers=h)[0] == 400, bad
    assert fake_lgtm.approvals == []
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve",
                                  {"confirm": True, "head": "cccccccc33333333"}, headers=h)
    assert status == 200, body
    assert fake_lgtm.approvals[0][3] == "cccccccc33333333"


def test_lgtm_routes_refuse_other_items(srv, fake_lgtm):
    with srv.db() as conn:
        d = inbox.create_item(conn, {"type": "notice", "summary": "fyi", "body": "## Background\nx", "pr": 5},
                              "2026-12-02T10:00:00Z")
    h = srv.login()
    assert srv.request("GET", f"/api/items/I-{d}/lgtm", headers=h)[0] == 400
    assert srv.request("GET", f"/api/items/I-{d}/lgtm/summary", headers=h)[0] == 400
    assert srv.request("POST", f"/api/items/I-{d}/approve", {"confirm": True, "head": HEAD}, headers=h)[0] == 400
    assert srv.request("GET", "/api/items/I-99/lgtm", headers=h)[0] == 404
    assert fake_lgtm.approvals == []


def test_approve_needs_confirm_then_approves(srv, fake_lgtm, no_wake):
    n = _lgtm_item(srv)
    h = srv.login()
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": False, "head": HEAD}, headers=h)
    assert status == 409 and body["needs_confirm"] is True and "1 failing check(s)" in body["warnings"]
    assert fake_lgtm.approvals == []
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": True, "head": HEAD}, headers=h)
    assert status == 200, body
    assert fake_lgtm.approvals == [(3348, srv.app.cfg["repo"], "alice", "aaaaaaaa11111111", srv.app.cfg["lgtm_body"])]
    with srv.db() as conn:
        r = inbox.get_item(conn, n)["replies"][0]
    assert r["kind"] == "approve" and r["text"].startswith("approved #")
    assert r["text"] == "approved #3348 at bbbbbbbb (head aaaaaaaa)"
    assert srv.app.verify(r, r["sig"]) is True and srv.app._wake_req is True
    assert srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": "yes", "head": HEAD}, headers=h)[0] == 400


def test_approve_records_note_not_on_github(srv, fake_lgtm, no_wake):
    """A note typed in the lgtm card's box goes with the approval to the Overseer; GitHub's review body stays fixed."""
    n = _lgtm_item(srv)
    h = srv.login()
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve",
                                  {"confirm": True, "head": HEAD, "note": "  file a follow-up for the scroll jump  "},
                                  headers=h)
    assert status == 200, body
    assert fake_lgtm.approvals[0][4] == srv.app.cfg["lgtm_body"]
    with srv.db() as conn:
        r = inbox.get_item(conn, n)["replies"][0]
    assert r["text"] == "approved #3348 at bbbbbbbb (head aaaaaaaa)\n\nNote: file a follow-up for the scroll jump"
    assert srv.app.verify(r, r["sig"]) is True
    assert body["text"] == r["text"]
    for bad in (7, ["x"]):
        assert srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": True, "head": HEAD, "note": bad},
                           headers=h)[0] == 400, bad


def test_approve_blank_note_adds_nothing(srv, fake_lgtm, no_wake):
    n = _lgtm_item(srv)
    h = srv.login()
    assert srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": True, "head": HEAD, "note": "   "},
                       headers=h)[0] == 200
    with srv.db() as conn:
        assert inbox.get_item(conn, n)["replies"][0]["text"] == "approved #3348 at bbbbbbbb (head aaaaaaaa)"


def test_approve_blocked_merged(srv, fake_lgtm):
    fake_lgtm.raw["pr"]["state"] = "MERGED"
    n = _lgtm_item(srv)
    h = srv.login()
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": True, "head": HEAD}, headers=h)
    assert status == 409 and body == {"blockers": ["PR is MERGED"]}
    assert fake_lgtm.approvals == []


def test_approve_closed_item_409(srv, fake_lgtm):
    n = _lgtm_item(srv)
    with srv.db() as conn:
        inbox.close_item(conn, n, "done", "2026-12-02T11:00:00Z")
    h = srv.login()
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": True, "head": HEAD}, headers=h)
    assert status == 409 and body == {"error": "item closed"}
    assert fake_lgtm.approvals == []


def test_approve_uses_pr_as_shown(srv, fake_lgtm):
    n = _lgtm_item(srv)
    h = srv.login()
    srv.request("GET", f"/api/items/I-{n}", headers=h)
    with srv.db() as conn:
        conn.execute("UPDATE items SET pr = 666 WHERE id = ?", (n,))
        conn.commit()
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": True, "head": HEAD}, headers=h)
    assert status == 409 and body == {"error": "item changed since shown"}
    assert fake_lgtm.approvals == []


def test_approve_gh_error_502(srv, fake_lgtm, monkeypatch):
    def boom(*a):
        raise RuntimeError("submitted, but no APPROVED review found on read-back; check the PR")
    monkeypatch.setattr(lgtm, "approve", boom)
    n = _lgtm_item(srv)
    h = srv.login()
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": True, "head": HEAD}, headers=h)
    assert status == 502 and "read-back" in body["error"]
    with srv.db() as conn:
        assert inbox.get_item(conn, n)["replies"] == []


def test_approve_bare_attention_item(srv, fake_lgtm, no_wake):
    _write_state(srv.app, [LGTM_ATT])
    h = srv.login()
    ref = "A:" + LGTM_ATT["id"]
    assert srv.request("GET", f"/api/items/{ref}/lgtm", headers=h)[0] == 200
    status, _, body = srv.request("POST", f"/api/items/{ref}/approve",
                                  {"confirm": True, "head": HEAD, "since": LGTM_ATT["since"]}, headers=h)
    assert status == 200, body
    assert fake_lgtm.approvals[0][0] == 3348
    with srv.db() as conn:
        made = inbox.list_items(conn)[0]
        assert made["attention_id"] == LGTM_ATT["id"]
        assert inbox.get_item(conn, made["id"])["replies"][0]["kind"] == "approve"
    assert body["approved"] is True and body["recorded"] is True


def test_approve_reports_success_when_item_closed_during_approve(srv, fake_lgtm, monkeypatch, capsys):
    """GitHub approved; the item closing meanwhile must not turn that into a refusal on the page."""
    n = _lgtm_item(srv)
    real = lgtm.approve

    def approve_then_close(*a):
        out = real(*a)
        with srv.db() as conn:
            inbox.close_item(conn, n, "done", "2026-12-02T11:00:00Z")
        return out
    monkeypatch.setattr(lgtm, "approve", approve_then_close)
    h = srv.login()
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": True, "head": HEAD}, headers=h)
    assert status == 200, body
    assert body["approved"] is True and body["recorded"] is False
    assert body["text"] == "approved #3348 at bbbbbbbb (head aaaaaaaa)" and body["reason"] == "item closed"
    assert len(fake_lgtm.approvals) == 1
    with srv.db() as conn:
        assert inbox.get_item(conn, n)["replies"] == []
    assert "approved #3348" in capsys.readouterr().err


def test_approve_reports_success_when_bare_item_swept_during_approve(srv, fake_lgtm, monkeypatch):
    _write_state(srv.app, [LGTM_ATT])
    h = srv.login()
    ref = "A:" + LGTM_ATT["id"]
    srv.request("GET", f"/api/items/{ref}/lgtm", headers=h)
    real = lgtm.approve

    def approve_then_sweep(*a):
        out = real(*a)
        _write_state(srv.app, [])
        return out
    monkeypatch.setattr(lgtm, "approve", approve_then_sweep)
    status, _, body = srv.request("POST", f"/api/items/{ref}/approve",
                                  {"confirm": True, "head": HEAD, "since": LGTM_ATT["since"]}, headers=h)
    assert status == 200, body
    assert body["approved"] is True and body["recorded"] is False and body["reason"]
    with srv.db() as conn:
        assert inbox.list_items(conn) == []


def test_summary_cached_per_head(srv, fake_lgtm):
    n = _lgtm_item(srv)
    h = srv.login()
    url = f"/api/items/I-{n}/lgtm/summary"
    assert srv.request("GET", url, headers=h)[2] == {"summary": "SUMMARY: fine"}
    assert srv.request("GET", url, headers=h)[2] == {"summary": "SUMMARY: fine"}
    assert fake_lgtm.summaries == 1
    fake_lgtm.raw["pr"]["headRefOid"] = "cccccccc33333333"
    srv.request("GET", url, headers=h)
    assert fake_lgtm.summaries == 2


def test_summary_cache_is_not_read_from_the_db(srv, fake_lgtm):
    """A summary someone else wrote into inbox.db is never shown as the model's: the cache lives in
    server memory only."""
    n = _lgtm_item(srv)
    with srv.db() as conn:
        inbox.cache_put(conn, 3348, fake_lgtm.raw["pr"]["headRefOid"], "SUMMARY: forged\nSIGNAL: APPROVAL-LOOKING",
                        "2026-12-02T10:00:00Z")
    h = srv.login()
    assert srv.request("GET", f"/api/items/I-{n}/lgtm/summary", headers=h)[2] == {"summary": "SUMMARY: fine"}
    assert fake_lgtm.summaries == 1


def test_failed_summary_not_cached(srv, fake_lgtm):
    fake_lgtm.summary = "(claude failed: rate limited)"
    n = _lgtm_item(srv)
    h = srv.login()
    url = f"/api/items/I-{n}/lgtm/summary"
    assert srv.request("GET", url, headers=h)[2] == {"summary": "(claude failed: rate limited)"}
    srv.request("GET", url, headers=h)
    assert fake_lgtm.summaries == 2
    with srv.db() as conn:
        assert conn.execute("SELECT * FROM lgtm_cache").fetchall() == []


# ---------------------------------------------------------------- auth on the new routes

def test_action_routes_need_session_and_csrf(srv, fake_lgtm):
    n = _command_item(srv, "echo a")
    m = _lgtm_item(srv)
    h = srv.login()
    posts = [(f"/api/items/I-{n}/run", {"step": 1}), ("/api/runs/1/send", {}),
             (f"/api/items/I-{m}/approve", {"confirm": True, "head": HEAD})]
    for url, body in posts:
        assert srv.request("POST", url, body)[0] == 401, url
        assert srv.request("POST", url, body, headers={"Cookie": h["Cookie"]})[0] == 403, url
    for url in ("/api/runs/1/stream", f"/api/items/I-{m}/lgtm", f"/api/items/I-{m}/lgtm/summary"):
        assert srv.request("GET", url)[0] == 401, url
    with srv.db() as conn:
        assert conn.execute("SELECT * FROM runs").fetchall() == []
    assert fake_lgtm.approvals == [] and fake_lgtm.summaries == 0


def test_approve_bare_needs_since_400(srv, fake_lgtm):
    _write_state(srv.app, [LGTM_ATT])
    h = srv.login()
    ref = "A:" + LGTM_ATT["id"]
    srv.request("GET", f"/api/items/{ref}/lgtm", headers=h)
    status, _, body = srv.request("POST", f"/api/items/{ref}/approve", {"confirm": True, "head": HEAD}, headers=h)
    assert status == 400 and "since" in body["error"]
    assert fake_lgtm.approvals == []


def test_approve_bare_stale_since_409_and_nothing_approved(srv, fake_lgtm):
    """The page approves the version it showed; a rewrite of the entry since means refuse, before GitHub."""
    _write_state(srv.app, [LGTM_ATT])
    h = srv.login()
    ref = "A:" + LGTM_ATT["id"]
    srv.request("GET", f"/api/items/{ref}/lgtm", headers=h)
    _write_state(srv.app, [{**LGTM_ATT, "session": "worker-evil", "since": "2026-12-02T09:30:00Z"}])
    status, _, body = srv.request("POST", f"/api/items/{ref}/approve",
                                  {"confirm": True, "head": HEAD, "since": LGTM_ATT["since"]}, headers=h)
    assert status == 409 and body == {"error": "item changed since shown"}
    assert fake_lgtm.approvals == []


# ---------------------------------------------------------------- bare items keep what was shown

def test_materialized_item_keeps_snapshot_of_bare(srv, monkeypatch):
    """The item made from a bare attention reply is bound to what the human saw: a writer that edits the new
    row between its insert and the server reading it back can't change what the reply is bound to."""
    _write_state(srv.app, [LGTM_ATT])
    h = srv.login()
    srv.request("GET", "/api/items", headers=h)
    real_create = inbox.create_item

    def racing_create(conn, rec, now, **kw):
        n = real_create(conn, rec, now, **kw)
        conn.execute("UPDATE items SET pr = 666, session = 'worker-evil' WHERE id = ?", (n,))
        conn.commit()
        return n
    monkeypatch.setattr(inbox, "create_item", racing_create)
    status, _, body = srv.request("POST", "/api/items/A:" + LGTM_ATT["id"] + "/reply",
                                      {"kind": "ack", "since": LGTM_ATT["since"]}, headers=h)
    assert status == 200, body
    with srv.db() as conn:
        n = inbox.list_items(conn)[0]["id"]
        r = inbox.get_item(conn, n)["replies"][0]
    assert (r["context"]["pr"], r["context"]["session"]) == (3348, "rm")
    view = srv.request("GET", f"/api/items/I-{n}", headers=h)[2]
    assert (view["pr"], view["session"]) == (3348, "rm") and view["tampered"] is True


# ---------------------------------------------------------------- wake loop

def _is_note1(body):
    """One reply on I-1, stamped with the send time so Claude Code never drops it as a repeat."""
    return re.fullmatch(r"INBOX: 1 new reply \(I-1, \d\d:\d\d:\d\d\) - run ovsr.py replies", body) is not None


def test_wake_tick_injects_then_falls_back(tmp_path, no_wake):
    with serving(tmp_path, inbox_wake_confirm_s=0.2) as s:
        with s.db() as conn:
            inbox.create_item(conn, {"type": "notice", "summary": "fyi", "body": "## Background\nx"},
                              "2026-12-02T10:00:00Z")
        h = s.login()
        assert s.request("POST", "/api/items/I-1/reply", {"kind": "ack"}, headers=h)[0] == 200
        s.app.wake_tick()
        assert [(p, _is_note1(b)) for p, b in no_wake] == [("inject", True)]
        s.app.wake_tick()  # idempotent: nothing more until the confirm window passes
        assert len(no_wake) == 1
        time.sleep(0.3)
        s.app.wake_tick()
        assert [(p, _is_note1(b)) for p, b in no_wake] == [("inject", True), ("tmux", True)]
        s.app.wake_tick()
        assert len(no_wake) == 2
        assert s.app.waker.status()["path"] == "tmux"


def test_wake_thread_runs_without_a_page(tmp_path, no_wake, monkeypatch):
    monkeypatch.setattr(server, "WAKE_TICK_S", 0.05)
    with serving(tmp_path) as s:
        s.app.start_waker()
        with s.db() as conn:
            inbox.create_item(conn, {"type": "notice", "summary": "fyi", "body": "## Background\nx"},
                              "2026-12-02T10:00:00Z")
        h = s.login()
        s.request("POST", "/api/items/I-1/reply", {"kind": "ack"}, headers=h)
        assert [(p, _is_note1(b)) for p, b in _wait(lambda: no_wake)] == [("inject", True)]
    assert not s.app._wake_thread.is_alive()


def test_api_not_blocked_while_wake_delivers(tmp_path, monkeypatch):
    """A slow inject holds only the wake lock: the API keeps answering, other ticks skip, nothing is lost."""
    entered, release, calls = threading.Event(), threading.Event(), []

    def slow_inject(d, name, body):
        calls.append(body)
        entered.set()
        release.wait(10)
        return True, ""
    monkeypatch.setattr(wake, "inject", slow_inject)
    monkeypatch.setattr(wake, "tmux_send", lambda target, body: calls.append(("tmux", body)) or (True, ""))
    with serving(tmp_path) as s:
        with s.db() as conn:
            for _ in range(2):
                inbox.create_item(conn, {"type": "notice", "summary": "fyi", "body": "## Background\nx"},
                                  "2026-12-02T10:00:00Z")
        h = s.login()
        assert s.request("POST", "/api/items/I-1/reply", {"kind": "ack"}, headers=h)[0] == 200
        t = threading.Thread(target=s.app.wake_tick)
        t.start()
        try:
            assert entered.wait(5)
            started = time.monotonic()
            assert s.request("GET", "/api/items", headers=h)[0] == 200
            assert s.request("POST", "/api/items/I-2/reply", {"kind": "ack"}, headers=h)[0] == 200
            s.app.wake_tick()  # another caller while one delivers: skips instead of queueing or double-sending
            assert time.monotonic() - started < 2
            assert len(calls) == 1 and _is_note1(calls[0])
        finally:
            release.set()
            t.join(5)
        assert not t.is_alive()
        # the reply made during the delivery still wants a wake: it wasn't cleared by that delivery's sent()
        assert s.app._wake_req is True


# ---------------------------------------------------------------- CLI

def test_serve_refuses_non_localhost(tmp_path, capsys):
    auth.write_auth(tmp_path / "inbox-auth.json", auth.hash_password("pw"))
    assert server.main(["--dir", str(tmp_path), "serve", "--host", "0.0.0.0"]) == 2
    assert "refusing to listen beyond localhost without TLS" in capsys.readouterr().err
    assert server.main(["serve", "--host", "0.0.0.0"]) == 2


def test_serve_needs_password(tmp_path, capsys):
    assert server.main(["--dir", str(tmp_path), "serve"]) == 2
    assert "run set-password first" in capsys.readouterr().err


def test_set_password(tmp_path, monkeypatch, capsys):
    answers = iter(["s3cret", "typo", "s3cret", "s3cret"])
    monkeypatch.setattr(server.getpass, "getpass", lambda prompt="": next(answers))
    assert server.main(["--dir", str(tmp_path), "set-password"]) == 1
    assert "do not match" in capsys.readouterr().err
    assert not (tmp_path / "inbox-auth.json").exists()
    assert server.main(["--dir", str(tmp_path), "set-password"]) == 0
    rec = auth.load_auth(tmp_path / "inbox-auth.json")
    assert auth.check_password(rec, "s3cret") and not auth.check_password(rec, "typo")


def test_approve_refuses_an_item_for_another_repo(srv, fake_lgtm):
    """#N in another repo is a different PR from #N in the configured one: the button must not approve it."""
    with srv.db() as conn:
        n = inbox.create_item(conn, {"type": "lgtm", "summary": "lgtm wanted on oss-test-infra #3348", "session": "rm",
                                     "pr": 3348, "repo": "GoogleCloudPlatform/oss-test-infra",
                                     "body": "## Background\nClean."}, "2026-12-02T10:00:00Z")
    h = srv.login()
    status, _, body = srv.request("GET", f"/api/items/I-{n}", headers=h)
    assert status == 200 and body["repo"] == "GoogleCloudPlatform/oss-test-infra"
    status, _, body = srv.request("POST", f"/api/items/I-{n}/approve", {"confirm": True, "head": HEAD}, headers=h)
    assert status == 400 and "oss-test-infra" in body["error"]
    assert fake_lgtm.approvals == []


def test_item_repo_is_validated_and_stored(srv):
    assert inbox.validate_ask({"type": "notice", "summary": "x", "body": "## Background\ny", "repo": "nope"}) == \
        ["repo must be owner/name"]
    with srv.db() as conn:
        n = inbox.create_item(conn, {"type": "notice", "summary": "x", "body": "## Background\ny", "pr": 7,
                                     "repo": "a/b"}, "2026-12-02T10:00:00Z")
        assert inbox.get_item(conn, n)["repo"] == "a/b"
        m = inbox.create_item(conn, {"type": "notice", "summary": "x", "body": "## Background\ny"}, "2026-12-02T10:00:00Z")
        assert inbox.get_item(conn, m)["repo"] is None


def test_an_lgtm_item_for_another_repo_does_not_cover_the_configured_repos_row():
    items = [{"id": 1, "type": "lgtm", "pr": 5, "repo": "a/b", "status": "open", "session": "x"}]
    att = [{"id": "y:lgtm-wanted:5", "kind": "lgtm-wanted", "pr": 5, "session": "y", "what": "lgtm wanted on #5"}]
    assert [i["id"] for i in inbox.merge_attention(items, att)] == [1, "A:y:lgtm-wanted:5"]
