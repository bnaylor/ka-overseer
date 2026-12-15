"""The rules file: numbered rules under a version line, with a changelog.

A rule keeps its number for life. Editing or retiring a rule bumps the file's version and
appends one changelog line, so a session that is behind is sent only what changed since the
version it last acknowledged. A reset (the whole file rewritten) asks for a full reread.

A file without a version line is a legacy append-only file: its version is its highest rule
number, which is what sessions acknowledged before versioning.

Rules are lines that start `N. ` (or `~~N. ` for a legacy struck-through rule). A reset may
renumber the whole set, and its RESET entry tells every session to drop the old numbers; the
"Highest rule number used" line still carries over, so a rule added later never takes a number
any earlier file gave to a different rule.
"""
import re

VERSION_RE = re.compile(r"^Version: (\d+)\. Highest rule number used: (\d+)\.$", re.M)
RULE_RE = re.compile(r"^(?:~~)?(\d+)\. ", re.M)
CHANGELOG_HEAD = "## Changelog"
ENTRY_RE = re.compile(r"^- v(\d+) \(([^)]*)\): (RESET )?(.*)$")
EMPTY = "# Overseer rules\n\n## Rules\n\n"


def _numbers(text):
    body = text.split(CHANGELOG_HEAD, 1)[0]
    return [int(m) for m in RULE_RE.findall(body)]


def info(text):
    """{version, high, versioned}. A legacy file's version is its highest rule number."""
    m = VERSION_RE.search(text)
    if m:
        return {"version": int(m.group(1)), "high": int(m.group(2)), "versioned": True}
    high = max(_numbers(text), default=0)
    return {"version": high, "high": high, "versioned": False}


def changes(text):
    """Changelog entries, oldest first: [{version, date, reset, text}]."""
    if CHANGELOG_HEAD not in text:
        return []
    out = []
    for line in text.split(CHANGELOG_HEAD, 1)[1].splitlines():
        m = ENTRY_RE.match(line.strip())
        if m:
            out.append({"version": int(m.group(1)), "date": m.group(2), "reset": bool(m.group(3)), "text": m.group(4)})
    return out


def since(text, version):
    """What a session at `version` must apply: (reread, [change texts]). No version, one older
    than the changelog covers, or a reset after it means reread the whole file."""
    log = changes(text)
    newer = [c for c in log if version is None or c["version"] > version]
    # older than the changelog reaches (an append-only era it can't replay): reread too
    if version is None or not log or version < log[0]["version"] - 1 or any(c["reset"] for c in newer):
        return True, []
    return False, [f"v{c['version']}: {c['text']}" for c in newer]


def _split(text):
    """(head, body, changelog) where body holds the rules. A legacy file has no changelog."""
    if CHANGELOG_HEAD in text:
        before, after = text.split(CHANGELOG_HEAD, 1)
        return before, CHANGELOG_HEAD + after
    return text, ""


def _with_version(text, version, high):
    line = f"Version: {version}. Highest rule number used: {high}."
    if VERSION_RE.search(text):
        return VERSION_RE.sub(line, text, count=1)
    # first versioned write: the line goes right under the title
    first, _, rest = text.partition("\n")
    return f"{first}\n\n{line}\n{rest}"


def _log(text, version, date, change, reset=False):
    before, log = _split(text)
    log = log.rstrip("\n") if log else CHANGELOG_HEAD + "\n"
    entry = f"- v{version} ({date}): {'RESET ' if reset else ''}{change}"
    return before.rstrip("\n") + "\n\n" + log.rstrip("\n") + "\n" + entry + "\n"


def _bump(text):
    i = info(text)
    return i["version"] + 1, i["high"]


def _block(body, n):
    """(start, end) of rule n's lines in the rules part: from its numbered line up to the next
    numbered rule or heading. None when there is no such rule."""
    lines = body.splitlines(keepends=True)
    start = next((k for k, l in enumerate(lines) if re.match(rf"^(?:~~)?{n}\. ", l)), None)
    if start is None:
        return None
    end = start + 1
    while end < len(lines) and not re.match(r"^(?:~~)?\d+\. |^#", lines[end]):
        end += 1
    while end > start + 1 and not lines[end - 1].strip():   # trailing blank lines stay with the gap
        end -= 1
    return sum(len(l) for l in lines[:start]), sum(len(l) for l in lines[:end])


def _summary(n, rule, verb):
    """One changelog line for a rule change. A multi-line rule logs its first line and points at
    the file, so the changelog stays one line per entry and the RULE message never cuts mid-rule."""
    lines = [l for l in rule.strip().splitlines() if l.strip()]
    if len(lines) <= 1:
        return f"{verb} {n}: {rule.strip()}" if verb == "new rule" else f"rule {n} now reads: {rule.strip()}"
    head = lines[0].strip()
    lead = f"new rule {n}" if verb == "new rule" else f"rule {n} changed"
    return f"{lead}: {head} ... ({len(lines)} lines; reread rule {n} in the file)"


def add(text, rule, date):
    """Append a new rule. Returns (text, number, version, change)."""
    text = text or EMPTY
    version, high = _bump(text)
    n = max(high, max(_numbers(text), default=0)) + 1
    before, log = _split(text)
    before = before.rstrip("\n") + f"\n\n{n}. {rule}\n"
    change = _summary(n, rule, "new rule")
    out = _log(_with_version(before + ("\n" + log if log else ""), version, n), version, date, change)
    return out, n, version, change


def edit(text, n, rule, date):
    """Replace rule n's text in place; it keeps its number. Returns (text, version, change)."""
    before, log = _split(text)
    span = _block(before, n)
    if span is None:
        raise KeyError(n)
    version, high = _bump(text)
    before = before[:span[0]] + f"{n}. {rule}\n" + before[span[1]:]
    change = _summary(n, rule, "edit")
    out = _log(_with_version(before + ("\n" + log if log else ""), version, max(high, n)), version, date, change)
    return out, version, change


def retire(text, n, reason, date):
    """Remove rule n. Its number is never reused. Returns (text, version, change)."""
    before, log = _split(text)
    span = _block(before, n)
    if span is None:
        raise KeyError(n)
    version, high = _bump(text)
    before = before[:span[0]] + before[span[1]:].lstrip("\n")
    change = f"rule {n} retired: {' '.join(reason.split())}"
    out = _log(_with_version(before + ("\n" + log if log else ""), version, max(high, n)), version, date, change)
    return out, version, change


def reset(text, new, date, note):
    """Replace the whole file with `new`, keeping the version sequence and the changelog.
    Every session is asked to reread it in full. Returns (text, version, change).
    Raises ValueError when `new` has no rule lines (`N. ` at the start of a line), since edit,
    retire and numbering would all see an empty file."""
    numbers = _numbers(new)
    if not numbers:
        raise ValueError("the new file has no rule lines; each rule must start a line with `N. `")
    _, log = _split(text)
    old = info(text)
    version = old["version"] + 1
    high = max([old["high"], *numbers])   # a later add never reuses a number an older file used
    new_before, _ = _split(new)
    out = _with_version(new_before.rstrip("\n") + "\n" + ("\n" + log if log else ""), version, high)
    return _log(out, version, date, note, reset=True), version, note


def message(text, version_acked, rules_path):
    """The RULE message for a session at `version_acked`, or None when it is current."""
    v = info(text)["version"]
    if version_acked is not None and version_acked >= v:
        return None
    reread, items = since(text, version_acked)
    if reread or not items:
        # a rule keeps its number for life, so a reread replaces wording, not what a number refers to
        return (f"RULE v{v}: the rules changed. Reread {rules_path} in full now; it replaces the version you have. "
                f"A rule keeps its number; a number missing from the file was retired. "
                f"Reply with a report whose rules: line is {v}.")
    return (f"RULE v{v}: apply these changes to the rules you have: " + " | ".join(items)
            + f". The file is {rules_path}. Reply with a report whose rules: line is {v}.")
