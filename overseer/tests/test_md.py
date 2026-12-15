import md


def test_md_escapes_html():
    out = md.render("hi <script>alert(1)</script>\n\n<img src=x onerror=a()>")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out
    assert "&lt;img src=x onerror=a()&gt;" in out
    assert "<script" not in out
    assert "<img" not in out


def test_md_escapes_inside_constructs():
    out = md.render('**<b>x</b>** `<i>` [<u>](https://e.com/"onmouseover=x)\n\n```\n<script>\n```')
    assert "<b>" not in out and "<i>" not in out and "<u>" not in out and "<script" not in out
    assert '"onmouseover' not in out


def test_md_links_only_http():
    assert "<a" not in md.render("[x](javascript:alert(1))")
    assert "<a" not in md.render("[x](data:text/html,hi)")
    out = md.render("[x](https://e.com)")
    assert 'href="https://e.com"' in out
    assert 'rel="noopener noreferrer"' in out and 'target="_blank"' in out
    assert 'href="http://e.com/a?b=1&amp;c=2"' in md.render("[x](http://e.com/a?b=1&c=2)")


def test_md_basic():
    out = md.render("## Background\nWhy **this** matters, run `make test`.\n\n"
                    "- one\n- two\n\n```\nline 1\n**not bold**\n```\n\nlast para")
    assert "<h4>Background</h4>" in out
    assert "<strong>this</strong>" in out
    assert "<code>make test</code>" in out
    assert "<ul><li>one</li><li>two</li></ul>" in out
    assert "<pre><code>line 1\n**not bold**</code></pre>" in out
    assert "<p>last para</p>" in out
    assert out.count("<p>") == 2


def test_md_code_span_protects_content():
    out = md.render("`**x**` and `[a](https://e.com)`")
    assert "<code>**x**</code>" in out
    assert "<a" not in out


def test_md_empty():
    assert md.render("") == ""
    assert md.render(None) == ""


def test_md_links_issue_refs_with_repo():
    out = md.render("see #9191 and (#12).", "o/r")
    assert '<a href="https://github.com/o/r/issues/9191" rel="noopener noreferrer" target="_blank">#9191</a>' in out
    assert 'issues/12"' in out
    assert "<a" not in md.render("see #9191")  # no repo, no links


def test_md_issue_refs_skip_code_links_entities_and_words():
    out = md.render("`#1` [x #2](https://e.com/#3) it's a#4 &amp; e.com/#5", "o/r")
    assert "issues/" not in out
    assert "<code>#1</code>" in out
    assert "<a" not in md.render("#7", "bad repo<")


def test_md_links_cross_repo_refs_to_their_repo():
    """owner/name#N and owner/name #N link to that repo, and the #N in them is not also a bare ref."""
    out = md.render("upstream bnaylor/ka-overseer #27 and o2/r2#28, here #9.", "o/r")
    assert ('<a href="https://github.com/bnaylor/ka-overseer/issues/27" rel="noopener noreferrer" '
            'target="_blank">bnaylor/ka-overseer #27</a>') in out
    assert '<a href="https://github.com/o2/r2/issues/28" rel="noopener noreferrer" target="_blank">o2/r2#28</a>' in out
    assert "https://github.com/o/r/issues/27" not in out and "https://github.com/o/r/issues/28" not in out
    assert '<a href="https://github.com/o/r/issues/9" rel="noopener noreferrer" target="_blank">#9</a>' in out
    # with no default repo, a cross-repo ref is still linked and a bare #N is not
    out = md.render("see bnaylor/ka-overseer #27 and #9")
    assert "github.com/bnaylor/ka-overseer/issues/27" in out and "issues/9" not in out


def test_md_cross_repo_refs_skip_code_links_urls_and_paths():
    out = md.render("`o2/r2#1` [o3/r3#2](https://e.com/o4/r4#3) https://github.com/o5/r5#4 "
                    "docs/a.md-x/y #5 a.b/c#6", "o/r")
    assert "<code>o2/r2#1</code>" in out
    for repo in ("o2/r2", "o3/r3", "o4/r4", "o5/r5", "x/y", "b/c"):
        assert f"github.com/{repo}/issues" not in out, repo
    # the #5 after a path and a space is still a bare ref to the default repo, as before
    assert "https://github.com/o/r/issues/5" in out
