import json
from pathlib import Path

import config

ROOT = Path(__file__).resolve().parents[2]


def test_example_config_has_inbox_keys():
    example = json.loads((ROOT / "overseer" / "config.example.json").read_text())
    want = [k for k in config.DEFAULTS
            if k.startswith(("inbox_", "lgtm_")) or k == "claude_sessions_dir"]
    assert len(want) == 8
    for k in want:
        assert k in example, k
        assert example[k] == config.DEFAULTS[k], k


def test_brief_mentions_inbox_commands():
    brief = (ROOT / "briefs" / "overseer-loop.txt").read_text()
    for needle in ("ovsr.py ask", "ovsr.py replies", "INBOX:"):
        assert needle in brief, needle
