import pytest

import rules as R

LEGACY = "# Overseer rules\n\nIntro text.\n\n## Rules\n\n1. one\n2. ~~two~~ gone\n3. three\n"
DRAFT = ("# Overseer rules\n\nIntro.\n\n## Group\n\n1. **First.** line one\n   - a bullet\n\n   more of one\n\n"
         "2. **Second.** two\n\n## Other\n\n3. **Third.** three\n")


def test_legacy_file_version_is_its_highest_rule_number():
    assert R.info(LEGACY) == {"version": 3, "high": 3, "versioned": False}
    assert R.changes(LEGACY) == []


def test_add_to_a_legacy_file_starts_versioning_and_logs_the_change():
    out, n, v, change = R.add(LEGACY, "four", "2026-12-15")
    assert (n, v) == (4, 4)
    assert R.info(out) == {"version": 4, "high": 4, "versioned": True}
    assert "\n4. four\n" in out
    assert out.splitlines()[2] == "Version: 4. Highest rule number used: 4."
    assert R.changes(out) == [{"version": 4, "date": "2026-12-15", "reset": False, "text": "new rule 4: four"}]


def test_edit_keeps_the_number_and_replaces_the_whole_multiline_block():
    text, _, _ = R.reset(LEGACY, DRAFT, "2026-12-15", "consolidated")
    out, v, change = R.edit(text, 1, "**First.** rewritten", "2026-12-16")
    assert v == R.info(text)["version"] + 1
    assert "1. **First.** rewritten\n\n2. **Second.** two" in out
    assert "a bullet" not in out and "more of one" not in out
    assert "## Other\n\n3. **Third.** three" in out
    assert change == "rule 1 now reads: **First.** rewritten"


def test_retire_removes_the_rule_and_its_number_is_never_reused():
    text, _, _ = R.reset(LEGACY, DRAFT, "2026-12-15", "consolidated")
    out, v, _ = R.retire(text, 3, "enforced by CI", "2026-12-16")
    assert "Third" not in out and "## Other" in out
    out, n, _, _ = R.add(out, "new one", "2026-12-16")
    assert n == 4                       # 3 is gone for good
    out, _, _ = R.retire(out, 4, "mistake", "2026-12-16")
    out, n, _, _ = R.add(out, "another", "2026-12-16")
    assert n == 5


def test_edit_or_retire_of_a_missing_rule_raises():
    with pytest.raises(KeyError):
        R.edit(LEGACY, 9, "x", "d")
    with pytest.raises(KeyError):
        R.retire(LEGACY, 9, "x", "d")


def test_edit_does_not_match_a_number_inside_another_rule():
    text = "# R\n\n## Rules\n\n1. see rule 12. for this\n12. twelve\n"
    out, _, _ = R.edit(text, 12, "new twelve", "d")
    assert "1. see rule 12. for this\n12. new twelve\n" in out


def test_reset_continues_the_version_sequence_and_asks_for_a_reread():
    text, v, _ = R.reset(LEGACY, DRAFT, "2026-12-15", "consolidated to 3 rules")
    assert v == 4                       # past every legacy acknowledgment
    assert R.info(text)["high"] == 3
    assert R.since(text, 3) == (True, [])
    assert R.since(text, None) == (True, [])
    assert "Intro." in text and "Intro text." not in text


def test_since_lists_only_the_changes_after_a_version():
    text, _, _ = R.reset(LEGACY, DRAFT, "2026-12-15", "consolidated")   # v4
    text, _, _ = R.edit(text, 2, "two, revised", "d")                    # v5
    text, _, _ = R.retire(text, 3, "obsolete", "d")                      # v6
    assert R.since(text, 4) == (False, ["v5: rule 2 now reads: two, revised", "v6: rule 3 retired: obsolete"])
    assert R.since(text, 5) == (False, ["v6: rule 3 retired: obsolete"])
    assert R.since(text, 3) == (True, [])      # behind the reset


def test_message_is_none_when_current_and_names_the_version_otherwise():
    text, _, _ = R.reset(LEGACY, DRAFT, "2026-12-15", "consolidated")
    text, _, _ = R.edit(text, 2, "two, revised", "d")
    assert R.message(text, 5, "rules.md") is None
    m = R.message(text, 4, "rules.md")
    assert m.startswith("RULE v5: apply these changes") and "rule 2 now reads: two, revised" in m and m.endswith("rules: line is 5.")
    m = R.message(text, 3, "rules.md")
    assert "Reread rules.md in full" in m
    assert "no longer apply" not in m and "keeps its number" in m    # numbers survive a reset


def test_changelog_survives_edits_and_stays_last():
    text, _, _ = R.reset(LEGACY, DRAFT, "2026-12-15", "consolidated")
    text, _, _ = R.edit(text, 1, "x", "d")
    text, _, _, _ = R.add(text, "y", "d")
    assert text.rstrip().splitlines()[-1].startswith("- v6 (d): new rule 4: y")
    assert [c["version"] for c in R.changes(text)] == [4, 5, 6]
    assert text.index("4. y") < text.index(R.CHANGELOG_HEAD)


def test_reset_to_a_shorter_renumbered_set_keeps_the_highest_number_used():
    long_legacy = "# Overseer rules\n\n" + "".join(f"{k}. rule {k}\n" for k in range(1, 9))   # high 8
    text, v, _ = R.reset(long_legacy, DRAFT, "2026-12-15", "consolidated 8 rules into 3")
    assert R.info(text) == {"version": 9, "high": 8, "versioned": True}
    out, n, _, _ = R.add(text, "new", "d")
    assert n == 9                      # never 4: 4-8 meant other rules in the old file


def test_reset_refuses_a_file_with_no_rule_lines():
    bold = "# Overseer rules\n\n**1. First.** one\n\n**2. Second.** two\n"
    with pytest.raises(ValueError):
        R.reset(LEGACY, bold, "2026-12-15", "bad shape")


def test_a_legacy_struck_rule_can_be_edited_and_retired():
    struck = "# Overseer rules\n\n1. one\n~~2. two~~ (ended)\n3. three\n"
    out, _, _ = R.retire(struck, 2, "ended", "d")
    assert "two" not in out.split(R.CHANGELOG_HEAD)[0] and "\n3. three" in out
    out, _, _ = R.edit(struck, 2, "two, back", "d")
    assert "\n2. two, back\n3. three" in out


def test_a_multiline_edit_logs_one_changelog_line_and_points_at_the_file():
    text, _, _ = R.reset(LEGACY, DRAFT, "2026-12-15", "consolidated")
    out, v, change = R.edit(text, 1, "**First.** new\n   - bullet a\n   - bullet b", "d")
    assert "\n" not in change and "reread rule 1" in change
    assert [c["version"] for c in R.changes(out)] == [4, 5]
    assert "   - bullet a\n   - bullet b" in out.split(R.CHANGELOG_HEAD)[0]
    assert out.split(R.CHANGELOG_HEAD)[1].count("bullet") == 0
    m = R.message(out, 4, "rules.md")
    assert "rule 1 changed: **First.** new" in m and m.endswith("rules: line is 5.")
