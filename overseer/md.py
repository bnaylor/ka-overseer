"""A small, safe markdown subset for inbox item bodies.

Bodies carry PR titles and session output, and the page that shows them can press Run, so everything
is HTML-escaped first and only these constructs are turned back into tags: fenced code blocks, inline
code, **bold**, "- " lists, "## " headings, [text](http/https links) and blank-line paragraphs."""
import html
import re

_CODE_SPAN = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_LINK = re.compile(r"\[([^\]\n]+)\]\(([^)\s]+)\)")
_SLOT = "\x00{}\x00"


def _link(m):
    text, url = m.group(1), m.group(2)
    if not url.startswith(("http://", "https://")):
        return m.group(0)
    # url is already escaped, so it cannot close the attribute
    return f'<a href="{url}" rel="noopener noreferrer" target="_blank">{text}</a>'


def _inline(s):
    spans = []

    def stash(m):
        spans.append(f"<code>{m.group(1)}</code>")
        return _SLOT.format(len(spans) - 1)

    s = _CODE_SPAN.sub(stash, s)
    s = _BOLD.sub(r"<strong>\1</strong>", s)
    s = _LINK.sub(_link, s)
    return re.sub("\x00(\\d+)\x00", lambda m: spans[int(m.group(1))], s)


def render(text):
    lines = html.escape((text or "").replace("\x00", "")).splitlines()
    out, para, items = [], [], []

    def flush():
        if para:
            out.append("<p>" + _inline("\n".join(para)) + "</p>")
            para.clear()
        if items:
            out.append("<ul>" + "".join(f"<li>{_inline(i)}</li>" for i in items) + "</ul>")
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
            out.append(f"<h4>{_inline(line[3:].strip())}</h4>")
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
