"""The page's static files as served: CSP-clean HTML, the XSS rule in app.js, and the routes it uses.
A browser can't be opened in the test sandbox; the manual checklist covers behaviour."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import server
from test_server import srv  # noqa: F401  (fixture)

STATIC = Path(server.__file__).with_name("static")
PAGES = ("index.html", "login.html")


def _get(srv, url, headers=None):
    status, hdrs, body = srv.request("GET", url, headers=headers)
    return status, hdrs, body.decode() if isinstance(body, bytes) else body


def test_static_files_served_with_csp(srv):
    for name, ctype in server.STATIC_FILES.items():
        status, hdrs, body = _get(srv, f"/static/{name}")
        assert status == 200 and hdrs["Content-Type"] == ctype, name
        assert body == (STATIC / name).read_text()
        assert "script-src" not in hdrs["Content-Security-Policy"]  # default-src 'self': no inline anything
        assert "'unsafe-inline'" not in hdrs["Content-Security-Policy"]
    h = srv.login()
    status, _, body = _get(srv, "/", headers={"Cookie": h["Cookie"]})
    assert status == 200 and body == (STATIC / "index.html").read_text()
    status, _, body = _get(srv, "/login")
    assert status == 200 and body == (STATIC / "login.html").read_text()


@pytest.mark.parametrize("name", PAGES)
def test_html_has_no_inline_script_or_style(name):
    html = (STATIC / name).read_text()
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S | re.I)
    assert scripts, "page must load app.js"
    for attrs, body in scripts:
        assert 'src="/static/app.js"' in attrs and not body.strip()
    assert not re.search(r"<style\b", html, re.I)
    assert not re.search(r"\sstyle\s*=", html, re.I)
    assert not re.search(r"\son[a-z]+\s*=", html, re.I)
    assert not re.search(r"javascript:", html, re.I)
    assert '<link rel="stylesheet" href="/static/style.css">' in html


def test_app_js_inserts_only_body_html_as_html():
    js = (STATIC / "app.js").read_text()
    code = "\n".join(l for l in js.splitlines() if not l.lstrip().startswith("//"))
    assignments = re.findall(r".*\.innerHTML\s*=.*", code)
    assert len(assignments) == 1 and re.search(r"\.innerHTML\s*=\s*d\.body_html;", assignments[0]), assignments
    for bad in ("outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "setAttribute(\"style\"",
                ".style.", "DOMParser", "createContextualFragment"):
        assert bad not in code, bad


def test_app_js_sends_csrf_on_every_post():
    js = (STATIC / "app.js").read_text()
    # one fetch for every API call (api()), which sets X-CSRF on POST; the other is a GET-only session probe
    fetches = re.findall(r"\bfetch\(([^,)]*)", js)
    assert fetches == ["path", '"/api/session"'], fetches
    assert re.search(r'if \(method === "POST"\) \{\s*opts\.headers\["X-CSRF"\] = csrf;', js)


def test_app_js_uses_every_route():
    js = (STATIC / "app.js").read_text()
    for needle in ('"/api/session"', '"/api/items"', '"/api/events"', '"/api/login"', '"/api/items/" + enc(r.id)',
                   '"/reply"', '"/run"', '"/api/runs/" + runId + "/stream"', '"/api/runs/" + st.runId + "/send"',
                   '"/lgtm"', '"/lgtm/summary"', '"/approve"', "head: lg.head", "recorded", "needs_confirm",
                   "PR changed since shown", "earlier server", "unwoken", "Saved, but the Overseer was not woken"):
        assert needle in js or needle in (STATIC / "index.html").read_text(), needle


def _node():
    for cand in (shutil.which("node"), "/opt/homebrew/bin/node"):
        if cand and Path(cand).exists():
            return cand
    return None


@pytest.mark.skipif(_node() is None, reason="node not installed")
def test_app_js_syntax():
    res = subprocess.run([_node(), "--check", str(STATIC / "app.js")], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


@pytest.mark.skipif(_node() is None, reason="node not installed")
def test_app_js_behaviour_in_fake_dom():
    """Merge by id keeps open rows, typed text and expansion; errors keep text; closed rows with text stay;
    bare items keep their row when materialized; approve arms on warnings and sends the full head."""
    harness = Path(__file__).with_name("page_dom_test.js")
    res = subprocess.run([_node(), str(harness), str(STATIC / "app.js")], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and res.stdout.strip() == "ok", res.stdout + res.stderr
