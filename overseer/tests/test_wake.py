import hashlib
import json
import os
import socket
import tempfile
import threading
from pathlib import Path

import wake


def _write_entry(d, pid, **kw):
    entry = {"pid": pid, "peerProtocol": 1, "name": "overseer", "statusUpdatedAt": 1, **kw}
    (Path(d) / f"{pid}.json").write_text(json.dumps(entry))


def test_frames_match_c2c_layout():
    raw = wake.frames("t", "hello", "m1")
    lines = raw.decode().split("\n")
    assert lines[2] == ""
    assert lines[0] == '{"type":"auth","token":"t"}'
    msg = json.loads(lines[1])
    assert msg["type"] == "user" and msg["priority"] == "next" and msg["msgV"] == 1
    assert msg["message"]["content"].startswith(
        '<cross-session-message from="uds:/dev/null" from-name="overseer-inbox" '
        'from-mode="prompting">\n')


def test_find_session_picks_live_named(tmp_path):
    _write_entry(tmp_path, 111)
    _write_entry(tmp_path, 222, statusUpdatedAt=5)
    _write_entry(tmp_path, 333, name="other")
    found = wake.find_session(str(tmp_path), "overseer", is_alive=lambda pid: pid != 111)
    assert found["pid"] == 222


def test_inject_no_session(tmp_path):
    assert wake.inject(str(tmp_path), "overseer", "x") == (False, "no session")


def test_inject_writes_socket(tmp_path):
    sdir = Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR")))
    sock_path = str(sdir / "s.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(1)
    got = []

    def serve():
        conn, _ = srv.accept()
        buf = b""
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
        got.append(buf)
        conn.close()

    t = threading.Thread(target=serve)
    t.start()
    pid = os.getpid()
    _write_entry(tmp_path, pid, messagingSocketPath=sock_path)
    h = hashlib.sha256(sock_path.encode()).hexdigest()
    (tmp_path / f"{pid}.{h}.key").write_text(json.dumps({"peerToken": "tok"}))
    assert wake.inject(str(tmp_path), "overseer", "hi") == (True, "")
    t.join(5)
    srv.close()
    assert got[0].split(b"\n")[0] == b'{"type":"auth","token":"tok"}'


def test_inject_no_token(tmp_path):
    _write_entry(tmp_path, os.getpid(), messagingSocketPath="/nonexistent/s")
    assert wake.inject(str(tmp_path), "overseer", "x") == (False, "no token")


def test_inject_without_overseer_name_never_matches_unnamed(tmp_path):
    _write_entry(tmp_path, os.getpid(), name=None, messagingSocketPath="/nonexistent/s")
    assert wake.find_session(str(tmp_path), None, is_alive=lambda pid: True) is None
    assert wake.inject(str(tmp_path), None, "x") == (False, "no overseer name")
    assert wake.inject(str(tmp_path), "", "x") == (False, "no overseer name")


def test_note_is_unique_and_keeps_prefix():
    a = wake.note(1, "I-12", "14:03:22")
    assert a == "INBOX: 1 new reply (I-12, 14:03:22) - run ovsr.py replies"
    assert wake.note(1, "I-12", "14:03:27") != a
    assert wake.note(3, "I-4", "09:00:00").startswith("INBOX: 3 new replies (I-4, ")


def test_tmux_send_args():
    calls = []
    note = wake.note(1, "I-1", "14:03:22")
    ok, err = wake.tmux_send("ov:0.0", note, run=lambda a, **k: calls.append(a))
    assert (ok, err) == (True, "")
    assert calls == [["tmux", "send-keys", "-t", "ov:0.0", "-l", note],
                     ["tmux", "send-keys", "-t", "ov:0.0", "Enter"]]
    assert wake.tmux_send("", "x") == (False, "no tmux target")


def test_waker_coalesces():
    w = wake.Waker(confirm_s=180)
    w.request(0)
    w.request(1)
    assert w.decide(1, None, 0) == "inject"
    w.sent("inject", True, 1)
    assert w.decide(2, None, 0) is None


def test_waker_falls_back_after_confirm():
    w = wake.Waker(confirm_s=180)
    w.sent("inject", True, 0)
    assert w.decide(179, -1, 1) is None
    assert w.decide(180, -1, 1) == "tmux"
    w.sent("tmux", True, 180)
    assert w.decide(400, -1, 1) is None


def test_waker_no_fallback_when_consumed():
    w = wake.Waker(confirm_s=180)
    w.sent("inject", True, 0)
    assert w.decide(500, None, 0) is None
    assert w.decide(500, 10, 1) is None  # reply newer than the note


def test_waker_falls_back_when_inject_fails():
    w = wake.Waker(confirm_s=180)
    w.sent("inject", False, 0, "boom")
    assert w.decide(0.1, None, 0) == "tmux"


def test_waker_reports_unwoken_without_tmux():
    w = wake.Waker(confirm_s=180)
    w.sent("inject", False, 0, "boom")
    assert w.status()["unwoken"] is False
    w.sent("tmux", False, 0.1, "no tmux target")
    st = w.status()
    assert st["unwoken"] is True and st["path"] == "tmux" and st["ok"] is False


def test_overseer_name(tmp_path):
    assert wake.overseer_name(tmp_path) is None
    (tmp_path / "OVERSEER").write_text("overseer\nignored\n")
    assert wake.overseer_name(tmp_path) == "overseer"


def test_waker_unwoken_when_inject_unconfirmed_and_tmux_fails():
    w = wake.Waker(confirm_s=180)
    w.sent("inject", True, 0)
    assert w.decide(180, -1, 1) == "tmux"
    w.sent("tmux", False, 180, "no tmux target")
    assert w.status()["unwoken"] is True
    assert w.decide(200, -1, 1) is None
    assert w.status()["unwoken"] is True
    assert w.decide(300, None, 0) is None
    assert w.status()["unwoken"] is False
