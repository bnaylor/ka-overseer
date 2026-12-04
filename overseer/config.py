"""Deployment settings. overseer/config.json (untracked; write it with configure.py, or copy
config.example.json) overrides these defaults; nothing else needs to change for a new team."""
import json
from pathlib import Path

DEFAULTS = {
    "repo": "owner/repo",
    "human": "the human",
    "human_short": "human",
    "session_pattern": "^overseer",  # set yours: a regex over the Claude Code session names to watch
    "cwd_prefixes": [],
    "worktree_roots": [],          # folders whose git clones' worktrees the dashboard lists; empty means cwd_prefixes
    "gating_bot": "",              # login of the review bot whose rounds gate merges; empty = none
    "advisory_bot": "",            # login of an advisory review bot, shown but never capped; empty = none
    # logins whose reviews never count as a human reviewer's word, on top of the two bots above,
    # github-actions and any login ending in [bot]: e.g. the account your own sessions post as
    "non_human_reviewers": [],
    # regex for comments your own sessions post under a human's account (e.g. a fixed opening line); such
    # comments never count as a reviewer blocking.  Empty: no comment is treated as a session post.
    "session_post_pattern": "",
    "round_cap": 6,
    "ignored_check_contexts": ["tide"],
    # check-run names whose red alone is not the owner's stall (e.g. an alert scan not required on the default branch)
    "ignored_check_names": [],
    # commenters whose PR comments are automation, not movement; logins ending in [bot] always are
    "automation_commenters": ["github-actions", "codecov", "k8s-ci-robot"],
    # logins whose last reply on an open review thread means the owner side answered it (e.g. the account your
    # sessions post as); the PR's author always counts.  An answered thread waits on the reviewer, not the owner.
    "thread_answerers": [],
    # PR authors (e.g. a review bot that opens its own PRs) whose PRs the Overseer holds once they reach the round cap
    "cap_hold_authors": [],
    # regex over a PR's title or branch marking a test copy that is never meant to merge (no pings); empty = none
    "test_copy_pattern": "do[- _]?not[- _]?merge",
    "scope_queries": {
        "mine": ["--author", "@me"],
        "review_requested": ["--search", "review-requested:@me"],
        "reviewed": ["--search", "reviewed-by:@me -author:@me"],
    },
    "notify": "osascript",
    "skill_name": "working-with-the-overseer",   # the skill sessions load; skills/<skill_name>/SKILL.md
    "rules_file": "",                            # relative to repo root (or absolute); empty = docs/rules.md
    "inbox_port": 8787,
    "inbox_tmux_target": "",            # tmux pane of the Overseer, e.g. "overseer:0.0"; empty = no fallback
    "inbox_wake_confirm_s": 180,        # replies unread this long after an inject note -> tmux fallback
    "inbox_command_timeout_s": 1800,
    "inbox_session_idle_h": 12,
    "claude_sessions_dir": "~/.claude/sessions",
    "lgtm_body": "lgtm",
    "lgtm_model": "sonnet",
}


def load(path=None):
    cfg = dict(DEFAULTS)
    p = Path(path) if path else Path(__file__).with_name("config.json")
    if p.exists():
        cfg.update(json.loads(p.read_text()))
    return cfg


CFG = load()
