# overseer/tests/test_signals.py
import signals as X
import state as S

T0 = "2026-10-01T18:00:00Z"
T_PLUS_70M = "2026-10-01T19:10:00Z"
T_PLUS_3H = "2026-10-01T21:00:00Z"
T_PLUS_2D = "2026-10-03T18:00:00Z"


def base():
    s = S.empty_state()
    row = S.session(s, "worker-1")
    row.update(status="working", roster_status="idle", cadence_min=30, last_report=T0, last_activity=T0, prs=[5])
    p = S.pr(s, 5)
    p.update(owner="worker-1", state="OPEN", checks="green", unresolved_threads=0, rounds=2,
             reviewers=["x"], last_activity=T0, last_owner_report=T0)
    return s


def types(actions, t):
    return [a for a in actions if a["type"] == t]


def test_quiet_state_yields_nothing():
    assert X.compute_actions(base(), T0) == []


def test_intro_for_session_never_poked_and_never_reported():
    s = base()
    S.session(s, "worker-2").update(roster_status="idle")
    a = types(X.compute_actions(s, T0), "INTRO")
    assert [x["session"] for x in a] == ["worker-2"]


def test_silent_past_twice_cadence_while_pr_moved_pings():
    s = base()
    s["prs"]["5"]["last_activity"] = "2026-10-01T18:30:00Z"   # moved after the last report
    a = types(X.compute_actions(s, T_PLUS_70M), "PING")
    assert len(a) == 1 and a[0]["session"] == "worker-1" and a[0]["ladder"] == 1


def test_silent_but_pr_unmoved_does_not_ping():
    assert types(X.compute_actions(base(), T_PLUS_70M), "PING") == []


def test_ladder_escalates_to_attention_on_third_pass():
    s = base()
    s["prs"]["5"]["last_activity"] = "2026-10-01T18:30:00Z"
    s["sessions"]["worker-1"]["ladder"] = 2
    s["sessions"]["worker-1"]["last_poke"] = T0
    a = X.compute_actions(s, T_PLUS_3H)
    att = types(a, "ATTENTION")
    assert len(att) == 1 and att[0]["kind"] == "stalled"
    assert types(a, "PING") == []


def test_round_cap_stops_once():
    s = base()
    s["prs"]["5"].update(rounds=6, rounds_prev=5)
    a = X.compute_actions(s, T0)
    assert [x["type"] for x in a] == ["STOP", "ATTENTION"]
    assert a[1]["kind"] == "drift-check"
    S.add_attention(s, "worker-1", "drift-check", 5, "x", T0)
    assert X.compute_actions(s, T0) == []     # already open: no repeat


def test_red_check_pings_then_attention():
    s = base()
    s["prs"]["5"].update(checks="red", last_activity=T0)
    s["sessions"]["worker-1"]["last_report"] = "2026-10-01T17:00:00Z"
    a = X.compute_actions(s, T_PLUS_70M)
    assert types(a, "PING") and types(a, "PING")[0]["kind"] == "red"
    s["sessions"]["worker-1"]["ladder"] = 2
    a = X.compute_actions(s, T_PLUS_3H)
    assert [x["kind"] for x in types(a, "ATTENTION")] == ["red"]


def test_untouched_threads_two_hours_with_silent_owner():
    s = base()
    s["prs"]["5"].update(unresolved_threads=3, last_activity=T0)
    s["sessions"]["worker-1"]["last_report"] = T0
    assert types(X.compute_actions(s, T_PLUS_70M), "PING") == []
    a = types(X.compute_actions(s, T_PLUS_3H), "PING")
    assert a and a[0]["kind"] == "threads"


def test_no_reviewer_for_a_day_advises():
    s = base()
    s["prs"]["5"].update(reviewers=[], last_activity=T0)
    s["sessions"]["worker-1"]["status"] = "waiting-review"
    assert types(X.compute_actions(s, T_PLUS_3H), "ADVICE") == []
    a = types(X.compute_actions(s, T_PLUS_2D), "ADVICE")
    assert a and a[0]["kind"] == "no-reviewer"


def test_gone_and_waiting_sessions_are_not_pinged():
    s = base()
    s["prs"]["5"]["last_activity"] = "2026-10-01T18:30:00Z"
    s["sessions"]["worker-1"]["roster_status"] = "waiting"
    assert types(X.compute_actions(s, T_PLUS_70M), "PING") == []
    s["sessions"]["worker-1"]["roster_status"] = "gone"
    assert types(X.compute_actions(s, T_PLUS_70M), "PING") == []


def test_a_session_back_by_report_is_escalated_like_a_live_one():
    s = base()
    s["prs"]["5"]["last_activity"] = "2026-10-01T18:30:00Z"
    s["sessions"]["worker-1"].update(roster_status="gone", gone_since="2026-10-01T17:00:00Z")
    assert S.is_live(s, "worker-1")
    assert types(X.compute_actions(s, T_PLUS_70M), "PING") != []


def test_apply_actions_bumps_ladder_and_opens_items():
    s = base()
    s["prs"]["5"]["last_activity"] = "2026-10-01T18:30:00Z"
    acts = X.compute_actions(s, T_PLUS_70M)
    new = X.apply_actions(s, acts, T_PLUS_70M)
    assert s["sessions"]["worker-1"]["ladder"] == 1
    assert s["sessions"]["worker-1"]["last_poke"] == T_PLUS_70M
    assert new == []
    s["sessions"]["worker-1"]["ladder"] = 2
    acts = X.compute_actions(s, T_PLUS_3H)
    new = X.apply_actions(s, acts, T_PLUS_3H)
    assert [i["kind"] for i in new] == ["stalled"]
    assert s["sessions"]["worker-1"]["ladder"] == 3


def test_overseer_never_acts_on_itself():
    s = base()
    s["overseer"]["session"] = "worker-65"
    S.session(s, "worker-65").update(roster_status="busy")
    assert [a for a in X.compute_actions(s, T0) if a["session"] == "worker-65"] == []


def test_round_cap_already_past_on_first_sight_is_not_a_stop():
    s = base()
    s["prs"]["5"].update(rounds=15, rounds_prev=None)       # first snapshot: inherited history
    assert X.compute_actions(s, T0) == []
    s["prs"]["5"].update(rounds=15, rounds_prev=15)         # unchanged past the cap: quiet
    assert X.compute_actions(s, T0) == []
    s["prs"]["5"].update(rounds=16, rounds_prev=15)         # another round past the cap: the spiral continues
    assert [x["type"] for x in X.compute_actions(s, T0)] == ["STOP", "ATTENTION"]


def test_no_intro_until_a_session_has_lived_five_minutes():
    s = base()
    S.session(s, "worker-new").update(roster_status="busy", started_at="2026-10-01T17:58:00Z")
    assert types(X.compute_actions(s, T0), "INTRO") == []                      # 2 minutes old
    s["sessions"]["worker-new"]["started_at"] = "2026-10-01T17:50:00Z"
    assert [a["session"] for a in types(X.compute_actions(s, T0), "INTRO")] == ["worker-new"]


def test_introd_session_that_never_reports_is_still_escalated():
    s = base()
    row = s["sessions"]["worker-1"]
    row.update(last_report=None, last_poke=T0, cadence_min=None, status=None)
    s["prs"]["5"].update(checks="red", last_activity=T0)
    a = types(X.compute_actions(s, T_PLUS_3H), "PING")
    assert a and a[0]["kind"] == "red" and a[0]["ladder"] == 1


def test_waiting_review_with_clean_pr_is_not_pinged_as_stalled():
    s = base()
    s["sessions"]["worker-1"]["status"] = "waiting-review"
    s["prs"]["5"].update(last_activity="2026-10-01T18:30:00Z", checks="pending", unresolved_threads=0)
    assert types(X.compute_actions(s, T_PLUS_3H), "PING") == []           # parked on a human; Tide/label churn is not a reason to ping
    s["prs"]["5"]["unresolved_threads"] = 2
    assert types(X.compute_actions(s, T_PLUS_3H), "PING") != []           # a new thread is


def test_review_minder_owned_prs_get_no_cap_stop():
    s = base()
    s["sessions"]["worker-1"]["role"] = "review-minder"
    s["prs"]["5"].update(rounds=7, rounds_prev=6)
    assert [a["type"] for a in X.compute_actions(s, T0)] == []          # it reviews the PR; the author drives the rounds


def test_pr_with_lgtm_and_nothing_open_is_not_a_stall_whatever_the_status_word():
    s = base()
    s["prs"]["5"].update(last_activity="2026-10-01T18:30:00Z", checks="green", unresolved_threads=0, lgtm=True)
    s["sessions"]["worker-1"]["status"] = "working"
    assert types(X.compute_actions(s, T_PLUS_3H), "PING") == []     # Tide owns it; the owner has nothing to do


def test_held_pr_threads_are_not_a_stall():
    s = base()
    s["prs"]["5"].update(unresolved_threads=3, last_activity=T0, hold=True)
    s["sessions"]["worker-1"]["last_report"] = T0
    assert types(X.compute_actions(s, T_PLUS_3H), "PING") == []     # a /hold parks the PR on purpose; its threads wait with it


def test_review_minder_is_not_pinged_for_an_authors_threads():
    s = base()
    s["prs"]["5"].update(unresolved_threads=2, last_activity=T0)
    s["sessions"]["worker-1"]["last_report"] = T0
    s["sessions"]["worker-1"]["role"] = "review-minder"
    assert [a for a in types(X.compute_actions(s, T_PLUS_3H), "PING") if a["kind"] == "threads"] == []


def test_snoozed_red_stays_quiet_until_the_head_changes():
    s = base()
    s["prs"]["5"].update(checks="red", head="aaaaaaaa", last_activity=T0)
    s["sessions"]["worker-1"].update(last_report=T0, ladder=2)
    S.snooze(s, "worker-1", "red", 5)          # pins the current head
    assert [a for a in X.compute_actions(s, T_PLUS_3H) if a["kind"] == "red"] == []
    s["prs"]["5"]["head"] = "bbbbbbbb"
    a = [a for a in X.compute_actions(s, T_PLUS_3H) if a["kind"] == "red"]
    assert a and a[0]["type"] == "ATTENTION"
    assert S.attention_id("worker-1", "red", 5) not in s.get("snoozed", {})


def test_snoozed_red_does_not_hide_a_silent_owner():
    # a red snoozed as stale used to end the check chain, so hours of owner silence after the PR moved never pinged
    s = base()
    s["prs"]["5"].update(checks="red", head="aaaaaaaa", last_activity="2026-10-01T18:05:00Z")   # moved after the report
    S.snooze(s, "worker-1", "red", 5)
    acts = X.compute_actions(s, T_PLUS_3H)
    assert [a for a in acts if a["kind"] == "red"] == []
    assert [a for a in acts if a["kind"] == "stalled" and a["pr"] == 5]


def test_snoozed_no_reviewer_advice_stays_quiet():
    s = base()
    s["prs"]["5"].update(reviewers=[], last_activity=T0, head="aaaaaaaa")
    s["sessions"]["worker-1"]["status"] = "waiting-review"
    assert types(X.compute_actions(s, T_PLUS_2D), "ADVICE")
    S.snooze(s, "worker-1", "no-reviewer", 5)
    assert types(X.compute_actions(s, T_PLUS_2D), "ADVICE") == []


def test_no_reviewer_advice_skips_a_pr_that_already_has_lgtm():
    s = base()
    s["prs"]["5"].update(reviewers=[], last_activity=T0, lgtm=True)
    s["sessions"]["worker-1"]["status"] = "waiting-review"
    assert types(X.compute_actions(s, T_PLUS_2D), "ADVICE") == []


def test_conflicting_pr_pings_once_the_owner_is_silent_an_hour_even_when_held():
    s = base()
    s["prs"]["5"].update(mergeable="CONFLICTING", hold=True)
    assert X.compute_actions(s, "2026-10-01T18:30:00Z") == []          # owner reported half an hour ago
    a = types(X.compute_actions(s, T_PLUS_70M), "PING")
    assert a and a[0]["kind"] == "conflict" and "rule 22" in a[0]["reason"]


def test_review_minder_is_not_pinged_for_another_authors_conflict():
    s = base()
    s["prs"]["5"].update(mergeable="CONFLICTING")
    s["sessions"]["worker-1"]["role"] = "review-minder"
    assert types(X.compute_actions(s, T_PLUS_70M), "PING") == []


def _owner(s):
    return next(iter(s["sessions"].values()))


def test_draft_pr_gets_no_reviewer_advice():
    s = base()
    s["prs"]["5"].update(reviewers=[], last_activity=T0, draft=True)
    _owner(s)["status"] = "waiting-review"
    assert types(X.compute_actions(s, T_PLUS_2D), "ADVICE") == []


def test_draft_pr_conflict_is_not_pinged():
    s = base()
    s["prs"]["5"].update(mergeable="CONFLICTING", draft=True, last_activity=T0)
    _owner(s)["last_report"] = T0
    assert [a for a in types(X.compute_actions(s, T_PLUS_3H), "PING") if a["kind"] == "conflict"] == []


def test_draft_pr_red_is_not_pinged():
    s = base()
    s["prs"]["5"].update(checks="red", draft=True, last_activity=T0)
    _owner(s)["last_report"] = T0
    assert [a for a in types(X.compute_actions(s, T_PLUS_3H), "PING") if a["kind"] == "red"] == []


def test_idle_loop_session_without_prs_is_not_pinged():
    s = base()
    row = _owner(s)
    row.update(prs=[], driver="loop")
    del s["prs"]["5"]
    stalled = [a for a in X.compute_actions(s, T_PLUS_3H) if a["kind"] == "stalled"]
    assert stalled == []
    row["driver"] = "manual"
    stalled = [a for a in X.compute_actions(s, T_PLUS_3H) if a["kind"] == "stalled"]
    assert stalled


HB = {"login": "reviewer-1", "at": "2026-10-01T18:10:00Z", "state": "COMMENTED", "url": "https://github.com/acme/widget/pull/5"}


def test_human_blocker_advises_once_after_the_bots_are_done():
    s = base()
    s["prs"]["5"].update(human_blocker=HB, reviewers=["reviewer-1"])
    acts = [a for a in X.compute_actions(s, T0) if a["kind"] == "human-review"]
    assert len(acts) == 1 and "reviewer-1" in acts[0]["reason"]
    X.apply_actions(s, acts, T0)
    assert [a for a in X.compute_actions(s, T0) if a["kind"] == "human-review"] == []   # once per review


def test_human_blocker_waits_for_the_bots():
    s = base()
    s["prs"]["5"].update(human_blocker=HB, reviewers=[])
    _owner(s)["status"] = "working"
    assert [a for a in X.compute_actions(s, T0) if a["kind"] == "human-review"] == []
    _owner(s)["status"] = "waiting-review"
    assert [a for a in X.compute_actions(s, T0) if a["kind"] == "human-review"]


def test_human_blocker_on_a_draft_is_not_advised():
    s = base()
    s["prs"]["5"].update(human_blocker=HB, reviewers=["reviewer-1"], draft=True)
    assert [a for a in X.compute_actions(s, T0) if a["kind"] == "human-review"] == []


def test_no_reviewer_advice_fires_once_per_head():
    s = base()
    s["prs"]["5"].update(reviewers=[], last_activity=T0, head="aaaaaaaa")
    s["sessions"]["worker-1"]["status"] = "waiting-review"
    a = types(X.compute_actions(s, T_PLUS_2D), "ADVICE")
    assert a and a[0]["kind"] == "no-reviewer"
    X.apply_actions(s, a, T_PLUS_2D)
    assert types(X.compute_actions(s, T_PLUS_2D), "ADVICE") == []      # sent for this head already
    s["prs"]["5"]["head"] = "bbbbbbbb"
    assert types(X.compute_actions(s, T_PLUS_2D), "ADVICE")            # a new head can earn it again


def test_answered_threads_do_not_ping():
    s = base()
    s["prs"]["5"].update(unresolved_threads=3, unanswered_threads=0, last_activity=T0)
    assert types(X.compute_actions(s, T_PLUS_3H), "PING") == []
    s["prs"]["5"]["unanswered_threads"] = 1
    a = types(X.compute_actions(s, T_PLUS_3H), "PING")
    assert a and a[0]["kind"] == "threads" and "1 unanswered" in a[0]["reason"]


def test_test_copy_pr_never_pings():
    s = base()
    s["prs"]["5"].update(checks="red", test_copy=True, last_activity=T0)
    s["sessions"]["worker-1"]["last_report"] = "2026-10-01T17:00:00Z"
    assert [a for a in X.compute_actions(s, T_PLUS_3H) if a.get("pr") == 5] == []   # session-level silence still counts


def test_a_cap_hold_author_at_the_round_cap_gets_one_hold_per_round_count(monkeypatch):
    monkeypatch.setattr(X, "CAP_HOLD_AUTHORS", {"pr-bot"})     # config cap_hold_authors
    s = base()
    s["prs"]["77"] = {**S._pr_row(), "author": "pr-bot", "state": "OPEN", "rounds": 5, "hold": False}
    assert not [a for a in X.compute_actions(s, T_PLUS_3H) if a["type"] == "HOLD"]     # round 5: no hold yet
    s["prs"]["77"]["rounds"] = 6
    a = [x for x in X.compute_actions(s, T_PLUS_3H) if x["pr"] == 77]
    assert [x["type"] for x in a] == ["HOLD", "ATTENTION"] and a[0]["kind"] == "cap-hold"
    X.apply_actions(s, a, T_PLUS_3H)
    assert not [x for x in X.compute_actions(s, T_PLUS_3H) if x["type"] == "HOLD"]     # sent for round 6
    s["prs"]["77"].update(rounds=7)                                                     # the human released a round
    assert [x for x in X.compute_actions(s, T_PLUS_3H) if x["type"] == "HOLD"]
    s["prs"]["77"].update(hold=True)
    assert not [x for x in X.compute_actions(s, T_PLUS_3H) if x["type"] == "HOLD"]     # already held


def test_cap_hold_skips_other_authors_and_drafts(monkeypatch):
    monkeypatch.setattr(X, "CAP_HOLD_AUTHORS", {"pr-bot"})
    s = base()
    s["prs"]["78"] = {**S._pr_row(), "author": "someone", "state": "OPEN", "rounds": 9}
    s["prs"]["79"] = {**S._pr_row(), "author": "pr-bot", "state": "OPEN", "rounds": 9, "draft": True}
    assert not [x for x in X.compute_actions(s, T_PLUS_3H) if x["type"] == "HOLD"]


def test_no_cap_hold_unless_authors_are_configured():
    s = base()
    s["prs"]["77"] = {**S._pr_row(), "author": "pr-bot", "state": "OPEN", "rounds": 9}
    assert not [x for x in X.compute_actions(s, T_PLUS_3H) if x["type"] == "HOLD"]


def test_planner_idle_in_roster_is_not_stalled_but_a_dev_is():
    for role, expected in (("planner", 0), ("dev", 1)):
        s = S.empty_state()
        S.session(s, "worker-x").update(role=role, status="working", roster_status="idle", cadence_min=30,
                                        last_report=T0, last_activity=T0)
        assert len(types(X.compute_actions(s, T_PLUS_3H), "PING")) == expected


def test_green_untouched_draft_pings_its_owner():
    s = base()
    s["sessions"]["worker-1"].update(status="waiting-review", last_report=T_PLUS_3H)
    s["prs"]["5"].update(draft=True, last_activity=T0)
    a = types(X.compute_actions(s, "2026-10-01T21:10:00Z"), "PING")
    assert a and a[0]["kind"] == "draft-stuck" and a[0]["pr"] == 5


def test_draft_stuck_ignores_held_red_threaded_and_fresh_drafts():
    for change in ({"hold": True}, {"checks": "red"}, {"unresolved_threads": 1}, {"last_activity": "2026-10-01T20:30:00Z"}):
        s = base()
        s["sessions"]["worker-1"].update(status="waiting-review", last_report=T_PLUS_3H)
        s["prs"]["5"].update(draft=True, **change)
        assert not [a for a in X.compute_actions(s, "2026-10-01T21:10:00Z") if a["kind"] == "draft-stuck"], change


def _idle_team(planner_report=T0, dev_report=T0):
    s = S.empty_state()
    S.session(s, "worker-dev-a").update(role="dev", status="idle", roster_status="idle", last_report=dev_report)
    S.session(s, "worker-planner").update(role="planner", status="working", roster_status="idle", last_report=planner_report)
    return s


def test_idle_dev_and_silent_planner_pings_the_planner():
    a = [x for x in X.compute_actions(_idle_team(), T_PLUS_3H) if x["kind"] == "pipeline-idle"]
    assert len(a) == 1 and a[0]["session"] == "worker-planner" and a[0]["type"] == "PING" and "worker-dev-a" in a[0]["reason"]


def test_pipeline_idle_stays_quiet_when_the_planner_just_reported_or_the_dev_has_work():
    assert not [x for x in X.compute_actions(_idle_team(planner_report="2026-10-01T20:30:00Z"), T_PLUS_3H) if x["kind"] == "pipeline-idle"]
    s = _idle_team()
    S.pr(s, 9).update(owner="worker-dev-a", state="OPEN", checks="red", unresolved_threads=0, last_activity=T0)
    assert not [x for x in X.compute_actions(s, T_PLUS_3H) if x["kind"] == "pipeline-idle"]
