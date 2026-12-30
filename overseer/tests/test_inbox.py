import json

import pytest

import inbox

NOW = "2026-12-02T10:00:00Z"
BODY = "## Background\nThe widget build is red on main after the merge.\n\n## Detail\nmore"


def ask(**kw):
    rec = {"type": "decision", "summary": "Pick a fix for the red build", "body": BODY,
           "options": [{"label": "A", "text": "revert the merge"}, {"label": "B", "text": "forward fix"}],
           "recommended": "A", "recommended_why": "fastest way to green", "session": "worker-1", "pr": 5}
    rec.update(kw)
    return rec


@pytest.fixture
def conn(tmp_path):
    return inbox.connect(str(tmp_path / "inbox.db"))


def test_valid_decision_creates_item(conn):
    assert inbox.create_item(conn, ask(), NOW) == 1
    assert inbox.get_item(conn, 1)["status"] == "open"
    assert inbox.display_id(1) == "I-1"


@pytest.mark.parametrize("rec,frag", [
    (ask(body="no heading here"), "Background"),
    (ask(body="## Background\n\n## Next\nx"), "Background"),
    (ask(options=[{"label": "A", "text": "x"}, {"label": "B", "text": ""}]), "option"),
    (ask(recommended="Z"), "recommended"),
    (ask(recommended_why=""), "recommended_why"),
    (ask(options=[{"label": "A", "text": "x"}], recommended=None, recommended_why=None), "2 options"),
    (ask(type="command", options=None, recommended=None, recommended_why=None,
         commands=[{"cmd": "ls"}]), "why_human"),
    (ask(type="veto", options=None, recommended=None, recommended_why=None), "expires"),
    (ask(summary="two\nlines"), "summary"),
    (ask(body=BODY + "\nsee above"), "see above"),
    (ask(body=BODY + "\nQ57"), "Q57"),
    (ask(body=BODY + "\nI-3"), "I-3"),
])
def test_validate_rejects_thin_items(rec, frag):
    errs = inbox.validate_ask(rec)
    assert errs and any(frag in e for e in errs)


def test_validate_accepts_good_command_and_veto():
    assert inbox.validate_ask(ask(type="command", options=None, recommended=None, recommended_why=None,
                                  commands=[{"cmd": "ls", "why_human": "needs your login"}])) == []
    assert inbox.validate_ask(ask(type="veto", options=None, recommended=None, recommended_why=None,
                                  expires="2026-12-03T00:00:00Z")) == []


def test_create_item_raises_on_invalid(conn):
    with pytest.raises(ValueError, match="Background"):
        inbox.create_item(conn, ask(body="nope"), NOW)
    assert inbox.create_item(conn, ask(body="nope"), NOW, validate=False, source="auto") == 1


def test_reply_marks_answered_and_closed_refuses(conn):
    inbox.create_item(conn, ask(), NOW)
    r = inbox.add_reply(conn, 1, "option", NOW, option="A")
    assert r["kind"] == "option" and r["option"] == "A"
    assert inbox.get_item(conn, 1)["status"] == "answered"
    assert len(inbox.get_item(conn, 1)["replies"]) == 1
    assert inbox.close_item(conn, 1, "done", NOW) is True
    with pytest.raises(inbox.ClosedItem):
        inbox.add_reply(conn, 1, "text", NOW, text="late")


def cmd_ask(n=2):
    return ask(type="command", options=None, recommended=None, recommended_why=None,
               commands=[{"cmd": f"step{i}", "why_human": "needs your login"} for i in range(1, n + 1)])


def run_rec(step, exit_code=0, timed_out=False):
    return {"step": step, "cmd": f"step{step}", "exit_code": exit_code, "timed_out": timed_out,
            "tail": "", "note": None}


def test_command_item_stays_open_until_its_last_step_succeeds(conn):
    """A passing step 1 used to move a two-step command item to "answered", out of the human's waiting list,
    before step 2 had run."""
    inbox.create_item(conn, cmd_ask(2), NOW)
    inbox.add_reply(conn, 1, "run", NOW, run=run_rec(1))
    assert inbox.get_item(conn, 1)["status"] == "open"
    inbox.add_reply(conn, 1, "run", NOW, run=run_rec(2, exit_code=1))
    assert inbox.get_item(conn, 1)["status"] == "open"  # a failed last step can be run again
    inbox.add_reply(conn, 1, "run", NOW, run=run_rec(2, timed_out=True))
    assert inbox.get_item(conn, 1)["status"] == "open"
    inbox.add_reply(conn, 1, "run", NOW, run=run_rec(2))
    assert inbox.get_item(conn, 1)["status"] == "answered"


def test_command_item_text_reply_still_marks_answered(conn):
    inbox.create_item(conn, cmd_ask(2), NOW)
    inbox.add_reply(conn, 1, "text", NOW, text="not now")
    assert inbox.get_item(conn, 1)["status"] == "answered"


def test_sign_verify_roundtrip_and_tamper(conn):
    inbox.create_item(conn, ask(), NOW)
    r = inbox.add_reply(conn, 1, "text", NOW, text="go", run={"step": 1})
    key = b"k" * 32
    sig = inbox.sign(key, r)
    assert inbox.verify(key, r, sig)
    assert not inbox.verify(key, dict(r, text="stop"), sig)
    assert not inbox.verify(b"x" * 32, r, sig)
    inbox.set_sig(conn, r["id"], sig)
    row = inbox.unconsumed(conn)[0]
    assert row["sig"] == sig and inbox.verify(key, row, row["sig"])  # sqlite row signs like the in-memory one


def test_reencoded_context_does_not_verify(conn):
    """A context rewritten in the db as a JSON string wrapping the signed JSON must not verify: the
    signature covers the values exactly as `replies` will use them, never a string decoded once more."""
    inbox.create_item(conn, ask(), NOW)
    ctx = {"type": "decision", "session": "planner", "pr": 1, "summary": "s", "attention_id": None}
    key = b"k" * 32
    r = inbox.add_reply(conn, 1, "text", NOW, text="go", run={"step": 1}, key=key, context=ctx)
    assert inbox.verify(key, r, r["sig"])
    assert not inbox.verify(key, dict(r, context=json.dumps(ctx)), r["sig"])
    assert not inbox.verify(key, dict(r, run=json.dumps({"step": 1})), r["sig"])


def test_add_reply_with_key_signs_in_the_insert(conn, tmp_path):
    inbox.create_item(conn, ask(), NOW)
    key = b"k" * 32
    r = inbox.add_reply(conn, 1, "text", NOW, text="go", run={"step": 1}, key=key)
    assert r["sig"] and inbox.verify(key, r, r["sig"])
    other = inbox.connect(str(tmp_path / "inbox.db"))  # a fresh reader sees the row already signed
    try:
        row = inbox.unconsumed(other)[0]
        assert row["id"] == r["id"] and inbox.verify(key, row, row["sig"])
    finally:
        other.close()
    assert inbox.add_reply(conn, 1, "ack", NOW)["sig"] is None  # no key: unsigned, as before


def test_sync_expires_and_overtakes(conn):
    inbox.create_item(conn, ask(type="veto", options=None, recommended=None, recommended_why=None,
                                expires="2026-12-01T00:00:00Z"), NOW)
    inbox.create_item(conn, ask(type="notice", options=None, recommended=None, recommended_why=None,
                                attention_id="w:waiting-human:-"), NOW)
    inbox.create_item(conn, ask(attention_id="w:keep:-"), NOW)
    closed = inbox.sync(conn, {"w:keep:-"}, NOW)
    assert sorted(closed) == [1, 2]
    assert inbox.get_item(conn, 1)["closed_reason"] == "expired"
    assert inbox.get_item(conn, 2)["closed_reason"] == "overtaken"
    assert inbox.get_item(conn, 3)["status"] == "open"


def test_sync_never_overtakes_an_unanswered_ask(conn):
    """A session reporting working while its ask is open clears its waiting row; the ask must survive."""
    for t in ("decision", "command", "veto"):
        extra = {} if t == "decision" else dict(options=None, recommended=None, recommended_why=None)
        if t == "command":
            extra["commands"] = [{"cmd": "true"}]
        inbox.create_item(conn, ask(type=t, attention_id=f"s-{t}:waiting-human:-", **extra), NOW, validate=False)
    inbox.create_item(conn, ask(type="lgtm", options=None, recommended=None, recommended_why=None, pr=5,
                                attention_id="s:lgtm-wanted:5"), NOW, validate=False)
    assert inbox.sync(conn, set(), NOW) == [4]          # only the lgtm ask is overtaken
    assert [inbox.get_item(conn, n)["status"] for n in (1, 2, 3)] == ["open"] * 3


def test_merge_attention_adds_bare_items():
    att = [{"id": "rm:lgtm-wanted:3348", "kind": "lgtm-wanted", "what": "review PR 3348", "session": "rm",
            "pr": 3348, "since": NOW},
           {"id": "d:main-red:1", "kind": "main-red", "what": "main red", "session": "d", "pr": None,
            "since": NOW}]
    items = [{"id": 4, "attention_id": "d:main-red:1"}]
    out = inbox.merge_attention(items, att)
    assert len(out) == 2
    s = out[1]
    assert s["id"] == "A:rm:lgtm-wanted:3348" and s["type"] == "lgtm" and s["bare"] is True
    assert s["summary"] == "review PR 3348" and s["status"] == "open"


def test_merge_attention_skips_rows_naming_a_listed_item():
    att = [{"id": "planner:waiting-human:-", "kind": "waiting-human", "what": "I-123 (#81 where it lives)",
            "session": "planner", "pr": 81, "since": NOW},
           {"id": "dev:waiting-human:-", "kind": "waiting-human", "what": "I-99 is long closed",
            "session": "dev", "pr": None, "since": NOW}]
    items = [{"id": 123, "type": "decision", "attention_id": None}]
    out = inbox.merge_attention(items, att)
    assert [o["id"] for o in out] == [123, "A:dev:waiting-human:-"]  # I-99 isn't listed, so that row still shows


def test_merge_attention_skips_lgtm_rows_for_a_listed_lgtm_pr():
    att = [{"id": "rm:lgtm-wanted:93", "kind": "lgtm-wanted", "what": "lgtm wanted on #93 (octocat)", "session": "rm",
            "pr": 93, "since": NOW},
           {"id": "rm:lgtm-wanted:94", "kind": "lgtm-wanted", "what": "lgtm wanted on #94", "session": "rm",
            "pr": 94, "since": NOW}]
    items = [{"id": 75, "type": "lgtm", "pr": 93}]
    out = inbox.merge_attention(items, att)
    assert [o["id"] for o in out] == [75, "A:rm:lgtm-wanted:94"]

def test_merge_attention_skips_waiting_rows_for_a_session_with_an_open_item():
    att = [{"id": "w3:waiting-human:-", "kind": "waiting-human", "what": "screenshots please", "session": "w3",
            "pr": 22, "since": NOW},
           {"id": "w4:waiting-human:-", "kind": "waiting-human", "what": "a question", "session": "w4",
            "pr": None, "since": NOW},
           {"id": "w5:waiting-human:-", "kind": "waiting-human", "what": "a new question", "session": "w5",
            "pr": None, "since": NOW},
           {"id": "w3:red:22", "kind": "red", "what": "red", "session": "w3", "pr": 22, "since": NOW}]
    items = [{"id": 70, "type": "notice", "session": "w3", "status": "open"},
             {"id": 71, "type": "decision", "session": "w5", "status": "answered"}]
    out = inbox.merge_attention(items, att)
    # w3's wait is covered by its open item; w4 has none; w5's only item is answered, so a new wait still
    # shows; other kinds for w3 are untouched
    assert [o["id"] for o in out] == [70, 71, "A:w4:waiting-human:-", "A:w5:waiting-human:-", "A:w3:red:22"]

def test_merge_attention_skips_waiting_rows_with_no_question_or_a_listed_pr():
    att = [{"id": "d6:waiting-human:-", "kind": "waiting-human", "what": "waiting on the human", "session": "d6",
            "pr": None, "since": NOW},
           {"id": "d7:waiting-human:-", "kind": "waiting-human", "what": "which shape for #9975?",
            "session": "d7", "pr": 9975, "since": NOW},
           {"id": "d8:waiting-human:-", "kind": "waiting-human", "what": "a real question", "session": "d8",
            "pr": 9001, "since": NOW},
           {"id": "d9:waiting-human:-", "kind": "waiting-human", "what": "another question", "session": "d9",
            "pr": 9002, "since": NOW}]
    items = [{"id": 80, "type": "decision", "session": "planner", "pr": 9975, "status": "open"},
             {"id": 81, "type": "decision", "session": "planner", "pr": 9001, "status": "closed"},
             {"id": 82, "type": "decision", "session": "planner", "pr": 9002, "status": "open", "repo": "o/other"}]
    out = inbox.merge_attention(items, att)
    # d6 has no question, so nothing for the human; d7's PR has an open item (filed by its planner);
    # d8's PR item is closed, and d9's open item is the same number in another repo, so both still show
    assert [o["id"] for o in out] == [80, 81, 82, "A:d8:waiting-human:-", "A:d9:waiting-human:-"]
    assert inbox.stand_in(att[0])["id"] == "A:d6:waiting-human:-"   # the server can still render one row


def test_rev_bumps_on_write(conn):
    r0 = inbox.rev(conn)
    inbox.create_item(conn, ask(), NOW)
    r1 = inbox.rev(conn)
    inbox.add_reply(conn, 1, "ack", NOW)
    assert r0 < r1 < inbox.rev(conn)


def test_unconsumed_then_consumed(conn):
    inbox.create_item(conn, ask(), NOW)
    a = inbox.add_reply(conn, 1, "option", NOW, option="A")
    b = inbox.add_reply(conn, 1, "text", NOW, text="hi")
    got = inbox.unconsumed(conn)
    assert [g["id"] for g in got] == [a["id"], b["id"]]
    assert got[0]["summary"] == "Pick a fix for the red build" and got[0]["session"] == "worker-1"
    assert got[0]["pr"] == 5
    inbox.mark_consumed(conn, [a["id"]])
    assert [g["id"] for g in inbox.unconsumed(conn)] == [b["id"]]


def test_runs_latest_per_step(conn):
    inbox.create_item(conn, ask(type="command", options=None, recommended=None, recommended_why=None,
                                commands=[{"cmd": "ls", "why_human": "w"}]), NOW)
    r1 = inbox.record_run(conn, 1, 0, "ls", NOW)
    inbox.finish_run(conn, r1, 1, "boom", NOW)
    r2 = inbox.record_run(conn, 1, 0, "ls", NOW)
    inbox.finish_run(conn, r2, 0, "ok", NOW)
    inbox.mark_run_sent(conn, r2)
    run = inbox.get_item(conn, 1)["runs"][0]
    assert run["id"] == r2 and run["exit_code"] == 0 and run["sent"] == 1


def test_list_items_newest_first_and_filter(conn):
    for _ in range(3):
        inbox.create_item(conn, ask(), NOW)
    inbox.close_item(conn, 2, "done", NOW)
    assert [i["id"] for i in inbox.list_items(conn)] == [3, 1]
    assert [i["id"] for i in inbox.list_items(conn, ("closed",))] == [2]


def test_cache_roundtrip(conn):
    assert inbox.cache_get(conn, 5, "abc") is None
    inbox.cache_put(conn, 5, "abc", "does a thing", NOW)
    assert inbox.cache_get(conn, 5, "abc") == "does a thing"


def test_parse_id():
    assert inbox.parse_id("I-12") == 12 and inbox.parse_id("12") == 12
    assert inbox.parse_id("x") is None and inbox.parse_id("I-") is None


def test_validate_rejects_naive_or_malformed_expires():
    for exp in ("2026-12-03T00:00:00", "garbage"):
        errs = inbox.validate_ask(ask(type="veto", options=None, recommended=None, recommended_why=None,
                                      expires=exp))
        assert any("expires" in e for e in errs)


def test_sync_skips_bad_expires_and_closes_others(conn):
    veto = dict(type="veto", options=None, recommended=None, recommended_why=None)
    inbox.create_item(conn, ask(expires="2026-12-03T00:00:00", **veto), NOW, validate=False)
    inbox.create_item(conn, ask(expires="garbage", **veto), NOW, validate=False)
    inbox.create_item(conn, ask(expires="2026-12-01T00:00:00Z", **veto), NOW)
    assert inbox.sync(conn, set(), NOW) == [3]
    assert inbox.get_item(conn, 1)["status"] == "open"


def test_connect_adds_context_to_old_replies_table(tmp_path):
    import sqlite3
    p = tmp_path / "old.db"
    old = sqlite3.connect(p)
    old.execute("CREATE TABLE replies(id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER, ts TEXT, kind TEXT,"
                " option TEXT, text TEXT, run TEXT, sig TEXT, consumed INTEGER DEFAULT 0)")
    old.commit()
    old.close()
    c = inbox.connect(p)
    try:
        inbox.create_item(c, ask(), NOW)
        r = inbox.add_reply(c, 1, "ack", NOW, key=b"k" * 32, context={"session": "worker-1"})
        assert r["context"] == {"session": "worker-1"} and inbox.verify(b"k" * 32, r, r["sig"])
        assert not inbox.verify(b"k" * 32, dict(r, context={"session": "other"}), r["sig"])
    finally:
        c.close()
