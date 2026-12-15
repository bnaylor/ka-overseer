"""A small, safe markdown subset for inbox item bodies.

Bodies carry PR titles and session output, and the page that shows them can press Run, so everything
is HTML-escaped first and only these constructs are turned back into tags: fenced code blocks, inline
code, **bold**, "- " lists, "## " headings, [text](http/https links) and blank-line paragraphs.  An explicit
cross-repo reference outside code and links ("owner/name#N" or "owner/name #N") becomes a link to that repo's
issue or PR, and with a repo ("owner/name"), a bare #N becomes a link to that repo's (GitHub's /issues/N
redirects to the PR when N is one)."""
import html
import re

_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_LINK = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
_SLOT = "\x00{}\x00"
# #N not preceded by a word char, '&' (an escaped entity like &#39;) or '/' (inside a URL); 1-7 digits
_REF = re.compile(r"(?<![\w&/])#(\d{1,7})\b")
_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")
# owner/name#N or owner/name #N: an owner as GitHub allows one (letters, digits, hyphens), not right after a word
# char, '/', '.', '-' or '&' (inside a URL, a path or an entity); the #N in it is never also a bare ref
_XREF = re.compile(r"(?<![\w/.&-])([A-Za-z0-9][A-Za-z0-9-]*/[\w.-]+)( ?)#(\d{1,7})\b")


def _link(m):
    text, url = m.group(1), m.group(2)
    if not url.startswith(("http://", "https://")):
        return m.group(0)
    # url is already escaped, so it cannot close the attribute
    return f'<a href="{url}" rel="noopener noreferrer" target="_blank">{text}</a>'


def _inline(s, repo=None):
    spans = []

    def stash_html(h):
        spans.append(h)
        return _SLOT.format(len(spans) - 1)

    s = _CODE_SPAN.sub(lambda m: stash_html(f"<code>{m.group(1)}</code>"), s)
    s = _BOLD.sub(r"<strong>\1</strong>", s)
    s = _LINK.sub(lambda m: stash_html(_link(m)), s)
    s = _XREF.sub(lambda m: stash_html(f'<a href="https://github.com/{m.group(1)}/issues/{m.group(3)}" '
                                       f'rel="noopener noreferrer" target="_blank">{m.group(0)}</a>'), s)
    if repo and _REPO.match(repo):
        s = _REF.sub(lambda m: f'<a href="https://github.com/{repo}/issues/{m.group(1)}" '
                               f'rel="noopener noreferrer" target="_blank">#{m.group(1)}</a>', s)
    return re.sub("\x00(\\d+)\x00", lambda m: spans[int(m.group(1))], s)


def render(text, repo=None):
    lines = html.escape((text or "").replace("\x00", "")).splitlines()
    out, para, items = [], [], []

    def flush():
        if para:
            out.append("<p>" + _inline("\n".join(para), repo) + "</p>")
            para.clear()
        if items:
            out.append("<ul>" + "".join(f"<li>{_inline(i, repo)}</li>" for i in items) + "</ul>")
            items.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            flush()
            code = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                code.append(lines[i])
                i += 1
            out.append("<pre><code>" + "\n".join(code) + "</code></pre>")
        elif not line.strip():
            flush()
        elif line.startswith("## "):
            flush()
            out.append(f"<h4>{_inline(line[3:].strip(), repo)}</h4>")
        elif line.startswith("- "):
            if para:
                flush()
            items.append(line[2:])
        else:
            if items:
                flush()
            para.append(line)
        i += 1
    flush()
    return "\n".join(out)
