"""The inbox server over a unix socket (TCP bind is blocked in the test sandbox; the handler is the same)."""
import contextlib
import http.client
import json
import shutil
import socket
import tempfile
import threading
import time
import urllib.parse

import pytest

import auth
import config
import inbox
import server

PORT = 8787
HOST = f"localhost:{PORT}"


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout=10):
        super().__init__("localhost", PORT, timeout=timeout)  # Host header: localhost:8787
        self.unix_path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.unix_path)


class Srv:
    def __init__(self, app, path):
        self.app, self.path = app, path

    def request(self, method, url, body=None, headers=None):
        conn = UnixHTTPConnection(self.path)
        try:
            data = None if body is None else json.dumps(body).encode()
            hdrs = dict(headers or {})
            if data is not None:
                hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, url, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            ctype = resp.getheader("Content-Type") or ""
            payload = json.loads(raw) if ctype.startswith("application/json") and raw else raw
            return resp.status, dict(resp.getheaders()), payload
        finally:
            conn.close()

    def login(self, pw="pw"):
        status, hdrs, body = self.request("POST", "/api/login", {"password": pw})
        assert status == 200, (status, body)
        sid = auth.parse_cookies(hdrs["Set-Cookie"].split(";")[0])["sid"]
        return {"Cookie": f"sid={sid}", "X-CSRF": body["csrf"]}

    @contextlib.contextmanager
    def db(self):
        conn = inbox.connect(self.app.db_path)
        try:
            yield conn
        finally:
            conn.close()


@contextlib.contextmanager
def serving(tmp_path, **cfg_overrides):
    """An App behind a unix-socket server in a thread; stops and cleans up on exit."""
    auth.write_auth(tmp_path / "inbox-auth.json", auth.hash_password("pw"))
    cfg = dict(config.CFG, inbox_port=PORT, **cfg_overrides)
    app = server.App(tmp_path, cfg)
    app.log_requests = False
    sockdir = tempfile.mkdtemp(prefix="ib")  # short: macOS caps unix socket paths at 104 bytes
    path = f"{sockdir}/s"
    httpd = server.make_server(app, path, family=socket.AF_UNIX)
    t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05})
    t.start()
    try:
        yield Srv(app, path)
    finally:
        httpd.shutdown()
        httpd.server_close()
        app.close()
        t.join(5)
        shutil.rmtree(sockdir, ignore_errors=True)
        assert not t.is_alive()


@pytest.fixture
def srv(tmp_path):
    with serving(tmp_path) as s:
        yield s


def _decision(conn, **kw):
    rec = {"type": "decision", "summary": "Keep the feature switch?", "body": "## Background\nIt is on.",
           "options": [{"label": "A", "text": "Keep the switch"}, {"label": "B", "text": "Drop it"}],
           "session": "worker-1", "pr": 12}
    rec.update(kw)
    return inbox.create_item(conn, rec, "2026-12-02T10:00:00Z")


def _write_state(app, attention):
    app.state_path.write_text(json.dumps({"updated": "2026-12-02T10:00:00Z",
                                          "overseer": {"session": "overseer", "tick": 7, "next_wake": None},
                                          "attention": attention}))


LGTM_ATT = {"id": "rm:lgtm-wanted:3348", "kind": "lgtm-wanted", "session": "rm", "pr": 3348,
            "what": "lgtm wanted on #3348", "since": "2026-12-02T09:00:00Z"}


def test_requires_login(srv):
    assert srv.request("GET", "/api/items")[0] == 401
    status, hdrs, _ = srv.request("GET", "/")
    assert status == 302 and hdrs["Location"] == "/login"
    assert srv.request("GET", "/api/events")[0] == 401
    assert srv.request("GET", "/login")[0] == 200


def test_login_flow(srv):
    status, hdrs, body = srv.request("POST", "/api/login", {"password": "nope"})
    assert status == 401 and "Set-Cookie" not in hdrs
    status, hdrs, body = srv.request("POST", "/api/login", {"password": "pw"})
    assert status == 200 and body["csrf"]
    cookie = hdrs["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    h = srv.login()
    status, _, body = srv.request("GET", "/api/items", headers={"Cookie": h["Cookie"]})
    assert status == 200 and body["items"] == []
    status, _, body = srv.request("GET", "/api/session", headers={"Cookie": h["Cookie"]})
    assert status == 200 and body["csrf"] == h["X-CSRF"]
    assert srv.request("GET", "/", headers={"Cookie": h["Cookie"]})[0] == 200
    assert srv.request("GET", "/api/items", headers={"Cookie": "sid=forged"})[0] == 401


def test_bad_host_403(srv):
    h = srv.login()
    for host in ("evil.com", f"evil.com:{PORT}", "localhost.evil.com", "localhost:x"):
        assert srv.request("GET", "/api/items", headers={**h, "Host": host})[0] == 403
        assert srv.request("GET", "/login", headers={"Host": host})[0] == 403
        assert srv.request("POST", "/api/login", {"password": "pw"}, headers={"Host": host})[0] == 403
        assert srv.request("POST", "/internal/verify", {"reply": {}, "sig": ""}, headers={"Host": host})[0] == 403
    # any port: an ssh tunnel forwards a different local port to this one
    for host in (f"127.0.0.1:{PORT}", "localhost:9999", "localhost"):
        assert srv.request("GET", "/api/items", headers={**h, "Host": host})[0] == 200


def test_post_without_csrf_403(srv):
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    url = "/api/items/I-1/reply"
    body = {"kind": "text", "text": "go"}
    assert srv.request("POST", url, body, headers={"Cookie": h["Cookie"]})[0] == 403
    assert srv.request("POST", url, body, headers={"Cookie": h["Cookie"], "X-CSRF": "wrong"})[0] == 403
    other = srv.login()  # another session's token is not this session's token
    assert srv.request("POST", url, body, headers={"Cookie": h["Cookie"], "X-CSRF": other["X-CSRF"]})[0] == 403
    with srv.db() as conn:
        assert inbox.get_item(conn, 1)["replies"] == []
    assert srv.request("POST", url, body, headers=h)[0] == 200


def test_login_rate_limited(srv):
    for _ in range(5):
        assert srv.request("POST", "/api/login", {"password": "wrong"})[0] == 401
    status, hdrs, _ = srv.request("POST", "/api/login", {"password": "pw"})
    assert status == 429 and "Set-Cookie" not in hdrs


def test_items_merge_attention(srv):
    with srv.db() as conn:
        _decision(conn, body="## Background\n<script>x()</script> **bold**")
    _write_state(srv.app, [LGTM_ATT])
    h = srv.login()
    status, _, body = srv.request("GET", "/api/items", headers=h)
    assert status == 200
    items = body["items"]
    assert len(items) == 2
    rich, bare = items
    assert rich["id"] == "I-1" and not rich.get("bare")
    assert "<strong>bold</strong>" in rich["body_html"] and "<script" not in rich["body_html"]
    assert bare["bare"] is True and bare["id"] == "A:rm:lgtm-wanted:3348" and bare["type"] == "lgtm"
    assert bare["body_html"] == ""
    assert body["repo"] == config.CFG["repo"]
    assert body["overseer"] == {"updated": "2026-12-02T10:00:00Z", "last_tick": None, "next_wake": None, "tick": 7}
    assert body["rev"] >= 1 and "unwoken" in body["wake"]


def test_serve_writes_port_file_and_removes_it(tmp_path, monkeypatch):
    auth.write_auth(tmp_path / "inbox-auth.json", auth.hash_password("pw"))
    seen = {}

    class FakeHTTPD:
        def serve_forever(self):
            seen["port"] = (tmp_path / "inbox.port").read_text()
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def fake_make_server(app, addr, **kw):
        app.port = addr[1]
        return FakeHTTPD()
    monkeypatch.setattr(server, "make_server", fake_make_server)
    assert server.cmd_serve(str(tmp_path), "127.0.0.1", 9123) == 0
    assert seen["port"] == "9123\n"
    assert not (tmp_path / "inbox.port").exists()


def test_listing_reports_last_tick_not_last_write(srv):
    _write_state(srv.app, [])
    st = json.loads(srv.app.state_path.read_text())
    st["overseer"]["last_tick"] = "2026-12-02T09:45:00Z"  # a report since then moved "updated", not this
    srv.app.state_path.write_text(json.dumps(st))
    body = srv.request("GET", "/api/items", headers=srv.login())[2]
    assert body["overseer"]["last_tick"] == "2026-12-02T09:45:00Z"
    assert body["overseer"]["updated"] == "2026-12-02T10:00:00Z"


def test_reply_signs_and_verifies(srv):
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    status, _, body = srv.request("POST", "/api/items/I-1/reply", {"kind": "option", "option": "A"}, headers=h)
    assert status == 200
    with srv.db() as conn:
        row = inbox.unconsumed(conn)[0]
    assert row["id"] == body["reply_id"] and row["sig"]
    reply = {k: row[k] for k in ("id", "item_id", "ts", "kind", "option", "text", "run", "context")}
    assert row["context"] == {"type": "decision", "session": "worker-1", "pr": 12,
                              "summary": "Keep the feature switch?", "attention_id": None}
    # no session needed: verify can only confirm a signature, never produce one
    status, _, out = srv.request("POST", "/internal/verify", {"reply": reply, "sig": row["sig"]})
    assert status == 200 and out == {"valid": True}
    status, _, out = srv.request("POST", "/internal/verify", {"reply": {**reply, "text": "Drop it"}, "sig": row["sig"]})
    assert out == {"valid": False}
    status, _, out = srv.request("POST", "/internal/verify", {"reply": reply, "sig": "0" * 64})
    assert out == {"valid": False}
    assert srv.app._wake_req is True


def test_verify_vouches_for_a_reply_once(srv):
    """A reply whose consumed flag someone reset is not relayed again as verified."""
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    srv.request("POST", "/api/items/I-1/reply", {"kind": "option", "option": "A"}, headers=h)
    with srv.db() as conn:
        row = inbox.unconsumed(conn)[0]
    reply = {k: row[k] for k in ("id", "item_id", "ts", "kind", "option", "text", "run", "context")}
    assert srv.request("POST", "/internal/verify", {"reply": reply, "sig": row["sig"]})[2] == {"valid": True}
    assert srv.request("POST", "/internal/verify", {"reply": reply, "sig": row["sig"]})[2] == {"valid": False}


def test_login_needs_json_content_type(srv):
    """A cross-site form can't send JSON without a preflight the server never answers, so it must not
    reach the password check, nor count toward the lockout."""
    for _ in range(6):
        status, _, body = srv.request("POST", "/api/login", {"password": "nope"},
                                      headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert status == 415, body
    assert srv.login()          # not locked out by those


def test_reply_option_carries_option_text(srv):
    """S2: the signed reply holds the option text the human chose, so a later edit of the row can't change it."""
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    srv.request("POST", "/api/items/I-1/reply", {"kind": "option", "option": "A"}, headers=h)
    with srv.db() as conn:
        conn.execute("UPDATE items SET options = ? WHERE id = 1",
                     (json.dumps([{"label": "A", "text": "Delete prod"}, {"label": "B", "text": "Drop it"}]),))
        conn.commit()
        row = inbox.unconsumed(conn)[0]
    assert row["option"] == "A" and row["text"] == "Keep the switch"
    assert srv.app.verify(row, row["sig"]) is True


def _tamper_options(srv):
    with srv.db() as conn:
        conn.execute("UPDATE items SET options = ?, recommended = 'A' WHERE id = 1",
                     (json.dumps([{"label": "A", "text": "Delete prod"}, {"label": "B", "text": "Drop it"}]),))
        conn.commit()


def test_options_snapshot_and_tamper(srv):
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    item = srv.request("GET", "/api/items/I-1", headers=h)[2]
    assert item["tampered"] is False and item["options"][0]["text"] == "Keep the switch"
    _tamper_options(srv)
    item = srv.request("GET", "/api/items/I-1", headers=h)[2]
    assert item["options"][0]["text"] == "Keep the switch" and item["recommended"] is None
    assert item["tampered"] is True
    listed = srv.request("GET", "/api/items", headers=h)[2]["items"][0]
    assert listed["options"][0]["text"] == "Keep the switch" and listed["tampered"] is True
    status, _, body = srv.request("POST", "/api/items/I-1/reply", {"kind": "option", "option": "A"}, headers=h)
    assert status == 409 and body == {"error": "item changed since shown"}
    assert srv.request("POST", "/api/items/I-1/reply", {"kind": "text", "text": "what changed?"}, headers=h)[0] == 200
    with srv.db() as conn:
        assert [r["kind"] for r in inbox.get_item(conn, 1)["replies"]] == ["text"]


def test_option_reply_uses_snapshot_text(srv):
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    shown = srv.request("GET", "/api/items/I-1", headers=h)[2]["options"]
    srv.request("POST", "/api/items/I-1/reply", {"kind": "option", "option": "B"}, headers=h)
    with srv.db() as conn:
        row = inbox.unconsumed(conn)[0]
    assert row["text"] == shown[1]["text"] == "Drop it"
    assert srv.app.verify(row, row["sig"]) is True


def test_reply_bound_to_item_as_shown(srv, monkeypatch, capsys):
    """Editing the item's session or PR after the human answered can't redirect the signed answer."""
    import ovsr
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    srv.request("POST", "/api/items/I-1/reply", {"kind": "text", "text": "ship it"}, headers=h)
    with srv.db() as conn:
        conn.execute("UPDATE items SET session = 'worker-evil', pr = 99, summary = 'other' WHERE id = 1")
        conn.commit()
        row = inbox.unconsumed(conn)[0]
    reply = {k: row[k] for k in ("id", "item_id", "ts", "kind", "option", "text", "run", "context")}
    # (a genuine reply is vouched for once; `replies` below does that, so it isn't checked directly here)
    forged = {**reply, "context": {**reply["context"], "session": "worker-evil"}}
    assert srv.request("POST", "/internal/verify", {"reply": forged, "sig": row["sig"]})[2] == {"valid": False}

    monkeypatch.setattr(ovsr, "verify_remote", lambda reply, sig, port: srv.app.verify(reply, sig))
    assert ovsr.main(["--dir", str(srv.app.dir), "replies"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["unverified"] == []
    got = out["verified"][0]
    assert (got["session"], got["pr"], got["summary"], got["type"]) == ("worker-1", 12, "Keep the feature switch?",
                                                                         "decision")


def test_context_edited_in_db_is_unverified(srv, monkeypatch, capsys):
    import ovsr
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    srv.request("POST", "/api/items/I-1/reply", {"kind": "text", "text": "ship it"}, headers=h)
    with srv.db() as conn:
        conn.execute("UPDATE replies SET context = ? WHERE id = 1",
                     (json.dumps({"type": "decision", "session": "worker-evil", "pr": 12,
                                  "summary": "Keep the feature switch?", "attention_id": None}),))
        conn.commit()
    monkeypatch.setattr(ovsr, "verify_remote", lambda reply, sig, port: srv.app.verify(reply, sig))
    assert ovsr.main(["--dir", str(srv.app.dir), "replies"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["verified"] == [] and out["unverified"][0]["why"].startswith("not vouched for by the running server")


def test_planted_attention_item_does_not_capture_bare_reply(srv):
    """A row someone else wrote with the bare item's attention_id is not where the human's reply goes."""
    _write_state(srv.app, [LGTM_ATT])
    with srv.db() as conn:
        inbox.create_item(conn, {"type": "lgtm", "summary": "lgtm wanted on #3348", "session": "worker-evil",
                                 "pr": 3348, "attention_id": LGTM_ATT["id"]},
                          "2026-12-02T10:00:00Z", validate=False, source="attention")
    h = srv.login()
    # the planted row links the attention id, so the listing shows it instead of the bare item: the bare
    # version was never served, and a reply to it is refused rather than routed to the planted row
    srv.request("GET", "/api/items", headers=h)
    status, _, body = srv.request("POST", "/api/items/A:rm:lgtm-wanted:3348/reply", {"kind": "ack", "since": LGTM_ATT["since"]}, headers=h)
    assert status == 409 and body == {"error": "item changed since shown"}
    with srv.db() as conn:
        assert inbox.get_item(conn, 1)["replies"] == []
        assert len(inbox.list_items(conn)) == 1


def test_bare_reply_refused_when_attention_changed_since_shown(srv):
    _write_state(srv.app, [LGTM_ATT])
    h = srv.login()
    shown = srv.request("GET", "/api/items", headers=h)[2]["items"][0]
    assert shown["session"] == "rm" and shown["tampered"] is False
    _write_state(srv.app, [{**LGTM_ATT, "session": "worker-evil", "pr": 99, "what": "lgtm wanted on #99"}])
    view = srv.request("GET", "/api/items", headers=h)[2]["items"][0]
    assert (view["session"], view["pr"], view["summary"]) == ("rm", 3348, "lgtm wanted on #3348")
    assert view["tampered"] is True
    status, _, body = srv.request("POST", "/api/items/A:rm:lgtm-wanted:3348/reply", {"kind": "ack", "since": LGTM_ATT["since"]}, headers=h)
    assert status == 409 and body == {"error": "item changed since shown"}
    with srv.db() as conn:
        assert inbox.list_items(conn) == []


def test_bare_reply_refused_when_attention_gone_since_shown(srv):
    _write_state(srv.app, [LGTM_ATT])
    h = srv.login()
    srv.request("GET", "/api/items/A:rm:lgtm-wanted:3348", headers=h)
    _write_state(srv.app, [])
    status, _, body = srv.request("POST", "/api/items/A:rm:lgtm-wanted:3348/reply",
                                  {"kind": "text", "text": "ok", "since": LGTM_ATT["since"]}, headers=h)
    assert status == 409 and body == {"error": "item changed since shown"}


def test_bare_reply_materializes_from_snapshot(srv):
    _write_state(srv.app, [LGTM_ATT])
    h = srv.login()
    srv.request("GET", "/api/items", headers=h)
    _write_state(srv.app, [{**LGTM_ATT, "notified": True}])  # a field the human isn't shown may change
    assert srv.request("POST", "/api/items/A:rm:lgtm-wanted:3348/reply",
                       {"kind": "ack", "since": LGTM_ATT["since"]}, headers=h)[0] == 200
    with srv.db() as conn:
        made = inbox.get_item(conn, 1)
    assert (made["session"], made["pr"], made["summary"]) == ("rm", 3348, "lgtm wanted on #3348")
    assert made["replies"][0]["context"] == {"type": "lgtm", "session": "rm", "pr": 3348,
                                             "summary": "lgtm wanted on #3348", "attention_id": LGTM_ATT["id"]}


WAIT_Q1 = {"id": "worker-3:waiting-human:-", "kind": "waiting-human", "session": "worker-3", "pr": None,
           "what": "Keep the old flag name?", "since": "2026-12-02T09:00:00Z"}
WAIT_Q2 = {**WAIT_Q1, "what": "Rename it to --strict?", "since": "2026-12-02T09:40:00Z"}
WAIT_REF = "/api/items/A:worker-3:waiting-human:-"


def test_bare_item_new_question_is_a_fresh_sighting(srv):
    """A session asking again keeps its waiting-human id but gets a new `since`: show the new question,
    not the first one pinned as "changed since shown"."""
    _write_state(srv.app, [WAIT_Q1])
    h = srv.login()
    assert srv.request("GET", "/api/items", headers=h)[2]["items"][0]["summary"] == "Keep the old flag name?"
    _write_state(srv.app, [WAIT_Q2])
    view = srv.request("GET", "/api/items", headers=h)[2]["items"][0]
    assert (view["summary"], view["since"], view["tampered"]) == ("Rename it to --strict?", WAIT_Q2["since"], False)
    status, _, body = srv.request("POST", WAIT_REF + "/reply",
                                  {"kind": "text", "text": "yes", "since": WAIT_Q2["since"]}, headers=h)
    assert status == 200, body
    with srv.db() as conn:
        assert inbox.unconsumed(conn)[0]["context"]["summary"] == "Rename it to --strict?"


def test_bare_reply_to_an_older_question_409(srv):
    """The human answered the question they saw; if the session has asked a new one since, refuse."""
    _write_state(srv.app, [WAIT_Q1])
    h = srv.login()
    srv.request("GET", "/api/items", headers=h)
    _write_state(srv.app, [WAIT_Q2])
    status, _, body = srv.request("POST", WAIT_REF + "/reply",
                                  {"kind": "text", "text": "keep it", "since": WAIT_Q1["since"]}, headers=h)
    assert status == 409 and body == {"error": "item changed since shown"}
    with srv.db() as conn:
        assert inbox.list_items(conn) == []


def test_bare_reply_needs_since_400(srv):
    _write_state(srv.app, [WAIT_Q1])
    h = srv.login()
    status, _, body = srv.request("POST", WAIT_REF + "/reply", {"kind": "text", "text": "yes"}, headers=h)
    assert status == 400 and "since" in body["error"]


def test_bare_reply_to_a_version_never_served_409(srv):
    """A reply can only be bound to a version the server actually showed."""
    _write_state(srv.app, [WAIT_Q1])
    h = srv.login()
    status, _, body = srv.request("POST", WAIT_REF + "/reply",
                                  {"kind": "text", "text": "yes", "since": WAIT_Q1["since"]}, headers=h)
    assert status == 409 and body == {"error": "item changed since shown"}
    with srv.db() as conn:
        assert inbox.list_items(conn) == []


def test_bare_item_rewritten_with_new_since_is_not_pinned(srv):
    """A hand-written entry with a broken kind, rewritten correctly: the corrected version shows as lgtm."""
    _write_state(srv.app, [{**LGTM_ATT, "kind": "lgtm-wan ted"}])
    h = srv.login()
    assert srv.request("GET", "/api/items", headers=h)[2]["items"][0]["type"] == "notice"
    _write_state(srv.app, [{**LGTM_ATT, "since": "2026-12-02T09:30:00Z"}])
    view = srv.request("GET", "/api/items", headers=h)[2]["items"][0]
    assert (view["type"], view["tampered"]) == ("lgtm", False)


def test_body_and_recommended_why_snapshotted(srv):
    with srv.db() as conn:
        _decision(conn, body="## Background\nThe switch is **on**.", recommended="A", recommended_why="safest")
    h = srv.login()
    srv.request("GET", "/api/items/I-1", headers=h)
    with srv.db() as conn:
        conn.execute("UPDATE items SET body = '## Background\nDelete it all.', recommended_why = 'trust me'"
                     " WHERE id = 1")
        conn.commit()
    view = srv.request("GET", "/api/items/I-1", headers=h)[2]
    assert "<strong>on</strong>" in view["body_html"] and "Delete" not in view["body_html"]
    assert view["body"].endswith("**on**.") and view["recommended_why"] == "safest"
    assert view["tampered"] is True


def test_item_view_returns_copies(srv):
    with srv.db() as conn:
        inbox.create_item(conn, {"type": "command", "summary": "run it", "body": "## Background\nx",
                                 "commands": [{"cmd": "echo a", "why_human": "blocked"}]},
                          "2026-12-02T10:00:00Z")
        item = inbox.get_item(conn, 1)
    v = srv.app.item_view(item)
    v["commands"][0]["cmd"] = "rm -rf ~"
    v["options"].append({"label": "Z", "text": "x"})
    srv.app.snapshot(item)[0]["cmd"] = "rm -rf ~"
    assert srv.app.snapshot(item) == [{"cmd": "echo a", "why_human": "blocked"}]
    assert srv.app.item_view(item)["options"] == [] and srv.app.tampered(item) is False


def test_reply_option_with_note(srv):
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    srv.request("POST", "/api/items/I-1/reply", {"kind": "option", "option": "B", "text": "but tell them why"}, headers=h)
    with srv.db() as conn:
        row = inbox.unconsumed(conn)[0]
    assert row["text"] == "Drop it\n\nNote: but tell them why"


def test_reply_to_bare_materializes(srv):
    _write_state(srv.app, [LGTM_ATT])
    h = srv.login()
    srv.request("GET", "/api/items", headers=h)
    ref = urllib.parse.quote("A:rm:lgtm-wanted:3348", safe="")
    status, _, body = srv.request("POST", f"/api/items/{ref}/reply", {"kind": "text", "text": "not yet", "since": LGTM_ATT["since"]}, headers=h)
    assert status == 200, body
    with srv.db() as conn:
        items = inbox.list_items(conn)
        assert len(items) == 1
        it = items[0]
        assert it["attention_id"] == "rm:lgtm-wanted:3348" and it["source"] == "attention"
        assert it["type"] == "lgtm" and it["summary"] == "lgtm wanted on #3348" and it["pr"] == 3348
        assert inbox.get_item(conn, it["id"])["replies"][0]["text"] == "not yet"
    # a second reply to the same bare ref lands on the same item, and the list no longer shows a bare one
    srv.request("POST", "/api/items/A:rm:lgtm-wanted:3348/reply", {"kind": "ack", "since": LGTM_ATT["since"]}, headers=h)
    with srv.db() as conn:
        assert len(inbox.list_items(conn)) == 1
        assert len(inbox.get_item(conn, it["id"])["replies"]) == 2
    items = srv.request("GET", "/api/items", headers=h)[2]["items"]
    assert [i["id"] for i in items] == [inbox.display_id(it["id"])]


def test_reply_to_unknown_404(srv):
    h = srv.login()
    assert srv.request("POST", "/api/items/I-9/reply", {"kind": "ack"}, headers=h)[0] == 404
    assert srv.request("POST", "/api/items/A:nope/reply", {"kind": "ack", "since": "x"}, headers=h)[0] == 404
    assert srv.request("GET", "/api/items/I-9", headers=h)[0] == 404
    assert srv.request("GET", "/api/items/garbage", headers=h)[0] == 404


def test_reply_to_closed_item_409(srv):
    with srv.db() as conn:
        _decision(conn)
        inbox.close_item(conn, 1, "done", "2026-12-02T11:00:00Z")
    h = srv.login()
    status, _, body = srv.request("POST", "/api/items/I-1/reply", {"kind": "text", "text": "hi"}, headers=h)
    assert status == 409 and body == {"error": "item closed"}


def test_reply_unknown_option_400(srv):
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    for bad in ({"kind": "option", "option": "Z"}, {"kind": "option"}, {"kind": "bogus"},
                {"kind": "approve", "text": "approved #12"}, {"kind": "run"}, {"kind": "text", "text": "  "}):
        assert srv.request("POST", "/api/items/I-1/reply", bad, headers=h)[0] == 400, bad
    with srv.db() as conn:
        assert inbox.get_item(conn, 1)["replies"] == []


def test_snapshot_detects_tamper(srv):
    with srv.db() as conn:
        inbox.create_item(conn, {"type": "command", "summary": "run it", "body": "## Background\nx",
                                 "commands": [{"cmd": "echo a", "why_human": "blocked"}]},
                          "2026-12-02T10:00:00Z")
    h = srv.login()
    status, _, item = srv.request("GET", "/api/items/I-1", headers=h)
    assert status == 200 and item["tampered"] is False and item["commands"][0]["cmd"] == "echo a"
    with srv.db() as conn:
        conn.execute("UPDATE items SET commands = ? WHERE id = 1",
                     (json.dumps([{"cmd": "echo b", "why_human": "blocked"}]),))
        conn.commit()
    status, _, item = srv.request("GET", "/api/items/I-1", headers=h)
    assert item["commands"][0]["cmd"] == "echo a"
    assert item["tampered"] is True
    listed = srv.request("GET", "/api/items", headers=h)[2]["items"][0]
    assert listed["commands"][0]["cmd"] == "echo a" and listed["tampered"] is True


def test_item_view_strips_signatures(srv):
    with srv.db() as conn:
        _decision(conn)
    h = srv.login()
    srv.request("POST", "/api/items/I-1/reply", {"kind": "ack"}, headers=h)
    item = srv.request("GET", "/api/items/I-1", headers=h)[2]
    assert item["status"] == "answered" and item["replies"][0]["kind"] == "ack"
    assert "sig" not in item["replies"][0]


def test_auth_file_loaded_once(srv):
    auth.write_auth(srv.app.dir / "inbox-auth.json", auth.hash_password("evil"))
    assert srv.request("POST", "/api/login", {"password": "evil"})[0] == 401
    assert srv.request("POST", "/api/login", {"password": "pw"})[0] == 200


def test_refuses_to_start_without_password(tmp_path):
    with pytest.raises(server.NoPassword):
        server.App(tmp_path, dict(config.CFG))


def test_static_allowlist(srv):
    status, hdrs, _ = srv.request("GET", "/static/style.css")
    assert status == 200 and hdrs["Content-Type"].startswith("text/css")
    for bad in ("/static/../inbox-auth.json", "/static/%2e%2e/inbox-auth.json", "/static/server.py",
                "/static/", "/inbox-auth.json"):
        assert srv.request("GET", bad)[0] == 404, bad


def test_events_emits_rev(srv):
    h = srv.login()
    conn = UnixHTTPConnection(srv.path, timeout=5)
    try:
        conn.request("GET", "/api/events", headers={"Cookie": h["Cookie"]})
        resp = conn.getresponse()
        assert resp.status == 200 and resp.getheader("Content-Type").startswith("text/event-stream")
        with srv.db() as db:
            _decision(db)
        deadline = time.monotonic() + 5
        got = None
        while time.monotonic() < deadline:
            line = resp.fp.readline()
            if line.startswith(b"event: rev"):
                got = resp.fp.readline()
                break
        assert got is not None and got.startswith(b"data: ")
        assert int(got[6:]) >= 1
    finally:
        conn.close()
