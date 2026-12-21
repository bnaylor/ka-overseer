import io
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import inbox
import ovsr
import state as S
from test_ovsr import REPORT, setup

ASK = {"type": "decision", "session": "planner", "pr": 6538, "summary": "Pick a merge order",
       "body": "## Background\nTwo PRs touch the same file.\n",
       "options": [{"label": "A", "text": "Land first PR first"}, {"label": "B", "text": "Land second first"}],
       "recommended": "A", "recommended_why": "smaller diff"}


def run(d, argv, monkeypatch, stdin=None):
    if stdin is not None:
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin if isinstance(stdin, str) else json.dumps(stdin)))
    return ovsr.main(["--dir", d] + argv)


def conn_for(d):
    return inbox.connect(Path(d) / "inbox.db")


def test_ask_prints_id_and_stores(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert run(d, ["ask"], monkeypatch, ASK) == 0
    assert capsys.readouterr().out == "I-1\n"
    assert inbox.get_item(conn_for(d), 1)["summary"] == "Pick a merge order"


def test_ask_invalid_exit_2(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert run(d, ["ask"], monkeypatch, dict(ASK, body="no sections")) == 2
    assert "Background" in capsys.readouterr().err
    assert inbox.get_item(conn_for(d), 1) is None


def test_inbox_lists_and_shows(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    run(d, ["report"], monkeypatch, REPORT)
    run(d, ["ask"], monkeypatch, ASK)
    capsys.readouterr()
    assert run(d, ["inbox"], monkeypatch) == 0
    out = capsys.readouterr().out
    assert "I-1" in out and "which side moves" in out
    assert run(d, ["inbox", "I-1"], monkeypatch) == 0
    out = capsys.readouterr().out
    assert "Two PRs touch the same file." in out
    assert any("(recommended)" in l and l.lstrip().startswith("A") for l in out.splitlines())


CMD_ASK = {"type": "command", "summary": "Say hello", "body": "## Background\nA test command.",
           "commands": [{"cmd": "echo hello", "expect": "hello", "why_human": "test"}]}


def test_inbox_item_shows_run_and_option_details(tmp_path, monkeypatch, capsys):
    """`replies` hands each record over once; `inbox <id>` is where the human looks afterwards."""
    d = setup(tmp_path, monkeypatch)
    c = conn_for(d)
    inbox.create_item(c, CMD_ASK, "2026-01-01T00:00:00Z")
    tail = "".join(f"line {n}\n" for n in range(1, 21))
    inbox.add_reply(c, 1, "run", "2026-01-01T00:01:00Z",
                    run={"step": 1, "cmd": "echo hello", "exit_code": 0, "timed_out": False,
                         "tail": tail, "note": "looks fine"})
    inbox.create_item(c, ASK, "2026-01-01T00:00:00Z")
    inbox.add_reply(c, 2, "option", "2026-01-01T00:02:00Z", option="A", text="Land first PR first")
    capsys.readouterr()

    assert run(d, ["inbox", "I-1"], monkeypatch) == 0
    out = capsys.readouterr().out
    assert "step 1: echo hello" in out
    assert "exit 0" in out
    assert "note: looks fine" in out
    assert "line 20" in out and "line 1\n" not in out      # the last lines, not the whole tail

    assert run(d, ["inbox", "I-2"], monkeypatch) == 0
    out = capsys.readouterr().out
    assert "option  A: Land first PR first" in out


def test_inbox_item_shows_timed_out_run(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    c = conn_for(d)
    inbox.create_item(c, CMD_ASK, "2026-01-01T00:00:00Z")
    inbox.add_reply(c, 1, "run", "2026-01-01T00:01:00Z",
                    run={"step": 1, "cmd": "sleep 9999", "exit_code": -1, "timed_out": True,
                         "tail": "", "note": None})
    capsys.readouterr()
    assert run(d, ["inbox", "I-1"], monkeypatch) == 0
    out = capsys.readouterr().out
    assert "step 1: sleep 9999" in out and "timed out" in out
    assert "note:" not in out


def _two_replies(d):
    c = conn_for(d)
    inbox.create_item(c, ASK, "2026-01-01T00:00:00Z")
    r1 = inbox.add_reply(c, 1, "option", "2026-01-01T00:01:00Z", option="A")
    r2 = inbox.add_reply(c, 1, "text", "2026-01-01T00:02:00Z", text="actually B")
    inbox.set_sig(c, r1["id"], "sig1")
    inbox.set_sig(c, r2["id"], "sig2")


def test_replies_verified_and_unverified(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    _two_replies(d)
    monkeypatch.setattr(ovsr, "verify_remote", lambda reply, sig, port: sig == "sig1")
    assert run(d, ["replies"], monkeypatch) == 0
    out = json.loads(capsys.readouterr().out)
    assert [r["option"] for r in out["verified"]] == ["A"]
    assert out["verified"][0]["item"] == "I-1"
    assert [r["text"] for r in out["unverified"]] == ["actually B"]
    assert out["unverified"][0]["why"] == "not vouched for by the running server (restarted, forged, or already relayed once)"
    assert run(d, ["replies"], monkeypatch) == 0
    assert json.loads(capsys.readouterr().out) == {"verified": [], "unverified": []}


def test_replies_server_down(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    _two_replies(d)
    monkeypatch.setattr(ovsr, "verify_remote", lambda reply, sig, port: None)
    assert run(d, ["replies"], monkeypatch) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["verified"] == [] and {r["why"] for r in out["unverified"]} == {"server not running"}


def test_replies_take_session_from_signed_context(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    c = conn_for(d)
    inbox.create_item(c, ASK, "2026-01-01T00:00:00Z")
    ctx = {"type": "decision", "session": "planner", "pr": 6538, "summary": "Pick a merge order", "attention_id": None}
    inbox.add_reply(c, 1, "text", "2026-01-01T00:01:00Z", text="go", key=b"k" * 32, context=ctx)
    c.execute("UPDATE items SET session = 'worker-evil', pr = 1, summary = 'other' WHERE id = 1")
    c.commit()
    seen = []
    monkeypatch.setattr(ovsr, "verify_remote", lambda reply, sig, port: seen.append(reply) or True)
    assert run(d, ["replies"], monkeypatch) == 0
    got = json.loads(capsys.readouterr().out)["verified"][0]
    assert (got["session"], got["pr"], got["summary"], got["type"]) == ("planner", 6538, "Pick a merge order", "decision")
    assert seen[0]["context"] == ctx  # the context goes to the server for verification with the rest


def test_replies_with_a_non_object_context_are_unverified(tmp_path, monkeypatch, capsys):
    """A signed reply whose context isn't an object never falls back to the editable items row."""
    d = setup(tmp_path, monkeypatch)
    c = conn_for(d)
    inbox.create_item(c, ASK, "2026-01-01T00:00:00Z")
    ctx = {"type": "decision", "session": "planner", "pr": 6538, "summary": "Pick a merge order", "attention_id": None}
    r = inbox.add_reply(c, 1, "text", "2026-01-01T00:01:00Z", text="go", key=b"k" * 32, context=ctx)
    c.execute("UPDATE replies SET context = ? WHERE id = ?", (json.dumps(json.dumps(ctx)), r["id"]))
    c.execute("UPDATE items SET session = 'worker-evil', pr = 1 WHERE id = 1")
    c.commit()
    monkeypatch.setattr(ovsr, "verify_remote", lambda reply, sig, port: True)
    assert run(d, ["replies"], monkeypatch) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["verified"] == []
    assert out["unverified"][0]["session"] != "worker-evil"
    assert "context" in out["unverified"][0]["why"]


def test_replies_without_context_fall_back_to_item(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    _two_replies(d)
    monkeypatch.setattr(ovsr, "verify_remote", lambda reply, sig, port: True)
    run(d, ["replies"], monkeypatch)
    got = json.loads(capsys.readouterr().out)["verified"][0]
    assert (got["session"], got["pr"], got["type"]) == ("planner", 6538, "decision")


def test_close(tmp_path, monkeypatch):
    d = setup(tmp_path, monkeypatch)
    run(d, ["ask"], monkeypatch, ASK)
    assert run(d, ["close", "I-1", "done"], monkeypatch) == 0
    assert run(d, ["close", "I-1", "done"], monkeypatch) == 1


def test_finish_syncs_inbox_but_keeps_an_unanswered_ask(tmp_path, monkeypatch):
    d = setup(tmp_path, monkeypatch)
    run(d, ["report"], monkeypatch, REPORT)
    run(d, ["ask"], monkeypatch, dict(ASK, attention_id="worker-54:waiting-human:-"))
    assert S.load_state(Path(d) / "state.json")["attention"][0]["id"] == "worker-54:waiting-human:-"
    # the session goes back to work while its question is still open: the waiting row clears, the ask stays
    run(d, ["report"], monkeypatch, REPORT.replace("waiting-human: which side moves", "working"))
    assert S.load_state(Path(d) / "state.json")["attention"] == []
    assert inbox.get_item(conn_for(d), 1)["status"] == "open"


# ---------------------------------------------------------------- final-review fixes

def _quiet_tick(d, monkeypatch, capsys):
    monkeypatch.setattr(ovsr, "_live_roster", lambda: [])
    capsys.readouterr()
    rc = run(d, ["tick", "--no-gh"], monkeypatch)
    return rc, capsys.readouterr()


def test_broken_inbox_db_never_breaks_a_command(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    (Path(d) / "inbox.db").write_text("this is not a sqlite database, just text " * 200)
    assert run(d, ["report"], monkeypatch, REPORT) == 0
    assert "inbox sync failed:" in capsys.readouterr().err
    (Path(d) / "dashboard.html").unlink()
    rc, out = _quiet_tick(d, monkeypatch, capsys)
    assert rc == 0 and "inbox sync failed:" in out.err
    assert json.loads(out.out)["summary"]
    assert (Path(d) / "dashboard.html").exists()


def test_tick_counts_unread_replies(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    rc, out = _quiet_tick(d, monkeypatch, capsys)
    assert "unread" not in json.loads(out.out)["summary"][-1]
    _two_replies(d)
    rc, out = _quiet_tick(d, monkeypatch, capsys)
    assert "2 unread inbox replies" in json.loads(out.out)["summary"][-1]


def test_tick_records_last_tick_and_report_does_not(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    run(d, ["report"], monkeypatch, REPORT)
    assert "last_tick" not in S.load_state(Path(d) / "state.json")["overseer"]
    _quiet_tick(d, monkeypatch, capsys)
    assert S.load_state(Path(d) / "state.json")["overseer"]["last_tick"]


def test_replies_uses_port_the_server_wrote(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    p = ovsr.Paths(d)
    assert ovsr._inbox_port(p) == ovsr.CFG["inbox_port"]
    (Path(d) / "inbox.port").write_text("garbage\n")
    assert ovsr._inbox_port(p) == ovsr.CFG["inbox_port"]
    (Path(d) / "inbox.port").write_text("9123\n")
    assert ovsr._inbox_port(p) == 9123
    _two_replies(d)
    ports = []
    monkeypatch.setattr(ovsr, "verify_remote", lambda reply, sig, port: ports.append(port) or True)
    assert run(d, ["replies"], monkeypatch) == 0
    assert ports == [9123, 9123]


class _Resp:
    def __init__(self, raw):
        self.raw = raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.raw


def test_verify_remote_wants_a_dict_saying_valid_true(monkeypatch):
    for raw, want in ((b'{"valid": true}', True), (b'{"valid": "yes"}', False), (b'[1]', False),
                      (b'"valid"', False), (b"<html>not json", False), (b'{"valid": false}', False)):
        monkeypatch.setattr(ovsr.urllib.request, "urlopen", lambda req, timeout, raw=raw: _Resp(raw))
        assert ovsr.verify_remote({}, "s", 1) is want, raw

    def down(req, timeout):
        raise ovsr.urllib.error.URLError("refused")
    monkeypatch.setattr(ovsr.urllib.request, "urlopen", down)
    assert ovsr.verify_remote({}, "s", 1) is None


def test_ask_refuses_unknown_attention_id(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    assert run(d, ["ask"], monkeypatch, dict(ASK, attention_id="worker-54:waiting-human:-")) == 2
    assert "no such attention item: worker-54:waiting-human:-" in capsys.readouterr().err
    assert inbox.get_item(conn_for(d), 1) is None
    run(d, ["report"], monkeypatch, REPORT)
    assert run(d, ["ask"], monkeypatch, dict(ASK, attention_id="worker-54:waiting-human:-")) == 0


def test_close_done_clears_its_attention_item(tmp_path, monkeypatch, capsys):
    import auth
    import config
    import server
    d = setup(tmp_path, monkeypatch)
    aid = "worker-54:waiting-human:-"
    run(d, ["report"], monkeypatch, REPORT)
    run(d, ["ask"], monkeypatch, dict(ASK, attention_id=aid))
    assert run(d, ["close", "I-1", "done"], monkeypatch) == 0
    assert aid not in {i["id"] for i in S.load_state(Path(d) / "state.json")["attention"]}
    capsys.readouterr()
    run(d, ["inbox"], monkeypatch)
    assert "A:" + aid not in capsys.readouterr().out
    auth.write_auth(Path(d) / "inbox-auth.json", auth.hash_password("pw"))
    app = server.App(d, dict(config.CFG))
    try:
        assert app.items() == []
    finally:
        app.close()


def test_close_overtaken_leaves_attention_alone(tmp_path, monkeypatch):
    d = setup(tmp_path, monkeypatch)
    aid = "worker-54:waiting-human:-"
    run(d, ["report"], monkeypatch, REPORT)
    run(d, ["ask"], monkeypatch, dict(ASK, attention_id=aid))
    assert run(d, ["close", "I-1", "overtaken"], monkeypatch) == 0
    assert aid in {i["id"] for i in S.load_state(Path(d) / "state.json")["attention"]}


def test_closing_one_of_two_asks_on_a_shared_attention_id_keeps_the_other_open(tmp_path, monkeypatch):
    d = setup(tmp_path, monkeypatch)
    aid = "worker-54:waiting-human:-"
    run(d, ["report"], monkeypatch, REPORT)
    run(d, ["ask"], monkeypatch, dict(ASK, attention_id=aid))
    run(d, ["ask"], monkeypatch, dict(ASK, attention_id=aid, summary="a second question from the same session"))
    assert run(d, ["close", "I-1", "done"], monkeypatch) == 0
    assert aid in {i["id"] for i in S.load_state(Path(d) / "state.json")["attention"]}
    run(d, ["report"], monkeypatch, REPORT)     # any later write syncs the inbox
    assert inbox.get_item(conn_for(d), 2)["status"] != "closed"
    assert run(d, ["close", "I-2", "done"], monkeypatch) == 0
    assert aid not in {i["id"] for i in S.load_state(Path(d) / "state.json")["attention"]}


def test_closing_a_done_lgtm_keeps_a_late_report_from_raising_it_again(tmp_path, monkeypatch):
    d = setup(tmp_path, monkeypatch)
    ask_report = "OVERSEER REPORT worker-54\nprs: none\nstatus: waiting-human: lgtm wanted on #9653\n"
    aid = "worker-54:lgtm-wanted:9653"
    run(d, ["report"], monkeypatch, ask_report)
    run(d, ["ask"], monkeypatch, {"type": "lgtm", "session": "worker-54", "pr": 9653, "attention_id": aid,
                                  "summary": "lgtm #9653 (someone): a change", "body": "## Background\nclean\n"})
    assert run(d, ["close", "I-1", "done"], monkeypatch) == 0
    run(d, ["report"], monkeypatch, ask_report)        # sent before the session saw the approval
    assert aid not in {i["id"] for i in S.load_state(Path(d) / "state.json")["attention"]}


def test_close_validates_reason_and_says_why(tmp_path, monkeypatch, capsys):
    d = setup(tmp_path, monkeypatch)
    run(d, ["ask"], monkeypatch, ASK)
    capsys.readouterr()
    assert run(d, ["close", "I-1", "finished"], monkeypatch) == 2
    assert "done, overtaken, expired, superseded" in capsys.readouterr().err
    assert inbox.get_item(conn_for(d), 1)["status"] == "open"
    assert run(d, ["close", "I-9", "done"], monkeypatch) == 1
    assert "no such item: I-9" in capsys.readouterr().err
    assert run(d, ["close", "I-1", "done"], monkeypatch) == 0
    assert run(d, ["close", "I-1", "done"], monkeypatch) == 1
    assert "already closed: I-1 (done)" in capsys.readouterr().err


def test_close_drops_waits_that_name_only_closed_items(tmp_path, monkeypatch):
    """A waiting row naming I-1 would surface as a bare notice once I-1 closes."""
    d = setup(tmp_path, monkeypatch)
    run(d, ["ask"], monkeypatch, ASK)                                     # I-1
    run(d, ["ask"], monkeypatch, dict(ASK, summary="another question"))  # I-2
    for who, what in (("a", "I-1 (rec B)"), ("b", "I-1 and I-2"), ("c", "a real question")):
        assert run(d, ["attention", who, "waiting-human", "-", what], monkeypatch) == 0
    p = Path(d) / "state.json"
    st = S.load_state(p)
    for i in st["attention"]:
        i["manual"] = False                     # as a report would raise them
    S.save_state(st, p)
    assert run(d, ["close", "I-1", "done"], monkeypatch) == 0
    left = {i["session"] for i in S.load_state(p)["attention"]}
    assert left == {"b", "c"}                   # b still names the open I-2; c names no item
