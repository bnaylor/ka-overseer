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
    assert out["unverified"][0]["why"] == "bad signature"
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


def test_finish_syncs_inbox(tmp_path, monkeypatch):
    d = setup(tmp_path, monkeypatch)
    run(d, ["report"], monkeypatch, REPORT)
    run(d, ["ask"], monkeypatch, dict(ASK, attention_id="worker-54:waiting-human:-"))
    assert S.load_state(Path(d) / "state.json")["attention"][0]["id"] == "worker-54:waiting-human:-"
    run(d, ["report"], monkeypatch, REPORT.replace("waiting-human: which side moves", "working"))
    item = inbox.get_item(conn_for(d), 1)
    assert item["status"] == "closed" and item["closed_reason"] == "overtaken"
