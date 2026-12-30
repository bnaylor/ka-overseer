"""The only place gh is called. Writes the prs part of state.json and looks up PRs for worktree branches."""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

import state as S

from config import CFG

REPO = CFG["repo"]
GATING_BOT = CFG["gating_bot"]
ADVISORY_BOT = CFG["advisory_bot"]
ROUND_CAP = int(CFG["round_cap"])
PR_FIELDS = "author,title,headRefOid,headRefName,url,state,isDraft,mergeable,labels,reviews,reviewRequests,statusCheckRollup,updatedAt,commits,comments"
THREADS_QUERY = ("query($o:String!,$r:String!,$n:Int!,$after:String){repository(owner:$o,name:$r)"
                 "{pullRequest(number:$n){reviewThreads(first:100,after:$after)"
                 "{nodes{isResolved comments(last:1){nodes{author{login}}}} pageInfo{hasNextPage endCursor}}}}}")
GOOD = {"SUCCESS", "SKIPPED", "NEUTRAL"}
BAD = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}


GH_TIMEOUT = 60   # seconds; a Mac that sleeps mid-tick leaves a gh call hung for tens of minutes


def _run(cmd, timeout=GH_TIMEOUT):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"timed out after {timeout}s")
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or f"exit {out.returncode}")
    return out.stdout


IGNORED_CONTEXTS = set(CFG["ignored_check_contexts"])  # e.g. tide: merge-pool state, PENDING until merge, not a CI check
# Check runs (by name) whose red is not the owner's stall: e.g. an alert scan that is not required on the
# default branch and stays red on known false positives until an admin dismisses them.
IGNORED_CHECK_NAMES = set(CFG.get("ignored_check_names") or ())
# A test copy (a do-not-merge twin opened only to run CI under different settings) is never meant to merge: no pings for it.
TEST_COPY = re.compile(CFG["test_copy_pattern"], re.I) if CFG.get("test_copy_pattern") else None
# A review or comment that carries /lgtm or /approve on its own line is an approval, whatever else it says.
APPROVES = re.compile(r"^\s*/(lgtm|approve)\s*$", re.I | re.M)


def _latest_runs(rollup):
    """A re-run check leaves its cancelled or failed predecessor in the roll-up; keep the latest run per name."""
    latest = {}
    for c in rollup:
        if c.get("__typename") == "CheckRun" and c.get("name"):
            key = ("run", c["name"])
            if key not in latest or (c.get("startedAt") or "") > (latest[key].get("startedAt") or ""):
                latest[key] = c
        else:
            latest[("ctx", c.get("context"), id(c))] = c
    return list(latest.values())


def checks_state(rollup):
    rollup = _latest_runs([c for c in (rollup or []) if c.get("context") not in IGNORED_CONTEXTS
                           and c.get("name") not in IGNORED_CHECK_NAMES])
    if not rollup:
        return "none"
    red = pending = False
    for c in rollup:
        if c.get("__typename") == "StatusContext":
            st = c.get("state")
            if st in ("FAILURE", "ERROR"):
                red = True
            elif st in ("PENDING", "EXPECTED"):
                pending = True
        else:
            if c.get("status") != "COMPLETED":
                pending = True
            elif c.get("conclusion") in BAD:
                red = True
    return "red" if red else "pending" if pending else "green"


AUTOMATION_COMMENTERS = set(CFG.get("automation_commenters") or ())


def _automation(login):
    return login.endswith("[bot]") or login in AUTOMATION_COMMENTERS


def last_activity(pr):
    """The latest real event: a commit, a comment, or a review. updatedAt moves for invisible reasons."""
    events = [c.get("committedDate") for c in pr.get("commits") or []]
    # Automation comments (CI notices, coverage, approval notifiers) aren't work the owner did or must answer,
    # so they don't count as movement; bot *reviews* still do, since findings need a reply.
    events += [c.get("createdAt") for c in pr.get("comments") or [] if not _automation((c.get("author") or {}).get("login") or "")]
    events += [r.get("submittedAt") for r in pr.get("reviews") or []]
    events = [e for e in events if e]
    return max(events) if events else pr.get("updatedAt")


def _rounds(reviews, login):
    """One round per distinct commit the bot reviewed; a duplicate submission on the same commit is not a new round."""
    if not login:                     # no such bot configured
        return 0
    commits = set()
    n = 0
    for r in reviews:
        if ((r.get("author") or {}).get("login")) != login:
            continue
        oid = (r.get("commit") or {}).get("oid")
        if oid is None:
            n += 1
        elif oid not in commits:
            commits.add(oid)
            n += 1
    return n


# Accounts whose reviews are machine output or the operator's own sessions: never a human reviewer's word.
NOT_HUMAN = {l for l in (GATING_BOT, ADVISORY_BOT, "github-actions", *CFG.get("non_human_reviewers", [])) if l}
# Only reviewers with standing on the repo count; anyone else can comment, and their words are untrusted.
TRUSTED_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
SESSION_POST = re.compile(CFG["session_post_pattern"]) if CFG.get("session_post_pattern") else None
BLOCKING = re.compile(r"\bblock(s|ing|er|ers)?\b|\bmust\b|\bbefore (merge|merging|lgtm)\b", re.I)
# "nothing blocks", "no blockers", "non-blocking", "doesn't block": a review saying it does NOT block.
# Removed before BLOCKING is read, so a "must" or a plain "blocks" elsewhere in the body still counts.
NOT_BLOCKING = re.compile(r"\b(?:nothing|no|not|never|doesn'?t|does not|don'?t|won'?t|isn'?t|aren'?t)\s+(?:\w+\s+){0,2}?"
                          r"block(?:s|ing|er|ers)?\b|\bnon-?blocking\b", re.I)


def _blocks(body):
    return bool(BLOCKING.search(NOT_BLOCKING.sub(" ", body)))


def human_blocker(pr):
    """The newest human review or PR comment after the last commit that asks for changes: CHANGES_REQUESTED,
    or a COMMENTED review or plain comment whose body says it blocks.  A body-only blocker has no thread, so the thread count
    reads 0 and the owner would otherwise report the PR lgtm-ready.  Keeps no review text: the result
    reaches an agent session, and quoting a reviewer's words there would be prompt injection."""
    last_commit = max((c.get("committedDate") or "" for c in pr.get("commits") or []), default="")
    # A reviewer's later APPROVED review settles their own earlier ask.
    approved_at = {}
    for r in pr.get("reviews") or []:
        if r.get("state") == "APPROVED":
            login = (r.get("author") or {}).get("login") or ""
            approved_at[login] = max(approved_at.get(login, ""), r.get("submittedAt") or "")
    found = None
    for r in pr.get("reviews") or []:
        login = (r.get("author") or {}).get("login") or ""
        if login in NOT_HUMAN or login.endswith("[bot]"):
            continue
        if r.get("authorAssociation") not in TRUSTED_ASSOCIATIONS:
            continue
        at = r.get("submittedAt") or ""
        if at <= last_commit:
            continue
        body = r.get("body") or ""
        if APPROVES.search(body):
            continue
        if approved_at.get(login, "") > at:
            continue
        if r.get("state") == "CHANGES_REQUESTED" or (r.get("state") == "COMMENTED" and _blocks(body)):
            if found is None or at > found["at"]:
                found = {"login": login, "at": at, "state": r.get("state"), "url": pr.get("url")}
    # A reviewer can also block in a plain PR comment, which has no review state and no thread.
    for c in pr.get("comments") or []:
        login = (c.get("author") or {}).get("login") or ""
        if login in NOT_HUMAN or login.endswith("[bot]"):
            continue
        at = c.get("createdAt") or ""
        if at <= last_commit or c.get("authorAssociation") not in TRUSTED_ASSOCIATIONS:
            continue
        body = c.get("body") or ""
        if (SESSION_POST and SESSION_POST.search(body)) or APPROVES.search(body) or not _blocks(body):
            continue
        if approved_at.get(login, "") > at:
            continue
        if found is None or at > found["at"]:
            found = {"login": login, "at": at, "state": "COMMENT", "url": pr.get("url")}
    return found


# Logins whose reply on a thread means the owner side answered it (e.g. the account the sessions post as);
# the PR's author always counts.
ANSWERERS = set(CFG.get("thread_answerers") or ())


def _threads(unresolved, author):
    """(unresolved, unanswered).  fetch_unresolved gives the last commenter of each open thread; a thread whose
    last word is the owner's (or a session's) is answered and waits on the reviewer, not the owner."""
    if isinstance(unresolved, dict):
        last = unresolved.get("last_logins") or []
        mine = ANSWERERS | ({author} if author else set())
        return unresolved.get("unresolved", len(last)), sum(1 for l in last if l not in mine)
    return unresolved, unresolved


def _test_copy(pr):
    return bool(TEST_COPY and (TEST_COPY.search(pr.get("title") or "") or TEST_COPY.search(pr.get("headRefName") or "")))


def classify_pr(pr, unresolved):
    labels = {l["name"] for l in pr.get("labels", [])}
    reviews = pr.get("reviews", [])
    author = (pr.get("author") or {}).get("login")
    unresolved, unanswered = _threads(unresolved, author)
    return {
        "title": pr.get("title"),
        "author": author,
        "head": (pr.get("headRefOid") or "")[:8] or None,
        "branch": pr.get("headRefName"),
        "url": pr.get("url"),
        "state": pr.get("state"),
        "draft": bool(pr.get("isDraft")),
        "mergeable": pr.get("mergeable"),
        "checks": checks_state(pr.get("statusCheckRollup") or []),
        "unresolved_threads": unresolved,
        "unanswered_threads": unanswered,
        "test_copy": _test_copy(pr),
        "rounds": _rounds(reviews, GATING_BOT),
        "advisory_rounds": _rounds(reviews, ADVISORY_BOT),
        # Prow repos use do-not-merge/hold; iris's auto-merge uses a plain `hold` label
        "hold": "do-not-merge/hold" in labels or "hold" in labels,
        "lgtm": "lgtm" in labels,
        "approved": "approved" in labels,
        "reviewers": [r.get("login") or r.get("name") for r in pr.get("reviewRequests", [])],
        "last_activity": last_activity(pr),
        "updated_at": pr.get("updatedAt"),
        "human_blocker": human_blocker(pr),
    }


def compute_drift(row):
    b = row.get("owner_belief")
    if not b:
        return None
    parts = []
    if b.get("rounds") is not None and row.get("rounds") is not None and b["rounds"] != row["rounds"]:
        parts.append(f"owner says rounds {b['rounds']}, GitHub {row['rounds']}")
    if b.get("threads") is not None and row.get("unresolved_threads") is not None and b["threads"] != row["unresolved_threads"]:
        parts.append(f"owner says threads {b['threads']}, GitHub {row['unresolved_threads']}")
    if b.get("hold") is not None and row.get("hold") is not None and b["hold"] != row["hold"]:
        parts.append("owner says hold, GitHub has no hold" if b["hold"] else "owner says no hold, GitHub has hold")
    return "; ".join(parts) or None


def fetch_pr(number):
    return json.loads(_run(["gh", "pr", "view", str(number), "-R", REPO, "--json", PR_FIELDS]))


def _graphql_threads(variables):
    cmd = ["gh", "api", "graphql", "-f", f"query={THREADS_QUERY}"]
    for k, v in variables.items():
        if v is not None:
            cmd += ["-F" if isinstance(v, int) else "-f", f"{k}={v}"]
    return json.loads(_run(cmd))


def fetch_unresolved(number, graphql=_graphql_threads):
    owner, name = REPO.split("/")
    after, last = None, []
    while True:
        out = graphql({"o": owner, "r": name, "n": number, "after": after})
        threads = out["data"]["repository"]["pullRequest"]["reviewThreads"]
        for t in threads["nodes"]:
            if t["isResolved"]:
                continue
            nodes = (t.get("comments") or {}).get("nodes") or []
            last.append(((nodes[-1].get("author") or {}).get("login") or "") if nodes else "")
        if not threads["pageInfo"]["hasNextPage"]:
            return {"unresolved": len(last), "last_logins": last}
        after = threads["pageInfo"]["endCursor"]


def _numbers(extra):
    # gh pr list returns 30 by default, which silently drops the oldest PRs of a busy search
    out = _run(["gh", "pr", "list", "-R", REPO, "--state", "open", "--limit", "200", *extra, "--json", "number", "--jq", ".[].number"])
    return [int(x) for x in out.split()]


LIST_CMDS = {name: (lambda extra=extra: _numbers(extra)) for name, extra in CFG["scope_queries"].items()}


def scope_numbers(state, list_cmds=LIST_CMDS):
    """Every PR to snapshot. Also records on each PR row which searches found it (`scopes`), for the dashboard's
    groups. A search that fails leaves every row's mark for it as it was."""
    nums = {int(n) for n in state["prs"]}
    for name, fn in list_cmds.items():
        try:
            hits = set(fn())
        except RuntimeError as e:
            print(f"scope list failed: {e}", file=sys.stderr)
            continue
        nums |= hits
        for n in hits:
            S.pr(state, n)
        for n, row in state["prs"].items():
            marks = [s for s in (row["scopes"] or []) if s != name]
            row["scopes"] = marks + [name] if int(n) in hits else marks
    return nums


NOT_A_PR = "NOT_A_PR"
DONE_STATES = ("MERGED", "CLOSED")
NOT_A_PR_ERROR = "Could not resolve to a PullRequest"
MERGEABLE_RETRY_WAIT = 5   # seconds; GitHub computes mergeability lazily, so the first read after main moves says UNKNOWN


def snapshot(state, numbers, fetch_pr=fetch_pr, fetch_unresolved=fetch_unresolved, now=None, sleep=time.sleep):
    now = now or S.now_iso()
    result = {"updated": [], "errors": {}}
    for n in sorted(numbers):
        row = S.pr(state, n)
        if row.get("state") == NOT_A_PR:     # an issue number a report cited; GitHub said so once, stop asking
            continue
        if row.get("state") in DONE_STATES and not row.get("scopes"):
            continue                         # merged or closed and no open-PR search found it again: nothing changes
            # (re-reading hundreds of merged rows every tick trips GitHub's secondary rate limit)
        try:
            prev = row.get("rounds")
            row.update(classify_pr(fetch_pr(n), fetch_unresolved(n)))
            row["rounds_prev"] = prev
            row["snapshot_error"] = None
            row["drift"] = compute_drift(row)
            result["updated"].append(n)
        except Exception as e:  # keep the old row, record why
            if NOT_A_PR_ERROR in str(e):
                row["state"] = NOT_A_PR
                row["snapshot_error"] = None
                continue
            row["snapshot_error"] = str(e)
            result["errors"][n] = str(e)
    _retry_unknown_mergeable(state, result["updated"], fetch_pr, sleep)
    state["updated"] = now
    return result


def _retry_unknown_mergeable(state, numbers, fetch_pr, sleep):
    """The first read asked GitHub to compute mergeability; one re-read after a short wait usually has it."""
    unknown = [n for n in numbers
               if state["prs"][str(n)].get("state") == "OPEN" and state["prs"][str(n)].get("mergeable") == "UNKNOWN"]
    if not unknown:
        return
    sleep(MERGEABLE_RETRY_WAIT)
    for n in unknown:
        try:
            value = fetch_pr(n).get("mergeable")
        except Exception:
            continue
        if value:
            state["prs"][str(n)]["mergeable"] = value


BRANCH_PR_FIELDS = "number,state,headRefName,headRefOid,headRepositoryOwner,url,updatedAt"


def _pick(candidates):
    """Several PRs can share a branch name over time: the open one wins, else the newest."""
    return max(candidates, key=lambda p: (p["state"] == "OPEN", p.get("updatedAt") or "")) if candidates else None


def branch_prs(rows, run=_run):
    """PRs for worktree branches: {(repo, branch): pr}, plus errors keyed by repo (the list failed) or (repo, branch).

    One `--author @me` list per repo covers most branches; a per-branch query covers PRs someone else opened.
    A PR only matches when its head is on the worktree's fork, so another person's same-named branch never does.
    """
    found, errors = {}, {}
    by_repo = {}
    for r in rows:
        by_repo.setdefault(r["repo"], {})[r["branch"]] = r.get("fork_owner")

    def matches(p, branch, owner):
        head_owner = (p.get("headRepositoryOwner") or {}).get("login")
        return p.get("headRefName") == branch and (owner is None or head_owner is None or head_owner.lower() == owner.lower())

    def row(repo, p):
        return {"repo": repo, "number": p["number"], "state": p["state"], "url": p.get("url"), "head_oid": p.get("headRefOid")}

    for repo, branches in by_repo.items():
        try:
            mine = json.loads(run(["gh", "pr", "list", "-R", repo, "--state", "all", "--author", "@me",
                                   "--limit", "200", "--json", BRANCH_PR_FIELDS]))
        except (RuntimeError, ValueError) as e:
            errors[repo] = str(e)
            continue
        for branch, owner in branches.items():
            hit = _pick([p for p in mine if matches(p, branch, owner)])
            if hit is None:
                try:
                    hit = _pick([p for p in json.loads(run(["gh", "pr", "list", "-R", repo, "--state", "all", "--head", branch,
                                                            "--json", BRANCH_PR_FIELDS])) if matches(p, branch, owner)])
                except (RuntimeError, ValueError) as e:
                    errors[(repo, branch)] = str(e)
                    continue
            if hit:
                found[(repo, branch)] = row(repo, hit)
    return found, errors


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default=str(Path(__file__).parent / "state.json"))
    ap.add_argument("numbers", nargs="*", type=int)
    a = ap.parse_args(argv)
    state = S.load_state(a.state)
    nums = set(a.numbers) or scope_numbers(state)
    result = snapshot(state, nums)
    S.save_state(state, a.state)
    print(json.dumps(result))
    return 1 if result["errors"] and not result["updated"] else 0


if __name__ == "__main__":
    sys.exit(main())
