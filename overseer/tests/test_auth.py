import os
import stat

import auth


def test_hash_check():
    a = auth.hash_password("hunter2")
    b = auth.hash_password("hunter2")
    assert auth.check_password(a, "hunter2") is True
    assert auth.check_password(a, "hunter3") is False
    assert a["salt"] != b["salt"]
    assert (a["n"], a["r"], a["p"]) == (2**14, 8, 1)


def test_write_auth_mode_0600(tmp_path):
    p = tmp_path / "inbox-auth.json"
    rec = auth.hash_password("pw")
    auth.write_auth(p, rec)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert auth.load_auth(p) == rec
    assert auth.load_auth(tmp_path / "missing.json") is None


def test_write_auth_overwrite_keeps_0600(tmp_path):
    p = tmp_path / "inbox-auth.json"
    auth.write_auth(p, auth.hash_password("one"))
    auth.write_auth(p, auth.hash_password("two"))
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert auth.check_password(auth.load_auth(p), "two")


def test_sessions_idle_expiry():
    s = auth.Sessions(idle_s=100)
    sid, csrf = s.create(1000.0)
    assert sid != csrf
    assert s.csrf_for(sid, 1010.0) == csrf
    assert s.csrf_for(sid, 1010.0 + 101) is None
    assert s.csrf_for(sid, 1010.0 + 102) is None  # expired sessions are gone
    assert s.csrf_for("nope", 1010.0) is None


def test_sessions_touch_extends_and_drop():
    s = auth.Sessions(idle_s=100)
    sid, csrf = s.create(0.0)
    assert s.csrf_for(sid, 90.0) == csrf
    assert s.csrf_for(sid, 180.0) == csrf
    s.drop(sid)
    assert s.csrf_for(sid, 181.0) is None
    s.drop(sid)  # idempotent


def test_ratelimit_blocks_after_5():
    r = auth.RateLimit()
    for i in range(4):
        r.fail(100.0 + i)
    assert r.allowed(110.0)
    r.fail(104.0)
    assert not r.allowed(110.0)
    assert r.allowed(104.0 + 301)
    r.fail(500.0)
    r.reset()
    assert r.allowed(501.0)


def test_host_ok():
    assert auth.host_ok("localhost:8787")
    assert auth.host_ok("127.0.0.1:8787")
    # an ssh tunnel on another local port
    assert auth.host_ok("localhost:8788")
    assert auth.host_ok("localhost")
    assert not auth.host_ok("evil.com:8787")
    assert not auth.host_ok("evil.com")
    assert not auth.host_ok("localhost.evil.com:8787")
    assert not auth.host_ok("evil.com:localhost")
    assert not auth.host_ok("localhost:x")
    assert not auth.host_ok("")
    assert not auth.host_ok(None)


def test_cookie_flags():
    c = auth.cookie_header("abc")
    assert c.startswith("sid=abc")
    assert "HttpOnly" in c and "SameSite=Strict" in c and "Path=/" in c


def test_parse_cookies():
    assert auth.parse_cookies("a=1; sid=xyz; b=2") == {"a": "1", "sid": "xyz", "b": "2"}
    assert auth.parse_cookies(None) == {}
    assert auth.parse_cookies("garbage") == {}
