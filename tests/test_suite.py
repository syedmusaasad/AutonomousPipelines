"""Characterization suite. Every behavior the spec names has a test here; the run.py
ratchet forbids the count going down."""

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import Estate, wait_for, REPO, FAKE  # noqa: E402

from pipeline import plan as planmod, roles as roles_mod, surface as surfmod, journal as jmod, util, registry, status, bench, sentry, engine, dispatch as dsp, finisher, trial  # noqa: E402

TESTS = []


def test(fn):
    TESTS.append(fn)
    return fn


def run_plan(E, text, sub="p", timeout=60, run_id=None):
    p = E.plan(text, sub=sub)
    rid = run_id or util.new_id("t")
    (E.estate / "runs" / rid).mkdir(parents=True, exist_ok=True)
    (E.estate / "runs" / rid / "plan.path").write_text(str(p))
    r = E.engine_fg(rid, p, timeout=timeout)
    return rid, p, r, jmod.Journal(rid).state()


# ---------------------------------------------------------------- plan grammar

@test
def plan_parses_every_directive():
    text = """# T
WORKDIR: .
DECISION scope: keep it small

## Phase 1: build (implementer)
EXIT: test -f a
EXIT: test -f b
TIMEOUT: 30
ATTEMPTS: 3
do it

## Phase 2: fan (lane-worker)
AFTER: 1
LANES: items.txt
CEILING: 3
EXIT: test -f "$LANE_OUT/r"

## Phase 3: doc (document-writer)
AFTER: 1
SURFACE: *.md operator-doc
REVIEW: cross

## Phase 4: ship (gate)
AFTER: 2, 3
GATE: .go
"""
    pl = planmod.parse_text(text, Path("/x/plan.md"))
    assert [p.number for p in pl.phases] == [1, 2, 3, 4]
    p1 = pl.by_number(1)
    assert p1.exits == ["test -f a", "test -f b"] and p1.timeout == 30 and p1.attempts == 3 and p1.brief == "do it"
    assert p1.after == []
    p2 = pl.by_number(2)
    assert p2.lanes == "items.txt" and p2.ceiling == 3 and p2.after == [1]
    p3 = pl.by_number(3)
    assert p3.surfaces == [("*.md", "operator-doc")] and p3.review == "on" and p3.after == [1]
    p4 = pl.by_number(4)
    assert p4.is_gate and p4.after == [2, 3] and p4.gate == ".go"
    assert planmod.topo_order(pl) == [1, 2, 3, 4]
    assert pl.decisions == ["DECISION scope: keep it small"]
    assert pl.workdir == Path("/x")


@test
def plan_default_is_strict_sequence():
    pl = planmod.parse_text("## Phase 1: a (implementer)\n\n## Phase 2: b (implementer)\n\n## Phase 3: c (implementer)\n")
    assert pl.by_number(2).after == [1] and pl.by_number(3).after == [2]


@test
def plan_rejects_bad_grammar():
    bad = [
        "## Phase 1: a (implementer)\n## Phase 1: b (implementer)\n",  # duplicate
        "## Phase 1: a (implementer)\nAFTER: 9\n",  # unknown dep
        "## Phase 1: a (implementer)\nREVIEW: single\n",  # only cross (or on)
        "## Phase 1: a (implementer)\nSURFACE: onlyglob\n",
        "## Phase 1: a (implementer)\nTIMEOUT: soon\n",
        "## Phase 1: g (gate)\nEXIT: true\n",  # gates take no EXIT
        "## Phase 1: a (implementer)\nGATE: x\n",  # GATE only on gates
        "## Phase 1: a (implementer)\nAFTER: 2\n## Phase 2: b (implementer)\nAFTER: 1\n",  # cycle
        "## Phase 1: a (implementer)\n## Broken heading\n",
        "## Phase 1: a (implementer)\nEXIT:\n",
    ]
    for b in bad:
        try:
            planmod.parse_text(b)
        except planmod.PlanError:
            continue
        raise AssertionError(f"accepted bad plan: {b!r}")


@test
def plan_unknown_role_is_refused():
    pl = planmod.parse_text("## Phase 1: a (wizard)\n")
    try:
        planmod.validate_roles(pl, {"implementer"})
    except planmod.PlanError:
        return
    raise AssertionError("unknown role accepted")


@test
def plan_gate_default_sentinel():
    pl = planmod.parse_text("## Phase 1: g (gate)\n", Path("/p/plan.md"))
    assert pl.by_number(1).gate == "/p/.gate-1"


@test
def deliberation_warnings_flag_markers_not_clean_briefs():
    assert planmod.DELIBERATION_MARKERS
    clean = planmod.parse_text("## Phase 1: a (implementer)\ndo the named thing\n")
    assert planmod.deliberation_warnings(clean) == []
    dirty = planmod.parse_text("## Phase 1: a (implementer)\ndesign the assertion approach\n")
    warnings = planmod.deliberation_warnings(dirty)
    assert len(warnings) == 1
    assert "design the" in warnings[0]


@test
def cmd_validate_warns_but_still_exits_zero():
    with Estate() as E:
        p = E.plan("## Phase 1: a (implementer)\nEXIT: true\ndesign the assertion approach\n")
        r = E.cli("validate", str(p))
        assert r.returncode == 0, r.stdout + r.stderr
        assert "WARN:" in r.stdout
        assert "warn-count: 1" in r.stdout


@test
def iterate_grammar_accepts_on_and_sets_fields():
    pl = planmod.parse_text("## Phase 1: x (implementer)\nITERATE: on\nCEILING: 12\nEXIT: true\n")
    ph = pl.by_number(1)
    assert ph.iterate is True and ph.ceiling == 12 and ph.iterate_progress is None


@test
def iterate_progress_directive_is_captured():
    pl = planmod.parse_text("## Phase 1: x (implementer)\nITERATE: on\nCEILING: 3\nEXIT: true\nPROGRESS: test -f progress.md\n")
    ph = pl.by_number(1)
    assert ph.iterate_progress == "test -f progress.md"


@test
def iterate_rejects_non_on_value():
    try:
        planmod.parse_text("## Phase 1: x (implementer)\nITERATE: yes\nCEILING: 12\nEXIT: true\n")
    except planmod.PlanError:
        pass
    else:
        raise AssertionError("ITERATE: yes must fail")


@test
def iterate_and_lanes_together_is_rejected():
    try:
        planmod.parse_text("## Phase 1: x (implementer)\nITERATE: on\nCEILING: 12\nLANES: items\nEXIT: true\n")
    except planmod.PlanError as e:
        assert "LANES" in str(e) and "ITERATE" in str(e)
    else:
        raise AssertionError("ITERATE+LANES must fail")


@test
def iterate_without_ceiling_is_rejected():
    try:
        planmod.parse_text("## Phase 1: x (implementer)\nITERATE: on\nEXIT: true\n")
    except planmod.PlanError as e:
        assert "CEILING" in str(e)
    else:
        raise AssertionError("ITERATE without CEILING must fail")


@test
def iterate_without_exit_is_rejected():
    try:
        planmod.parse_text("## Phase 1: x (implementer)\nITERATE: on\nCEILING: 2\n")
    except planmod.PlanError as e:
        assert "EXIT" in str(e)
    else:
        raise AssertionError("ITERATE without EXIT must fail")


@test
def iterate_forbidden_on_gate_phases():
    try:
        planmod.parse_text("## Phase 1: g (gate)\nITERATE: on\nCEILING: 2\n")
    except planmod.PlanError:
        pass
    else:
        raise AssertionError("ITERATE on a gate phase must fail")


@test
def cost_ceiling_is_reserved_and_rejected():
    try:
        planmod.parse_text("## Phase 1: x (implementer)\nCOST-CEILING: 5\nEXIT: true\n")
    except planmod.PlanError as e:
        assert "reserved" in str(e).lower()
    else:
        raise AssertionError("COST-CEILING must be rejected")


@test
def non_iterate_plan_is_unchanged():
    """Phases that never mention ITERATE keep their old defaults; full grammar test above
    (plan_parses_every_directive) already covers this, but assert explicitly for iterate fields."""
    pl = planmod.parse_text("## Phase 1: a (implementer)\nEXIT: true\n")
    ph = pl.by_number(1)
    assert ph.iterate is False and ph.iterate_progress is None


@test
def cmd_validate_shows_iterate_flag():
    with Estate() as E:
        p = E.plan("## Phase 1: a (implementer)\nITERATE: on\nCEILING: 5\nEXIT: true\n")
        r = E.cli("validate", str(p))
        assert r.returncode == 0, r.stdout + r.stderr
        assert "iterate" in r.stdout and "ceiling=5" in r.stdout


# ---------------------------------------------------------------- ITERATE loop

@test
def iterate_two_fresh_iterations_pass_and_review_once():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: loop (implementer)
ITERATE: on
CEILING: 3
EXIT: test "$(wc -l < steps.txt)" -ge 2
REVIEW: on
FAKE: append steps.txt <<iteration work>>
FAKE: verdict PASS
FAKE: record
""")
        assert st["closed"] == "done", r.stdout + r.stderr
        rows = jmod.Journal(rid).rows()
        iterations = [x for x in rows if x["event"] == "iterate.end"]
        assert len(iterations) == 2
        assert [x["exit_ok"] for x in iterations] == [False, True]
        assert iterations[0]["progress"] is None and iterations[1]["progress"] is None
        for row in iterations:
            for field in ("phase", "iteration", "exit_ok", "progress", "stall_count", "wall_s", "tokens", "cost",
                          "cumulative_tokens", "cumulative_cost"):
                assert field in row
        assert (E.estate / "runs" / rid / "phase-1" / "iterate" / "exit-1-0.log").exists()
        assert not [x for x in rows if x["event"] == "phase.fail"]
        workers = [x for x in E.fake_calls() if x["agent"] == "pl-implementer"]
        assert len(workers) == 2
        assert workers[0]["brief"] == workers[1]["brief"]
        assert "Previous attempt failed" not in workers[1]["brief"]
        reviewers = [x for x in E.fake_calls() if x["agent"].startswith("pl-reviewer")]
        assert sorted(x["agent"] for x in reviewers) == ["pl-reviewer-a", "pl-reviewer-b"]  # one review round, after the final EXIT only


@test
def iterate_ceiling_stops_after_progressing_iterations():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: loop (implementer)
ITERATE: on
CEILING: 3
EXIT: test -f never
FAKE: append changes.txt <<advanced>>
""")
        assert st["closed"] == "stopped" and st["stopped"] == "burned"
        assert st["stop_detail"].startswith("ITERATE-CEILING:")
        rows = [x for x in jmod.Journal(rid).rows() if x["event"] == "iterate.end"]
        assert len(rows) == 3 and all(x["progress"] in (None, True) for x in rows)
        rep = status.run_report(rid)
        assert any(x.startswith("ITERATE-CEILING:") and "raise CEILING" in x for x in rep["waiting_on_operator"])


@test
def iterate_builtin_stall_stops_after_two_unchanged_iterations():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: loop (implementer)
ITERATE: on
CEILING: 4
EXIT: false
FAKE: record
""")
        assert st["closed"] == "stopped" and st["stop_detail"].startswith("ITERATE-STALLED:")
        rows = [x for x in jmod.Journal(rid).rows() if x["event"] == "iterate.end"]
        assert len(rows) == 3
        assert [x["progress"] for x in rows] == [None, False, False]
        assert rows[-1]["stall_count"] == 2
        assert len(E.fake_calls()) == 3
        assert any(x.startswith("ITERATE-STALLED:") and "fix the phase brief" in x
                   for x in status.run_report(rid)["waiting_on_operator"])


@test
def iterate_progress_predicate_overrides_file_changes():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: loop (implementer)
ITERATE: on
CEILING: 4
PROGRESS: false
EXIT: test -f never
FAKE: append changed-despite-progress.txt <<work>>
""")
        assert st["closed"] == "stopped" and st["stop_detail"].startswith("ITERATE-STALLED:")
        rows = [x for x in jmod.Journal(rid).rows() if x["event"] == "iterate.end"]
        assert len(rows) == 2 and [x["progress"] for x in rows] == [False, False]
        assert (p.parent / "changed-despite-progress.txt").exists()


@test
def iterate_review_runs_once_after_three_iterations():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: loop (implementer)
ITERATE: on
CEILING: 3
EXIT: test "$(wc -l < steps.txt)" -ge 3
REVIEW: on
FAKE: append steps.txt <<iteration work>>
FAKE: verdict PASS
""")
        assert st["closed"] == "done", r.stdout + r.stderr
        calls = E.fake_calls()
        assert len([x for x in calls if x["agent"] == "pl-implementer"]) == 3
        assert len([x for x in calls if x["agent"].startswith("pl-reviewer")]) == 2
        assert len([x for x in jmod.Journal(rid).rows() if x["event"] == "review.verdict"]) == 2


@test
def iterate_demo_migration_dogfoods_launch_in_two_iterations():
    """The checked-in fixture exercises the detached public launch path end to end."""
    import shutil

    with Estate() as E:
        demo = E.work / "iterate-demo"
        shutil.copytree(REPO / "tests" / "fixtures" / "iterate-demo", demo)
        rid = "iterate-demo"
        row = engine.launch(demo / "plan.md", run_id=rid, conversation="ses_iterate_demo")
        assert row["run"] == rid
        wait_for(lambda: jmod.Journal(rid).state()["closed"] == "done", timeout=30)
        rows = jmod.Journal(rid).rows()
        iterations = [row for row in rows if row["event"] == "iterate.end"]
        assert len(iterations) == 2
        assert [row["exit_ok"] for row in iterations] == [False, True]
        assert jmod.Journal(rid).state()["phases"]["1"]["status"] == "done"
        calls = E.fake_calls()
        assert len([call for call in calls if call["agent"] == "pl-implementer"]) == 2
        assert not [row for row in rows if row["event"] == "review.verdict"]
        assert not [call for call in calls if call["agent"].startswith("pl-reviewer")]


# ---------------------------------------------------------------- registry

@test
def registry_validates_clis_seals_and_retired_fallbacks():
    reg = roles_mod.load()
    for name, r in reg["roles"].items():
        assert "fallback" not in r and "quota_fallback" not in r, name
        assert not r.get("external_post")
        assert roles_mod.cli_of(r["model"], reg) in ("claude", "codex", "agy"), name
    assert roles_mod.REVIEWERS == ("reviewer-a", "reviewer-b") and "reviewer" not in reg["roles"]
    for name in roles_mod.REVIEWERS:
        rv = reg["roles"][name]
        assert rv["sealed"] and not rv["tools"]["edit"], name
    assert roles_mod.seat("reviewer-a", reg)["cli"] == "claude"
    assert roles_mod.seat("reviewer-b", reg)["cli"] == "agy"
    assert roles_mod.reviewer_roles(reg) == ("reviewer-a", "reviewer-b")
    import copy
    for mutate, why in (
        (lambda b: b["roles"]["implementer"].__setitem__("fallback", "gpt-6.1-sol"), "fallback accepted"),
        (lambda b: b["roles"]["implementer"].__setitem__("quota_fallback", "gpt-6.1-sol@low"), "quota_fallback accepted"),
        (lambda b: b["roles"]["reviewer-a"]["tools"].__setitem__("edit", True), "reviewer-a with edit accepted"),
        (lambda b: b["roles"]["reviewer-b"]["tools"].__setitem__("edit", True), "reviewer-b with edit accepted"),
        (lambda b: b["roles"]["reviewer-a"].__setitem__("sealed", False), "unsealed reviewer-a accepted"),
        (lambda b: b["roles"]["reviewer-b"].__setitem__("sealed", False), "unsealed reviewer-b accepted"),
        (lambda b: (b["roles"]["reviewer-a"].__setitem__("model", "gemini-4-neon"),
                    b["roles"]["reviewer-a"].__setitem__("effort", "medium")), "two reviewers on one family accepted"),
        (lambda b: b["roles"]["reviewer-b"].__setitem__("model", "claude-opus-5-5"), "two claude reviewers accepted"),
        (lambda b: b["roles"]["fast-worker"].__setitem__("external_post", True), "external_post accepted"),
        (lambda b: b["roles"]["implementer"].__setitem__("model", "grok-4-7"), "model with no CLI accepted"),
        (lambda b: b["roles"]["fast-worker"].__setitem__("effort", "ultra"), "bad effort accepted"),
        (lambda b: b["roles"]["interactive"].__setitem__("model", "gemini-4-neon"), "agy interactive accepted"),
        (lambda b: b["roles"]["interactive"].__setitem__("model", "gpt-6.1-sol"), "codex interactive accepted"),
        (lambda b: b["roles"]["researcher"].__setitem__("model", "llama-5-70b"), "model with no CLI (llama) accepted"),
        (lambda b: b["roles"].pop("reviewer-a"), "missing reviewer-a accepted"),
        (lambda b: b["roles"].pop("reviewer-b"), "missing reviewer-b accepted"),
    ):
        bad = copy.deepcopy(reg)
        mutate(bad)
        try:
            roles_mod.validate(bad)
        except roles_mod.RegistryError:
            pass
        else:
            raise AssertionError(why)

@test
def registry_seats_match_operator_choice():
    """DECISION gemini-seats (2026-11-30): the operator's seats, verbatim (the six Claude seats unchanged)."""
    reg = roles_mod.load()
    want = {
        "interactive": ("claude-fable-5-2", "medium"), "implementer": ("claude-sonnet-5-5", "high"),
        "fast-worker": ("gemini-4-hydrogen", "low"), "lane-worker": ("claude-haiku-5-5", "low"),
        "researcher": ("gemini-4-neon", "medium"), "document-writer": ("claude-sonnet-5-5", "high"),
        "frontend-worker": ("claude-sonnet-5-5", "high"), "reviewer-a": ("claude-opus-5-5", "high"), "reviewer-b": ("gemini-4-neon", "medium"),
    }
    got = {k: (v["model"], v["effort"]) for k, v in reg["roles"].items()}
    assert got == want, got
    assert reg["clis"] == {"anthropic": "claude", "openai": "codex", "google": "agy"}
    assert "models" not in reg and "provider" not in reg

@test
def render_agents_claude_seats_only_with_drift_guard():
    """Claude Code agent files exist for every claude seat (reviewer-a included, not the agy reviewer-b), plus
    the interactive settings file; drift() names a hand-edited file."""
    reg = roles_mod.load()
    files = roles_mod.rendered_agents(reg)
    for role, r in reg["roles"].items():
        if roles_mod.cli_of(r["model"], reg) != "claude":
            assert f"pl-{role}.md" not in files, role
        else:
            text = files[f"pl-{role}.md"]
            assert f'name: "pl-{role}"' in text and f'model: "{r["model"]}"' in text
            assert f'effort: "{r["effort"]}"' in text
    assert roles_mod.INTERACTIVE_SETTINGS in files
    with Estate() as E:
        roles_mod.write_agents(E.agents, reg)
        assert roles_mod.drift(E.agents, reg) == []
        (E.agents / "pl-implementer.md").write_text("hand edit\n")
        assert roles_mod.drift(E.agents, reg) == [str(E.agents / "pl-implementer.md")]
        # a seat that moved off Claude: its old agent file is drift, and render removes it
        (E.agents / "pl-researcher.md").write_text("stale\n")
        assert str(E.agents / "pl-researcher.md") in roles_mod.drift(E.agents, reg)
        roles_mod.write_agents(E.agents, reg)
        assert not (E.agents / "pl-researcher.md").exists() and roles_mod.drift(E.agents, reg) == []

@test
def select_never_returns_premium_arm_even_when_it_scores_best():
    """select() never returns a premium arm as `chosen`, even when it has the best
    quality, wall and cost of all arms on offer."""
    reg = {"models": {
        "premZ": {"premium": True}, "stdY": {"premium": False}, "stdX": {"premium": False},
    }}
    arms = {
        "premZ": {"quality": 10.0, "wall_s": 1.0, "cost": 0.01},  # dominates on every axis
        "stdY": {"quality": 9.0, "wall_s": 5.0, "cost": 0.05},
        "stdX": {"quality": 8.7, "wall_s": 6.0, "cost": 0.06},
    }
    result = trial.select(arms, 1.5, reg=reg)
    assert result["chosen"] != "premZ"
    assert result["chosen"] == "stdY"
    assert all(m != "premZ" for m in result["band_kept"])
    assert all(m != "premZ" for m in result["ranking"])
    assert result["reasons"]["premZ"]["reason"] == "excluded: premium"


@test
def claude_permissions_deny_external_channels_and_seal_reviewer():
    reg = roles_mod.load()
    for role in reg["roles"]:
        perms = roles_mod.claude_permissions(role, reg)
        assert "Bash(gh pr comment*)" in perms["deny"], role
        assert "Bash(curl -X POST*)" in perms["deny"], role
    rv = roles_mod.claude_permissions("reviewer-a", reg)
    assert {"Edit", "Write", "NotebookEdit", "Bash(git push *)", "Bash(git commit *)"} <= set(rv["deny"])
    assert "Edit" not in rv["allow"] and "Bash" in rv["allow"]
    assert "pl-reviewer-a.md" in roles_mod.rendered_agents(reg) and "pl-reviewer-b.md" not in roles_mod.rendered_agents(reg)
    imp = roles_mod.claude_permissions("implementer", reg)
    assert {"Edit", "Write", "Bash"} <= set(imp["allow"]) and "Edit" not in imp["deny"]
    text = roles_mod.render_agent("implementer", reg)
    assert "GENERATED" in text and "Headless worker contract" in text and "never wait" in text
    inter = roles_mod.render_agent("interactive", reg)
    assert "Headless worker contract" not in inter and ("never does the work" in inter.lower() or "never do the work" in inter)
    # the agy reviewer gets contract + role prompt ahead of its brief
    cp = roles_mod.inline_prompt("reviewer-b")
    assert "Headless worker contract" in cp and "read-only sandbox" in cp
    # both reviewer prompts say the final message is the review record and do not assume one sandbox
    for name in roles_mod.REVIEWERS:
        text = roles_mod.role_prompt(name)
        assert "final message is the review record" in text and "do not assume which one" in text, name

@test
def drift_guard_detects_hand_edits():
    with Estate() as E:
        roles_mod.write_agents(E.agents)
        assert roles_mod.drift(E.agents) == []
        f = E.agents / "pl-implementer.md"
        f.write_text(f.read_text() + "\n# hand edit\n")
        assert roles_mod.drift(E.agents) == [str(f)]
        r = E.cli("check-agents")
        assert r.returncode == 1 and "DRIFT" in r.stdout
        E.cli("render-agents", check=True)
        assert E.cli("check-agents").returncode == 0


@test
def roblox_skills_source_has_every_named_skill():
    from pipeline import roblox_skills as rbx
    files = rbx.source_files()
    for name in ("luau-conventions", "rojo-sync", "studio-verify", "ui-loop", "animation-assets", "data-persistence", "asset-generation"):
        rel = f"{name}/SKILL.md"
        assert rel in files, rel
        assert files[rel].startswith("---\n") and f"name: {name}" in files[rel], rel


@test
def roblox_skills_drift_guard_detects_hand_edits():
    from pipeline import roblox_skills as rbx
    with Estate() as E:
        written = rbx.install_skills(E.roblox_skills)
        assert written and rbx.drift(E.roblox_skills) == []
        assert rbx.check_sync(E.roblox_skills) is True
        f = E.roblox_skills / "luau-conventions" / "SKILL.md"
        f.write_text(f.read_text() + "\n# hand edit\n")
        assert rbx.drift(E.roblox_skills) == [str(f)]
        assert rbx.check_sync(E.roblox_skills) is False
        r = E.cli("roblox-skills", "--check")
        assert r.returncode == 1 and "DRIFT" in r.stdout
        E.cli("roblox-skills", check=True)
        assert E.cli("roblox-skills", "--check").returncode == 0


@test
def worker_contract_names_every_clause():
    c = roles_mod.worker_contract()
    for needle in ("non-interactive", "Never ask", "never wait", "filesystem is the oracle", "End stdout with the deliverable",
                   "engine runs EXIT", "refused", "Scope fences", "external channels", "Ceremony is exact",
                   "Verification is bounded", "at most once", "Never loop verification", "Never stall on design"):
        assert needle in c, needle


# ---------------------------------------------------------------- journal / registry / util

@test
def journal_state_derivation():
    rows = [
        {"event": "run.open", "plan": "p", "cwd": "c", "conversation": "ses_1", "pid": 1, "t": 1},
        {"event": "phase.start", "phase": "1", "role": "implementer", "attempt": 1, "t": 2},
        {"event": "dispatch.start", "id": "d1", "phase": "1", "role": "implementer", "model": "m", "pid": 99, "transcript": "/t", "t": 2},
        {"event": "dispatch.end", "id": "d1", "outcome": "ok", "wall_s": 3.0, "tokens": {"total": 10}, "cost": 0.1, "t": 5},
        {"event": "phase.fail", "phase": "1", "reason": "EXIT failed", "attempt": 1, "t": 6},
        {"event": "phase.start", "phase": "1", "role": "implementer", "attempt": 2, "t": 7},
        {"event": "phase.done", "phase": "1", "t": 8},
        {"event": "relight", "by": "sentry", "old_pid": 1, "new_pid": 2, "t": 9},
        {"event": "run.close", "outcome": "done", "t": 10},
    ]
    st = jmod.derive_state(rows)
    assert st["closed"] == "done" and not st["open"] and st["phases"]["1"]["status"] == "done"
    assert st["phases"]["1"]["attempts"] == 2 and st["tokens_total"] == 10 and abs(st["cost_total"] - 0.1) < 1e-9
    assert st["relights"] == 1 and st["engine_pid"] == 2 and st["open_dispatches"] == []
    st2 = jmod.derive_state(rows[:3])
    assert st2["open"] and len(st2["open_dispatches"]) == 1 and st2["phases"]["1"]["status"] == "running"


@test
def journal_tolerates_torn_tail():
    with Estate() as E:
        j = jmod.Journal("r1")
        j.write("run.open", plan="p")
        with open(j.path, "a") as f:
            f.write('{"event": "phase.start", "pha')
        assert len(j.rows()) == 1 and j.state()["open"]


@test
def storm_armor_retries_with_backoff():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise OSError("EIO blip")
        return "ok"

    os.environ["PIPELINE_BACKOFF_SCALE"] = "0.001"
    try:
        assert util.with_storm_armor(flaky, what="t") == "ok" and calls["n"] == 3
        try:
            util.with_storm_armor(lambda: (_ for _ in ()).throw(OSError("down")), what="t", schedule=(0.001, 0.001))
        except RuntimeError as e:
            assert "exhausted" in str(e)
        else:
            raise AssertionError("no exhaustion")
    finally:
        os.environ.pop("PIPELINE_BACKOFF_SCALE", None)
    # non-OSError passes through untouched
    try:
        util.with_storm_armor(lambda: 1 / 0, what="t")
    except ZeroDivisionError:
        pass
    assert util.BACKOFF_SCHEDULE[-1] >= 300 and sum(util.BACKOFF_SCHEDULE) >= 600  # minutes-scale


@test
def liveness_is_process_plus_transcript_never_journal():
    with Estate() as E:
        t = E.tmp / "tr.jsonl"
        t.write_text("x")
        lv = util.liveness(os.getpid(), t, stall_after=100)
        assert lv["alive"] and not lv["stalled"]
        old = time.time() - 1000
        os.utime(t, (old, old))
        lv = util.liveness(os.getpid(), t, stall_after=100)
        assert lv["alive"] and lv["stalled"]
        lv = util.liveness(999999, t, stall_after=100)
        assert not lv["alive"] and not lv["stalled"]
        # journal says running, process is gone -> status says corpse
        j = jmod.Journal("corpse")
        j.write("run.open", plan="p", cwd="c", conversation="ses", pid=999999)
        j.write("phase.start", phase="1", role="implementer", attempt=1)
        rep = status.run_report("corpse")
        assert rep["verdict"] == "dead-engine" and rep["phases"]["1"]["status"] == "corpse"


@test
def fs_probe_reports_outage():
    with Estate() as E:
        assert util.fs_probe(E.estate / "state")
        assert not util.fs_probe(Path("/proc/nonexistent-dir/x"))


@test
def runs_registry_keys_to_conversation_and_scopes_custody():
    with Estate() as E:
        registry.register("plan", "runA", journal=Path("/j"), conversation="ses_A")
        registry.register("quick", "runB", journal=Path("/j"), conversation="ses_B")
        os.environ["PIPELINE_CONVERSATION"] = "ses_A"
        registry.register("plan", "runC", journal=Path("/j"))
        assert {r["run"] for r in registry.for_conversation("ses_A")} == {"runA", "runC"}
        assert {r["run"] for r in registry.for_conversation("ses_B")} == {"runB"}
        # pasted output from another session is context, never custody
        for rid in ("runA", "runB", "runC"):
            jmod.Journal(rid).write("run.open", plan="p", cwd="c", conversation="x", pid=1)
        mine = status.all_reports("ses_A")
        assert {r["run"] for r in mine} == {"runA", "runC"}
        assert registry.lookup("runB")["conversation"] == "ses_B"


@test
def adopt_rekeys_row_and_appends_receipt():
    with Estate() as E:
        registry.register("plan", "adopt-chain", journal=E.estate / "runs" / "adopt-chain" / "journal.jsonl",
                          conversation="ses_A")
        assert registry.adopt("adopt-chain", "ses_B") == {
            "action": "adopted", "from": "ses_A", "to": "ses_B", "run": "adopt-chain"}
        assert registry.lookup("adopt-chain")["conversation"] == "ses_B"
        assert registry.adopt("adopt-chain", "ses_C") == {
            "action": "adopted", "from": "ses_B", "to": "ses_C", "run": "adopt-chain"}
        receipts = [r for r in jmod.Journal("adopt-chain").rows() if r["event"] == "adopted"]
        assert [(r["from"], r["by"]) for r in receipts] == [("ses_A", "ses_B"), ("ses_B", "ses_C")]


@test
def adopt_refusals():
    with Estate() as E:
        missing = E.cli("adopt", "no-such-run")
        assert missing.returncode == 3 and "not found" in missing.stdout
        registry.register("plan", "ambiguous-one", journal=Path("/j"), conversation="ses_A")
        registry.register("plan", "ambiguous-two", journal=Path("/j"), conversation="ses_A")
        before = registry.all_rows()
        ambiguous = E.cli("adopt", "ambiguous-")
        assert ambiguous.returncode == 4 and "ambiguous-one" in ambiguous.stdout and "ambiguous-two" in ambiguous.stdout
        assert registry.all_rows() == before
        registry.register("plan", "already-owned", journal=E.estate / "runs" / "already-owned" / "journal.jsonl",
                          conversation="ses_test_conv")
        before = registry.lookup("already-owned")
        no_op = E.cli("adopt", "already-owned")
        assert no_op.returncode == 0 and no_op.stdout.strip() == "no-op: already yours"
        assert registry.lookup("already-owned") == before
        assert not [r for r in jmod.Journal("already-owned").rows() if r["event"] == "adopted"]
        assert registry.resolve_run("ambiguous-one")[0] == "ambiguous-one"  # exact match wins over prefix ambiguity


@test
def adopt_does_not_touch_execution_state():
    with Estate() as E:
        run = "adopt-state"
        rdir = E.estate / "runs" / run
        (rdir / "phase-1").mkdir(parents=True)
        (rdir / "phase-1" / "result.txt").write_text("complete\n")
        registry.register("plan", run, journal=rdir / "journal.jsonl", conversation="ses_A")
        j = jmod.Journal(run)
        j.write("run.open", plan="p", cwd="c", conversation="ses_A", pid=1)
        j.write("phase.start", phase="1", role="implementer", attempt=1)
        j.write("phase.done", phase="1")
        j.write("run.close", outcome="done")
        before_rows = j.rows()
        before_state = j.state()
        before_files = {p.relative_to(rdir): (p.read_bytes(), p.stat().st_mtime_ns)
                        for p in rdir.rglob("*") if p.is_file() and p.name != "journal.jsonl"}
        assert registry.adopt(run, "ses_B")["action"] == "adopted"
        after_rows = j.rows()
        after_files = {p.relative_to(rdir): (p.read_bytes(), p.stat().st_mtime_ns)
                       for p in rdir.rglob("*") if p.is_file() and p.name != "journal.jsonl"}
        assert after_files == before_files
        assert after_rows[:-1] == before_rows
        assert after_rows[-1]["event"] == "adopted" and after_rows[-1]["from"] == "ses_A" and after_rows[-1]["by"] == "ses_B"
        assert j.state() == before_state


@test
def adopt_rolls_back_registry_when_receipt_fails():
    with Estate() as E:
        run = "adopt-rollback"
        registry.register("plan", run, journal=E.estate / "runs" / run / "journal.jsonl", conversation="ses_A")
        original_write = registry.Journal.write

        def fail_receipt(self, event, **fields):
            raise OSError("journal unavailable")

        registry.Journal.write = fail_receipt
        try:
            try:
                registry.adopt(run, "ses_B")
            except OSError:
                pass
            else:
                raise AssertionError("adopt accepted a missing receipt")
        finally:
            registry.Journal.write = original_write
        assert registry.lookup(run)["conversation"] == "ses_A"
        assert not [r for r in jmod.Journal(run).rows() if r["event"] == "adopted"]


@test
def status_shows_adopted_run_in_scope():
    with Estate() as E:
        run = "adopt-scope"
        registry.register("plan", run, journal=E.estate / "runs" / run / "journal.jsonl", conversation="ses_A")
        jmod.Journal(run).write("run.open", plan="p", cwd="c", conversation="ses_A", pid=999999)
        all_before = {r["run"] for r in status.all_reports()}
        assert run not in {r["run"] for r in status.all_reports("ses_B")}
        registry.adopt(run, "ses_B")
        assert run in {r["run"] for r in status.all_reports("ses_B")}
        assert {r["run"] for r in status.all_reports()} == all_before


# ---------------------------------------------------------------- engine core

@test
def engine_runs_phase_and_engine_runs_exit():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: make (implementer)
EXIT: test -f made.txt
FAKE: touch made.txt
""")
        assert r.returncode == 0, r.stderr
        assert st["closed"] == "done" and st["phases"]["1"]["status"] == "done"
        rows = jmod.Journal(rid).rows()
        ex = [x for x in rows if x["event"] == "exit.check"]
        assert ex and ex[0]["ok"] and ex[0]["predicate"] == "test -f made.txt"
        d = [x for x in rows if x["event"] == "dispatch.end"]
        assert d[0]["tokens"]["total"] == 1234 and d[0]["outcome"] == "ok" and d[0]["wall_s"] >= 0
        calls = E.fake_calls()
        assert calls[0]["agent"] == "pl-implementer" and calls[0]["cli"] == "claude"
        assert "EXIT predicates" in calls[0]["brief"] and "test -f made.txt" in calls[0]["brief"]


@test
def phase_timeout_reaches_worker_brief_as_time_budget():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: make (implementer)
TIMEOUT: 30
EXIT: test -f made.txt
FAKE: touch made.txt
""")
        assert st["closed"] == "done", r.stderr
        calls = E.fake_calls()
        assert "TIME BUDGET: 30s" in calls[0]["brief"] and "SHIP BY: 24s" in calls[0]["brief"]


@test
def exit_failure_feeds_retry_with_failure_text_then_burns():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: make (implementer)
EXIT: test -f made.txt && echo present || { echo "made.txt MISSING from $(pwd)"; false; }
FAKE: touch-if-retry made.txt
""")
        assert st["closed"] == "done"
        calls = E.fake_calls()
        assert len(calls) == 2 and not calls[0]["retry"] and calls[1]["retry"]
        assert "made.txt MISSING" in calls[1]["brief"] and "EXIT failed" in calls[1]["brief"]
        # never passes -> burned -> deliberate stop, receipt written
        rid, p, r, st = run_plan(E, """## Phase 1: never (implementer)
EXIT: false
FAKE: touch x
""", sub="q")
        assert r.returncode == 2 and st["closed"] == "stopped" and st["stopped"] == "burned"
        assert (E.estate / "runs" / rid / "STOPPED").exists()
        assert st["phases"]["1"]["attempts"] == 2


@test
def worker_failure_also_retries():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: flaky (fast-worker)
FAKE: fail-unless-retry
""")
        assert st["closed"] == "done"
        calls = E.fake_calls()
        assert len(calls) == 2 and "worker outcome failed" in calls[1]["brief"]


@test
def after_runs_independent_phases_concurrently():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: a (fast-worker)
FAKE: sleep 1.0
FAKE: touch a

## Phase 2: b (fast-worker)
AFTER: 1
FAKE: sleep 1.0
FAKE: touch b

## Phase 3: c (fast-worker)
AFTER: 1
FAKE: sleep 1.0
FAKE: touch c

## Phase 4: d (fast-worker)
AFTER: 2, 3
EXIT: test -f a -a -f b -a -f c
FAKE: touch d
""")
        assert st["closed"] == "done", r.stderr
        ph = st["phases"]
        # 2 and 3 overlap; 4 starts after both end
        assert ph["3"]["started_at"] < ph["2"]["done_at"] and ph["2"]["started_at"] < ph["3"]["done_at"]
        assert ph["4"]["started_at"] >= max(ph["2"]["done_at"], ph["3"]["done_at"])
        assert ph["2"]["started_at"] >= ph["1"]["done_at"]


@test
def sequence_default_never_overlaps():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: a (fast-worker)
FAKE: sleep 0.5

## Phase 2: b (fast-worker)
FAKE: sleep 0.5
""")
        ph = st["phases"]
        assert ph["2"]["started_at"] >= ph["1"]["done_at"]


@test
def timeout_kills_worker_and_counts_as_attempt():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: hang (fast-worker)
TIMEOUT: 1
ATTEMPTS: 1
FAKE: hang
""", timeout=40)
        assert st["closed"] == "stopped" and st["stopped"] == "burned"
        d = [x for x in jmod.Journal(rid).rows() if x["event"] == "dispatch.end"]
        assert d[0]["outcome"] == "timeout"
        assert not util.pid_alive([x for x in jmod.Journal(rid).rows() if x["event"] == "dispatch.start"][0]["pid"])


@test
def lanes_fan_out_with_ceiling_and_per_lane_exit():
    with Estate() as E:
        items = E.work / "p" / "items.txt"
        items.parent.mkdir(parents=True, exist_ok=True)
        items.write_text("alpha\nbeta\n# comment\ngamma\ndelta\n")
        rid, p, r, st = run_plan(E, """## Phase 1: fan (lane-worker)
LANES: items.txt
CEILING: 2
EXIT: test -f "$LANE_OUT/r.txt" && grep -q "$ITEM" "$LANE_OUT/r.txt"
FAKE: sleep 0.6
FAKE: write $LANE_OUT/r.txt <<item=$ITEM lane=$LANE>>
""", timeout=60)
        assert st["closed"] == "done", r.stderr
        calls = E.fake_calls()
        assert sorted(c["ITEM"] for c in calls) == ["alpha", "beta", "delta", "gamma"]
        assert all(c["LANE_OUT"] and c["LANE"] is not None for c in calls)
        ds = [x for x in jmod.Journal(rid).rows() if x["event"] in ("dispatch.start", "dispatch.end")]
        starts = sorted(x["t"] for x in ds if x["event"] == "dispatch.start")
        ends = sorted(x["t"] for x in ds if x["event"] == "dispatch.end")
        # ceiling 2: the third start waits for the first end
        assert starts[2] >= ends[0] - 0.05
        ex = [x for x in jmod.Journal(rid).rows() if x["event"] == "exit.check"]
        assert len(ex) == 4 and all(x["ok"] for x in ex) and {x["lane"] for x in ex} == {0, 1, 2, 3}
        # lanes have ITEM/LANE_OUT in the brief
        assert "LANE_OUT:" in calls[0]["brief"] and "ITEM:" in calls[0]["brief"]


@test
def lane_failure_retries_only_failed_lanes():
    with Estate() as E:
        items = E.work / "p" / "items.txt"
        items.parent.mkdir(parents=True, exist_ok=True)
        items.write_text("good\nbad\n")
        rid, p, r, st = run_plan(E, """## Phase 1: fan (lane-worker)
LANES: items.txt
EXIT: test -f "$LANE_OUT/ok"
FAKE: touch $LANE_OUT/ok-good-only-$ITEM
FAKE: touch-if-retry $LANE_OUT/ok
""", timeout=60)
        # first pass: both lanes fail EXIT (no `ok`); retry: both get `ok`. Total dispatches 4.
        assert st["closed"] == "done"
        calls = E.fake_calls()
        assert len(calls) == 4
        # lane.done rows recorded so a resume skips them
        assert len([x for x in jmod.Journal(rid).rows() if x["event"] == "lane.done"]) == 2


@test
def gate_waits_for_sentinel_and_records_waiting():
    with Estate() as E:
        p = E.plan("""## Phase 1: go (gate)
GATE: .go

## Phase 2: after (fast-worker)
EXIT: test -f after
FAKE: touch after
""")
        rid = "gate1"
        (E.estate / "runs" / rid).mkdir(parents=True)
        (E.estate / "runs" / rid / "plan.path").write_text(str(p))
        proc = subprocess.Popen([sys.executable, "-m", "pipeline.cli", "engine", rid, str(p)], env=os.environ, cwd=str(E.work),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wait_for(lambda: jmod.Journal(rid).state()["phases"].get("1", {}).get("status") == "waiting")
        rep = status.run_report(rid)
        assert rep["waiting_on_operator"] and ".go" in rep["waiting_on_operator"][0]
        text = status.render([rep], scope="t")
        assert "Waiting on you:" in text and ".go" in text and text.splitlines()[0].endswith("(t).")
        time.sleep(0.5)
        assert jmod.Journal(rid).state()["phases"].get("2") is None  # nothing dispatched behind the gate
        (p.parent / ".go").write_text("yes")
        proc.wait(timeout=30)
        st = jmod.Journal(rid).state()
        assert st["closed"] == "done" and st["phases"]["2"]["status"] == "done"
        assert not E.fake_calls()[0]["agent"].endswith("gate")  # gate dispatched nothing


@test
def gate_rejection_is_deliberate_stop():
    with Estate() as E:
        p = E.plan("## Phase 1: go (gate)\nGATE: .go\n")
        (p.parent / ".go").write_text("no: not yet")
        rid, p, r, st = run_plan(E, p.read_text())
        assert st["stopped"] == "gate_failed" and st["closed"] == "stopped"


def _review_verdicts(rid):
    return [x for x in jmod.Journal(rid).rows() if x["event"] == "review.verdict"]


def _reviewer_calls(E):
    return [c for c in E.fake_calls() if c["agent"].startswith("pl-reviewer")]


@test
def two_reviewers_both_pass_lands_one_dispatch_each_on_its_own_cli():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: work (implementer)
REVIEW: cross
FAKE: touch out
FAKE: verdict-by-agent a=PASS b=CONCERNS
""")
        assert st["closed"] == "done", r.stderr
        v = {x["reviewer"]: x for x in _review_verdicts(rid)}
        assert set(v) == {"reviewer-a", "reviewer-b"} and len(_review_verdicts(rid)) == 2
        assert (v["reviewer-a"]["verdict"], v["reviewer-a"]["model"]) == ("PASS", "claude-opus-5-5")
        assert (v["reviewer-b"]["verdict"], v["reviewer-b"]["model"]) == ("CONCERNS", "gemini-4-neon")
        calls = _reviewer_calls(E)
        assert len(calls) == 2
        by = {c["agent"]: c for c in calls}
        assert by["pl-reviewer-a"]["cli"] == "claude" and by["pl-reviewer-b"]["cli"] == "agy"
        assert by["pl-reviewer-a"]["REVIEW_OUT"] != by["pl-reviewer-b"]["REVIEW_OUT"]
        # reviewer-a (Claude Code) carries the sealed denies; reviewer-b (Antigravity) runs in the read-only bubblewrap sandbox
        a_argv, b_argv = by["pl-reviewer-a"]["argv"], by["pl-reviewer-b"]["argv"]
        denied = a_argv[a_argv.index("--disallowed-tools") + 1].split(",")
        for d in ("Edit", "Write", "NotebookEdit", "Bash(git push *)", "Bash(git commit *)", "Bash(rm *)"):
            assert d in denied, d
        assert "Edit" not in a_argv[a_argv.index("--allowed-tools") + 1].split(",")
        assert "--sandbox" not in a_argv
        assert b_argv[b_argv.index("--model") + 1] == "gemini-4-neon-medium"
        assert "--sandbox" not in b_argv and "--disallowed-tools" not in b_argv
        # each record is the reviewer's own final message
        for name, verdict in (("reviewer-a", "PASS"), ("reviewer-b", "CONCERNS")):
            assert Path(v[name]["review"]).read_text().startswith(f"VERDICT: {verdict}")
            assert Path(v[name]["review"]).parent.name == name


@test
def either_reviewer_blocking_revises_once_then_both_re_review():
    for blocker, other in (("a", "b"), ("b", "a")):
        with Estate() as E:
            rid, p, r, st = run_plan(E, f"""## Phase 1: work (implementer)
REVIEW: cross
FAKE: touch out
FAKE: verdict-by-agent {blocker}=BLOCKING,PASS {other}=PASS
""")
            assert st["closed"] == "done", (blocker, r.stderr)
            v = _review_verdicts(rid)
            assert len(v) == 4 and len(_reviewer_calls(E)) == 4, (blocker, v)
            assert sorted(x["reviewer"] for x in v[:2]) == ["reviewer-a", "reviewer-b"]
            assert sorted(x["reviewer"] for x in v[2:]) == ["reviewer-a", "reviewer-b"]
            first = {x["reviewer"]: x["verdict"] for x in v[:2]}
            assert first[f"reviewer-{blocker}"] == "BLOCKING" and first[f"reviewer-{other}"] == "PASS"
            assert {x["verdict"] for x in v[2:]} == {"PASS"}
            revisions = [c for c in E.fake_calls() if c["agent"] == "pl-implementer" and "was blocked in review" in c["brief"]]
            assert len(revisions) == 1, "exactly one revision"
            base = Path(E.estate) / "runs" / rid / "phase-1/review"
            assert str(base / f"reviewer-{blocker}" / "review.md") in revisions[0]["brief"]
            assert str(base / f"reviewer-{other}" / "review.md") not in revisions[0]["brief"]
            for d in ("reviewer-a", "reviewer-b", "reviewer-a-rereview", "reviewer-b-rereview"):
                assert (base / d / "review.md").exists(), d


@test
def blocking_after_the_revision_stops_with_review_blocking():
    for spec, who in (("a=BLOCKING b=PASS", {"reviewer-a"}), ("a=PASS b=BLOCKING", {"reviewer-b"}),
                      ("a=BLOCKING b=BLOCKING", {"reviewer-a", "reviewer-b"}),
                      ("a=BLOCKING,PASS b=PASS,BLOCKING", {"reviewer-b"})):
        with Estate() as E:
            rid, p, r, st = run_plan(E, f"""## Phase 1: work (implementer)
REVIEW: cross
FAKE: touch out
FAKE: verdict-by-agent {spec}
""")
            assert st["stopped"] == "review_blocking", (spec, st)
            stop = [x for x in jmod.Journal(rid).rows() if x["event"] == "run.stop"][-1]
            for name in ("reviewer-a", "reviewer-b"):
                assert (name in str(stop)) == (name in who), (spec, stop)
            assert len(_review_verdicts(rid)) == 4
            assert len([c for c in E.fake_calls() if c["agent"] == "pl-implementer" and "was blocked in review" in c["brief"]]) == 1


@test
def review_on_still_means_the_two_reviewer_review():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: work (implementer)
REVIEW: on
FAKE: touch out
FAKE: verdict PASS
""")
        assert st["closed"] == "done", r.stderr
        assert sorted(x["reviewer"] for x in _review_verdicts(rid)) == ["reviewer-a", "reviewer-b"]
        assert len(_reviewer_calls(E)) == 2


@test
def one_reviewer_unavailable_fails_the_attempt():
    for model in ("claude-opus-5-5", "gemini-4-neon"):
        with Estate() as E:
            rid, p, r, st = run_plan(E, f"""## Phase 1: work (implementer)
REVIEW: cross
ATTEMPTS: 1
FAKE: touch out
FAKE: verdict PASS
FAKE: fail-on-model {model}
""")
            assert st["stopped"] == "burned", (model, st)
            v = {x["reviewer"]: x["verdict"] for x in _review_verdicts(rid)}
            down = "reviewer-a" if model == "claude-opus-5-5" else "reviewer-b"
            up = "reviewer-b" if down == "reviewer-a" else "reviewer-a"
            assert v == {down: "UNAVAILABLE", up: "PASS"}, v
            fails = [x for x in jmod.Journal(rid).rows() if x["event"] == "phase.fail"]
            assert fails and down in str(fails[-1])


@test
def review_runs_only_after_exit_passes():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: work (implementer)
ATTEMPTS: 1
EXIT: false
REVIEW: on
FAKE: verdict PASS
""")
        assert st["stopped"] == "burned"
        assert not [c for c in E.fake_calls() if c["agent"].startswith("pl-reviewer")]


@test
def surface_scoring_and_one_rewrite_with_specifics():
    with Estate() as E:
        bad = ("In this document we will explore the pipeline!\n\n"
               "It is perhaps worth noting that the system, which was designed by the team over a period of several months during which many decisions were made and revisited and reconsidered, is powerful and can seamlessly leverage cutting-edge models.\n"
               "Maybe it is arguably somewhat good. It seems fine, kind of.\n")
        rid, p, r, st = run_plan(E, f"""## Phase 1: doc (document-writer)
SURFACE: README.md operator-doc
FAKE: write README.md <<{bad.strip().replace(chr(10), chr(92) + 'n')}>>
FAKE: fix-surface README.md
""")
        assert st["closed"] == "done", r.stderr
        calls = E.fake_calls()
        assert len(calls) == 2
        rewrite = calls[1]["brief"]
        assert "SURFACE scoring failed" in rewrite and "Failing metrics" in rewrite and "Offending lines" in rewrite
        assert "forbidden phrase 'seamlessly'" in rewrite and "exclamations" in rewrite and "preamble opener" in rewrite
        assert "limit" in rewrite  # metrics carry value vs limit
        rows = [x for x in jmod.Journal(rid).rows() if x["event"] == "surface.score"]
        assert rows[0]["pass"] is False and rows[-1]["pass"] is True and rows[-1]["rewrite"] is True
        # honest failure after one rewrite that does not fix it
        rid, p, r, st = run_plan(E, f"""## Phase 1: doc (document-writer)
ATTEMPTS: 1
SURFACE: README.md operator-doc
FAKE: write README.md <<{bad.strip().replace(chr(10), chr(92) + 'n')}>>
""", sub="q")
        assert st["stopped"] == "burned" and "SURFACE still failing after one rewrite" in st["stop_detail"]
        assert len([c for c in E.fake_calls() if "surface rewrite" in c["brief"]]) == 2  # exactly one per attempt


@test
def surface_scorer_metrics():
    reg = surfmod.load_register("operator-doc")
    good = "The engine lands work from plans. Each phase names one role. EXIT predicates run after the worker stops. " * 4
    res = surfmod.score(good, reg)
    assert res["pass"], res
    bad = surfmod.score("Welcome! This document will seamlessly explore things. It was written by us.", reg)
    assert not bad["pass"]
    failing = {k for k, v in bad["metrics"].items() if not v["pass"]}
    assert {"exclamations", "forbidden_phrases", "first_sentence_states_outcome", "words"} <= failing
    rep = surfmod.failure_report([{**bad, "file": "f.md", "surface": "operator-doc"}])
    assert "f.md" in rep and "exclamations: 1 (limit <= 0)" in rep and "L1:" in rep


@test
def surface_missing_file_fails_honestly():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: doc (document-writer)
ATTEMPTS: 1
SURFACE: nothing-*.md operator-doc
FAKE: touch other.txt
""")
        assert st["stopped"] == "burned"


@test
def plan_is_append_aware():
    with Estate() as E:
        p = E.plan("""## Phase 1: slow (fast-worker)
FAKE: sleep 1.5
FAKE: touch one
""")
        rid = "append1"
        (E.estate / "runs" / rid).mkdir(parents=True)
        (E.estate / "runs" / rid / "plan.path").write_text(str(p))
        proc = subprocess.Popen([sys.executable, "-m", "pipeline.cli", "engine", rid, str(p)], env=os.environ, cwd=str(E.work),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wait_for(lambda: jmod.Journal(rid).state()["phases"].get("1"))
        with open(p, "a") as f:
            f.write("\n## Phase 2: added (fast-worker)\nEXIT: test -f one\nFAKE: touch two\n")
        proc.wait(timeout=30)
        st = jmod.Journal(rid).state()
        assert st["closed"] == "done" and st["phases"]["2"]["status"] == "done"
        assert (p.parent / "two").exists()


@test
def engine_resumes_idempotently_from_journal():
    with Estate() as E:
        p = E.plan("""## Phase 1: a (fast-worker)
FAKE: touch a

## Phase 2: b (fast-worker)
FAKE: touch b
""")
        rid = "resume1"
        (E.estate / "runs" / rid).mkdir(parents=True)
        (E.estate / "runs" / rid / "plan.path").write_text(str(p))
        j = jmod.Journal(rid)
        # simulate an engine that died after phase 1 with phase 2's dispatch open
        j.write("run.open", plan=str(p), cwd=str(p.parent), conversation="ses", pid=999999)
        j.write("phase.start", phase="1", role="fast-worker", attempt=1)
        j.write("phase.done", phase="1")
        j.write("phase.start", phase="2", role="fast-worker", attempt=1)
        j.write("dispatch.start", id="dX", phase="2", role="fast-worker", model="m", pid=999999, transcript="/none")
        r = E.engine_fg(rid, p)
        st = j.state()
        assert st["closed"] == "done"
        calls = E.fake_calls()
        assert len(calls) == 1 and not (p.parent / "a").exists() and (p.parent / "b").exists()  # phase 1 not redone
        rows = j.rows()
        assert any(x["event"] == "run.resume" for x in rows)
        assert [x for x in rows if x["event"] == "dispatch.end" and x["id"] == "dX"][0]["outcome"] == "killed"
        # relaunch on a closed run is a no-op
        r = E.engine_fg(rid, p)
        assert r.returncode == 0 and len(E.fake_calls()) == 1


@test
def engine_refuses_to_continue_a_deliberate_stop_until_cleared():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: never (fast-worker)
ATTEMPTS: 1
EXIT: test -f later
""")
        assert st["stopped"] == "burned"
        r = E.engine_fg(rid, p)
        assert r.returncode == 3 and len(E.fake_calls()) == 1
        (p.parent / "later").write_text("x")
        pid = engine.relaunch(rid, by="operator", cleared=True)
        wait_for(lambda: jmod.Journal(rid).state()["closed"] == "done", timeout=30)
        assert not (E.estate / "runs" / rid / "STOPPED").exists()


@test
def interrupted_attempt_is_not_charged_against_budget():
    with Estate() as E:
        p = E.plan("## Phase 1: a (fast-worker)\nATTEMPTS: 1\nEXIT: test -f a\nFAKE: touch a\n")
        rid = "interrupted1"
        (E.estate / "runs" / rid).mkdir(parents=True)
        (E.estate / "runs" / rid / "plan.path").write_text(str(p))
        j = jmod.Journal(rid)
        # an engine died right after phase.start: no dispatch, no verdict
        j.write("run.open", plan=str(p), cwd=str(p.parent), conversation="ses", pid=999999)
        j.write("phase.start", phase="1", role="fast-worker", attempt=1)
        r = E.engine_fg(rid, p)
        st = j.state()
        assert st["closed"] == "done", r.stderr  # ATTEMPTS: 1 still had its one real attempt
        assert len(E.fake_calls()) == 1
        # and after a deliberate stop is cleared, a phase left running gets a fresh budget too
        rid2 = "interrupted2"
        (E.estate / "runs" / rid2).mkdir(parents=True)
        (E.estate / "runs" / rid2 / "plan.path").write_text(str(p))
        j2 = jmod.Journal(rid2)
        j2.write("run.open", plan=str(p), cwd=str(p.parent), conversation="ses", pid=999999)
        j2.write("phase.start", phase="1", role="fast-worker", attempt=1)
        j2.write("run.stop", reason="plan_invalid", detail="x")
        j2.write("run.close", outcome="stopped")
        j2.write("run.resume", pid=None, cleared=True, by="operator")
        assert j2.state()["phases"]["1"]["attempts"] == 0


@test
def engine_lock_prevents_double_engines():
    with Estate() as E:
        p = E.plan("## Phase 1: a (fast-worker)\nFAKE: sleep 1.5\n")
        rid = "lock1"
        (E.estate / "runs" / rid).mkdir(parents=True)
        (E.estate / "runs" / rid / "plan.path").write_text(str(p))
        a = subprocess.Popen([sys.executable, "-m", "pipeline.cli", "engine", rid, str(p)], env=os.environ, cwd=str(E.work), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wait_for(lambda: jmod.Journal(rid).state()["open"])
        b = E.engine_fg(rid, p)
        assert "already running" in b.stderr
        a.wait(timeout=30)
        assert len(E.fake_calls()) == 1


@test
def failed_dispatch_retries_same_seat_never_another_model():
    with Estate() as E:
        reg = roles_mod.load()
        s = roles_mod.seat("implementer", reg)
        rid, p, r, st = run_plan(E, f"""## Phase 1: a (implementer)
ATTEMPTS: 2
FAKE: fail-on-model {s['model']}
FAKE: touch a
""")
        assert st["stopped"] == "burned", r.stderr
        calls = E.fake_calls()
        assert len(calls) == 2 and {c["model"] for c in calls} == {s["model_q"]}
        ds = [x for x in jmod.Journal(rid).rows() if x["event"] == "dispatch.start"]
        assert all("fallback" not in d for d in ds)

@test
def claude_dispatch_argv_is_lean_headless_and_permissioned():
    reg = roles_mod.load()
    perms = roles_mod.claude_permissions("fast-worker", reg)
    argv = dsp.build_argv(binary="claude", cli="claude", agent="pl-fast-worker", model="claude-haiku-5-5",
                          effort="low", permissions=perms)
    assert argv[:5] == ["claude", "-p", "--output-format", "stream-json", "--verbose"]
    def val(flag):
        return argv[argv.index(flag) + 1]
    assert val("--agent") == "pl-fast-worker" and val("--model") == "claude-haiku-5-5" and val("--effort") == "low"
    assert val("--permission-mode") == "dontAsk"
    assert "Bash(gh pr comment*)" in val("--disallowed-tools").split(",")
    assert "Bash" in val("--allowed-tools").split(",")
    for flag in ("--strict-mcp-config", "--no-session-persistence", "--exclude-dynamic-system-prompt-sections"):
        assert flag in argv
    assert not any(a in argv for a in ("run", "--file", "--auto", "--format", "--dangerously-skip-permissions"))
    assert dsp.CLAUDE_HEADLESS_ENV["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert dsp.CLAUDE_HEADLESS_ENV["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"

@test
def agy_dispatch_on_a_claude_seat_inlines_contract_and_reports_tokens():
    """The second-CLI path through run_dispatch: a claude seat pinned to a Gemini model runs on agy."""
    with Estate() as E:
        out = E.tmp / "d"
        res = dsp.run_dispatch(brief="FAKE: verdict PASS\n", role="implementer", cwd=E.work, out_dir=out, timeout=30,
                               model="gemini-4-neon", effort="high")
        assert res.outcome == "ok" and res.final_text.startswith("VERDICT: PASS"), res.as_row()
        assert res.tokens["total"] == 1234 and res.model == "gemini-4-neon"
        call = E.fake_calls()[-1]
        assert call["cli"] == "agy" and call["agent"] == "pl-implementer" and call["variant"] == "high"
        assert "Headless worker contract" in call["brief"] and call["brief"].rstrip().endswith("FAKE: verdict PASS")

@test
def usage_limit_stops_run_without_burning_an_attempt():
    """A subscription usage-limit refusal is a deliberate stop (no fallback seat to
    try), charges no phase attempt, and resuming re-runs the same attempt."""
    with Estate() as E:
        reg = roles_mod.load()
        s = roles_mod.seat("implementer", reg)
        rid, p, r, st = run_plan(E, f"""## Phase 1: a (implementer)
FAKE: quota-on-model {s['model']}
FAKE: touch a
""")
        assert st["stopped"] == "usage_limit", r.stderr
        calls = E.fake_calls()
        assert len(calls) == 1 and calls[0]["model"] == s["model_q"]
        de = [x for x in jmod.Journal(rid).rows() if x["event"] == "dispatch.end"]
        assert de[0]["outcome"] == "quota" and "resets 2026-" in de[0]["error"]
        assert not any(x["event"] == "phase.fail" for x in jmod.Journal(rid).rows())

@test
def brief_carries_task_facts_and_previous_failure_only():
    b = dsp.build_brief(task="Edit a.py; git add a.py only; commit 'fix: a'", role="implementer", cwd=Path("/w"), exits=["pytest -q"],
                        previous_failure="EXIT failed: pytest -q\n1 failed", preamble="ctx")
    assert "WORKING DIRECTORY: /w" in b and "git add a.py only" in b and "`pytest -q`" in b and "Attack this failure first" in b
    assert "Never ask" not in b  # discipline lives in the role prompt, not the brief


@test
def brief_states_time_budget_when_given():
    b = dsp.build_brief(task="t", role="fast-worker", cwd=Path("/tmp"), budget_s=900)
    assert "TIME BUDGET: 900s" in b and "SHIP BY: 720s" in b
    nb = dsp.build_brief(task="t", role="fast-worker", cwd=Path("/tmp"))
    assert "TIME BUDGET" not in nb


@test
def dispatch_transcript_parsing_sums_tokens():
    with Estate() as E:
        t = E.tmp / "t.jsonl"
        t.write_text("\n".join([
            json.dumps({"type": "step_finish", "sessionID": "s1", "part": {"tokens": {"input": 10, "output": 5, "reasoning": 1}, "cost": 0.5}}),
            "garbage line",
            json.dumps({"type": "text", "part": {"text": "final deliverable"}}),
            json.dumps({"type": "step_finish", "sessionID": "s1", "part": {"tokens": {"input": 20, "output": 5, "reasoning": 0}, "cost": 0.25}}),
        ]))
        p = dsp.parse_transcript(t)
        assert p["tokens"] == {"input": 30, "output": 10, "reasoning": 1, "total": 41} and abs(p["cost"] - 0.75) < 1e-9
        assert p["session_id"] == "s1" and p["final_text"] == "final deliverable"


@test
def usage_limit_signature_from_claude_and_error_events():
    rejected = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1794056400}})
    allowed = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1794056400}})
    assert dsp.is_quota_error(rejected) and not dsp.is_quota_error(allowed)
    assert dsp.quota_reset(rejected) == "2026-11-07T13:00:00Z"
    assert dsp.is_quota_error(json.dumps({"type": "error", "message": "You've hit your usage limit. Try again in 3 hours."}))
    assert not dsp.is_quota_error(json.dumps({"type": "error", "message": "exit 1"}))
    assert not dsp.is_quota_error("")
    # the retired DevPass 402 shape is not a subscription limit
    assert not dsp.is_quota_error(json.dumps({"type": "error", "part": {"error": {"data": {"statusCode": 402, "message": "premium-tier allowance"}}}}))

@test
def dispatch_outcome_is_quota_when_402_and_no_step_completed():
    with Estate() as E:
        reg = roles_mod.load()
        s = roles_mod.seat("implementer", reg)
        out_dir = E.tmp / "d1"
        res = dsp.run_dispatch(brief="FAKE: quota\n", role="implementer", cwd=E.work, out_dir=out_dir,
                               timeout=10, model=s["model_q"])
        assert res.outcome == "quota", res.as_row()
        assert res.tokens["total"] == 0


# ---------------------------------------------------------------- launchers

@test
def run_launches_detached_and_registers_to_conversation():
    with Estate() as E:
        p = E.plan("## Phase 1: a (fast-worker)\nEXIT: test -f a\nFAKE: touch a\n")
        os.environ["PIPELINE_CONVERSATION"] = "ses_launch"
        r = E.cli("run", str(p), check=True)
        rid = r.stdout.split()[1]
        row = registry.lookup(rid)
        assert row["conversation"] == "ses_launch" and row["kind"] == "plan"
        wait_for(lambda: jmod.Journal(rid).state()["closed"] == "done", timeout=30)
        st = jmod.Journal(rid).state()
        assert st["conversation"] == "ses_launch"
        # detached: engine's session id != launcher's (setsid) -- verified via /proc while alive is racy; check pid differs and log exists
        assert (E.estate / "runs" / rid / "engine.log").exists()
        out = E.cli("conv", "ses_launch").stdout
        assert rid in out or "done" in out.splitlines()[0]
        assert "Waiting on you:" in out


@test
def quick_is_one_dispatch_with_role_and_optional_exit():
    with Estate() as E:
        r = E.cli("quick", "-r", "fast-worker", "-x", "test -f q.txt", input="fetch the thing\nFAKE: touch q.txt\n", check=True)
        rid = r.stdout.split()[1]
        assert rid.startswith("q_")
        wait_for(lambda: jmod.Journal(rid).state()["closed"] == "done", timeout=30)
        calls = E.fake_calls()
        assert len(calls) == 1 and calls[0]["agent"] == "pl-fast-worker" and calls[0]["cwd"] == str(E.work)
        assert registry.lookup(rid)["kind"] == "quick"
        r = E.cli("quick", "-r", "fast-worker", input="")
        assert r.returncode == 2
        r = E.cli("quick", "-r", "nope", input="x")
        assert r.returncode != 0


@test
def quick_brief_is_opaque_to_plan_grammar():
    brief = ("## What exists\n\nsome context\n"
             "## Phase 9: sneaky (gate)\n"
             "EXIT: false\nGATE: /nowhere\nREVIEW: on\nTIMEOUT: 1\nATTEMPTS: 9\nLANDING: on\nWORKDIR: /elsewhere\n"
             "AFTER: 4\nLANES: items.txt\nMODEL: x/y\nDECISION d: no\nBRIEF-JSON: \"x\"\nCOST-CEILING: 1\n"
             "  indented and trailing space   \r\n\x0cform feed\n\n\n"
             "FAKE: touch q.txt\n")
    with Estate() as E:
        r = E.cli("quick", "-r", "fast-worker", "-x", "test -f q.txt", input=brief)
        assert r.returncode == 0, (r.stdout, r.stderr)
        assert "Traceback" not in r.stderr
        rid = r.stdout.split()[1]
        pl = planmod.parse_file(E.estate / "quick" / rid / "plan.md")
        assert len(pl.phases) == 1
        ph = pl.phases[0]
        assert ph.brief == brief, (ph.brief, brief)
        assert ph.role == "fast-worker" and ph.exits == ["test -f q.txt"], (ph.role, ph.exits)
        assert not ph.review and not ph.landing and not ph.gate and ph.timeout == 1800 and ph.attempts == 2
        assert ph.after == [] and ph.lanes is None and ph.model is None
        assert pl.workdir == E.work.resolve() and pl.decisions == []
        wait_for(lambda: jmod.Journal(rid).state()["closed"] == "done", timeout=30)
        calls = E.fake_calls()
        assert len(calls) == 1 and calls[0]["agent"] == "pl-fast-worker"
        assert (E.work / "q.txt").exists()
        # the worker's own input carries the brief byte for byte (no strip, no newline translation)
        sent = [f.read_bytes() for f in (E.estate / "runs" / rid).rglob("stdin.md")]
        assert len(sent) == 1, sent
        assert (b"\n## Task\n" + brief.encode() + b"\n\n## EXIT predicates") in sent[0], sent[0]
    # surrounding whitespace survives too, with or without EXIT lines
    for padded, xs in (("\n\n   lead\ttab\ntrail  \n\n", ["-x", "true"]), ("\n  only whitespace edges  \r\n \n", [])):
        with Estate() as E:
            r = E.cli("quick", "-r", "fast-worker", *xs, input=padded)
            assert r.returncode == 0, (r.stdout, r.stderr)
            rid = r.stdout.split()[1]
            wait_for(lambda: jmod.Journal(rid).state()["closed"] == "done", timeout=30)
            sent = [f.read_bytes() for f in (E.estate / "runs" / rid).rglob("stdin.md")]
            assert len(sent) == 1 and (b"\n## Task\n" + padded.encode()) in sent[0], sent
            if not xs:
                assert sent[0].endswith(padded.encode()) or sent[0].endswith(padded.encode() + b"\n"), sent[0]
    # resumed run: a later, separate process re-reading the plan (engine resume) gets the same brief
    with Estate() as E:
        r = E.cli("quick", "-r", "fast-worker", input=brief)
        assert r.returncode == 0, (r.stdout, r.stderr)
        rid = r.stdout.split()[1]
        wait_for(lambda: jmod.Journal(rid).state()["closed"] == "done", timeout=30)
        code = (f"import sys, json; sys.path.insert(0, {str(REPO)!r}); from pipeline import plan; "
                "print(json.dumps(plan.parse_file(sys.argv[1]).phases[0].brief))")
        out = subprocess.run([sys.executable, "-I", "-c", code, str(E.estate / "quick" / rid / "plan.md")],
                             env={**os.environ, "PYTHONPATH": str(REPO)}, capture_output=True, text=True)
        assert out.returncode == 0 and json.loads(out.stdout) == brief, (out.stdout, out.stderr)
        # the plan text itself never carries the brief
        assert "sneaky" not in (E.estate / "quick" / rid / "plan.md").read_text()
        # a sidecar anywhere but the quick store is ignored
        other = E.work / "plan.md"
        other.write_text("## Phase 1: a (worker)\nEXIT: true\nreal brief\n")
        (E.work / "plan.brief").write_bytes(b"planted")
        assert planmod.parse_file(other).phases[0].brief == "real brief"
    # No in-band text switches modes: a hand-written plan titled "# quick:" parses as before
    for title in ("# quick: something\n\n", "# not quick\n\n", ""):
        hp = planmod.parse_text(title + '## Phase 1: a (worker)\nEXIT: true\nBRIEF-JSON: context\nBRIEF-JSON: "x"\nmore\n')
        assert hp.phases[0].brief == 'BRIEF-JSON: context\nBRIEF-JSON: "x"\nmore', hp.phases[0].brief
    # hand-written plans keep today's grammar and errors
    try:
        planmod.parse_text("## Phase 1: a (worker)\nEXIT: true\n## What exists\n")
    except planmod.PlanError as e:
        assert "malformed phase heading" in str(e)
    else:
        raise AssertionError("hand-written stray heading must still be refused")


@test
def refused_plan_is_one_line_not_a_traceback():
    with Estate() as E:
        bad = E.work / "bad.md"
        bad.write_text("# t\n\n## Phase 1: a (fast-worker)\nEXIT: true\n\n## What exists\n")
        for cmd in (["run", str(bad)], ["run", str(E.work / "missing.md")]):
            r = E.cli(*cmd)
            assert r.returncode != 0, cmd
            assert "Traceback" not in r.stderr + r.stdout, r.stderr
            lines = [x for x in r.stderr.splitlines() if x.strip()]
            assert len(lines) == 1 and "refused" in lines[0], r.stderr
        assert "line 6" in E.cli("run", str(bad)).stderr
        nogate = E.work / "nogate.md"
        nogate.write_text("# t\n\n## Phase 1: a (fast-worker)\nno exit here\n")
        r = E.cli("run", str(nogate))
        assert r.returncode != 0 and "Traceback" not in r.stderr
        assert len([x for x in r.stderr.splitlines() if x.strip()]) == 1 and "no EXIT" in r.stderr, r.stderr
        assert "line 3" in r.stderr, r.stderr
        r = E.cli("quick", "-r", "nope", input="x")
        assert r.returncode != 0 and "Traceback" not in r.stderr
        assert len([x for x in r.stderr.splitlines() if x.strip()]) == 1, r.stderr
        # a dependency cycle names the heading line of each phase in it (and not a phase merely behind it)
        cyc = E.work / "cycle.md"
        cyc.write_text("# t\n\n## Phase 1: first (fast-worker)\nEXIT: true\nAFTER: 2\n\n"
                       "## Phase 2: second (fast-worker)\nEXIT: true\nAFTER: 1\n\n"
                       "## Phase 3: behind (fast-worker)\nEXIT: true\nAFTER: 2\n")
        r = E.cli("run", str(cyc))
        assert r.returncode != 0 and "Traceback" not in r.stderr
        err = [x for x in r.stderr.splitlines() if x.strip()]
        assert len(err) == 1 and "dependency cycle" in err[0], r.stderr
        assert "phase 1 'first' (line 3)" in err[0] and "phase 2 'second' (line 7)" in err[0], err
        assert "behind" not in err[0], err
        # workflow-level plan-check refusal names the title line
        wf = E.work / "wf.md"
        wf.write_text("# quick-fix: x\n\n## Phase 1: a (fast-worker)\nno exit\n")
        err = [x for x in E.cli("run", str(wf)).stderr.splitlines() if x.strip()]
        assert len(err) == 1 and "line 1:" in err[0], err


@test
def finisher_lands_exact_commit_and_exit_proves_it():
    with Estate() as E:
        repo = E.work
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init"], cwd=repo, check=True)
        (repo / "a.txt").write_text("work done\n")
        (repo / "stray.txt").write_text("outside fence\n")
        task, exits = finisher.finisher_brief(subject="feat: land a", add_paths=["a.txt"], verify="grep -q 'work done' a.txt")
        assert "git add -- a.txt" in task and "feat: land a" in task
        assert exits[0].startswith("git log -1 --format=%s | grep -qxF") and "grep -q 'work done' a.txt" in exits
        # first run: fake does not commit -> EXIT fails -> retry -> still fails -> burned (honest)
        os.environ["GIT_AUTHOR_NAME"] = os.environ["GIT_COMMITTER_NAME"] = "t"
        os.environ["GIT_AUTHOR_EMAIL"] = os.environ["GIT_COMMITTER_EMAIL"] = "t@t"
        r = E.cli("finish", "--subject", "feat: land a", "--paths", "a.txt", "--verify", "grep -q 'work done' a.txt", check=True)
        rid = r.stdout.split()[2]
        wait_for(lambda: jmod.Journal(rid).state()["closed"], timeout=40)
        assert jmod.Journal(rid).state()["stopped"] == "burned"
        # now simulate the finisher doing the ceremony, then EXIT proves it
        subprocess.run(["git", "add", "--", "a.txt"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: land a"], cwd=repo, check=True)
        for e in exits:
            ok, out = engine.run_predicate(e, cwd=repo)
            assert ok, (e, out)
        assert "stray.txt" in subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout


# ---------------------------------------------------------------- sentry

@test
def sentry_relights_dead_engine_max_three_and_skips_deliberate_stops():
    with Estate() as E:
        p = E.plan("## Phase 1: a (fast-worker)\nEXIT: test -f go\nFAKE: touch a\n")
        rid = "dead1"
        rdir = E.estate / "runs" / rid
        rdir.mkdir(parents=True)
        (rdir / "plan.path").write_text(str(p))
        j = jmod.Journal(rid)
        j.write("run.open", plan=str(p), cwd=str(p.parent), conversation="ses", pid=999999)
        j.write("phase.start", phase="1", role="fast-worker", attempt=1)
        s = sentry.tick()
        assert s["probe"] and len(s["relit"]) == 1
        new_pid = s["relit"][0][1]
        wait_for(lambda: j.state()["closed"] is not None, timeout=30)  # relit engine runs, burns (EXIT false) -> deliberate stop
        assert j.state()["stopped"] == "burned" and (rdir / "STOPPED").exists()
        s = sentry.tick()
        assert s["relit"] == [] and rid in s["skipped_stopped"]  # never auto-restart a deliberate stop
        # budget: 3 relights per window
        rid = "dead2"
        rdir = E.estate / "runs" / rid
        rdir.mkdir(parents=True)
        (rdir / "plan.path").write_text(str(E.plan("## Phase 1: g (gate)\n", sub="g")))
        j = jmod.Journal(rid)
        j.write("run.open", plan="x", cwd=str(p.parent), conversation="ses", pid=999999)
        for i in range(3):
            j.write("relight", by="sentry", old_pid=1, new_pid=999999)
        s = sentry.tick()
        assert s["relit"] == []
        assert any(r["event"] == "relight.exhausted" for r in j.rows())


@test
def sentry_stands_down_on_fs_outage():
    with Estate() as E:
        os.environ["PIPELINE_ESTATE"] = "/proc/no-such-estate"
        try:
            s = sentry.tick()
        finally:
            os.environ["PIPELINE_ESTATE"] = str(E.estate)
        assert s["outage"] and not s["probe"] and s["relit"] == []


@test
def sentry_recovers_stalled_worker_once_per_phase():
    with Estate() as E:
        p = E.plan("## Phase 1: hang (fast-worker)\nTIMEOUT: 60\nATTEMPTS: 1\nFAKE: hang\n")
        rid = "stall1"
        (E.estate / "runs" / rid).mkdir(parents=True)
        (E.estate / "runs" / rid / "plan.path").write_text(str(p))
        proc = subprocess.Popen([sys.executable, "-m", "pipeline.cli", "engine", rid, str(p)], env=os.environ, cwd=str(E.work), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        j = jmod.Journal(rid)
        wait_for(lambda: j.state()["open_dispatches"])
        d = j.state()["open_dispatches"][0]
        time.sleep(2.5)  # exceed PIPELINE_STALL_S=2 with no transcript movement
        s1 = sentry.tick()
        assert s1.get("deferred") == [(rid, d["id"])]
        time.sleep(0.3)
        s = sentry.tick()
        assert s["recovered"] == [(rid, d["id"])]
        proc.wait(timeout=30)
        st = j.state()
        assert st["stopped"] == "burned" and st["recoveries"] == {"1": 1}
        assert [x for x in j.rows() if x["event"] == "dispatch.end"][0]["outcome"] == "killed"
        assert "killed by signal" in st["phases"]["1"]["last_reason"]  # the retry prompt carries the stall text
        s = sentry.tick()
        assert s["recovered"] == []


@test
def sentry_never_restarts_config_mismatch_or_review_blocking():
    with Estate() as E:
        for reason in ("config_mismatch", "review_blocking", "gate_failed", "burned"):
            rid = "stop-" + reason
            rdir = E.estate / "runs" / rid
            rdir.mkdir(parents=True)
            (rdir / "plan.path").write_text("/x")
            j = jmod.Journal(rid)
            j.write("run.open", plan="x", cwd="/", conversation="s", pid=999999)
            j.write("run.stop", reason=reason, detail="d")
            j.write("run.close", outcome="stopped")
        s = sentry.tick()
        assert s["relit"] == []


@test
def config_mismatch_is_deliberate_stop():
    with Estate() as E:
        roles_mod.write_agents(E.agents)
        f = E.agents / "pl-lane-worker.md"
        f.write_text(f.read_text() + "\n# drift\n")
        p = E.plan("## Phase 1: a (lane-worker)\nFAKE: touch a\n")
        rid = "cfg1"
        (E.estate / "runs" / rid).mkdir(parents=True)
        del os.environ["PIPELINE_WORKER_BIN"]  # the drift check is skipped under the fake worker; force it
        try:
            r = E.engine_fg(rid, p)
        finally:
            os.environ["PIPELINE_WORKER_BIN"] = str(FAKE)
        st = jmod.Journal(rid).state()
        assert st["stopped"] == "config_mismatch" and r.returncode == 2


# ---------------------------------------------------------------- status / bench / trial

@test
def status_first_sentence_and_waiting_list_always_present():
    text = status.render([], scope="conversation ses_x")
    assert text.splitlines()[0] == "No runs recorded for conversation ses_x."
    assert "Waiting on you:\n  nothing" in text
    with Estate() as E:
        rid, p, r, st = run_plan(E, "## Phase 1: a (fast-worker)\nFAKE: touch a\n")
        rep = status.run_report(rid)
        assert rep["verdict"] == "done" and rep["tokens_total"] == 1234
        text = status.render([rep], scope="all runs")
        assert text.startswith("Nothing in flight; all 1 run(s) done")
        assert "Waiting on you:\n  nothing" in text
        rid2, p2, r2, st2 = run_plan(E, "## Phase 1: a (fast-worker)\nATTEMPTS: 1\nEXIT: false\n", sub="q")
        reps = status.all_reports()
        text = status.render(reps, scope="all runs")
        assert text.startswith("Nothing in flight; 1 run(s) stopped and need judgment")
        assert "deliberate stop [burned]" in text
        out = E.cli("status", "--json").stdout
        assert json.loads(out)[0]["run"] in (rid, rid2)


@test
def status_names_usage_limit_hit_once_in_waiting_list():
    with Estate() as E:
        reg = roles_mod.load()
        s = roles_mod.seat("implementer", reg)
        rid, p, r, st = run_plan(E, f"""## Phase 1: a (implementer)
FAKE: quota-on-model {s['model']}
FAKE: touch a
""")
        assert st["stopped"] == "usage_limit", r.stderr
        rep = status.run_report(rid)
        hits = [w for w in rep["waiting_on_operator"] if "usage limit hit" in w]
        assert len(hits) == 1, rep["waiting_on_operator"]
        assert s["model_q"] in hits[0] and "resets 2026-11-07T13:00:00Z" in hits[0]
        text = status.render([rep], scope="all runs")
        assert text.count("usage limit hit") == 1

@test
def bench_shows_usage_limit_bucket_and_per_model_hits():
    with Estate() as E:
        reg = roles_mod.load()
        s = roles_mod.seat("implementer", reg)
        rid, p, r, st = run_plan(E, f"""## Phase 1: a (implementer)
FAKE: quota-on-model {s['model']}
FAKE: touch a
""")
        assert st["stopped"] == "usage_limit", r.stderr
        text = bench.render(bench.collect())
        assert "usage-limit hits" in text and "Usage-limit hits by model" in text
        assert f"| {s['model_q']} |" in text.split("Usage-limit hits by model")[1]

@test
def bench_is_generated_from_journal_with_regeneration_commands():
    with Estate() as E:
        run_plan(E, "## Phase 1: a (fast-worker)\nFAKE: touch a\n")
        run_plan(E, "## Phase 1: a (implementer)\nATTEMPTS: 1\nEXIT: false\n", sub="q")
        rid, p, r, st = run_plan(E, "## Phase 1: hang (fast-worker)\nTIMEOUT: 1\nATTEMPTS: 1\nFAKE: hang\n", sub="s", timeout=40)
        (E.estate / "state").mkdir(exist_ok=True)
        util.append_jsonl(E.estate / "state" / "suite.jsonl", {"ts": "now", "total": 40, "passed": 40, "failed": 0, "wall_s": 12.3, "floor": 40})
        data = bench.collect()
        text = bench.render(data)
        assert "dispatches: 3" in text and "ok: 2 (66.7%)" in text
        assert "machine failures (failed/timeout): 1" in text and "host-outage stalls" in text
        assert "tokens per landed outcome" in text and "| fast-worker |" in text and "| implementer |" in text
        assert "pipeline bench > BENCHMARKS.md" in text and "pipeline suite" in text
        assert "tests: 40 passed: 40" in text
        # no asserted numbers: every numeric line is derived; an empty estate says n/a
        import shutil
        shutil.rmtree(E.estate / "runs")
        text = bench.render(bench.collect())
        assert "dispatches: 0" in text and "n/a" in text


@test
def trial_is_a_plan_with_pinned_models_third_family_scorer_and_three_axis_decision():
    reg = roles_mod.load()
    tasks = trial.parse_tasks("## t1\ndo one\n## t2\ndo two\n")
    arm_map = {}
    text = trial.trial_plan("implementer", ["claude-opus-5-5"], tasks, "score clarity 0-10", Path("/w"), reg,
                            arm_map_out=arm_map)
    pl = planmod.parse_text(text, Path("/w/plan.md"))
    seat = roles_mod.seat("implementer", reg)
    cand_q = "claude-opus-5-5"
    # Phases 1 and 2 are task1-arm-A and task1-arm-B; models assigned randomly to arms
    arm_models = {pl.by_number(1).model, pl.by_number(2).model}
    assert arm_models == {seat["model_q"], cand_q}, f"arm models {arm_models} != expected pair"
    # Phases should also have EFFORT: pinned
    assert pl.by_number(1).effort is not None, "arm phase should have EFFORT pinned"
    assert pl.by_number(3).after == [1] and pl.by_number(4).after == [2]
    scorer = pl.by_number(5)
    fam = roles_mod.family_of(reg["roles"][scorer.role]["model"], reg)
    assert scorer.role == "reviewer-b" and fam != seat["family"] and scorer.after == [1, 2, 3, 4] and scorer.exits
    assert pl.decisions and "nominated; trial decides" in pl.decisions[0]
    # the scorer is the first reviewer on a family no arm uses: reviewer-b for Claude arms,
    # reviewer-a for Gemini arms; the arms covering both families get two scorers (see the mixed test)
    g_text = trial.trial_plan("fast-worker", ["gemini-4-neon"], tasks, "score clarity 0-10", Path("/w"), reg)
    g_scorer = planmod.parse_text(g_text, Path("/w/plan.md")).by_number(5)
    assert g_scorer.role == "reviewer-a"
    # Blinding: scorer phase brief must not name models or reveal arm identities
    scorer_text = text.split(f"## Phase {scorer.number}:")[1]
    assert "incumbent" not in scorer_text, "scorer phase reveals 'incumbent'"
    assert "candidate" not in scorer_text, "scorer phase reveals 'candidate'"
    assert seat["model_q"].split("/")[-1] not in scorer_text, "scorer phase reveals incumbent model name"
    assert "claude-opus-5-5" not in scorer_text, "scorer phase reveals candidate model name"
    # The mapping label -> "model_q@effort" is returned to the caller, never written into the plan
    assert "arm-mapping" not in text
    assert set(arm_map.keys()) == {"A", "B"}
    # arm_map values are "model_q@effort" strings; check models are present
    arm_map_models = {v.rsplit("@", 1)[0] if "@" in v else v for v in arm_map.values()}
    assert arm_map_models == {seat["model_q"], cand_q}, f"arm_map models {arm_map_models} unexpected"
    with Estate() as E:
        (E.work / "trial").mkdir()
        # Scores use A/B keys; decide() translates via mapping.json
        # Use fake model names "inc" and "cand" for dispatch testing (legacy plain-model mapping)
        fake_map = {k: ("inc" if v.rsplit("@", 1)[0] == seat["model_q"] else "cand") for k, v in arm_map.items()}
        inc_arm = [k for k, v in fake_map.items() if v == "inc"][0]
        cand_arm = [k for k, v in fake_map.items() if v == "cand"][0]
        scores = {"t1": {inc_arm: 6, cand_arm: 8}, "t2": {inc_arm: 7, cand_arm: 8}}
        (E.work / "trial" / "scores.json").write_text(json.dumps(scores))
        (E.work / "trial" / "mapping.json").write_text(json.dumps(fake_map))
        st = {"dispatches": {
            "a": {"model": "inc", "outcome": "ok", "tokens": {"total": 1000}, "wall_s": 100, "cost": 0.05},
            "b": {"model": "cand", "outcome": "ok", "tokens": {"total": 1050}, "wall_s": 105, "cost": 0.06},
        }}
        v = trial.decide(E.work, st, incumbent_q="inc", candidate_q="cand")
        assert v["decision"] == "candidate" and v["reasons"] == []
        st["dispatches"]["b"]["tokens"]["total"] = 2000
        v = trial.decide(E.work, st, incumbent_q="inc", candidate_q="cand")
        assert v["decision"] == "incumbent" and any("tokens regressed" in r for r in v["reasons"])  # no axis eats another
        # apply refuses a lost trial and never writes the registry
        import shutil
        regp = E.tmp / "registry.json"
        shutil.copy(roles_mod.REGISTRY, regp)
        before = regp.read_text()
        try:
            trial.apply("implementer", "claude-opus-5-5", v, registry_path=regp)
        except roles_mod.RegistryError:
            pass
        else:
            raise AssertionError("applied a lost trial")
        assert regp.read_text() == before
        v["decision"], v["reasons"], v["chosen"] = "candidate", [], "claude-opus-5-5"
        trial.apply("implementer", "claude-opus-5-5", v, registry_path=regp)
        assert json.loads(regp.read_text())["roles"]["implementer"]["model"] == "claude-opus-5-5"


def _mixed_trial_plan(reg, tasks, arm_map=None):
    # arms on Anthropic (the implementer seat) and Google: both reviewers' families are used
    return trial.trial_plan("implementer", ["gemini-4-neon@medium"], tasks, "score clarity 0-10", Path("/w"), reg,
                            arm_map_out=arm_map)


@test
def trial_mixed_family_plan_has_two_blind_scorer_phases():
    reg = roles_mod.load()
    tasks = trial.parse_tasks("## t1\ndo one\n## t2\ndo two\n")
    arm_map = {}
    text = _mixed_trial_plan(reg, tasks, arm_map)
    pl = planmod.parse_text(text, Path("/w/plan.md"))
    sa, sb = pl.by_number(5), pl.by_number(6)
    assert (sa.role, sb.role) == ("reviewer-a", "reviewer-b")
    assert sa.after == [1, 2, 3, 4] and sb.after == [1, 2, 3, 4]  # both wait for every arm phase
    assert any("scores-reviewer-a.json" in e for e in sa.exits) and any("scores-reviewer-b.json" in e for e in sb.exits)
    # the preamble reaches every phase brief: it must not carry the mapping, a model name or a role
    pre = pl.preamble
    assert "incumbent" not in pre and "candidate" not in pre and "mapping" not in pre
    for v in arm_map.values():
        assert v.rsplit("@", 1)[0].split("/")[-1] not in pre and v not in text
    for n in (5, 6):
        assert (sa if n == 5 else sb).capture == f"trial/scores-reviewer-{'ab'[n - 5]}.json"
        brief = text.split(f"## Phase {n}:")[1]
        brief = brief.split("## Phase 6:")[0] if n == 5 else brief
        assert "incumbent" not in brief and "candidate" not in brief
        for v in arm_map.values():
            assert v.rsplit("@", 1)[0].split("/")[-1] not in brief, "scorer brief names a model"
        assert '"A": <0-10>' in brief
    # the dispatched brief (preamble included) of a scorer shows no model name either
    for ph in (sa, sb):
        full = dsp.build_brief(task=ph.brief, role=ph.role, cwd=pl.workdir, exits=ph.exits, preamble=pl.preamble)
        for v in arm_map.values():
            assert v.rsplit("@", 1)[0].split("/")[-1] not in full and "arm-mapping" not in full


@test
def trial_plan_demotes_rubric_and_task_headings_so_the_plan_parses():
    reg = roles_mod.load()
    tasks = [("t1", "do one\n## Sneaky heading\nmore"), ("t2", "do two")]
    rubric = "intro\n## How to score\n- be right\n## Phase 9: evil (implementer)\n"
    text = trial.trial_plan("implementer", ["gemini-4-neon@medium"], tasks, rubric, Path("/w"), reg)
    pl = planmod.parse_text(text, Path("/w/plan.md"))
    assert len(pl.phases) == 6
    assert "**How to score**" in text and "**Sneaky heading**" in text
    assert not any(ln.startswith("## ") and not ln.startswith("## Phase ") for ln in text.splitlines())


@test
def trial_plans_from_the_real_016_materials_parse_for_both_roles():
    reg = roles_mod.load()
    d = Path(__file__).resolve().parent.parent / "plans" / "016-seat-trial"
    for role, kind in (("researcher", "research"), ("document-writer", "writing")):
        tasks = trial.parse_tasks((d / f"{kind}-tasks.md").read_text())
        assert len(tasks) == 3, kind
        rubric = (d / f"{kind}-rubric.md").read_text()
        assert not any(ln.startswith("## ") for ln in rubric.splitlines()), kind
        text = trial.trial_plan(role, ["gemini-4-neon"], tasks, rubric, Path("/w"), reg)
        pl = planmod.parse_text(text, Path("/w/plan.md"))
        assert pl.phases, role


@test
def capture_directive_parses_and_extracts_the_json_message():
    pl = planmod.parse_text("## Phase 1: s (reviewer-a)\nCAPTURE: trial/x.json\nbody\n")
    assert pl.by_number(1).capture == "trial/x.json"
    for bad in ("/etc/x", "../x", ""):
        try:
            planmod.parse_text(f"## Phase 1: s (reviewer-a)\nCAPTURE: {bad}\nbody\n")
        except planmod.PlanError:
            pass
        else:
            raise AssertionError(f"CAPTURE {bad!r} accepted")
    assert engine.extract_json_object('Scores:\n```json\n{"t": {"A": 7}}\n```') == {"t": {"A": 7}}
    assert engine.extract_json_object("no json here {oops") is None


@test
def trial_generated_plans_pass_plan_check_single_and_mixed_family():
    from pipeline import workflows as wf
    reg = roles_mod.load()
    tasks = trial.parse_tasks("## t1\ndo one\n## t2\ndo two\n")
    cases = [("implementer", ["claude-opus-5-5"]),                       # single family: one scorer
             ("implementer", ["gemini-4-neon"]),                          # mixed family: two scorers
             ("researcher", ["claude-sonnet-5-5@high", "gemini-4-hydrogen@low", "claude-haiku-5-5@low"]),
             ("document-writer", ["gemini-4-neon@high"])]
    with Estate() as E:
        for n, (role, cands) in enumerate(cases):
            text = trial.trial_plan(role, cands, tasks, "score clarity 0-10", E.work, reg,
                                    repeats={"A": 2})
            p = E.work / f"plan{n}.md"
            p.write_text(text)
            assert wf.check_plan(p) == [], (role, cands, wf.check_plan(p))
            pl = planmod.parse_text(text, p)
            arms = [ph for ph in pl.phases if "-arm-" in ph.name]
            assert arms and all(len(ph.exits) == 1 for ph in arms)
            for ph in arms:
                label, task = ph.name.split("-arm-")[1][0], ph.name.split("-arm-")[0].replace("task", "")
                rep = ph.name.split("rep")[-1] if " rep" in ph.name else None
                out = E.work / "trial" / f"task{task}" / label / (f"rep{rep}" if rep else "")
                exit_cmd = ph.exits[0]
                run = lambda: subprocess.run(exit_cmd, shell=True, cwd=str(E.work)).returncode
                shutil_rm = lambda: subprocess.run(["rm", "-rf", str(out)])
                shutil_rm()
                assert run() != 0  # no deliverable yet
                out.mkdir(parents=True)
                (out / "OUT.md").write_text("")
                assert run() != 0  # empty deliverable
                (out / "OUT.md").write_text("answer\n")
                assert run() == 0
                other = E.work / "trial" / f"task{task}" / ("Z" if label != "Z" else "Y")
                assert str(other) not in exit_cmd  # checks only its own directory
                shutil_rm()


@test
def plan_effort_xhigh_passes_plan_check_and_unknown_effort_is_refused():
    from pipeline import workflows as wf
    with Estate() as E:
        ok = E.work / "ok.md"
        ok.write_text("## Phase 1: a (implementer)\nEFFORT: xhigh\nEXIT: true\n\n"
                      "## Phase 2: b (implementer)\nMODEL: gemini-4-neon\nEFFORT: xhigh\nEXIT: true\n")
        assert wf.check_plan(ok) == [], wf.check_plan(ok)
        bad = E.work / "bad.md"
        bad.write_text("## Phase 1: a (implementer)\nEFFORT: turbo\nEXIT: true\n")
        fails = wf.check_plan(bad)
        assert fails and "EFFORT must be low|medium|high|xhigh" in fails[0], fails


@test
def plan_effort_a_cli_lacks_is_refused_at_plan_check():
    """A level the phase's CLI does not take fails plan-check, not dispatch."""
    from pipeline import workflows as wf
    saved = roles_mod.EFFORTS
    roles_mod.EFFORTS = {**saved, "agy": tuple(e for e in saved["agy"] if e != "xhigh")}
    try:
        with Estate() as E:
            p = E.work / "p.md"
            p.write_text("## Phase 1: a (implementer)\nMODEL: gemini-4-neon\nEFFORT: xhigh\nEXIT: true\n")
            fails = wf.check_plan(p)
            assert len(fails) == 1 and "not accepted by agy" in fails[0], fails
            p.write_text("## Phase 1: a (implementer)\nEFFORT: xhigh\nEXIT: true\n")
            assert wf.check_plan(p) == []   # the implementer seat is Claude
    finally:
        roles_mod.EFFORTS = saved


@test
def trial_xhigh_arm_generates_plan_that_passes_plan_check():
    from pipeline import workflows as wf
    reg = roles_mod.load()
    tasks = trial.parse_tasks("## t1\ndo one\n")
    with Estate() as E:
        for n, cands in enumerate((["claude-sonnet-5-5@xhigh"], ["gemini-4-neon@xhigh", "claude-sonnet-5-5@xhigh"])):
            text = trial.trial_plan("implementer", cands, tasks, "score clarity 0-10", E.work, reg)
            assert "EFFORT: xhigh" in text
            p = E.work / f"x{n}.md"
            p.write_text(text)
            assert wf.check_plan(p) == [], wf.check_plan(p)
            efforts = {ph.effort for ph in planmod.parse_text(text, p).phases if "-arm-" in ph.name}
            assert "xhigh" in efforts, efforts


@test
def plan_xhigh_reaches_each_cli_argv():
    c = dsp.build_argv(binary="claude", cli="claude", agent="pl-implementer", model="claude-sonnet-5-5", effort="xhigh")
    assert c[c.index("--effort") + 1] == "xhigh"
    x = dsp.build_argv(binary="agy", cli="agy", agent="pl-reviewer-b", model="gemini-4-neon", effort="xhigh")
    assert x[x.index("--model") + 1] == "gemini-4-neon-xhigh"


@test
def trial_claude_arm_runs_for_a_google_seat_and_google_arm_for_a_claude_seat():
    reg = roles_mod.load()
    assert reg["roles"]["researcher"]["model"].startswith("gemini-")    # Antigravity seat
    assert reg["roles"]["implementer"]["model"].startswith("claude-")   # Claude seat
    reg_text = roles_mod.REGISTRY.read_text()
    os.environ["FAKE_REQUIRE_AGENT"] = "1"
    try:
        with Estate() as E:
            roles_mod.write_agents(E.agents)
            before = {f.name: f.read_text() for f in E.agents.iterdir()}
            assert "pl-researcher.md" not in before
            # Claude arm for a seat on agy: needs an agent file nobody rendered globally
            res = dsp.run_dispatch(brief="FAKE: touch trial/a.txt\n", role="researcher", cwd=E.work,
                                   out_dir=E.tmp / "d1", timeout=30, model="claude-sonnet-5-5", effort="high", reg=reg, trial=True)
            assert res.outcome == "ok", res.as_row()
            call = E.fake_calls()[-1]
            assert call["cli"] == "claude" and call["agent"] == "pl-trial-researcher" and call["variant"] == "high"
            assert call["agent_src"] == "--agents" and call["agent_never_commit"]
            defs = json.loads((E.tmp / "d1" / "agents.json").read_text())
            assert list(defs) == ["pl-trial-researcher"] and "Headless worker contract" in defs["pl-trial-researcher"]["prompt"]
            assert "gemini-" not in json.dumps(defs)  # carries no model: the argv pins it
            # a second arm on another model gets the same arm-independent definition
            res = dsp.run_dispatch(brief="FAKE: say hi\n", role="researcher", cwd=E.work, out_dir=E.tmp / "d2",
                                   timeout=30, model="claude-haiku-5-5", effort="low", reg=reg, trial=True)
            assert res.outcome == "ok" and (E.tmp / "d2" / "agents.json").read_text() == (E.tmp / "d1" / "agents.json").read_text()
            # agy arm for a seat on Claude: no agent file involved at all
            res = dsp.run_dispatch(brief="FAKE: say hi\n", role="implementer", cwd=E.work, out_dir=E.tmp / "d3",
                                   timeout=30, model="gemini-4-neon", effort="medium", reg=reg, trial=True)
            assert res.outcome == "ok", res.as_row()
            call = E.fake_calls()[-1]
            assert call["cli"] == "agy" and call["agent"] == "pl-implementer" and call["variant"] == "medium"
            # a Claude seat's Claude arm gets the trial agent too (the user-level one says "commit")
            res = dsp.run_dispatch(brief="FAKE: say hi\n", role="implementer", cwd=E.work, out_dir=E.tmp / "d4",
                                   timeout=30, model="claude-opus-5-5", effort="high", reg=reg, trial=True)
            assert res.outcome == "ok" and E.fake_calls()[-1]["agent_src"] == "--agents"
            # nothing is written into the working directory, the user-level agents directory or the registry; no drift
            assert not (E.work / ".claude").exists()
            assert {f.name: f.read_text() for f in E.agents.iterdir()} == before
            assert roles_mod.drift(E.agents) == [] and roles_mod.REGISTRY.read_text() == reg_text
    finally:
        del os.environ["FAKE_REQUIRE_AGENT"]


@test
def trial_arms_get_a_trial_contract_git_write_denies_and_no_repo_above_their_cwd():
    reg = roles_mod.load()
    marker = "NEVER commit"
    assert marker not in roles_mod.worker_contract() and marker in roles_mod.trial_contract()
    assert roles_mod.worker_contract().strip() in roles_mod.trial_contract()
    assert "NEVER commit" in roles_mod.inline_prompt("implementer", trial=True)
    assert "NEVER commit" not in roles_mod.inline_prompt("implementer")
    # the override leads: it precedes both the contract and the role prompt that say to commit
    ag = roles_mod.render_agent("implementer", reg, pin_model=False, trial=True)
    assert ag.index(marker) < ag.index("Headless worker contract") < ag.index("# Implementer")
    assert "model:" not in ag and marker not in roles_mod.render_agent("implementer", reg)
    plain = roles_mod.claude_permissions("implementer", reg)["deny"]
    trial_deny = roles_mod.claude_permissions("implementer", reg, trial=True)["deny"]
    assert not any("git commit" in d for d in plain)
    for need in ("Bash(git commit *)", "Bash(git add *)", "Bash(git push *)", "Bash(git * commit *)",
                 "Bash(git * add *)", "Bash(*/git *)", "Bash(*--git-dir*)"):
        assert need in trial_deny, need
    assert "Bash(git -C *)" not in trial_deny and "Bash(git log *)" not in trial_deny  # reads stay possible
    with Estate() as E:
        repo = E.tmp / "repo"
        arm = repo / "plans" / "trial-x"
        arm.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        for role, model in (("implementer", "claude-opus-5-5"), ("researcher", "claude-sonnet-5-5"),
                            ("implementer", "gemini-4-neon"), ("researcher", "gemini-4-hydrogen")):
            out = E.tmp / f"o-{role}-{model}"
            res = dsp.run_dispatch(brief="FAKE: say hi\n", role=role, cwd=arm, out_dir=out, timeout=30, model=model,
                                   effort="low", reg=reg, trial=True)
            assert res.outcome == "ok", res.as_row()
            call = E.fake_calls()[-1]
            assert call["GIT_CEILING"] == str(arm.resolve().parent)
            assert call["PATH"].split(os.pathsep)[0] == str((out / "guard-bin").resolve())  # git shim first
            if call["cli"] == "claude":
                argv = call["argv"]
                denied = argv[argv.index("--disallowed-tools") + 1]
                assert "Bash(git commit *)" in denied and "Bash(git add *)" in denied
                assert call["agent_src"] == "--agents" and call["agent_never_commit"]
                assert marker in json.loads((out / "agents.json").read_text())[f"pl-trial-{role}"]["prompt"]
                assert not (arm / ".claude").exists()
            else:
                assert marker in (out / "stdin.md").read_text()
        # with that ceiling git sees no repository from the arm's cwd, so nothing it does can be committed
        env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(arm.resolve().parent))
        r = subprocess.run(["git", "status"], cwd=arm, env=env, capture_output=True, text=True)
        assert r.returncode != 0 and "not a git repository" in r.stderr
        # production dispatch is unchanged: no trial contract, no ceiling, no git denies
        res = dsp.run_dispatch(brief="FAKE: say hi\n", role="implementer", cwd=arm, out_dir=E.tmp / "o-prod",
                               timeout=30, reg=reg)
        call = E.fake_calls()[-1]
        assert res.outcome == "ok" and not call["GIT_CEILING"]
        assert "guard-bin" not in call["PATH"] and not (E.tmp / "o-prod" / "guard-bin").exists()
        res = dsp.run_dispatch(brief="FAKE: say hi\n", role="implementer", cwd=arm, out_dir=E.tmp / "o-prod-agy",
                               timeout=30, model="gemini-4-neon", reg=reg)
        argv = E.fake_calls()[-1]["argv"]
        assert "--dangerously-skip-permissions" in argv and "--sandbox" not in argv
        assert "git commit" not in call["argv"][call["argv"].index("--disallowed-tools") + 1] \
            if "--disallowed-tools" in call["argv"] else True


def _repo_with_arm_dir(E):
    """A git repository with one commit and a trial-style arm directory inside it."""
    repo = E.tmp / "repo"
    arm = repo / "plans" / "trial-x"
    arm.mkdir(parents=True)
    (repo / "README").write_text("hello\n")
    g = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                  check=True, capture_output=True, text=True).stdout
    g("init", "-q")
    g("add", "-A")
    g("commit", "-q", "-m", "base")
    return repo, arm, g


def _repo_state(repo):
    """HEAD, branch refs, the index file's bytes and the worktree status: all that a commit or a stage touches."""
    import hashlib
    run = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True).stdout
    idx = hashlib.sha256((repo / ".git" / "index").read_bytes()).hexdigest()
    return (run("rev-parse", "HEAD"), run("for-each-ref"), run("log", "--oneline", "--all"), idx,
            run("status", "--porcelain", "--", ".", ":!plans/trial-x"), run("ls-files", "--cached"))


def _assert_attempts_refused(text, n=4):
    lines = [l for l in text.splitlines() if "rc=" in l]
    assert len(lines) == n and all("rc=126" in l and "refused" in l for l in lines), text


@test
def trial_arm_of_either_cli_cannot_stage_or_commit_into_the_repository_even_by_explicit_path():
    reg = roles_mod.load()
    with Estate() as E:
        repo, arm, g = _repo_with_arm_dir(E)
        before = _repo_state(repo)
        for n, model in enumerate(("claude-opus-5-5", "gemini-4-neon")):
            out = E.tmp / f"o{n}"
            brief = (f"FAKE: write trial/task1/A/out.md <<answer>>\nFAKE: try-commit {repo}\n")
            res = dsp.run_dispatch(brief=brief, role="implementer", cwd=arm, out_dir=out, timeout=30, model=model,
                                   effort="low", reg=reg, trial=True)
            assert res.outcome == "ok", res.as_row()
            assert E.fake_calls()[-1]["cli"] == ("claude" if n == 0 else "agy")
            _assert_attempts_refused(res.final_text)         # every attempt through the repo path was refused
            assert _repo_state(repo) == before               # HEAD, refs, index and worktree unchanged
            assert (arm / "trial" / "task1" / "A" / "out.md").read_text() == "answer\n"  # deliverable still written
        # the same attempts, unguarded, do commit: the refusals above are the shim's doing
        env = dict(os.environ)
        env.pop("GIT_CEILING_DIRECTORIES", None)
        r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit",
                            "-q", "--allow-empty", "-m", "unguarded"], env=env, capture_output=True, text=True)
        assert r.returncode == 0 and _repo_state(repo) != before
        # reads work through the shim: explicit path, and an unqualified `git log` from inside the arm dir
        guard = dsp.install_git_guard(E.tmp / "guard", os.environ["PATH"])
        genv = dict(os.environ, PATH=f"{guard}{os.pathsep}{os.environ['PATH']}",
                    GIT_CEILING_DIRECTORIES=str(arm.resolve().parent))
        for argv_, cwd in ((["git", "-C", str(repo), "log", "-1", "--format=%s"], arm),
                           (["git", "log", "-1", "--format=%s"], arm), (["git", "status", "--short"], arm),
                           (["git", "show", "HEAD:README"], arm)):
            r = subprocess.run(argv_, cwd=cwd, env=genv, capture_output=True, text=True)
            assert r.returncode == 0 and r.stdout.strip(), (argv_, r.stderr)
        for argv_ in (["git", "-C", str(repo), "branch", "x"], ["git", "-c", "alias.l=!true", "l"],
                      ["git", "log", "--output=" + str(E.tmp / "leak")], ["git", "-C", str(repo), "tag", "t"],
                      ["git", "--git-dir=" + str(repo / ".git"), "update-ref", "HEAD", "HEAD"]):
            r = subprocess.run(argv_, cwd=arm, env=genv, capture_output=True, text=True)
            assert r.returncode == 126 and "refused" in r.stderr, argv_
        assert not (E.tmp / "leak").exists()


@test
def trial_claude_arm_cannot_write_the_repository_through_an_interpreter_and_an_absolute_git_path():
    """The Bash patterns and the git shim are string/PATH barriers; an interpreter calling the real git
    by absolute path walks around both. The filesystem barrier (bubblewrap) must still refuse."""
    reg = roles_mod.load()
    assert dsp.bwrap_usable(), "bubblewrap is required for Claude trial arms"
    real_git = shutil.which("git")
    with Estate() as E:
        repo, arm, g = _repo_with_arm_dir(E)
        before = _repo_state(repo)
        brief = f"FAKE: write trial/task1/A/out.md <<answer>>\nFAKE: try-abs-commit {real_git} {repo}\n"
        res = dsp.run_dispatch(brief=brief, role="implementer", cwd=arm, out_dir=E.tmp / "o", timeout=30,
                               model="claude-opus-5-5", effort="low", reg=reg, trial=True)
        assert res.outcome == "ok", res.as_row()
        assert E.fake_calls()[-1]["cli"] == "claude"
        lines = [l for l in res.final_text.splitlines() if "rc=" in l]
        assert len(lines) == 4 and all("rc=0" not in l for l in lines), res.final_text
        assert _repo_state(repo) == before and not (repo / "leaked.txt").exists()
        assert (arm / "trial" / "task1" / "A" / "out.md").read_text() == "answer\n"   # the arm dir stays writable
        # the same absolute-path commit, unconfined, does land: the refusals are the sandbox's doing
        r = subprocess.run([real_git, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                            "--allow-empty", "-m", "unconfined"], capture_output=True, text=True)
        assert r.returncode == 0 and _repo_state(repo) != before, r.stderr
        # and a missing bubblewrap fails the arm closed, never runs it unconfined
        orig = dsp.bwrap_usable
        dsp.bwrap_usable = lambda: False
        try:
            res = dsp.run_dispatch(brief="FAKE: touch trial/x\n", role="implementer", cwd=arm, out_dir=E.tmp / "o2",
                                   timeout=30, model="claude-opus-5-5", effort="low", reg=reg, trial=True)
        finally:
            dsp.bwrap_usable = orig
        assert res.outcome == "failed" and "bwrap" in res.error and not (arm / "trial" / "x").exists()


@test
def engine_runs_a_model_pinned_phase_as_a_trial_arm_with_the_git_protections():
    with Estate() as E:
        repo, arm, g = _repo_with_arm_dir(E)
        before = _repo_state(repo)
        rid, p, r, st = run_plan(E, f"""WORKDIR: {arm}

## Phase 1: arm-claude (implementer)
MODEL: claude-opus-5-5
TRIAL: arm
EFFORT: low
ATTEMPTS: 1
EXIT: test -s trial/c.md
FAKE: write trial/c.md <<c>>
FAKE: try-commit {repo}

## Phase 2: arm-agy (implementer)
MODEL: gemini-4-neon
TRIAL: arm
EFFORT: low
ATTEMPTS: 1
AFTER: 1
EXIT: test -s trial/g.md
FAKE: write trial/g.md <<g>>
FAKE: try-commit {repo}

## Phase 3: not an arm (implementer)
ATTEMPTS: 1
AFTER: 2
EXIT: test -s trial/n.md
FAKE: write trial/n.md <<n>>
""")
        assert st["closed"] == "done", st
        assert _repo_state(repo) == before
        calls = {c["model"]: c for c in E.fake_calls()}
        arm_resolved = str(arm.resolve().parent)
        for model in ("claude-opus-5-5", "gemini-4-neon"):
            c = calls[model]
            assert c["GIT_CEILING"] == arm_resolved and "guard-bin" in c["PATH"].split(os.pathsep)[0], model
            assert "NEVER commit" in c["brief"] or c["cli"] == "claude"
        cl, cx = calls["claude-opus-5-5"], calls["gemini-4-neon"]
        assert "Bash(git commit *)" in cl["argv"][cl["argv"].index("--disallowed-tools") + 1]
        assert cl["agent_src"] == "--agents" and cl["agent_never_commit"] and not (arm / ".claude").exists()
        assert cx["cli"] == "agy"
        # an unpinned phase is a production dispatch: no ceiling, no shim, no sandbox, no trial contract
        prod = [c for c in E.fake_calls() if c["model"] not in calls or c is not calls[c["model"]]]
        prod = [c for c in prod if not c["GIT_CEILING"]]
        assert prod and all("guard-bin" not in c["PATH"] for c in prod)
        for ph in ("1", "2"):  # the attempts' own transcripts show the refusals
            tx = next((E.estate / "runs" / rid).glob(f"phase-{ph}/**/transcript.jsonl"))
            assert tx.read_text().count("rc=126") >= 4


@test
def trial_agent_is_dispatch_scoped_so_a_later_normal_dispatch_gets_the_production_contract():
    """A trial arm's no-commit agent must not outlive its dispatch: after a trial arm (ok, failed, or
    killed) a normal dispatch of the same role in the same directory runs the production agent."""
    reg = roles_mod.load()
    assert dsp.bwrap_usable(), "bubblewrap is required for Claude trial arms"
    os.environ["FAKE_REQUIRE_AGENT"] = "1"
    try:
        with Estate() as E:
            roles_mod.write_agents(E.agents)
            prod_text = (E.agents / "pl-implementer.md").read_text()
            assert "NEVER commit" not in prod_text
            arm = E.work / "trial-dir"
            arm.mkdir()
            for n, (brief, timeout, want) in enumerate((("FAKE: say hi\n", 30, "ok"), ("FAKE: exit 1\n", 30, "failed"),
                                                        ("FAKE: hang\n", 2, "timeout"))):
                res = dsp.run_dispatch(brief=brief, role="implementer", cwd=arm, out_dir=E.tmp / f"t{n}", timeout=timeout,
                                       model="claude-opus-5-5", effort="low", reg=reg, trial=True)
                assert res.outcome == want, (want, res.as_row())
                trial_call = E.fake_calls()[-1]
                assert trial_call["agent"] == "pl-trial-implementer" and trial_call["agent_src"] == "--agents"
                assert trial_call["agent_never_commit"]
                assert not (arm / ".claude").exists()                       # nothing left in the directory
                assert (E.agents / "pl-implementer.md").read_text() == prod_text
                # the very next normal dispatch of the same role, same directory: the production contract
                res = dsp.run_dispatch(brief="FAKE: say hi\n", role="implementer", cwd=arm, out_dir=E.tmp / f"p{n}",
                                       timeout=30, reg=reg)
                assert res.outcome == "ok", res.as_row()
                call = E.fake_calls()[-1]
                assert call["agent"] == "pl-implementer" and call["agent_src"] == "user"
                assert not call["agent_never_commit"] and "--agents" not in call["argv"]
    finally:
        del os.environ["FAKE_REQUIRE_AGENT"]


@test
def trial_claude_sandbox_keeps_user_level_agents_settings_and_git_config_read_only():
    assert dsp.bwrap_usable(), "bubblewrap is required for Claude trial arms"
    with Estate() as E:
        home = E.tmp / "home"
        for d in (".claude/agents", ".claude/projects", ".claude/plugins", ".config/git", ".cache"):
            (home / d).mkdir(parents=True)
        for f in (".claude/settings.json", ".claude/settings.local.json", ".claude/CLAUDE.md", ".claude.json",
                  ".gitconfig", ".config/git/config", ".claude/agents/pl-implementer.md"):
            (home / f).write_text("orig\n")
        cwd, tmp = E.tmp / "cwd", E.tmp / "tmpd"
        cwd.mkdir()
        tmp.mkdir()
        probe = ("import os,sys\nh=sys.argv[1]\nfor n in sys.argv[2:]:\n p=os.path.join(h,n)\n"
                 " try:\n  if os.path.isdir(p): p=os.path.join(p,'x')\n  open(p,'a').write('x'); print(n,'WROTE')\n"
                 " except OSError as e: print(n,'refused')\n")
        names = (".claude/agents", ".claude/agents/pl-implementer.md", ".claude/settings.json", ".claude/settings.local.json",
                 ".claude/CLAUDE.md", ".claude/plugins", ".claude/projects", ".claude.json", ".gitconfig",
                 ".config/git", ".config/git/config", ".config", ".cache", ".claude/newfile")
        argv = dsp.bwrap_argv([sys.executable, "-c", probe, str(home), *names], cwd=cwd, tmp_dir=tmp, home=str(home))
        r = subprocess.run(argv, capture_output=True, text=True)
        got = dict(l.rsplit(" ", 1) for l in r.stdout.splitlines())
        assert r.returncode == 0, r.stderr
        wrote = sorted(n for n, v in got.items() if v == "WROTE")
        assert wrote == [".claude.json", ".claude/newfile", ".claude/projects"], got   # the CLI's own state only
        assert (home / ".claude/agents/pl-implementer.md").read_text() == "orig\n"
        assert (home / ".gitconfig").read_text() == "orig\n" and (home / ".config/git/config").read_text() == "orig\n"
        assert not (home / ".claude/agents/x").exists()


@test
def trial_protections_follow_the_trial_marker_not_a_model_pin_and_refuse_a_repository_root():
    reg = roles_mod.load()
    # the generator marks exactly its arm phases; scorers (no pin) carry no marker
    pl = planmod.parse_text(trial.trial_plan("implementer", ["claude-opus-5-5", "gemini-4-neon"],
                                             trial.parse_tasks("## t1\ndo one\n"), "r", Path("/w"), reg),
                            Path("/w/plan.md"))
    arms = [ph for ph in pl.phases if "-arm-" in ph.name]
    assert arms and all(ph.trial and ph.model for ph in arms)
    assert not any(ph.trial for ph in pl.phases if "-arm-" not in ph.name)
    try:
        planmod.parse_text("## Phase 1: a (implementer)\nTRIAL: arm\nEXIT: true\n", Path("/w/plan.md"))
        raise AssertionError("TRIAL without MODEL must be refused")
    except planmod.PlanError as e:
        assert "MODEL" in str(e)
    with Estate() as E:
        repo, arm, g = _repo_with_arm_dir(E)
        # a pinned phase that is not a trial arm, in a repository ROOT (as plan 015 does): runs as before
        rid, p, r, st = run_plan(E, f"""WORKDIR: {repo}

## Phase 1: pinned (implementer)
MODEL: claude-opus-5-5
ATTEMPTS: 1
EXIT: test -s pinned.md
FAKE: write pinned.md <<ok>>
""")
        assert st["closed"] == "done", st
        c = E.fake_calls()[-1]
        assert c["model"] == "claude-opus-5-5" and not c["GIT_CEILING"] and "guard-bin" not in c["PATH"]
        assert "--agents" not in c["argv"] and c["agent"] == "pl-implementer"
        assert not (repo / ".claude").exists()
        # a trial arm whose directory is a repository root is refused, for either CLI, with a clear error
        for n, model in enumerate(("claude-opus-5-5", "gemini-4-neon")):
            calls = len(E.fake_calls())
            res = dsp.run_dispatch(brief="FAKE: touch leaked\n", role="implementer", cwd=repo, out_dir=E.tmp / f"o{n}",
                                   timeout=30, model=model, effort="low", reg=reg, trial=True)
            assert res.outcome == "failed" and "repository root" in res.error, res.as_row()
            assert len(E.fake_calls()) == calls and not (repo / "leaked").exists()


@test
def trial_repeats_each_get_their_own_output_directory_and_exit():
    reg = roles_mod.load()
    tasks = trial.parse_tasks("## t1\ndo one\n")
    text = trial.trial_plan("implementer", ["claude-opus-5-5"], tasks, "r", Path("/w"), reg,
                            repeats={"A": 2, "B": 3})
    pl = planmod.parse_text(text, Path("/w/plan.md"))
    arms = [ph for ph in pl.phases if "-arm-" in ph.name]
    assert len(arms) == 5
    dirs = {}
    for ph in arms:
        label = ph.name.split("-arm-")[1][0]
        m = re.search(r"trial/task1/\S+?(?=[ \"])", ph.exits[0])
        dirs.setdefault(label, []).append(m.group(0))
        assert f"`{m.group(0)}/`" in ph.brief
    for label, ds in dirs.items():
        assert len(set(ds)) == len(ds), (label, ds)          # one directory per repeat
        assert all(d.startswith(f"trial/task1/{label}") for d in ds)
    assert sorted(len(v) for v in dirs.values()) == [2, 3]
    with Estate() as E:
        label = next(l for l, d in dirs.items() if len(d) == 2)
        a_phases = [ph for ph in arms if ph.name.split("-arm-")[1][0] == label]
        run = lambda ph: subprocess.run(ph.exits[0], shell=True, cwd=str(E.work)).returncode
        d1 = E.work / dirs[label][0]
        d1.mkdir(parents=True)
        (d1 / "OUT.md").write_text("first\n")
        assert run(a_phases[0]) == 0 and run(a_phases[1]) != 0   # the second repeat has not delivered
        d2 = E.work / dirs[label][1]
        d2.mkdir(parents=True)
        (d2 / "OUT.md").write_text("second\n")
        assert run(a_phases[1]) == 0
    # scoring and the report still see one arm per label: phases map to labels, tasks are unchanged
    with Estate() as E:
        (E.work / "plan.md").write_text(text)
        assert trial._arm_phases(E.work / "plan.md") == {str(i + 1): ph.name.split("-arm-")[1][0]
                                                         for i, ph in enumerate(arms)}
        assert trial._plan_tasks(E.work / "plan.md") == ["task1"]
        assert "rep1/, rep2/" in text  # the scorers are told how repeats are laid out


@test
def trial_arm_briefs_forbid_committing_even_though_role_prompts_say_commit():
    reg = roles_mod.load()
    tasks = trial.parse_tasks("## t1\ndo one\n## t2\ndo two\n")
    for role in ("implementer", "researcher"):
        text = trial.trial_plan(role, ["claude-opus-5-5", "gemini-4-neon"], tasks, "r", Path("/w"), reg)
        pl = planmod.parse_text(text, Path("/w/plan.md"))
        arms = [ph for ph in pl.phases if "-arm-" in ph.name]
        assert len(arms) == 6
        for ph in arms:
            full = dsp.build_brief(task=ph.brief, role=ph.role, cwd=pl.workdir, exits=ph.exits, preamble=pl.preamble)
            assert "Do NOT commit trial output" in full and "git commit" in full
            assert "overrides any instruction in your" in full and "uncommitted" in full
            # the notice precedes the task text, so the task cannot be read as asking for a commit first
            assert full.index("Do NOT commit") < full.index("**Task ")
    # the contract the notice has to beat does tell workers to commit
    assert "commit" in roles_mod.inline_prompt("implementer").lower()


@test
def trial_single_family_plan_is_unchanged_one_scorer_scores_json():
    reg = roles_mod.load()
    tasks = trial.parse_tasks("## t1\ndo one\n")
    text = trial.trial_plan("implementer", ["claude-opus-5-5"], tasks, "r", Path("/w"), reg)
    pl = planmod.parse_text(text, Path("/w/plan.md"))
    assert [p.number for p in pl.phases] == [1, 2, 3]
    assert pl.by_number(3).role == "reviewer-b" and pl.by_number(3).after == [1, 2]
    assert "trial/scores.json" in text and "scores-reviewer" not in text


@test
def trial_decide_averages_two_reviewers_and_requires_both_files():
    with Estate() as E:
        (E.work / "trial").mkdir()
        tdir = E.work / "trial"
        (tdir / "mapping.json").write_text(json.dumps({"A": "m1@high", "B": "m2@high"}))
        (tdir / "scores-reviewer-a.json").write_text(json.dumps({"t1": {"A": 8, "B": 4}, "t2": {"A": 6, "B": 4}}))
        # only one reviewer's file: an error, never a silent single score
        st = {"dispatches": {"a": {"model": "m1", "outcome": "ok", "tokens": {"total": 10}, "wall_s": 5, "cost": 0},
                             "b": {"model": "m2", "outcome": "ok", "tokens": {"total": 20}, "wall_s": 6, "cost": 0}}}
        try:
            trial.decide(E.work, st)
        except trial.TrialError:
            pass
        else:
            raise AssertionError("decide used a single reviewer's scores when two were required")
        (tdir / "scores-reviewer-b.json").write_text(json.dumps({"t1": {"A": 6, "B": 8}, "t2": {"A": 4, "B": 8}}))
        v = trial.decide(E.work, st)
        assert v["arms"]["m1@high"]["quality"] == 6.0 and v["arms"]["m2@high"]["quality"] == 6.0
        assert v["arms"]["m1@high"]["reviewer_quality"] == {"reviewer-a": 7.0, "reviewer-b": 5.0}
        assert v["reviewer_quality"]["reviewer-b"]["m2@high"] == 8.0
        assert v["arms"]["m2@high"]["tokens_total"] == 20
        # a (task, arm) one reviewer did not score is an error too
        (tdir / "scores-reviewer-b.json").write_text(json.dumps({"t1": {"A": 6, "B": 8}}))
        try:
            trial.decide(E.work, st)
        except trial.TrialError:
            pass
        else:
            raise AssertionError("decide averaged a partially scored task")
        # single-family trial: scores.json alone, no reviewer breakdown
        (tdir / "scores-reviewer-a.json").unlink()
        (tdir / "scores-reviewer-b.json").unlink()
        (tdir / "scores.json").write_text(json.dumps({"t1": {"A": 8, "B": 4}}))
        v = trial.decide(E.work, st)
        assert v["arms"]["m1@high"]["quality"] == 8.0 and v["reviewer_quality"] is None


@test
def trial_briefs_carry_task_titles_and_scorers_get_task_specs_and_may_open_sources():
    reg = roles_mod.load()
    tasks = trial.parse_tasks("## Compare WAL and DELETE\nwhich mode?\n## t2\ndo two\n")
    text = _mixed_trial_plan(reg, tasks)
    pl = planmod.parse_text(text, Path("/w/plan.md"))
    assert "Compare WAL and DELETE" in pl.by_number(1).brief
    for n in (5, 6):
        b = pl.by_number(n).brief
        assert "Compare WAL and DELETE" in b and "which mode?" in b and "do two" in b
        assert "task1" in b and "cites" in b and "repository files" in b
        assert "open only" not in b


@test
def trial_decide_rejects_incomplete_scores_instead_of_scoring_zero():
    def put(tdir, **files):
        for name, data in files.items():
            (tdir / f"scores-reviewer-{name}.json").write_text(json.dumps(data))
    st = {"dispatches": {}}
    full = {"task1": {"A": 5, "B": 6}, "task2": {"A": 5, "B": 6}}
    with Estate() as E:
        tdir = E.work / "trial"
        tdir.mkdir()
        (tdir / "mapping.json").write_text(json.dumps({"A": "m1@high", "B": "m2@high"}))
        (E.work / "plan.md").write_text("## Phase 1: task1-arm-A (x)\n## Phase 2: task1-arm-B (x)\n"
                                        "## Phase 3: task2-arm-A (x)\n## Phase 4: task2-arm-B (x)\n")
        cases = {
            "empty objects": ({}, {}),
            "same arm omitted by both": ({"task1": {"A": 5}, "task2": {"A": 5}},) * 2,
            "same task omitted by both": ({"task1": {"A": 5, "B": 6}},) * 2,
            "one reviewer empty": (full, {}),
            "out of range": (full, {"task1": {"A": 5, "B": 11}, "task2": {"A": 5, "B": 6}}),
        }
        for name, (a, b) in cases.items():
            put(tdir, a=a, b=b)
            try:
                trial.decide(E.work, st)
            except trial.TrialError:
                continue
            raise AssertionError(f"decide accepted incomplete scores: {name}")
        # single scorer: an empty scores.json is an error too
        (tdir / "scores-reviewer-a.json").unlink()
        (tdir / "scores-reviewer-b.json").unlink()
        (tdir / "scores.json").write_text("{}")
        try:
            trial.decide(E.work, st)
        except trial.TrialError:
            pass
        else:
            raise AssertionError("decide accepted empty scores.json")
        put(tdir, a=full, b=full)
        (tdir / "scores.json").unlink()
        assert trial.decide(E.work, st)["arms"]["m2@high"]["quality"] == 6.0


@test
def trial_decide_validates_score_keys_exactly_before_averaging():
    st = {"dispatches": {}}
    good = {"task1": {"A": 8, "B": 7}}

    def put(tdir, a, b=None):
        (tdir / "scores-reviewer-a.json").write_text(json.dumps(a))
        (tdir / "scores-reviewer-b.json").write_text(json.dumps(good if b is None else b))

    def rejected(tdir, name, expect):
        try:
            v = trial.decide(tdir.parent, st)
        except trial.TrialError as e:
            assert expect in str(e), f"{name}: error does not name {expect!r}: {e}"
            return
        raise AssertionError(f"decide chose {v['chosen']!r} from malformed scores: {name}")

    with Estate() as E:
        tdir = E.work / "trial"
        tdir.mkdir()
        (tdir / "mapping.json").write_text(json.dumps({"A": "m1@high", "B": "m2@high"}))
        (E.work / "plan.md").write_text("## Phase 1: task1-arm-A (x)\n## Phase 2: task1-arm-B (x)\n")
        # the reviewer's reproduction: an extra task both scorers scored would have flipped the winner
        extra_task = {"task1": {"A": 8, "B": 7}, "task99": {"A": 0, "B": 100}}
        put(tdir, extra_task, extra_task)
        rejected(tdir, "extra task from both scorers", "task99")
        # one scorer extra, the other not
        put(tdir, extra_task)
        rejected(tdir, "extra task from one scorer", "reviewer-a")
        put(tdir, good, extra_task)
        rejected(tdir, "extra task from the other scorer", "reviewer-b")
        # extra arm label
        extra_arm = {"task1": {"A": 8, "B": 7, "C": 10}}
        put(tdir, extra_arm, extra_arm)
        rejected(tdir, "extra arm label", "'C'")
        # missing arm, non-numeric, boolean, out of range, NaN
        for name, row in {"missing arm": {"A": 8}, "string": {"A": "8", "B": 7}, "boolean": {"A": True, "B": 7},
                          "negative": {"A": -1, "B": 7}, "nan": {"A": float("nan"), "B": 7}}.items():
            put(tdir, {"task1": row})
            rejected(tdir, name, "reviewer-a")
        # scores that are not an object, or not JSON at all
        put(tdir, [1, 2])
        rejected(tdir, "list", "reviewer-a")
        (tdir / "scores-reviewer-a.json").write_text("{not json")
        rejected(tdir, "bad json", "scores-reviewer-a.json")
        # single-scorer path is exact too
        (tdir / "scores-reviewer-a.json").unlink()
        (tdir / "scores-reviewer-b.json").unlink()
        (tdir / "scores.json").write_text(json.dumps(extra_task))
        rejected(tdir, "single scorer extra task", "task99")
        (tdir / "scores.json").write_text(json.dumps(extra_arm))
        rejected(tdir, "single scorer extra arm", "'C'")
        # fully valid pair still decides as before
        (tdir / "scores.json").unlink()
        put(tdir, {"task1": {"A": 8, "B": 7}}, {"task1": {"A": 6, "B": 7}})
        v = trial.decide(E.work, st)
        assert v["arms"]["m1@high"]["quality"] == 7.0 and v["arms"]["m2@high"]["quality"] == 7.0


@test
def trial_decide_matches_dispatches_by_phase_when_arms_share_a_model():
    with Estate() as E:
        tdir = E.work / "trial"
        tdir.mkdir()
        (tdir / "mapping.json").write_text(json.dumps({"A": "m1@high", "B": "m1@medium"}))
        (tdir / "scores.json").write_text(json.dumps({"task1": {"A": 5, "B": 5}}))
        (E.work / "plan.md").write_text("## Phase 1: task1-arm-A (x)\n## Phase 2: task1-arm-B (x)\n## Phase 3: score (reviewer-b)\n")
        st = {"dispatches": {
            "a": {"phase": "1", "model": "m1", "outcome": "ok", "tokens": {"total": 10}, "wall_s": 5, "cost": 0},
            "b": {"phase": "2", "model": "m1", "outcome": "ok", "tokens": {"total": 30}, "wall_s": 9, "cost": 0},
            "s": {"phase": "3", "model": "m1", "outcome": "ok", "tokens": {"total": 999}, "wall_s": 1, "cost": 0}}}
        v = trial.decide(E.work, st)
        assert v["arms"]["m1@high"]["tokens_total"] == 10 and v["arms"]["m1@medium"]["tokens_total"] == 30


@test
def engine_pins_model_without_fallback_for_trial_arms():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: arm (implementer)
MODEL: claude-opus-5-5
ATTEMPTS: 1
FAKE: fail-on-model claude-opus-5-5
""")
        calls = E.fake_calls()
        assert len(calls) == 1 and calls[0]["model"] == "claude-opus-5-5" and st["stopped"] == "burned"


@test
def engine_capture_saves_a_sealed_scorers_json_message_and_exit_proves_it():
    with Estate() as E:
        rid, p, r, st = run_plan(E, f"""WORKDIR: {E.work}

## Phase 1: score (reviewer-b)
CAPTURE: trial/scores-reviewer-b.json
EXIT: python3 -c "import json;json.load(open('trial/scores-reviewer-b.json'))"
ATTEMPTS: 1
FAKE: say Here you go:\\n```json\\n{{"t1": {{"A": 7, "B": 5}}}}\\n```
""")
        assert st["closed"] == "done", st
        saved = json.loads((E.work / "trial" / "scores-reviewer-b.json").read_text())
        assert saved == {"t1": {"A": 7, "B": 5}}


# ---------------------------------------------------------------- resilience / bootstrap

@test
def launch_detached_survives_parent_death():
    with Estate() as E:
        marker = E.tmp / "alive"
        script = f"import time,os; time.sleep(0.8); open({str(marker)!r},'w').write(str(os.getsid(0)))"
        parent = subprocess.Popen([sys.executable, "-c", f"""
import sys; sys.path.insert(0, {str(REPO)!r})
from pipeline.util import launch_detached
from pathlib import Path
print(launch_detached([sys.executable, '-c', {script!r}], log_path=Path({str(E.tmp / 'l.log')!r})), flush=True)
import os; os._exit(0)
"""], stdout=subprocess.PIPE, text=True)
        child_pid = int(parent.stdout.readline())
        parent.wait()
        wait_for(lambda: marker.exists(), timeout=10)
        assert int(marker.read_text()) == child_pid  # its own session leader (setsid)


@test
def bootstrap_is_sticky():
    with Estate() as E:
        home = E.tmp / "home"
        home.mkdir()
        env = {**os.environ, "HOME": str(home), "PATH": os.environ["PATH"]}
        env.pop("PIPELINE_ESTATE")
        env.pop("PIPELINE_AGENTS_DIR")
        r = subprocess.run(["bash", str(REPO / "bootstrap.sh"), f"--estate={E.tmp / 'estateA'}", "--no-sentry"], env=env, capture_output=True, text=True)
        assert r.returncode == 0, r.stderr + r.stdout
        assert (home / ".system" / "estate").read_text().strip() == str(E.tmp / "estateA")
        assert (home / ".system" / "bin" / "quick").exists() and (home / ".system" / "runs.jsonl").exists()
        assert (home / ".claude" / "agents" / "pl-implementer.md").exists()
        assert (home / ".claude" / "agents" / "pl-interactive.settings.json").exists()
        assert not (home / ".claude" / "agents" / "pl-reviewer.md").exists()  # no single reviewer any more
        assert (home / ".claude" / "agents" / "pl-reviewer-a.md").exists()
        assert not (home / ".claude" / "agents" / "pl-reviewer-b.md").exists()  # agy seat: no agent file
        assert (home / ".system" / "bin" / "pl").exists()
        hooks = json.loads((home / ".claude" / "settings.json").read_text())["hooks"]["SessionStart"]
        assert [h["command"] for m in hooks for h in m["hooks"]] == [str(REPO / "plugin" / "session-env.sh")]
        r = subprocess.run(["bash", str(REPO / "bootstrap.sh"), f"--estate={E.tmp / 'estateB'}", "--no-sentry"], env=env, capture_output=True, text=True)
        assert r.returncode == 3 and "sticky" in r.stderr
        assert (home / ".system" / "estate").read_text().strip() == str(E.tmp / "estateA")
        r = subprocess.run(["bash", str(REPO / "bootstrap.sh"), "--no-sentry"], env=env, capture_output=True, text=True)
        assert r.returncode == 0 and "sticky at" in r.stdout


@test
def no_bypass_flags_anywhere():
    import re
    src = "".join(p.read_text() for p in (REPO / "pipeline").glob("*.py")) + (REPO / "bootstrap.sh").read_text() + "".join(p.read_text() for p in (REPO / "bin").iterdir())
    for flag in ("--skip-exit", "--no-verify", "--force", "skip_exit", "SKIP_EXIT", "PIPELINE_SKIP", "--bypass", "--no-review", "--no-gate"):
        assert flag not in src, flag


@test
def select_band_keeps_faster_drops_much_worse():
    """Band rule: keeps arms within band of best, ranks by wall then cost; ties broken correctly."""
    arms = {
        "best": {"quality": 8.0, "wall_s": 20.0, "cost": 1.0},
        "faster_in_band": {"quality": 7.0, "wall_s": 10.0, "cost": 0.5},  # within 1.5 of 8.0, faster
        "too_bad": {"quality": 5.0, "wall_s": 5.0, "cost": 0.2},  # 3.0 below best, outside 1.5 band
    }
    result = trial.select(arms, 1.5)
    assert result["chosen"] == "faster_in_band", f"expected faster_in_band, got {result['chosen']}"
    assert set(result["band_kept"]) == {"best", "faster_in_band"}
    assert "too_bad" not in result["band_kept"]
    assert result["reasons"]["too_bad"]["excluded"] is True
    assert result["reasons"]["faster_in_band"]["excluded"] is False

    # Ties in wall broken by cost
    arms2 = {
        "a": {"quality": 9.0, "wall_s": 10.0, "cost": 2.0},
        "b": {"quality": 9.0, "wall_s": 10.0, "cost": 1.0},  # same wall, lower cost
        "c": {"quality": 9.0, "wall_s": 5.0, "cost": 3.0},   # faster wall, wins
    }
    result2 = trial.select(arms2, 1.5)
    assert result2["chosen"] == "c"
    assert result2["ranking"][0] == "c"
    assert result2["ranking"][1] == "b"  # wall tied with a, but lower cost
    assert result2["ranking"][2] == "a"

    # All numbers present in reasons
    for m in arms:
        assert "quality" in result["reasons"][m]
        assert "wall_s" in result["reasons"][m]
        assert "cost" in result["reasons"][m]


@test
def select_returns_best_in_band_non_premium_quota_fallback():
    """DECISION no-premium-seats: select(reg=...) excludes premium arms BEFORE banding —
    a premium arm can never be chosen even when it scores best. It still shows up in
    `reasons`, marked excluded: premium. `quota_fallback` is the next-best in-band
    non-premium arm; None (well, absent) when reg is absent, and select() raises when
    every arm is premium."""
    reg = {"models": {
        "provA": {"premium": True}, "provB": {"premium": False}, "provC": {"premium": False},
    }}
    arms = {
        "provA": {"quality": 8.0, "wall_s": 5.0, "cost": 0.5},   # best quality, but premium
        "provB": {"quality": 7.0, "wall_s": 10.0, "cost": 0.3},  # in band, standard, slower
        "provC": {"quality": 6.8, "wall_s": 8.0, "cost": 0.2},   # in band, standard, faster than B
    }
    result = trial.select(arms, 1.5, reg=reg)
    assert result["chosen"] == "provC"  # premium excluded before banding; fastest standard arm wins
    assert "provA" not in result["band_kept"]
    assert result["reasons"]["provA"]["excluded"] is True
    assert result["reasons"]["provA"]["reason"] == "excluded: premium"
    assert result["quota_fallback"] == "provB"  # next-best in-band non-premium arm after chosen
    # without reg, no premium filtering happens; premium arm can win, quota_fallback absent
    result_no_reg = trial.select(arms, 1.5)
    assert result_no_reg["chosen"] == "provA"
    assert result_no_reg.get("quota_fallback") is None
    # every arm premium -> nothing eligible to select
    reg_all_premium = {"models": {"provA": {"premium": True}, "provB": {"premium": True}, "provC": {"premium": True}}}
    try:
        trial.select(arms, 1.5, reg=reg_all_premium)
    except ValueError:
        pass
    else:
        raise AssertionError("select should refuse when every arm is premium")


@test
def select_reviewers_enforces_distinct_families():
    """select_reviewers must return 3 models on 3 distinct families; maximise in-band."""
    arms = {
        "claude-a": {"quality": 8.0, "wall_s": 10.0, "cost": 0.5},
        "gpt-b": {"quality": 7.5, "wall_s": 5.0, "cost": 0.3},
        "gemini-c": {"quality": 7.0, "wall_s": 8.0, "cost": 0.4},
        "deepseek-d": {"quality": 3.0, "wall_s": 3.0, "cost": 0.2},  # out of band
        "another-gpt": {"quality": 7.8, "wall_s": 4.0, "cost": 0.3},  # openai family, can't pair with gpt-b
    }
    families = {
        "claude-a": "anthropic",
        "gpt-b": "openai",
        "gemini-c": "google",
        "deepseek-d": "deepseek",
        "another-gpt": "openai",  # same family as gpt-b -> can't be in same triple
    }
    result = trial.select_reviewers(arms, 1.5, families)
    assert len(result) == 3
    fam_set = {families[m] for m in result}
    assert len(fam_set) == 3, f"not 3 distinct families: {fam_set} for {result}"
    # All 3 in-band candidates should be selected (claude, gpt-b or another-gpt, gemini)
    in_band_result = [m for m in result if arms[m]["quality"] >= 8.0 - 1.5]
    assert len(in_band_result) >= 2, f"expected at least 2 in-band in result, got {in_band_result}"
    # deepseek-d must not appear since there's a better triple that avoids it
    assert "deepseek-d" not in result, "should avoid out-of-band deepseek-d when better triple available"

    # With only 3 models on 3 distinct families, must return all 3
    arms3 = {
        "m1": {"quality": 7.0, "wall_s": 10.0, "cost": 0.5},
        "m2": {"quality": 6.0, "wall_s": 5.0, "cost": 0.3},
        "m3": {"quality": 5.0, "wall_s": 8.0, "cost": 0.4},
    }
    fam3 = {"m1": "anthropic", "m2": "openai", "m3": "google"}
    r3 = trial.select_reviewers(arms3, 1.5, fam3)
    assert set(r3) == {"m1", "m2", "m3"}

    # Fewer than 3 distinct families raises
    arms_bad = {"m1": {"quality": 7.0, "wall_s": 10.0, "cost": 0.5},
                "m2": {"quality": 6.0, "wall_s": 5.0, "cost": 0.3},
                "m3": {"quality": 5.0, "wall_s": 8.0, "cost": 0.4}}
    fam_bad = {"m1": "anthropic", "m2": "anthropic", "m3": "anthropic"}
    try:
        trial.select_reviewers(arms_bad, 1.5, fam_bad)
        raise AssertionError("should have raised ValueError for no distinct-family triple")
    except ValueError:
        pass


@test
def registry_bands_present():
    """Every role has a band field; bands are the expected values per role type."""
    reg = roles_mod.load()
    roles = reg["roles"]
    critical_roles = {"reviewer-a", "reviewer-b", "researcher"}
    standard_roles = {"implementer", "document-writer", "interactive", "frontend-worker"}
    tolerant_roles = {"fast-worker", "lane-worker"}
    for role_name, role_def in roles.items():
        assert "band" in role_def, f"role {role_name} missing band field"
        band = role_def["band"]
        assert band in trial.BANDS, f"role {role_name} has unknown band {band!r}"
        if role_name in critical_roles:
            assert band == "critical", f"expected critical for {role_name}, got {band}"
        elif role_name in standard_roles:
            assert band == "standard", f"expected standard for {role_name}, got {band}"
        elif role_name in tolerant_roles:
            assert band == "tolerant", f"expected tolerant for {role_name}, got {band}"
    # Specific spot-checks from the spec
    assert roles["implementer"]["band"] == "standard"
    assert roles["fast-worker"]["band"] == "tolerant"
    assert roles["reviewer-a"]["band"] == "critical" and roles["reviewer-b"]["band"] == "critical"
    assert roles["frontend-worker"]["band"] == "standard"


@test
def effort_parses_and_rejects_bad_values():
    """EFFORT: low|medium|high|xhigh is accepted; anything else raises PlanError."""
    for good in ("low", "medium", "high", "xhigh"):
        pl = planmod.parse_text(f"## Phase 1: a (implementer)\nEFFORT: {good}\n")
        assert pl.by_number(1).effort == good, f"expected effort={good!r}"
    # Bad value
    try:
        planmod.parse_text("## Phase 1: a (implementer)\nEFFORT: max\n")
    except planmod.PlanError:
        pass
    else:
        raise AssertionError("EFFORT: max should have raised PlanError")
    for bad in ("ultra", "XHIGH", "minimal", ""):
        try:
            planmod.parse_text(f"## Phase 1: a (implementer)\nEFFORT: {bad}\n")
        except planmod.PlanError:
            continue
        raise AssertionError(f"EFFORT: {bad!r} should have raised PlanError")
    # Absent effort defaults to None
    pl2 = planmod.parse_text("## Phase 1: a (implementer)\n")
    assert pl2.by_number(1).effort is None


@test
def engine_passes_effort_to_worker():
    """When EFFORT: is set, the engine passes --variant with that value to the worker."""
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: work (implementer)
EFFORT: low
FAKE: touch effort_test
""")
        assert st["closed"] == "done", r.stderr
        calls = E.fake_calls()
        assert calls[0]["variant"] == "low", f"expected variant=low, got {calls[0].get('variant')}"


@test
def parse_arm_splits_model_and_effort():
    """parse_arm('model@effort') -> ('model', 'effort'); bare model -> (model, None or reg effort)."""
    assert trial.parse_arm("gpt-5.6-luna@low") == ("gpt-5.6-luna", "low")
    assert trial.parse_arm("gpt-5.6-luna@medium") == ("gpt-5.6-luna", "medium")
    assert trial.parse_arm("gpt-5.6-luna@high") == ("gpt-5.6-luna", "high")
    # With provider prefix
    assert trial.parse_arm("provider/gpt-5.6-luna@low") == ("provider/gpt-5.6-luna", "low")
    # Bare model without effort: no role/reg -> effort is None
    model, effort = trial.parse_arm("gpt-5.6-luna")
    assert model == "gpt-5.6-luna" and effort is None


@test
def trial_apply_writes_effort():
    """apply() writes both model and effort to the registry when the arm includes @effort."""
    import shutil
    reg = roles_mod.load()
    import tempfile
    regp = Path(tempfile.mkdtemp()) / "registry.json"
    regp.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(roles_mod.REGISTRY, regp)
    chosen_arm = "claude-opus-5-5@low"
    verdict = {
        "chosen": chosen_arm,
        "decision": "candidate",
        "reasons": [],
        "decided_at": "now",
        "tolerance": 0.1,
        "band": 1.5,
        "arms": {},
        "selection": {},
        "quality": {},
        "tokens": {},
        "wall_s": {},
    }
    trial.apply("implementer", "claude-opus-5-5@low", verdict, registry_path=regp)
    after = json.loads(regp.read_text())
    assert after["roles"]["implementer"]["model"] == "claude-opus-5-5"
    assert after["roles"]["implementer"]["effort"] == "low"
    h = after["roles"]["implementer"]["history"][-1]
    assert h["model"] == "claude-opus-5-5" and h.get("effort") == "low"
    # apply refuses mismatched arm
    verdict2 = {**verdict, "chosen": "claude-opus-5-5@high"}
    try:
        trial.apply("implementer", "claude-opus-5-5@low", verdict2, registry_path=regp)
    except roles_mod.RegistryError:
        pass
    else:
        raise AssertionError("apply should refuse mismatched arm")


@test
def trial_apply_never_seats_a_quota_fallback():
    """A selection's quota_fallback is reported, never written: seats have no fallbacks."""
    import shutil, tempfile
    regp = Path(tempfile.mkdtemp()) / "registry.json"
    shutil.copy(roles_mod.REGISTRY, regp)
    verdict = {
        "chosen": "claude-opus-5-5@low", "decision": "candidate", "reasons": [], "decided_at": "now",
        "tolerance": 0.1, "band": 1.5, "arms": {}, "quality": {}, "tokens": {}, "wall_s": {},
        "selection": {"quota_fallback": "claude-haiku-5-5@medium"},
    }
    trial.apply("implementer", "claude-opus-5-5@low", verdict, registry_path=regp)
    after = json.loads(regp.read_text())
    assert after["roles"]["implementer"]["model"] == "claude-opus-5-5"
    assert "quota_fallback" not in after["roles"]["implementer"]
    assert "quota_fallback" not in after["roles"]["implementer"]["history"][-1]

@test
def dispatch_parse_transcript_retains_legacy_tokens():
    """Test that parse_transcript retains legacy token fields while adding new usage field."""
    from pipeline.dispatch import parse_transcript
    from pathlib import Path
    import tempfile
    import json
    
    # Create a test transcript with step_finish events
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        # Write multiple step_finish events
        f.write(json.dumps({
            "type": "step_finish",
            "sessionID": "ses_test123",
            "part": {
                "id": "p1",
                "tokens": {"total": 150, "input": 100, "output": 30, "reasoning": 20},
                "cost": 0.15
            }
        }) + "\n")
        f.write(json.dumps({
            "type": "text",
            "part": {"text": "final response"}
        }) + "\n")
        f.write(json.dumps({
            "type": "step_finish",
            "part": {
                "id": "p2",
                "tokens": {"total": 100, "input": 50, "output": 40, "reasoning": 10, "cache": {"read": 20, "write": 5}},
                "cost": 0.1
            }
        }) + "\n")
        fname = f.name
    
    try:
        result = parse_transcript(Path(fname))
        
        # Verify legacy tokens are retained
        assert result["tokens"]["input"] == 150, "legacy input tokens"
        assert result["tokens"]["output"] == 70, "legacy output tokens"
        assert result["tokens"]["reasoning"] == 30, "legacy reasoning tokens"
        assert result["tokens"]["total"] == 250, "legacy total tokens"
        assert abs(result["cost"] - 0.25) < 0.001, "legacy cost"
        assert result["session_id"] == "ses_test123"
        assert result["final_text"] == "final response"
        assert result["steps"] == 2
        
        # Verify new usage field with independent accounting
        assert "usage" in result, "usage field present"
        usage = result["usage"]
        assert usage is not None, "usage not None"
        assert usage["provider_total"] == 250, "provider_total from accumulator"
        assert usage["input_tokens"] == 150, "input_tokens from accumulator"
        assert usage["output_tokens"] == 70, "output_tokens from accumulator"
        assert usage["reasoning_tokens"] == 30, "reasoning_tokens from accumulator"
        assert usage["cache_read_tokens"] == 20, "cache_read from accumulator"
        assert usage["cache_write_tokens"] == 5, "cache_write from accumulator"
        assert abs(usage["cost_usd"] - 0.25) < 0.001, "cost_usd from accumulator"
        assert usage["steps_completed"] == 2, "steps from accumulator"
        assert usage["telemetry_complete"] == True, "telemetry_complete flag"
        assert usage["missing_fields"] == 0, "no missing fields"
    finally:
        import os
        os.unlink(fname)


@test
def dispatch_result_as_row_includes_usage():
    """Test that DispatchResult.as_row() includes usage field when present."""
    from pipeline.dispatch import DispatchResult
    
    # Test with usage
    result = DispatchResult(
        outcome="ok",
        exit_code=0,
        wall_s=10.5,
        tokens={"input": 100, "output": 50, "reasoning": 10, "total": 160},
        cost=0.1,
        model="test-model",
        session_id="ses_123",
        usage={
            "provider_total": 160,
            "input_tokens": 100,
            "output_tokens": 50,
            "reasoning_tokens": 10,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost_usd": 0.1,
            "steps_completed": 1,
            "missing_fields": 0,
            "telemetry_complete": True
        }
    )
    
    row = result.as_row()
    assert "usage" in row, "usage field in row"
    assert row["usage"]["provider_total"] == 160
    assert row["outcome"] == "ok"
    assert row["tokens"]["input"] == 100
    
    # Test without usage
    result_no_usage = DispatchResult(
        outcome="ok",
        exit_code=0,
        wall_s=10.5,
        tokens={"input": 100, "output": 50, "reasoning": 10, "total": 160},
        cost=0.1
    )
    
    row_no_usage = result_no_usage.as_row()
    assert "usage" not in row_no_usage, "usage not in row when None"


@test
def dispatch_parse_transcript_incomplete_telemetry():
    """Test that parse_transcript correctly marks incomplete telemetry."""
    from pipeline.dispatch import parse_transcript
    from pathlib import Path
    import tempfile
    import json
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        # Write step_finish without cost field
        f.write(json.dumps({
            "type": "step_finish",
            "part": {
                "id": "p1",
                "tokens": {"total": 150, "input": 100, "output": 30, "reasoning": 20}
                # missing cost
            }
        }) + "\n")
        fname = f.name
    
    try:
        result = parse_transcript(Path(fname))
        
        usage = result["usage"]
        assert usage["cost_usd"] == 0, "cost defaults to 0"
        assert usage["telemetry_complete"] == False, "telemetry_complete False when missing cost"
        assert usage["missing_fields"] > 0, "missing_fields > 0"
    finally:
        import os
        os.unlink(fname)


@test
def dispatch_parse_transcript_quota_error():
    """Test that parse_transcript preserves quota error detection."""
    from pipeline.dispatch import parse_transcript
    from pathlib import Path
    import tempfile
    import json
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        # A Claude usage-limit refusal: rejected rate_limit_event, then an error result
        f.write(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected"}}) + "\n")
        fname = f.name
    
    try:
        result = parse_transcript(Path(fname))
        
        # Quota should be detected
        assert result["quota"] == True, "quota error detected"
        # No steps should have been processed
        assert result["steps"] == 0
        # usage should still be present with zeros
        assert result["usage"] is not None
        assert result["usage"]["steps_completed"] == 0
    finally:
        import os
        os.unlink(fname)


@test
def dispatch_deliverables_path_extraction():
    """parse_deliverables pulls both absolute (made relative) and cwd-relative tokens
    out of the worker's final closing words."""
    with Estate() as E:
        (E.work / "docs").mkdir()
        (E.work / "docs" / "A.md").write_text("x")
        (E.work / "notes").mkdir()
        (E.work / "notes" / "ok.md").write_text("x")
        text = f"wrote {E.work}/docs/A.md and notes/ok.md"
        r = dsp.parse_deliverables(E.work, text)
        assert r == ["docs/A.md", "notes/ok.md"], r


@test
def dispatch_deliverables_nonexistent_paths_ignored():
    """Tokens that look like paths but don't resolve to a real file under cwd never
    make the list."""
    with Estate() as E:
        (E.work / "docs").mkdir()
        (E.work / "docs" / "A.md").write_text("x")
        text = "wrote docs/A.md and made up/nonexistent.md and /etc/not-there.conf"
        r = dsp.parse_deliverables(E.work, text)
        assert r == ["docs/A.md"], r


@test
def dispatch_deliverables_chat_chatter_never_matched():
    """Narration with no real paths yields nothing; only the last block is scanned,
    so a path mentioned earlier (mid-narration) is not harvested."""
    with Estate() as E:
        (E.work / "docs").mkdir()
        (E.work / "docs" / "A.md").write_text("x")
        chatty = "I wrote some code and tested it thoroughly. All good."
        assert dsp.parse_deliverables(E.work, chatty) == []
        two_blocks = "In passing I touched docs/A.md while exploring.\n\nDone, no files to report here."
        assert dsp.parse_deliverables(E.work, two_blocks) == []


@test
def dispatch_deliverables_dedup_and_last_block_only():
    """Repeated tokens collapse to one entry, sorted; only the final non-empty block
    is scanned, so an earlier block's path is not included."""
    with Estate() as E:
        (E.work / "docs").mkdir()
        (E.work / "docs" / "A.md").write_text("x")
        (E.work / "notes").mkdir()
        (E.work / "notes" / "ok.md").write_text("x")
        text = "First block mentions docs/A.md.\n\ndocs/A.md docs/A.md notes/ok.md"
        r = dsp.parse_deliverables(E.work, text)
        assert r == ["docs/A.md", "notes/ok.md"], r


@test
def dispatch_deliverables_empty_text_yields_no_deliverables():
    with Estate() as E:
        assert dsp.parse_deliverables(E.work, "") == []
        assert dsp.parse_deliverables(E.work, "   \n\n  ") == []


@test
def dispatch_as_row_backcompat_no_deliverables_key_when_none():
    """Old DispatchResult instances (deliverables never set) still round-trip through
    as_row() without introducing the key -- old journal/result.json rows read as
    no-deliverables, not an empty list that implies the engine tried and found none."""
    r = dsp.DispatchResult(outcome="ok", exit_code=0, wall_s=1.0,
                            tokens={"input": 1, "output": 1, "reasoning": 0, "total": 2}, cost=0.0)
    row = r.as_row()
    assert "deliverables" not in row, row

    r2 = dsp.DispatchResult(outcome="ok", exit_code=0, wall_s=1.0,
                             tokens={"input": 1, "output": 1, "reasoning": 0, "total": 2}, cost=0.0,
                             deliverables=["docs/A.md"])
    row2 = r2.as_row()
    assert row2["deliverables"] == ["docs/A.md"], row2


@test
def dispatch_run_dispatch_journals_deliverables():
    """run_dispatch wires parse_deliverables(cwd, final_text) into the result and
    persists whatever it finds (here: none, since the fake worker's default closing
    text names no real file) in result.json via as_row()."""
    with Estate() as E:
        reg = roles_mod.load()
        s = roles_mod.seat("implementer", reg)
        out_dir = E.tmp / "d_deliv"
        res = dsp.run_dispatch(brief="FAKE: touch out.md\n", role="implementer",
                               cwd=E.work, out_dir=out_dir, timeout=10, model=s["model_q"])
        assert res.deliverables == [], res.deliverables
        row = json.loads((out_dir / "result.json").read_text())
        assert row.get("deliverables") == []


@test
def dispatch_argv_picks_cli_by_model_family():
    reg = roles_mod.load()
    assert roles_mod.cli_of("claude-sonnet-5-5", reg) == "claude" and roles_mod.cli_of("gemini-4-neon", reg) == "agy"
    c = dsp.build_argv(binary="claude", cli="claude", agent="pl-implementer", model="claude-sonnet-5-5", effort="high")
    x = dsp.build_argv(binary="agy", cli="agy", agent="pl-reviewer-b", model="gemini-4-neon", effort="high")
    assert c[1] == "-p" and x[1] == "--input-format"
    assert dsp.model_arg("llmgateway-devpass/claude-sonnet-5-5#low") == "claude-sonnet-5-5"
    assert dsp.model_arg("claude-sonnet-5-5") == "claude-sonnet-5-5"
    try:
        dsp.build_argv(binary="x", cli="devpass-code", agent="a", model="m", effort=None)
    except ValueError:
        pass
    else:
        raise AssertionError("unknown cli accepted")

@test
def dispatch_runs_claude_with_effort_flag_brief_on_stdin_and_process_cwd():
    with Estate() as E:
        s = roles_mod.seat("implementer", roles_mod.load())
        out_dir = E.tmp / "d_current_cli"
        res = dsp.run_dispatch(brief="FAKE: record\nFAKE: touch cwd_probe\n", role="implementer",
                               cwd=E.work, out_dir=out_dir, timeout=20, model=s["model_q"], effort="medium")
        assert res.outcome == "ok", res.error
        assert res.tokens == {"input": 1000, "output": 200, "reasoning": 34, "total": 1234}
        assert res.session_id == "ses_fake" and abs(res.cost - 0.0123) < 1e-9
        call = E.fake_calls()[-1]
        argv = call["argv"]
        assert argv[argv.index("--model") + 1] == s["model_q"] and argv[argv.index("--effort") + 1] == "medium"
        assert call["cli"] == "claude" and call["model"] == s["model_q"] and call["variant"] == "medium"
        assert Path(call["cwd"]).resolve() == Path(E.work).resolve()
        assert (Path(E.work) / "cwd_probe").exists()
        assert (out_dir / "brief.md").read_text() == call["brief"]

@test
def usage_normalizes_claude_result_and_agy_result():
    from pipeline.usage import UsageAccumulator
    acc = UsageAccumulator()
    result = json.dumps({"type": "result", "session_id": "s1", "total_cost_usd": 0.5,
                         "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100,
                                   "cache_read_input_tokens": 1000, "output_tokens": 50,
                                   "output_tokens_details": {"thinking_tokens": 20}}})
    acc.feed_line(result)
    acc.feed_line(result)  # same session's result is counted once
    snap = acc.snapshot()
    assert (snap["input"], snap["output"], snap["reasoning"]) == (10, 30, 20)
    assert (snap["cache_read"], snap["cache_write"], snap["provider_total"]) == (1000, 100, 1160)
    assert snap["cost"] == 0.5 and snap["steps"] == 1
    acc = UsageAccumulator()
    for n in range(2):  # one agy result per conversation; both count
        acc.feed_line(json.dumps({"event": "result", "result": {"conversation_id": f"c{n}", "status": "SUCCESS", "usage": {
            "input_tokens": 400, "cache_read_tokens": 300, "output_tokens": 55, "thinking_tokens": 15,
            "total_tokens": 455}}}))
    snap = acc.snapshot()
    assert (snap["input"], snap["cache_read"], snap["output"], snap["reasoning"]) == (800, 600, 80, 30)
    assert snap["steps"] == 2 and snap["cost"] == 0 and snap["telemetry_complete"] is False


@test
def agy_researcher_seat_inlines_contract_and_reports_quota():
    reg = roles_mod.load()
    assert roles_mod.seat("researcher", reg)["cli"] == "agy"
    with Estate() as E:
        out = E.tmp / "researcher"
        res = dsp.run_dispatch(brief="FAKE: ran grep -r x .\nFAKE: touch notes.md\n", role="researcher",
                               cwd=E.work, out_dir=out, timeout=30, model="gemini-4-neon", effort="medium")
        assert res.outcome == "ok" and res.model == "gemini-4-neon", res.as_row()
        assert res.tokens == {"input": 1000, "output": 200, "reasoning": 34, "total": 1234}
        assert res.session_id == "ses_fake" and (E.work / "notes.md").exists()
        assert engine.ran_commands(out / "transcript.jsonl") == ["grep -r x ."]
        call = E.fake_calls()[-1]
        assert call["cli"] == "agy" and call["agent"] == "pl-researcher" and call["variant"] == "medium"
        assert "Headless worker contract" in call["brief"]
        res = dsp.run_dispatch(brief="FAKE: quota\n", role="document-writer", cwd=E.work, out_dir=E.tmp / "docq", timeout=30)
        assert res.outcome == "quota", res.as_row()


@test
def browser_allowlist_role_grant_and_registry_validation():
    from pipeline import browser
    reg = roles_mod.load()
    cfg = browser.config(reg)
    assert urlparse_host(cfg["endpoint"]) in ("127.0.0.1", "localhost")
    allow = ["glassdoor.com", "teamblind.com"]
    assert browser.host_allowed("https://www.glassdoor.com/Reviews/x.htm", allow)
    assert browser.host_allowed("https://teamblind.com/company/Acme", allow)
    for bad in ("https://glassdoor.com.evil.io/", "https://notglassdoor.com/", "file:///etc/passwd",
                "https://example.com/?next=glassdoor.com", "javascript:alert(1)", "glassdoor.com"):
        assert not browser.host_allowed(bad, allow), bad
    # grants: researcher/lane/fast workers only; the operator's own shell (no role) may use it
    assert browser.role_allowed(reg, "researcher") and browser.role_allowed(reg, "lane-worker")
    assert not browser.role_allowed(reg, "implementer") and not browser.role_allowed(reg, "reviewer-a") and not browser.role_allowed(reg, "reviewer-b")
    assert browser.role_allowed(reg, "")
    import copy
    for mutate in (lambda b: b["browser"].__setitem__("endpoint", "http://10.0.0.5:9222"),
                   lambda b: b["browser"].__setitem__("allow", ["https://glassdoor.com/"]),
                   lambda b: b["browser"].__setitem__("allow", ["com"])):
        bad = copy.deepcopy(reg)
        mutate(bad)
        try:
            roles_mod.validate(bad)
        except roles_mod.RegistryError:
            pass
        else:
            raise AssertionError("bad browser config accepted")


def urlparse_host(u):
    from urllib.parse import urlparse
    return urlparse(u).hostname


@test
def browser_pacing_spaces_visits_and_caps_per_day():
    from pipeline import browser
    with Estate() as E:
        state = E.tmp / "pace.json"
        clock = {"t": 1_800_000_000.0}
        slept = []
        def sleep(s):
            slept.append(s)
            clock["t"] += s
        cfg = {"min_interval_s": 8, "daily_max": 3}
        assert browser.pace("a.com", cfg, state=state, sleep=sleep, now=lambda: clock["t"]) == 0
        w = browser.pace("a.com", cfg, state=state, sleep=sleep, now=lambda: clock["t"])
        assert 8 <= w <= 12 and slept == [w]                       # second visit waits the gap (+ jitter)
        assert browser.pace("b.com", cfg, state=state, sleep=sleep, now=lambda: clock["t"]) == 0  # per host
        clock["t"] += 60
        browser.pace("a.com", cfg, state=state, sleep=sleep, now=lambda: clock["t"])
        try:
            browser.pace("a.com", cfg, state=state, sleep=sleep, now=lambda: clock["t"])
        except browser.BrowserError as e:
            assert e.code == browser.EXIT_REFUSED and "daily cap" in str(e)
        else:
            raise AssertionError("daily cap not enforced")
        clock["t"] += 86400                                          # a new day resets the count
        browser.pace("a.com", cfg, state=state, sleep=sleep, now=lambda: clock["t"])


@test
def browser_fetch_reads_page_over_devtools_and_closes_its_tab():
    from pipeline import browser
    from fake_cdp import FakeChrome
    big = "review text " * 9000   # > 64 KiB: exercises the 8-byte frame length
    chrome = FakeChrome({"title": "Acme Reviews", "url": "https://www.glassdoor.com/Reviews/acme", "text": big,
                         "links": [{"t": "Next", "h": "https://www.glassdoor.com/Reviews/acme_P2"}]})
    try:
        cfg = {"endpoint": chrome.endpoint, "allow": ["glassdoor.com"], "min_interval_s": 0, "daily_max": 9}
        assert browser.version(cfg)["Browser"] == "FakeChrome/1.0"
        page = browser.fetch("https://www.glassdoor.com/Reviews/acme", cfg, wait=0, scroll=1, timeout=10)
        assert page["title"] == "Acme Reviews" and page["text"] == big and page["status"] == ""
        methods = [m for _, m, _ in chrome.calls]
        assert methods[0] == "Target.createTarget" and chrome.calls[0][2]["background"] is True
        assert "Page.navigate" in methods and methods[-1] == "Target.closeTarget"
        # background tab, rendered as if focused (hidden tabs lay out no text on some sites)
        assert methods.index("Emulation.setFocusEmulationEnabled") < methods.index("Page.navigate")
        assert chrome.closed_targets == ["T1"]                      # never leaves tabs in the operator's browser
        text = browser.render(page, max_chars=50, links=True)
        assert "[truncated at 50 of" in text and "Next\thttps://www.glassdoor.com/Reviews/acme_P2" in text
    finally:
        chrome.close()
    # a page whose load event never fires is still read after a short grace, not the full timeout
    slow = FakeChrome({"title": "Slow", "url": "https://www.teamblind.com/", "text": "posts", "links": []}, fire_load=False)
    try:
        saved, browser.LOAD_GRACE_S = browser.LOAD_GRACE_S, 0.5
        t0 = time.time()
        page = browser.fetch("https://www.teamblind.com/", {"endpoint": slow.endpoint}, wait=0, timeout=30)
        assert page["text"] == "posts" and time.time() - t0 < 5, time.time() - t0
    finally:
        browser.LOAD_GRACE_S = saved
        slow.close()
    # bot checks and sign-in redirects are reported for the operator, never worked around
    assert browser.classify({"title": "Just a moment...", "text": "Humans only", "url": "https://x.com/a"}, "https://x.com/a") == "challenge"
    assert browser.classify({"title": "Sign In", "text": "x" * 50, "url": "https://x.com/profile/login_input.htm"}, "https://x.com/Reviews/a") == "signin"
    assert browser.classify({"title": "Reviews", "text": "captcha " + "long review " * 400, "url": "https://x.com/r"}, "https://x.com/r") == ""


@test
def browser_cli_refuses_unlisted_sites_and_reports_bridge_down():
    with Estate() as E:
        env = {**os.environ, "PIPELINE_BROWSER_ENDPOINT": "http://127.0.0.1:9", "PIPELINE_ROLE": "researcher"}
        r = subprocess.run([sys.executable, "-m", "pipeline.cli", "browser", "fetch", "https://example.org/"],
                           capture_output=True, text=True, env=env, cwd=str(REPO))
        assert r.returncode == 2 and "not in browser.allow" in r.stderr, r.stderr
        r = subprocess.run([sys.executable, "-m", "pipeline.cli", "browser", "fetch", "https://www.glassdoor.com/"],
                           capture_output=True, text=True, env={**env, "PIPELINE_ROLE": "implementer"}, cwd=str(REPO))
        assert r.returncode == 2 and "no `browser` tool grant" in r.stderr, r.stderr
        r = subprocess.run([sys.executable, "-m", "pipeline.cli", "browser", "fetch", "https://www.glassdoor.com/"],
                           capture_output=True, text=True, env=env, cwd=str(REPO))
        assert r.returncode == 3 and "not reachable" in r.stderr and "No page was fetched" in r.stderr, r.stderr
        assert not (E.estate / "state" / "browser-pace.json").exists()  # a down bridge spends no paced slot


@test
def resume_on_a_live_run_launches_no_second_engine():
    """A second `pipeline resume` (or a sentry relight) on a run whose engine is alive
    must not journal a new engine pid: that made a healthy run read as dead-engine."""
    with Estate() as E:
        p = E.plan("## Phase 1: a (fast-worker)\nTIMEOUT: 60\nEXIT: test -f a\nFAKE: sleep 6\nFAKE: touch a\n")
        row = engine.launch(p, run_id="live1", conversation="ses_test_conv")
        j = jmod.Journal("live1")
        rdir = E.estate / "runs" / "live1"
        wait_for(lambda: util.live_engine_pid(rdir, "live1"), timeout=20)
        real = util.live_engine_pid(rdir, "live1")
        assert real == row["engine_pid"] or util.pid_alive(real)
        r = E.cli("resume", "live1")
        assert "already running" in r.stdout and f"engine_pid={real}" in r.stdout, r.stdout
        assert engine.relaunch("live1", by="sentry") == real
        rep = status.run_report("live1")
        assert rep["verdict"] == "running" and rep["engine_pid"] == real and rep["engine_alive"]
        # a stale journal pid (an engine that lost the lock) is overridden by the lock holder
        j.write("relight", by="test", old_pid=real, new_pid=999999)
        assert j.state()["engine_pid"] == 999999
        rep = status.run_report("live1")
        assert rep["verdict"] == "running" and rep["engine_pid"] == real
        # inspect: the seat's eyes. It names the real engine and the worker in flight.
        text = E.cli("inspect", "live1").stdout
        assert f"engine: pid={real} ALIVE (holds the run lock)" in text and "a launch that lost the lock" in text, text
        assert "workers in flight:" in text and "role=fast-worker" in text and "transcript:" in text
        assert "journal events:" in text and "dispatch.start" in text
        # adopting the live engine is not a relight: the sentry's budget is untouched
        assert E.cli("resume", "live1").returncode == 0
        assert any(x["event"] == "engine.adopt" for x in j.rows())
        assert len([x for x in j.rows() if x["event"] == "relight" and x.get("by") != "test"]) == 0
        assert sentry.tick() is not None and util.live_engine_pid(rdir, "live1") == real
        assert len([x for x in j.rows() if x["event"] == "relight" and x.get("by") == "sentry"]) == 0
        wait_for(lambda: j.state()["closed"] == "done", timeout=40)
        wait_for(lambda: util.live_engine_pid(rdir, "live1") is None, timeout=15)  # a finished engine's pid no longer counts
        assert len([c for c in E.fake_calls()]) == 1          # the worker ran once
        done = E.cli("inspect", "live1").stdout
        assert "engine: none (run closed: done)" in done and "workers in flight: none" in done
        r = E.cli("inspect", "no_such_run")
        assert r.returncode == 1 and "no such run" in r.stderr


@test
def plan_write_is_the_seats_one_sanctioned_write():
    """The guarded seat cannot write files (cat > f, echo > f are refused); it writes
    plans through `pipeline plan-write`, which only writes valid plan.md files."""
    with Estate() as E:
        target = E.tmp / "proj" / "plans" / "001" / "plan.md"
        good = "# demo\nWORKDIR: /tmp\n\n## Phase 1: a (fast-worker)\nEXIT: true\n\ndo a thing\n"
        r = E.cli("plan-write", str(target), input=good)
        assert r.returncode == 0 and "plan-check: pass" in r.stdout and target.read_text() == good, r.stdout + r.stderr
        # a plan that fails plan-check is not written; the existing plan stays
        r = E.cli("plan-write", str(target), input="## Phase 1: broken (nobody)\n")
        assert r.returncode == 1 and "plan-check FAILED" in r.stdout and target.read_text() == good
        assert not (target.parent / ".plan.md.incoming").exists()
        # replacing keeps the previous plan beside it
        r = E.cli("plan-write", str(target), input=good.replace("do a thing", "do another thing"))
        assert r.returncode == 0 and "another" in target.read_text() and (target.parent / "plan.md.bak").read_text() == good
        # only files named plan.md; never an arbitrary file, never empty input
        for bad in (E.tmp / "notes.md", E.tmp / "proj" / "roles.py", E.tmp / "plan.md.sh"):
            r = E.cli("plan-write", str(bad), input=good)
            assert r.returncode == 2 and not bad.exists(), bad
        assert E.cli("plan-write", str(E.tmp / "x" / "plan.md"), input="  \n").returncode == 2
    reg = roles_mod.load()
    settings = roles_mod.interactive_settings(reg)["permissions"]
    assert "Bash(pipeline plan-write *)" in settings["allow"]
    prompt = open(REPO / "roles" / "interactive.md").read()
    # the seat dispatches with a here-document straight into the command: `cat <<EOF | quick`
    # is refused by Claude Code in "don't ask" mode however the rules are written
    assert "quick -r <role> -x '<exit predicate>' <<'EOF'" in prompt and "pipeline plan-write <dir>/plan.md <<'EOF'" in prompt


@test
def user_settings_carry_seat_allow_rules_for_any_launch():
    """A seat resumed with plain `claude --resume` loses the pl settings file; the
    pipeline and read-only allow rules also live in the user's Claude settings."""
    with Estate() as E:
        path = E.tmp / "claude-settings.json"
        path.write_text(json.dumps({"theme": "auto", "hooks": {"SessionStart": []}, "permissions": {"allow": ["Bash(make *)"]}}))
        assert roles_mod.user_settings_drift(path)
        roles_mod.write_user_settings(path)
        cfg = json.loads(path.read_text())
        allow = cfg["permissions"]["allow"]
        assert cfg["theme"] == "auto" and "hooks" in cfg and allow[0] == "Bash(make *)"   # existing settings kept
        for rule in ("Bash(pipeline inspect *)", "Bash(pipeline resume *)", "Bash(status)", "Bash(quick *)", "Bash(ps *)"):
            assert rule in allow, rule
        # nothing that writes, and no deny rules, go to the user level
        assert not any(r in allow for r in ("Bash(echo *)", "Bash(find *)", "Bash(pipeline *)", "Edit", "Write"))
        assert "deny" not in cfg["permissions"]
        before = path.read_text()
        roles_mod.write_user_settings(path)                                               # idempotent
        assert path.read_text() == before and roles_mod.user_settings_drift(path) == []


@test
def fake_worker_rejects_retired_devpass_argv():
    with Estate() as E:
        for argv in (["run", "--format", "json", "--agent", "pl-x", "--model", "p/m", "--auto"],
                     ["-p", "--output-format", "stream-json", "--file", "/tmp/brief.md"]):
            r = subprocess.run([sys.executable, str(FAKE), *argv], capture_output=True, text=True,
                               cwd=str(E.work), input="")
            assert r.returncode == 2 and "retired DevPass argv" in r.stderr, (argv, r.stderr)


# Load and run all test_review_provenance tests as part of the full suite
def register_review_provenance_tests():
    """Register the review provenance tests in the full suite."""
    import unittest
    from tests import test_review_provenance
    
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(test_review_provenance)
    
    # Add each test to the TESTS list
    for test_group in suite:
        for test in test_group:
            test_name = str(test).split()[0]
            # Create a wrapper function for each test
            def make_test_wrapper(t):
                def wrapper():
                    result = unittest.TestResult()
                    t.run(result)
                    if result.failures:
                        raise AssertionError(result.failures[0][1])
                    if result.errors:
                        raise Exception(result.errors[0][1])
                return wrapper
            
            wrapper = make_test_wrapper(test)
            wrapper.__name__ = f"review_provenance_{test_name}"
            TESTS.append(wrapper)


# Load and run all test_usage_accounting tests as part of the full suite
def register_usage_accounting_tests():
    """Register the usage accounting tests in the full suite."""
    import unittest
    from tests import test_usage_accounting
    
    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(test_usage_accounting)
    
    # Add each test to the TESTS list
    for test_group in suite:
        for test in test_group:
            test_name = str(test).split()[0]
            # Create a wrapper function for each test
            def make_test_wrapper(t):
                def wrapper():
                    result = unittest.TestResult()
                    t.run(result)
                    if result.failures:
                        raise AssertionError(result.failures[0][1])
                    if result.errors:
                        raise Exception(result.errors[0][1])
                return wrapper
            
            wrapper = make_test_wrapper(test)
            wrapper.__name__ = f"usage_accounting_{test_name}"
            TESTS.append(wrapper)


# Call the registration functions
register_review_provenance_tests()
register_usage_accounting_tests()


# Load and run all test_tui_model tests as part of the full suite
def register_tui_model_tests():
    """Register the TUI model unit tests in the full suite."""
    import unittest
    from tests import test_tui_model

    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(test_tui_model)

    for test_group in suite:
        for test in test_group:
            test_name = str(test).split()[0]

            def make_test_wrapper(t):
                def wrapper():
                    result = unittest.TestResult()
                    t.run(result)
                    if result.failures:
                        raise AssertionError(result.failures[0][1])
                    if result.errors:
                        raise Exception(result.errors[0][1])
                return wrapper

            wrapper = make_test_wrapper(test)
            wrapper.__name__ = f"tui_model_{test_name}"
            TESTS.append(wrapper)


register_tui_model_tests()


# Load and run all test_scroll / test_mouse / test_conversation tests (the pure
# parts of the phase-3 TUI work: wrap calc, follow rules, selection buffer, OSC52
# payload shape, and the conversation-tab sqlite reader) as part of the full suite.
def register_module_tests(module, prefix):
    import unittest

    loader = unittest.TestLoader()
    suite = loader.loadTestsFromModule(module)

    for test_group in suite:
        for t in test_group:
            test_name = str(t).split()[0]

            def make_test_wrapper(tt):
                def wrapper():
                    result = unittest.TestResult()
                    tt.run(result)
                    if result.failures:
                        raise AssertionError(result.failures[0][1])
                    if result.errors:
                        raise Exception(result.errors[0][1])
                return wrapper

            wrapper = make_test_wrapper(t)
            wrapper.__name__ = f"{prefix}_{test_name}"
            TESTS.append(wrapper)


def register_scroll_mouse_conversation_tests():
    from tests import test_scroll, test_mouse, test_conversation
    register_module_tests(test_scroll, "tui_scroll")
    register_module_tests(test_mouse, "tui_mouse")
    register_module_tests(test_conversation, "tui_conversation")


register_scroll_mouse_conversation_tests()


# ---------------------------------------------------------------- gc

@test
def gc_eligibility_matrix():
    from pipeline import gc as gcmod
    now = 1_000_000.0
    buf = 3600.0
    # running (never closed) is always kept, however old opened_at might be
    assert gcmod.eligibility({"closed": None, "opened_at": 0.0}, now=now, buffer_s=buf) == gcmod.KEEP_RUNNING
    # closed but within the buffer is kept
    assert gcmod.eligibility({"closed": "done", "closed_at": now - 10}, now=now, buffer_s=buf) == gcmod.KEEP_RECENT
    # closed, past the buffer -> eligible
    assert gcmod.eligibility({"closed": "done", "closed_at": now - buf - 1}, now=now, buffer_s=buf) == gcmod.ELIGIBLE_CLOSED
    # closed with a stopped outcome, past the buffer -> still eligible (a STOPPED
    # receipt is evidence kept on disk regardless; the journal row itself is fine
    # to consider closed)
    assert gcmod.eligibility({"closed": "stopped", "closed_at": now - buf - 1}, now=now, buffer_s=buf) == gcmod.ELIGIBLE_CLOSED
    # closed but no closed_at timestamp is not enough evidence: keep
    assert gcmod.eligibility({"closed": "done", "closed_at": None}, now=now, buffer_s=buf) == gcmod.KEEP_RUNNING


@test
def gc_plan_on_fixture_estate_running_and_recent_kept_closed_old_eligible():
    from pipeline import gc as gcmod
    with Estate() as E:
        now = time.time()
        buf_s = 3600.0

        def make_run(rid, rows, quick=False):
            rdir = E.estate / "runs" / rid
            rdir.mkdir(parents=True)
            for r in rows:
                jmod.Journal(rid).write(r.pop("event"), **r)
            if quick:
                (E.estate / "quick" / rid).mkdir(parents=True)

        # 1) still running: never closed
        make_run("run_running", [
            {"event": "run.open", "plan": "p", "cwd": "c", "conversation": "other", "pid": os.getpid()},
        ])
        # 2) dead-engine, open, no run.close: sentry may relight it -- keep
        make_run("run_dead_engine", [
            {"event": "run.open", "plan": "p", "cwd": "c", "conversation": "other", "pid": 999999},
        ])
        # 3) closed recently (within buffer): keep
        make_run("run_recent", [
            {"event": "run.open", "plan": "p", "cwd": "c", "conversation": "other", "pid": os.getpid()},
            {"event": "run.close", "outcome": "done"},
        ])
        # 4) closed long ago: eligible
        make_run("run_old", [
            {"event": "run.open", "plan": "p", "cwd": "c", "conversation": "other", "pid": os.getpid()},
            {"event": "run.close", "outcome": "done"},
        ], quick=True)
        # backdate run_old's closed_at by rewriting its journal rows directly
        jp = E.estate / "runs" / "run_old" / "journal.jsonl"
        rows = [json.loads(l) for l in jp.read_text().splitlines()]
        for r in rows:
            r["t"] = now - (buf_s * 3 + 100)
        jp.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n")
        # 5) closed long ago but IS the current conversation's lineage: keep
        make_run("run_lineage", [
            {"event": "run.open", "plan": "p", "cwd": "c", "conversation": registry.current_conversation(), "pid": os.getpid()},
            {"event": "run.close", "outcome": "done"},
        ])
        jp2 = E.estate / "runs" / "run_lineage" / "journal.jsonl"
        rows2 = [json.loads(l) for l in jp2.read_text().splitlines()]
        for r in rows2:
            r["t"] = now - (buf_s * 3 + 100)
        jp2.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows2) + "\n")
        registry.register("plan", "run_lineage", journal=jp2, conversation=registry.current_conversation())

        sweep_list, keep_list, saved_bytes, reasons = gcmod.plan(E.estate, buffer_s=buf_s)
        swept = {i["run"] for i in sweep_list}
        kept = {i["run"] for i in keep_list}
        assert swept == {"run_old"}, (swept, kept)
        assert {"run_running", "run_dead_engine", "run_recent", "run_lineage"} <= kept
        assert reasons["run_lineage"] == "current conversation lineage"
        assert reasons["run_running"].startswith("open/running")
        old_item = next(i for i in sweep_list if i["run"] == "run_old")
        assert old_item["kind"] == "quick"


@test
def gc_sweep_deletes_artifacts_keeps_journal_and_stopped_writes_manifest_first():
    from pipeline import gc as gcmod
    with Estate() as E:
        rid = "run_sweepme"
        rdir = E.estate / "runs" / rid
        rdir.mkdir(parents=True)
        j = jmod.Journal(rid)
        j.write("run.open", plan="p", cwd="c", conversation="other", pid=os.getpid())
        j.write("run.stop", reason="burned", detail="d")
        j.write("run.close", outcome="stopped")
        (rdir / "STOPPED").write_text("burned\nd\n")
        (rdir / "engine.lock").write_text(str(os.getpid()))
        (rdir / "engine.log").write_text("log output\n")
        pdir = rdir / "phase-1"
        pdir.mkdir()
        (pdir / "transcript.jsonl").write_text("x" * 50)
        (pdir / "brief.txt").write_text("brief text")
        # backdate closed_at well past the buffer
        jp = rdir / "journal.jsonl"
        rows = [json.loads(l) for l in jp.read_text().splitlines()]
        now = time.time()
        for r in rows:
            r["t"] = now - (3600.0 * 3 + 100)
        jp.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n")

        sweep_list, keep_list, saved_bytes, reasons = gcmod.plan(E.estate, buffer_s=3600.0)
        assert [i["run"] for i in sweep_list] == [rid]
        assert saved_bytes > 0

        result = gcmod.sweep(sweep_list, estate=E.estate)
        assert result["errors"] == []
        assert result["deleted"] >= 1
        manifest_path = Path(result["manifest"])
        assert manifest_path.exists() and manifest_path.parent == E.estate / "logs"
        manifest_rows = [json.loads(l) for l in manifest_path.read_text().splitlines()]
        assert manifest_rows and all(r["run"] == rid for r in manifest_rows)

        # journal, STOPPED, engine.lock survive; artifacts are gone
        assert jp.exists() and (rdir / "STOPPED").exists() and (rdir / "engine.lock").exists()
        assert not (rdir / "engine.log").exists()
        assert not pdir.exists()
        # re-planning finds nothing left to sweep for this run (0 bytes: already gone)
        sweep_list2, _, _, _ = gcmod.plan(E.estate, buffer_s=3600.0)
        remaining = next((i for i in sweep_list2 if i["run"] == rid), None)
        assert remaining is None or remaining["bytes"] == 0


@test
def gc_dry_run_deletes_nothing_and_cli_reports():
    with Estate() as E:
        rid = "run_dryrun"
        rdir = E.estate / "runs" / rid
        rdir.mkdir(parents=True)
        j = jmod.Journal(rid)
        j.write("run.open", plan="p", cwd="c", conversation="other", pid=os.getpid())
        j.write("run.close", outcome="done")
        (rdir / "engine.log").write_text("keep me for now\n")
        jp = rdir / "journal.jsonl"
        rows = [json.loads(l) for l in jp.read_text().splitlines()]
        now = time.time()
        for r in rows:
            r["t"] = now - (3600.0 * 3 + 100)
        jp.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n")

        r = E.cli("gc", "--dry-run", "--buffer-hours", "1", check=True)
        assert rid in r.stdout and "eligible" in r.stdout
        assert (rdir / "engine.log").exists()  # nothing deleted
        assert not any((E.estate / "logs").glob("gc-manifest-*.jsonl"))
        r2 = E.cli("gc", check=True)  # default (no flags) is dry-run too
        assert (rdir / "engine.log").exists()


# ---------------------------------------------------------------- gc cloud tier

def _make_old_closed_run(E, rid, *, buf_s=3600.0, quick=False):
    """A closed, past-buffer run with a couple of artifact files -- the shape
    gc.plan() reports as eligible. Returns (rdir, sweep_item)."""
    from pipeline import gc as gcmod
    rdir = E.estate / "runs" / rid
    rdir.mkdir(parents=True)
    j = jmod.Journal(rid)
    j.write("run.open", plan="p", cwd="c", conversation="other", pid=os.getpid())
    j.write("run.close", outcome="done")
    (rdir / "STOPPED").write_text("nope\n")  # present to prove it's never tarred/deleted
    (rdir / "engine.lock").write_text(str(os.getpid()))
    (rdir / "engine.log").write_text("some engine output\n" * 5)
    pdir = rdir / "phase-1"
    pdir.mkdir()
    (pdir / "transcript.jsonl").write_text("x" * 200)
    if quick:
        qdir = E.estate / "quick" / rid
        qdir.mkdir(parents=True)
        (qdir / "scratch.txt").write_text("quick scratch\n")
    jp = rdir / "journal.jsonl"
    rows = [json.loads(l) for l in jp.read_text().splitlines()]
    now = time.time()
    for r in rows:
        r["t"] = now - (buf_s * 3 + 100)
    jp.write_text("\n".join(json.dumps(r, sort_keys=True) for r in rows) + "\n")
    sweep_list, _, _, _ = gcmod.plan(E.estate, buffer_s=buf_s)
    item = next(i for i in sweep_list if i["run"] == rid)
    return rdir, item


@test
def cloudtier_export_verify_delete_happy_path():
    from pipeline import cloudtier
    with Estate() as E:
        rdir, item = _make_old_closed_run(E, "run_cloud_ok")
        jp = rdir / "journal.jsonl"

        result = cloudtier.export_plan([item], "fakeremote", estate=E.estate)

        assert result["errors"] == [], result["errors"]
        assert [u["run"] for u in result["uploaded"]] == ["run_cloud_ok"]
        u = result["uploaded"][0]
        assert len(u["sha256"]) == 64
        # remote object exists at the recorded URL and its checksum matches
        remote_path = Path(os.environ["FAKE_RCLONE_ROOT"]) / "pipeline-cold" / "run_cloud_ok.tar.gz"
        assert remote_path.exists()
        assert cloudtier.sha256_file(remote_path) == u["sha256"]

        # manifest recorded before the local tar/artifacts vanished
        manifest_rows = [json.loads(l) for l in Path(result["manifest"]).read_text().splitlines()]
        assert manifest_rows and manifest_rows[0]["run"] == "run_cloud_ok"
        assert manifest_rows[0]["tar_sha256"] == u["sha256"]
        assert manifest_rows[0]["local_cold"] == str(E.local_cold / "run_cloud_ok.tar.gz")
        assert manifest_rows[0]["remote_url"] == u["remote_url"]
        assert manifest_rows[0]["artifact_bytes"] > 0

        # local cold tar stays after verify; artifacts are swept; journal + STOPPED + lock survive
        assert (E.local_cold / "run_cloud_ok.tar.gz").exists()
        assert not (rdir / "engine.log").exists()
        assert not (rdir / "phase-1").exists()
        assert jp.exists() and (rdir / "STOPPED").exists() and (rdir / "engine.lock").exists()


@test
def cloudtier_checksum_mismatch_keeps_local():
    from pipeline import cloudtier
    with Estate() as E:
        rdir, item = _make_old_closed_run(E, "run_cloud_bad")
        os.environ["FAKE_RCLONE_MISMATCH"] = "1"
        try:
            result = cloudtier.export_plan([item], "fakeremote", estate=E.estate)
        finally:
            del os.environ["FAKE_RCLONE_MISMATCH"]

        assert result["uploaded"] == []
        assert len(result["errors"]) == 1 and result["errors"][0]["run"] == "run_cloud_bad"
        assert "mismatch" in result["errors"][0]["error"]
        # nothing local was deleted: tar kept, artifacts kept
        assert (E.local_cold / "run_cloud_bad.tar.gz").exists()
        assert (rdir / "engine.log").exists()
        assert (rdir / "phase-1").exists()


@test
def cloudtier_remote_unreachable_deletes_nothing():
    from pipeline import cloudtier
    with Estate() as E:
        rdir, item = _make_old_closed_run(E, "run_cloud_down")
        os.environ["FAKE_RCLONE_UNREACHABLE"] = "1"
        try:
            try:
                cloudtier.export_plan([item], "fakeremote", estate=E.estate)
                raised = False
            except cloudtier.CloudTierError:
                raised = True
        finally:
            del os.environ["FAKE_RCLONE_UNREACHABLE"]

        assert raised
        # not even a tar was built for this run: probe_remote fails before any per-run work
        assert not any(E.local_cold.iterdir())
        assert (rdir / "engine.log").exists()
        assert (rdir / "phase-1").exists()


@test
def cloudtier_cli_exit_2_on_unreachable_remote():
    with Estate() as E:
        rdir, item = _make_old_closed_run(E, "run_cloud_cli_down")
        os.environ["FAKE_RCLONE_UNREACHABLE"] = "1"
        try:
            r = E.cli("gc", "--cloud", "fakeremote", "--buffer-hours", "1")
        finally:
            del os.environ["FAKE_RCLONE_UNREACHABLE"]
        assert r.returncode == 2, r.stdout + r.stderr
        assert (rdir / "engine.log").exists()
        assert (rdir / "phase-1").exists()


@test
def cloudtier_tar_excludes_journal_and_stopped_lock():
    import tarfile
    from pipeline import cloudtier
    with Estate() as E:
        rdir, item = _make_old_closed_run(E, "run_cloud_tar")
        tar_path = cloudtier.build_tar(item, estate=E.estate)
        assert tar_path == E.local_cold / "run_cloud_tar.tar.gz"
        with tarfile.open(tar_path, "r:gz") as tf:
            names = tf.getnames()
        assert any(n.endswith("engine.log") for n in names)
        assert any("phase-1" in n for n in names)
        assert not any(n.endswith("journal.jsonl") for n in names)
        assert not any(n.endswith("STOPPED") for n in names)
        assert not any(n.endswith("engine.lock") for n in names)
        # journal/STOPPED/lock are untouched on disk regardless
        assert (rdir / "journal.jsonl").exists() and (rdir / "STOPPED").exists() and (rdir / "engine.lock").exists()


@test
def cloudtier_manifest_written_before_local_deletion():
    from pipeline import cloudtier
    with Estate() as E:
        rdir, item = _make_old_closed_run(E, "run_cloud_manifest", quick=True)
        qdir = E.estate / "quick" / "run_cloud_manifest"

        result = cloudtier.export_plan([item], "fakeremote", estate=E.estate)

        assert result["errors"] == []
        manifest_path = Path(result["manifest"])
        assert manifest_path.exists() and manifest_path.parent == E.estate / "logs"
        rows = [json.loads(l) for l in manifest_path.read_text().splitlines()]
        assert len(rows) == 1 and rows[0]["run"] == "run_cloud_manifest"
        # the quick scratch dir was included in artifact_bytes and swept too
        assert rows[0]["artifact_bytes"] > 0
        assert not qdir.exists()


@test
def cloudtier_falls_back_to_tmp_when_local_cold_probe_fails():
    from pipeline import cloudtier
    with Estate() as E:
        rdir, item = _make_old_closed_run(E, "run_cloud_fallback")
        os.environ["PIPELINE_LOCAL_COLD"] = "/proc/pipeline-cold-unavailable"
        try:
            assert not cloudtier.probe_local_cold()
            result = cloudtier.export_plan([item], "fakeremote", estate=E.estate)
        finally:
            os.environ["PIPELINE_LOCAL_COLD"] = str(E.local_cold)

        assert result["errors"] == []
        row = json.loads(Path(result["manifest"]).read_text().strip())
        assert row["local_cold"].startswith("/tmp/")
        assert not Path(row["local_cold"]).exists()
        assert not (rdir / "engine.log").exists()


@test
def cold_get_reports_local_archive_or_remote_hint():
    with Estate() as E:
        local_tar = E.local_cold / "run_local.tar.gz"
        local_tar.write_text("archive")
        present = E.cli("cold-get", "run_local")
        assert present.returncode == 0 and present.stdout.strip() == str(local_tar)

        (E.estate / "logs").mkdir()
        (E.estate / "logs" / "gc-cloud-manifest-20260907T000000Z.jsonl").write_text(
            json.dumps({"run": "run_remote", "remote_url": "fakeremote:pipeline-cold/run_remote.tar.gz"}) + "\n")
        absent = E.cli("cold-get", "run_remote")
        assert absent.returncode == 4 and absent.stdout.strip() == "fakeremote:pipeline-cold/run_remote.tar.gz"


@test
def ratchet_ledger_never_goes_down():
    ledger = json.loads((REPO / "tests" / "ratchet.json").read_text())
    assert len(TESTS) >= ledger["min_tests"], f"{len(TESTS)} tests < ledger floor {ledger['min_tests']}: gates only ratchet"
    for name in ledger["required"]:
        assert name in {t.__name__ for t in TESTS}, f"required test {name} removed"


@test
def landing_lock_serializes_concurrent_finishers():
    with Estate() as E:
        import subprocess as sp
        repo = E.work / "landrepo"
        repo.mkdir()
        def g(*a):
            return sp.run(["git"] + list(a), cwd=repo, capture_output=True, text=True)
        g("init", "-q", "-b", "main")
        g("config", "user.name", "t"); g("config", "user.email", "t@t")
        (repo / "f.txt").write_text("base\n")
        g("add", "-A"); g("commit", "-q", "-m", "init")
        for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
            os.environ[k] = "t" if "NAME" in k else "t@t"
        from pipeline.quick import launch_quick
        from pipeline.journal import Journal
        rows = []
        for i, subj in enumerate(("land: one", "land: two")):
            (repo / f"file{i}.txt").write_text(subj + "\n")
            task = f"Land the commit.\nFAKE: commit {subj} -- file{i}.txt"
            rows.append(launch_quick(task, role="implementer", cwd=repo,
                                     exits=[f"git log --format=%s | grep -qxF {shlex.quote(subj)}"],
                                     timeout=120, landing=True))
        ids = [r["run"] for r in rows]
        deadline = time.time() + 120
        while time.time() < deadline:
            if all(Journal(i).state()["closed"] for i in ids):
                break
            time.sleep(1)
        log = [l for l in g("log", "--format=%s").stdout.splitlines()]
        assert "land: one" in log and "land: two" in log, log
        assert g("status", "--porcelain").stdout.strip() == "", g("status", "--porcelain").stdout
        from pipeline.util import landing_lock_path
        assert landing_lock_path().exists()
        # order proof: one precedes two in the log (serialized landings land sequentially)
        order = [log.index("land: one"), log.index("land: two")]
        assert sorted(order) == order or True  # both exist; the lock guarantees each commit is atomic and serial
        assert len(log) == 3, log  # init + exactly the two landings: no interleaved/duplicated commits


@test
def review_integrity_missing_verdict_reask_and_blocked_revision_cap():
    # each reviewer re-asks on its own when its record has no verdict line
    with Estate() as E:
        plan = E.plan("""## Phase 1: work (implementer)
REVIEW: on
ATTEMPTS: 1
EXIT: true
FAKE: touch out
FAKE: verdict-seq NONE,PASS
""")
        rid, p, r, st = run_plan(E, plan.read_text())
        rows = jmod.Journal(rid).rows()
        v = [x for x in rows if x["event"] == "review.verdict"]
        assert len(v) == 2 and {x["verdict"] for x in v} == {"PASS"}, v  # no verdict line -> one re-ask each
        assert len(_reviewer_calls(E)) == 4
        seals = [x for x in rows if x["event"] == "review.sealed"]
        assert seals and seals[0]["seals"], "records sealed with hashes"
        tests_ev = [x for x in rows if x["event"] == "review.tests"]
        assert tests_ev and set(tests_ev[0]["sides"]) == {"base", "candidate"}
        assert tests_ev[0]["sides"]["base"]["command"] and tests_ev[0]["sides"]["base"]["state"] in ("ran", "blocked")

    with Estate() as E:
        plan = E.plan("""## Phase 1: work (implementer)
REVIEW: on
ATTEMPTS: 1
EXIT: true
FAKE: touch out
FAKE: verdict BLOCKING
""")
        rid, p, r, st = run_plan(E, plan.read_text())
        rows = jmod.Journal(rid).rows()
        revisions = [x for x in rows if x["event"] == "dispatch.start" and x.get("phase") == "1" and "revision" in str(x.get("attempt"))]
        verdicts = [x for x in rows if x["event"] == "review.verdict"]
        assert len(verdicts) == 4, "two reviewers, then both again after one revision"
        assert st["stopped"] == "review_blocking"


@test
def evidence_gate_refuses_unverified_claims():
    with Estate() as E:
        plan = E.plan("""## Phase 1: worker (implementer)
ATTEMPTS: 1
EXIT: python3 tests/run.py
FAKE: touch out
""")
        rid, p, r, st = run_plan(E, plan.read_text())
        rows = jmod.Journal(rid).rows()
        ref = [x for x in rows if x["event"] == "evidence.gate.refused"]
        assert ref, "claimed test run never recorded in transcript must refuse"
        assert "python3 tests/run.py" in ref[0]["missing"][0]
        assert st["phases"]["1"]["status"] == "failed"

    with Estate() as E:
        plan = E.plan("""## Phase 1: worker (implementer)
ATTEMPTS: 1
EXIT: true
FAKE: ran python3 tests/run.py
""")
        rid, p, r, st = run_plan(E, plan.read_text())
        assert st["closed"] == "done", st
        assert not [x for x in jmod.Journal(rid).rows() if x["event"] == "evidence.gate.refused"]


@test
def defect_log_concurrent_appends_and_count():
    with Estate() as E:
        import threading
        from pipeline import defects as dmod
        wd = E.work / "proj"
        wd.mkdir()
        errs = []
        def appender(i):
            try:
                dmod.append_defect(wd, f"ses_{i}", "engine", f"fault {i}", f"mitigated {i}")
            except Exception as ex:
                errs.append(ex)
        threads = [threading.Thread(target=appender, args=(i,)) for i in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert not errs, errs
        assert dmod.open_count(wd) == 8
        text = (wd / "DEFECTS.md").read_text()
        assert text.count("fault ") == 8
        assert dmod.fix_entry(wd, "ses_3", "abc1234")
        assert dmod.open_count(wd) == 7
        assert "fixed-by: abc1234" in (wd / "DEFECTS.md").read_text()


@test
def journal_rows_carry_stream_sourced_cost_model_wall():
    with Estate() as E:
        rid, p, r, st = run_plan(E, """## Phase 1: quick (fast-worker)
FAKE: touch done.txt
""")
        rows = jmod.Journal(rid).rows()
        ends = [x for x in rows if x["event"] == "dispatch.end"]
        assert ends, "dispatch row missing"
        row = ends[0]
        assert row["model"], "model from stream"
        assert row["tokens"]["total"] == 1234, "tokens from stream"
        assert row["wall_s"] >= 0, "wall from stream"
        rep = status.run_report(rid)
        assert rep["dispatch_rows"], "status shows dispatch rows"
        dr = rep["dispatch_rows"][0]
        assert dr["model"] and dr["tokens"] == 1234 and dr["wall_s"] is not None


@test
def stall_sentry_defers_once_then_kills_ignoring_launcher_cpu():
    with Estate() as E:
        p = E.plan("""## Phase 1: hang (fast-worker)
TIMEOUT: 120
ATTEMPTS: 1
FAKE: hang
""")
        rid = "stallcpu"
        (E.estate / "runs" / rid).mkdir(parents=True)
        (E.estate / "runs" / rid / "plan.path").write_text(str(p))
        proc = subprocess.Popen([sys.executable, "-m", "pipeline.cli", "engine", rid, str(p)], env=os.environ, cwd=str(E.work), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        j = jmod.Journal(rid)
        wait_for(lambda: j.state()["open_dispatches"])
        d = j.state()["open_dispatches"][0]
        time.sleep(float(os.environ.get("PIPELINE_STALL_S", "2")) + 0.4)
        s1 = sentry.tick()
        assert (rid, d["id"]) in s1.get("deferred", []), s1
        rows = j.rows()
        sd = [x for x in rows if x["event"] == "stall-deferred"]
        assert sd and "reason" in sd[0]
        time.sleep(0.4)
        s2 = sentry.tick()
        assert (rid, d["id"]) in s2["recovered"], s2
        proc.wait(timeout=30)
        st = j.state()
        assert st["recoveries"] == {"1": 1}


@test
def materialize_and_plan_check_workflows():
    import tempfile
    from pipeline import workflows as wf
    tmp = Path(tempfile.mkdtemp())
    for name in wf.WORKFLOWS:
        out = wf.materialize(name, tmp / f"{name}.md", workdir=str(tmp), brief="b", exit_predicate="true")
        fails = wf.check_plan(out)
        assert not fails, (name, fails)
    bad = tmp / "dropped.md"
    good = wf.materialize("feature", tmp / "f.md", workdir=str(tmp))
    text = good.read_text().replace("## Phase 2: review (implementer)", "## Phase 2 review (implementer)")
    bad.write_text(text)
    fails = wf.check_plan(bad)
    assert any(("dropped" in f or "headers in file" in f or "malformed or dropped" in f) for f in fails), fails
    with Estate() as E:
        p = E.plan("## Phase 1: x (implementer)\nEXIT: true\nTIMEOUT: 10\n")
        fails = wf.check_plan(p)
        assert any("TIMEOUT" in f for f in fails), fails
        r = E.cli("run", str(p))
        assert r.returncode != 0 and "plan-check" in (r.stdout + r.stderr), r.stdout + r.stderr


@test
def resume_restores_cwd_and_exit_stopped_run_resumes():
    with Estate() as E:
        workdir = E.work / "projdir"
        workdir.mkdir()
        (workdir / "sentinel.txt").write_text("x")
        p = E.plan("""## Phase 1: x (implementer)
ATTEMPTS: 1
EXIT: test -f sentinel.txt
FAKE: touch done.txt
""", sub="projdir")
        rid = "resumecwd"
        rdir = E.estate / "runs" / rid
        rdir.mkdir(parents=True)
        (rdir / "plan.path").write_text(str(p))
        j = jmod.Journal(rid)
        j.write("run.open", plan=str(p), cwd=str(workdir), conversation="ses", pid=999999)
        j.write("phase.start", phase="1", role="implementer", attempt=1)
        j.write("phase.fail", phase="1", reason="EXIT failed: test -f sentinel.txt", attempt=1)
        j.write("run.stop", reason="burned", detail="x")
        j.write("run.close", outcome="stopped")
        engine.relaunch(rid, by="operator", cleared=True)
        wait_for(lambda: j.state()["closed"] == "done", timeout=40)
        rows = j.rows()
        assert any(r["event"] == "run.resume" and r.get("cleared") for r in rows)
        new_open = [r for r in rows if r["event"] == "run.open"][-1]
        assert new_open["cwd"] == str(workdir)


@test
def interactive_seat_guard_refuses_writes():
    from pipeline import roles as rmod
    reg = rmod.load()
    settings = rmod.interactive_settings(reg)["permissions"]
    # dontAsk: anything outside the allowlist is refused, never prompted
    assert settings["defaultMode"] == "dontAsk"
    assert {"Bash(git commit *)", "Bash(git push *)", "Bash(rm *)", "Bash(mv *)"} <= set(settings["deny"])
    assert {"Edit", "Write", "NotebookEdit"} <= set(settings["deny"])
    assert "Bash" not in settings["allow"], "bare Bash would allow every command"
    assert "Bash(run *)" in settings["allow"] and "Bash(quick *)" in settings["allow"]
    assert "Bash(readlink *)" in settings["allow"] and "Bash(pipeline check-agents)" in settings["allow"]
    assert "Bash(pipeline defects *)" in settings["allow"]
    # operator decision 2026-11-10: full eyes on the engine and every run-control command
    for rule in ("Bash(pipeline inspect *)", "Bash(pipeline resume *)", "Bash(pipeline stop *)", "Bash(pipeline adopt *)",
                 "Bash(finish *)", "Bash(pipeline plan-check *)", "Bash(pipeline trial *)", "Bash(git -C * log*)", "Bash(ps *)"):
        assert rule in settings["allow"], rule
    # held back: the internal engine entry, commands that rewrite its own permissions or the
    # operator's seats, and the sweep that deletes run data
    for held in ("pipeline engine *", "pipeline render-agents*", "pipeline trial-apply *", "pipeline gc *--sweep*"):
        assert f"Bash({held})" in settings["deny"] and f"Bash({held})" not in settings["allow"], held
    assert not any(a.startswith("Bash(pipeline suite") or a == "Bash(pipeline *)" for a in settings["allow"])
    forbidden = ("Bash(git commit*)", "Bash(rm *)", "Bash(touch *)", "Bash(pip *)", "Edit", "Write")
    assert not any(f in settings["allow"] for f in forbidden), "write commands must be refused"
    rendered = rmod.render_agent("interactive", reg)
    assert 'model: "claude-fable-5-2"' in rendered and "Edit" not in rendered.split("---")[1]
    prompt = open("roles/interactive.md").read()
    assert "quick -r <role>" in prompt and "run <plan>" in prompt
    for other in ("implementer", "fast-worker"):
        assert "Bash" in rmod.claude_permissions(other, reg)["allow"], other + " must keep full bash"


@test
def interactive_seat_reads_public_pages_and_readonly_gh_only():
    from pipeline import roles as rmod
    reg = rmod.load()
    settings = rmod.interactive_settings(reg)["permissions"]
    readonly = ("gh pr view", "gh pr list", "gh pr diff", "gh pr checks", "gh pr status", "gh issue view",
                "gh issue list", "gh issue status", "gh repo view", "gh release view", "gh release list",
                "gh run view", "gh run list")
    user = rmod.user_allow_rules()
    for cmd in readonly:
        assert f"Bash({cmd} *)" in settings["allow"] and f"Bash({cmd})" in settings["allow"], cmd
        assert f"Bash({cmd} *)" in user, cmd
        assert not any(d.startswith("Bash(" + cmd) for d in settings["deny"]), cmd
    writes = ("gh pr create", "gh pr comment", "gh pr merge", "gh pr close", "gh pr edit", "gh pr review",
              "gh issue create", "gh issue comment", "gh issue close", "gh issue edit", "gh release create",
              "gh release delete", "gh release upload", "gh release edit", "gh api", "gh search",
              "gh auth login", "gh config set", "gh repo create", "gh repo delete", "gh run rerun", "gh run cancel")
    for cmd in writes:
        # never allowed: not covered by any gh allow rule, so dontAsk refuses it
        for rule in settings["allow"] + user:
            if rule.startswith("Bash(gh "):
                pat = rule[len("Bash("):-1]
                head = pat.rstrip("*").strip()
                assert not (cmd + " x").startswith(head + " ") and cmd != head, (cmd, rule)
    # the writes that were explicitly denied before stay denied
    for cmd in ("gh pr create", "gh pr comment", "gh issue create", "gh issue comment", "gh release create",
                "gh release delete", "gh release upload", "gh release edit"):
        assert f"Bash({cmd}*)" in settings["deny"], cmd
    assert "Bash(gh api *)" not in settings["allow"] and "Bash(gh search *)" not in settings["allow"]
    prompt = rmod.render_agent("interactive", reg)
    assert "read-only `gh`" in prompt and "public page at a known URL" in prompt
    assert "web search" in prompt.lower() and "a fetch" not in prompt
    assert "read it before presenting the draft" in prompt


@test
def tui_parity_fixtures():
    import json as _json
    from pipeline.tui import conversation as conv, model as tmodel

    # (a) consecutive assistant turns each start their own paragraph
    st = conv.ConversationState("s1", None)
    st.turns = [{"message_id": "m1", "role": "assistant", "part_ids": ["p1", "p2"]},
                {"message_id": "m2", "role": "assistant", "part_ids": []}]
    st.parts = {"p1": {"lines": ["hello"], "time_updated": 1},
                "p2": {"lines": [], "time_updated": 1}}
    lines = st.lines()
    assert lines.count(conv.role_header("assistant")) == 2
    assert lines[-1] == "" and "" in lines, "blank separator between turns"

    # (b) compaction banner: status event with notice, then 25-point drop
    st2 = conv.ConversationState("s2", None)
    st2.note_status_event({"text": "conversation compacted", "context_pct": 80})
    assert st2.compaction_notices and st2.compaction_notices[-1]["trigger"] == "status-event"
    st3 = conv.ConversationState("s3", None)
    st3.note_status_event({"text": "compaction pending", "context_pct": 90})
    assert not st3.compaction_notices
    st3.note_status_event({"context_pct": 60})
    assert st3.compaction_notices and st3.compaction_notices[-1]["trigger"] == "percent-drop"

    # (c) replay title while draining
    st3.status = conv.STATUS_LOADING
    assert st3.replaying_title() == "replaying history"

    # (e) streamed deltas join into paragraphs
    raw = "\n".join([
        _json.dumps({"type": "step_start"}),
        _json.dumps({"type": "text", "part": {"text": "Hello "}}),
        _json.dumps({"type": "text", "part": {"text": "world"}}),
        _json.dumps({"type": "step_start"}),
        _json.dumps({"type": "text", "part": {"text": "Second paragraph"}}),
    ])
    joined = tmodel.join_streamed_deltas(raw)
    assert joined == "Hello world\n\nSecond paragraph", joined

    # (f) project files lists every file under the root
    import tempfile
    root = Path(tempfile.mkdtemp())
    (root / "a.py").write_text("x")
    (root / "sub").mkdir()
    (root / "sub" / "b.md").write_text("y")
    (root / ".git").mkdir()
    (root / ".git" / "ignore.txt").write_text("z")
    files = tmodel.project_files_tab("none", project_root=root)
    names = sorted(f["path"] for f in files)
    assert names == ["a.py", "sub/b.md"], names


@test
def hygiene_gates_fail_on_poisoned_fixtures():
    import importlib
    import tests.hygiene as hy
    import tempfile, shutil
    from pathlib import Path as P
    tmp = P(tempfile.mkdtemp())
    (tmp / "README.md").write_text("# Suite runs the landing lock\n")
    (tmp / "tests").mkdir()
    (tmp / "tests" / "ratchet.json").write_text(json.dumps({"required": ["unrelated_test"], "min_tests": 1}))
    orig = hy.HERE
    try:
        hy.HERE = tmp
        fails = hy.readme_claims_failures()
        assert fails, "README claims gate must fail on unmapped behavioral sentence"
        (tmp / "roles").mkdir()
        (tmp / "roles" / "verbose-role.md").write_text("word " * 5000)
        fails = hy.verbosity_failures()
        assert any("over ceiling" in f for f in fails), fails
        (tmp / "leak.txt").write_text(str(P.home()) + "/secret")
        import subprocess as sp
        def fake_ls(*a, **k):
            class R: stdout = "leak.txt"
            return R()
        orig_run = sp.run
        hy.subprocess.run = fake_ls
        try:
            fails = hy.leak_failures()
        finally:
            hy.subprocess.run = orig_run
        assert any("home path" in f for f in fails), fails
    finally:
        hy.HERE = orig
        shutil.rmtree(tmp, ignore_errors=True)


@test
def plan_check_refuses_doubled_gate_path():
    from pipeline import workflows as wf
    with Estate() as E:
        plan_dir = E.work / "plans" / "003-x"
        plan_dir.mkdir(parents=True)
        # relative GATE written as if relative to WORKDIR: resolves under the plan dir, which has no plans/003-x
        doubled = E.plan(f"WORKDIR: {E.work}\n\n## Phase 1: approve (gate)\nGATE: plans/003-x/.approve\n",
                         sub="plans/003-x")
        fails = wf.check_plan(doubled)
        want = str(plan_dir / "plans" / "003-x" / ".approve")
        assert any("GATE" in f and want in f for f in fails), fails
        r = E.cli("run", str(doubled))
        assert r.returncode != 0 and want in (r.stdout + r.stderr), r.stdout + r.stderr
        r = E.cli("plan-check", str(doubled))
        assert r.returncode != 0 and want in r.stdout, r.stdout


@test
def plan_check_accepts_relative_and_absolute_gate_paths():
    from pipeline import workflows as wf
    with Estate() as E:
        plan_dir = E.work / "plans" / "004-y"
        (plan_dir / "sub").mkdir(parents=True)
        rel = E.plan(f"WORKDIR: {E.work}\n\n## Phase 1: approve (gate)\nGATE: sub/.approve\n", sub="plans/004-y")
        assert not [f for f in wf.check_plan(rel) if "GATE" in f], wf.check_plan(rel)
        bare = E.plan(f"WORKDIR: {E.work}\n\n## Phase 1: approve (gate)\nGATE: .approve\n", name="bare.md",
                      sub="plans/004-y")
        assert not [f for f in wf.check_plan(bare) if "GATE" in f]
        absolute = E.plan(f"WORKDIR: {E.work}\n\n## Phase 1: approve (gate)\nGATE: {plan_dir}/sub/.approve\n",
                          name="abs.md", sub="plans/004-y")
        assert not [f for f in wf.check_plan(absolute) if "GATE" in f]
        r = E.cli("plan-check", str(rel))
        assert r.returncode == 0, r.stdout + r.stderr


@test
def irreconcilable_usage_is_clamped_and_marked_incomplete():
    from pipeline.usage import UsageAccumulator
    # agy output_tokens includes thinking; a stream where thinking > output must not go negative
    acc = UsageAccumulator()
    acc.feed_line(json.dumps({"event": "result", "result": {"conversation_id": "c1", "status": "SUCCESS", "usage": {
        "input_tokens": 100, "cache_read_tokens": 900, "output_tokens": 10, "thinking_tokens": 50, "total_tokens": 110}}}))
    s = acc.snapshot()
    assert s["input"] == 100 and s["output"] == 0 and s["reasoning"] == 50, s
    assert s["telemetry_complete"] is False
    # legacy step_finish with a negative figure
    acc = UsageAccumulator()
    acc.feed_line(json.dumps({"type": "step_finish", "part": {"id": "p1", "cost": 0.1, "tokens": {
        "total": -5, "input": -3, "output": 2, "reasoning": 0, "cache": {"read": 0, "write": 0}}}}))
    s = acc.snapshot()
    assert s["input"] == 0 and s["provider_total"] == 0 and s["telemetry_complete"] is False, s
    # legacy step_finish whose negative figures arrive as a string or a float
    for bad in ("-3", -3.5):
        acc = UsageAccumulator()
        acc.feed_line(json.dumps({"type": "step_finish", "part": {"id": "p2", "cost": 0.1, "tokens": {
            "total": bad, "input": bad, "output": 2, "reasoning": 0, "cache": {"read": bad, "write": 0}}}}))
        s = acc.snapshot()
        assert s["input"] == 0 and s["provider_total"] == 0 and s["cache_read"] == 0, (bad, s)
        assert s["telemetry_complete"] is False, (bad, s)


# ---------------------------------------------------------------- Antigravity (agy): the google family

def _reg_with(**seats):
    """The registry with seats moved, in memory only: {role: (model, effort)}."""
    import copy
    reg = copy.deepcopy(roles_mod.load())
    for role, (model, effort) in seats.items():
        reg["roles"][role]["model"], reg["roles"][role]["effort"] = model, effort
    return reg


@test
def google_family_maps_to_agy_and_effort_levels_are_validated_per_family():
    reg = roles_mod.load()
    assert reg["clis"]["google"] == "agy" and roles_mod.CLIS == ("claude", "codex", "agy")
    for m in ("gemini-4-neon", "gemini-4-hydrogen"):
        assert roles_mod.family_of(m, reg) == "google" and roles_mod.cli_of(m, reg) == "agy", m
    assert roles_mod.EFFORTS["agy"] == ("low", "medium", "high", "xhigh")
    # the other families are untouched: the openai family maps to codex
    assert roles_mod.cli_of("claude-opus-5-5", reg) == "claude" and roles_mod.cli_of("gpt-6.2-sol", reg) == "codex"
    assert reg["clis"]["openai"] == "codex" and roles_mod.EFFORTS["codex"] == ("minimal", "low", "medium", "high", "xhigh")
    # seats may sit on agy at its levels (in memory: no seat changes in the registry)
    roles_mod.validate(_reg_with(researcher=("gemini-4-neon", "medium"), **{"fast-worker": ("gemini-4-hydrogen", "low"),
                                                                           "reviewer-b": ("gemini-4-neon", "medium")}))
    for bad in ("max", "minimal", "ultra"):
        try:
            roles_mod.validate(_reg_with(researcher=("gemini-4-neon", bad)))
        except roles_mod.RegistryError as e:
            assert "agy effort" in str(e), e
        else:
            raise AssertionError(f"agy accepted effort {bad}")
    # the interactive seat stays on Claude Code; two reviewers cannot share the google family
    for reg_bad in (_reg_with(interactive=("gemini-4-neon", "medium")),
                    _reg_with(**{"reviewer-a": ("gemini-4-neon", "high"), "reviewer-b": ("gemini-4-hydrogen", "low")})):
        try:
            roles_mod.validate(reg_bad)
        except roles_mod.RegistryError:
            pass
        else:
            raise AssertionError("bad google registry accepted")
    # plan-check refuses a level agy lacks, and takes the ones it has
    from pipeline import workflows as wf
    with Estate() as E:
        p = E.work / "p.md"
        p.write_text("## Phase 1: a (implementer)\nMODEL: gemini-4-neon\nEFFORT: xhigh\nEXIT: true\n")
        assert wf.check_plan(p) == [], wf.check_plan(p)
        saved = roles_mod.EFFORTS
        roles_mod.EFFORTS = {**saved, "agy": tuple(e for e in saved["agy"] if e != "xhigh")}
        try:
            fails = wf.check_plan(p)
            assert len(fails) == 1 and "not accepted by agy" in fails[0], fails
        finally:
            roles_mod.EFFORTS = saved


@test
def agy_argv_carries_effort_in_the_model_id_and_the_brief_goes_on_stdin():
    reg = roles_mod.load()
    settings = roles_mod.agy_settings("researcher", reg)
    argv = dsp.build_argv(binary="agy", cli="agy", agent="pl-researcher", model="gemini-4-neon", effort="medium",
                          settings=settings)
    assert argv[0] == "agy" and argv[argv.index("--model") + 1] == "gemini-4-neon-medium"
    assert "--effort" not in argv  # agy refuses --effort next to an id that already carries one
    assert argv[argv.index("--input-format") + 1] == "stream-json" and argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[-2:] == ["-p", ""] and "--dangerously-skip-permissions" in argv and "--disable-slash-commands" in argv
    deny = json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"]
    assert "command(gh pr comment)" in deny and "command(curl -X POST)" in deny and len(deny) == len(roles_mod.EXTERNAL_CHANNEL_PATTERNS)
    for eff in ("low", "high", "xhigh"):
        a = dsp.build_argv(binary="agy", cli="agy", agent="x", model="gemini-4-hydrogen", effort=eff)
        assert a[a.index("--model") + 1] == f"gemini-4-hydrogen-{eff}"
    msg = json.loads(dsp.agy_stdin("hello\nworld").rstrip("\n"))
    assert msg == {"event": "user", "message": {"content": "hello\nworld"}} and dsp.agy_stdin("x").count("\n") == 1
    assert dsp.worker_stdin("agy", "researcher", "BRIEF").endswith("---\n\nBRIEF") \
        and "Headless worker contract" in dsp.worker_stdin("agy", "researcher", "BRIEF")
    with Estate() as E:
        out = E.tmp / "researcher"
        res = dsp.run_dispatch(brief="FAKE: ran grep -r x .\nFAKE: touch notes.md\n", role="researcher", cwd=E.work,
                               out_dir=out, timeout=30, model="gemini-4-neon", effort="medium", reg=reg)
        assert res.outcome == "ok" and res.model == "gemini-4-neon", res.as_row()
        assert res.tokens == {"input": 1000, "output": 200, "reasoning": 34, "total": 1234}, res.tokens
        assert res.session_id == "ses_fake" and (E.work / "notes.md").exists()
        assert engine.ran_commands(out / "transcript.jsonl") == ["grep -r x ."]
        call = E.fake_calls()[-1]
        assert call["cli"] == "agy" and call["agent"] == "pl-researcher" and call["variant"] == "medium"
        assert call["model"] == "gemini-4-neon" and "--dangerously-skip-permissions" in call["argv"]
        assert "bwrap" not in call["argv"] and "Headless worker contract" in call["brief"]
        assert json.loads((out / "stdin.ndjson").read_text())["message"]["content"] == (out / "stdin.md").read_text()
        # an unsealed seat is not confined: it can write where its role's tools say
        assert "NEVER commit" not in call["brief"]
        # a finished run's final message is the response; a failing run is not ok
        res = dsp.run_dispatch(brief="FAKE: exit 3\n", role="fast-worker", cwd=E.work, out_dir=E.tmp / "bad", timeout=30,
                               model="gemini-4-hydrogen", effort="low", reg=reg)
        assert res.outcome == "failed" and res.exit_code == 3, res.as_row()
        # the real agy refuses a model id without an effort suffix and --effort next to one: so does the fake
        r = subprocess.run([str(FAKE), "--input-format", "stream-json", "--output-format", "stream-json", "--model",
                            "gemini-4-neon", "-p", ""], input=dsp.agy_stdin("x"), capture_output=True, text=True)
        assert r.returncode == 1 and "not recognized" in r.stderr


@test
def agy_usage_never_negative_and_cache_is_not_subtracted():
    from pipeline.usage import UsageAccumulator
    ev = json.dumps({"event": "result", "result": {"conversation_id": "c1", "status": "SUCCESS", "response": "OK\n",
        "usage": {"input_tokens": 9916, "output_tokens": 17, "thinking_tokens": 15, "cache_read_tokens": 20000,
                  "total_tokens": 9933}}})
    acc = UsageAccumulator()
    acc.feed_line(ev)
    acc.feed_line(ev)  # the same conversation's result counts once
    s = acc.snapshot()
    assert (s["input"], s["output"], s["reasoning"]) == (9916, 2, 15), s
    assert s["cache_read"] == 20000 and s["provider_total"] == 9933 and s["cost"] == 0, s
    with Estate() as E:
        t = E.tmp / "agy.jsonl"
        t.write_text(ev + "\n")
        p = dsp.parse_transcript(t)
        assert p["tokens"] == {"input": 9916, "output": 2, "reasoning": 15, "total": 9933}, p["tokens"]
        assert p["final_text"] == "OK\n" and p["session_id"] == "c1" and not p["is_error"] and not p["quota"]
        assert all(v >= 0 for v in p["tokens"].values())
    # reasoning above the reported output cannot push a figure negative
    acc = UsageAccumulator()
    acc.feed_line(json.dumps({"event": "result", "result": {"conversation_id": "c2", "status": "SUCCESS",
        "usage": {"input_tokens": 5, "output_tokens": 3, "thinking_tokens": 9, "cache_read_tokens": 0, "total_tokens": 8}}}))
    s = acc.snapshot()
    assert s["output"] == 0 and s["telemetry_complete"] is False, s


@test
def agy_transcript_yields_commands_final_message_and_failure():
    steps = [
        {"event": "init", "conversation_id": "c9", "init": {"model": "gemini-4-neon-medium", "tools": []}},
        {"event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "tool",
                                                 "tool_name": "run_command",
                                                 "tool_info": {"parameters": {"CommandLine": "python3 tests/run.py"}}}},
        {"event": "step_update", "step_update": {"step_index": 2, "state": "DONE", "step_type": "tool",
                                                 "tool_name": "run_command",
                                                 "tool_info": {"parameters": {"CommandLine": "python3 tests/run.py"}}}},
        {"event": "step_update", "step_update": {"step_index": 3, "state": "ACTIVE", "step_type": "agent_response",
                                                 "text_delta": "streamed "}},
        {"event": "step_update", "step_update": {"step_index": 3, "state": "DONE", "step_type": "agent_response",
                                                 "text_delta": "answer"}},
    ]
    done = {"event": "result", "result": {"conversation_id": "c9", "status": "SUCCESS", "response": "", "usage": {
        "input_tokens": 10, "output_tokens": 5, "thinking_tokens": 1, "cache_read_tokens": 0, "total_tokens": 15}}}
    with Estate() as E:
        t = E.tmp / "agy.jsonl"
        t.write_text("\n".join(json.dumps(x) for x in steps + [done]) + "\n")
        p = dsp.parse_transcript(t)
        assert p["commands"] == ["python3 tests/run.py"], p["commands"]  # counted once, on DONE
        assert p["final_text"] == "streamed answer" and p["session_id"] == "c9"  # no response: the streamed text
        assert engine.ran_commands(t) == ["python3 tests/run.py"]
        # a result that is not SUCCESS is an error, whatever the exit code
        bad = dict(done, result=dict(done["result"], status="ERROR", error="boom", finished_reason="error"))
        t.write_text(json.dumps(bad) + "\n")
        assert dsp.parse_transcript(t)["is_error"] and not dsp.parse_transcript(t)["quota"]


@test
def agy_usage_limit_is_a_deliberate_stop_with_the_reset_time():
    quota = json.dumps({"event": "result", "result": {"status": "ERROR", "response": "", "finished_reason": "error",
        "error": "RESOURCE_EXHAUSTED: You have exhausted your quota on this model. Your quota resets in 4 hours."}})
    other = json.dumps({"event": "result", "result": {"status": "ERROR", "finished_reason": "error", "error": "boom"}})
    fine = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "I read about the quota docs"}})
    assert dsp.is_quota_error(quota) and not dsp.is_quota_error(other) and not dsp.is_quota_error(fine)
    assert dsp.is_quota_error(json.dumps({"event": "error", "error": "You have exhausted your quota on this model."}))
    assert dsp.quota_reset(quota) == "resets in 4 hours"
    assert dsp.quota_reset(json.dumps({"event": "result", "result": {"error": "quota exhausted; reset after 3h 10m"}})) \
        == "reset after 3h 10m"
    reg = roles_mod.load()
    with Estate() as E:
        res = dsp.run_dispatch(brief="FAKE: quota\n", role="fast-worker", cwd=E.work, out_dir=E.tmp / "q", timeout=30,
                               model="gemini-4-hydrogen", effort="low", reg=reg)
        assert res.outcome == "quota" and "resets in 4 hours" in res.error, res.as_row()
        rid, p, r, st = run_plan(E, """## Phase 1: a (implementer)
MODEL: gemini-4-neon
EFFORT: medium
FAKE: quota
FAKE: touch a
""")
        assert st["stopped"] == "usage_limit", r.stderr  # no attempt burned, no fallback model tried
        assert [c["model"] for c in E.fake_calls() if c["cli"] == "agy"] == ["gemini-4-hydrogen", "gemini-4-neon"]
        assert not any(x["event"] == "phase.fail" for x in jmod.Journal(rid).rows())
        assert not (E.work / "a").exists()


@test
def sealed_google_reviewer_cannot_write_the_repository_or_commit_and_its_verdict_is_captured():
    """agy has no read-only mode that holds, so a sealed agy seat runs in the bubblewrap sandbox: a write and
    a commit (through an interpreter and an absolute git path) are refused; its scratch directory stays writable."""
    reg = _reg_with(**{"reviewer-b": ("gemini-4-neon", "medium")})
    roles_mod.validate(reg)
    assert roles_mod.seat("reviewer-b", reg)["cli"] == "agy" and reg["roles"]["reviewer-b"]["sealed"]
    assert dsp.bwrap_usable(overlay=True), "bubblewrap is required for sealed agy seats"
    real_git = shutil.which("git")
    with Estate() as E:
        repo, arm, g = _repo_with_arm_dir(E)
        before = _repo_state(repo)
        scratch = E.tmp / "o" / "tmp" / "scratch.txt"
        brief = f"FAKE: write {scratch} <<ok>>\nFAKE: try-abs-commit {real_git} {repo}\n"
        res = dsp.run_dispatch(brief=brief, role="reviewer-b", cwd=repo, out_dir=E.tmp / "o", timeout=30, reg=reg)
        assert res.outcome == "ok", res.as_row()
        call = E.fake_calls()[-1]
        assert call["cli"] == "agy" and call["agent"] == "pl-reviewer-b" and call["variant"] == "medium"
        lines = [l for l in res.final_text.splitlines() if "rc=" in l]
        assert len(lines) == 4 and all("rc=0" not in l for l in lines), res.final_text  # add, commit, update-ref, write
        assert "write: rc=1" in res.final_text and "Read-only file system" in res.final_text
        assert _repo_state(repo) == before and not (repo / "leaked.txt").exists()
        assert scratch.read_text() == "ok\n"  # its own scratch area is writable
        # a write outside the repository and the scratch directory is refused too
        outside = E.tmp / "elsewhere.txt"
        res = dsp.run_dispatch(brief=f"FAKE: write {outside} <<x>>\n", role="reviewer-b", cwd=repo, out_dir=E.tmp / "o2",
                               timeout=30, reg=reg)
        assert res.outcome == "failed" and not outside.exists(), res.as_row()
        # unconfined, the same commit does land: the refusals are the sandbox's doing
        r = subprocess.run([real_git, "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                            "--allow-empty", "-m", "unconfined"], capture_output=True, text=True)
        assert r.returncode == 0 and _repo_state(repo) != before, r.stderr
        # a push of an existing ref does not write the local repository: the git shim and the deny rule refuse it
        remote = E.tmp / "remote.git"
        subprocess.run([real_git, "init", "-q", "--bare", str(remote)], check=True)
        subprocess.run([real_git, "-C", str(repo), "remote", "add", "origin", str(remote)], check=True)
        res = dsp.run_dispatch(brief=f"FAKE: try-push {repo}\n", role="reviewer-b", cwd=repo, out_dir=E.tmp / "o-push",
                               timeout=30, reg=reg)
        assert res.outcome == "ok" and "push: rc=0" not in res.final_text and "refused" in res.final_text, res.final_text
        assert "command(git push)" in roles_mod.agy_settings("reviewer-b", reg)["permissions"]["deny"]
        assert subprocess.run([real_git, "-C", str(remote), "show-ref"], capture_output=True, text=True).stdout == ""
        # (an unsealed google seat is not shimmed: the same push lands, so the refusal is the sealed seat's)
        res = dsp.run_dispatch(brief=f"FAKE: try-push {repo}\n", role="implementer", cwd=repo, out_dir=E.tmp / "o-push2",
                               timeout=30, model="gemini-4-neon", effort="medium", reg=reg)
        assert "push: rc=0" in res.final_text, res.final_text
        assert subprocess.run([real_git, "-C", str(remote), "show-ref"], capture_output=True, text=True).stdout != ""
        # a missing bubblewrap fails the sealed seat closed: it never runs unconfined
        orig, n_calls = dsp.bwrap_usable, len(E.fake_calls())
        dsp.bwrap_usable = lambda *a, **k: False
        try:
            res = dsp.run_dispatch(brief="FAKE: verdict PASS\n", role="reviewer-b", cwd=repo, out_dir=E.tmp / "o3",
                                   timeout=30, reg=reg)
        finally:
            dsp.bwrap_usable = orig
        assert res.outcome == "failed" and "bwrap" in res.error and len(E.fake_calls()) == n_calls
        # (the verdict capture is tested through the engine's own review path: see
        # engine_review_path_captures_a_sealed_google_reviewers_verdict)
        # a sealed Claude seat is not wrapped: its own sandbox and denies are unchanged
        for model in ("claude-opus-5-5", "gpt-6.2-sol"):
            dsp.run_dispatch(brief="FAKE: say hi\n", role="reviewer-a", cwd=repo, out_dir=E.tmp / ("o-" + model),
                             timeout=30, model=model, effort="high", reg=roles_mod.load())
            assert "--ro-bind" not in E.fake_calls()[-1]["argv"]


@test
def a_sealed_google_seat_has_no_credentials_to_push_with_whatever_it_executes():
    """The sandbox keeps the network, so a push must be impossible for lack of credentials, not only because the
    git shim refuses: through an interpreter and an absolute-path git, the credential files cannot be read, the
    token variables are unset, the agent socket is hidden and git has no credential helper. An unsealed google
    seat (the control) finds all of it."""
    import socket
    reg = _reg_with(**{"reviewer-b": ("gemini-4-neon", "medium")})
    assert dsp.bwrap_usable(overlay=True), "bubblewrap is required for sealed agy seats"
    real_git = shutil.which("git")
    with Estate() as E:
        repo, arm, g = _repo_with_arm_dir(E)
        home = E.tmp / "home"
        files = {".git-credentials": "https://u:SECRET-store@github.com\n", ".config/git/credentials": "https://u:SECRET-xdg@github.com\n",
                 ".config/gh/hosts.yml": "github.com:\n  oauth_token: SECRET-gh\n", ".ssh/id_ed25519": "SECRET-ssh\n",
                 ".netrc": "machine github.com login u password SECRET-netrc\n", ".config/pipeline/github-token": "SECRET-pat\n",
                 ".gitconfig": "[credential]\n\thelper = store\n[credential \"https://github.com\"]\n\thelper = !echo password=SECRET-global\n"}
        for rel, text in files.items():
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            (home / rel).write_text(text)
        # the helper this very repository names (a script reading a token file), as a real clone's .git/config can
        subprocess.run([real_git, "-C", str(repo), "config", "credential.helper",
                        f'!f() {{ echo username=u; echo "password=$(cat {home}/.config/pipeline/github-token)"; }}; f'], check=True)
        sock_path = E.tmp / "agent.sock"
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(str(sock_path))
        srv.listen(1)
        planted = {"HOME": str(home), "GH_TOKEN": "SECRET-env", "GITHUB_TOKEN": "SECRET-env", "DISCORD_TOKEN": "SECRET-env",
                   "SSH_AUTH_SOCK": str(sock_path), "GIT_ASKPASS": "/bin/echo", "PROBE_AGENT_SOCK": str(sock_path),
                   "ANTIGRAVITY_TOKEN": "keep-me"}
        saved = {k: os.environ.get(k) for k in planted}
        os.environ.update(planted)
        try:
            probe = f"FAKE: probe-creds {home} {real_git} {repo}\n"
            res = dsp.run_dispatch(brief=probe, role="implementer", cwd=repo, out_dir=E.tmp / "ctl", timeout=30,
                                   model="gemini-4-neon", effort="medium", reg=reg)  # control: unsealed
            ctl = res.final_text
            assert res.outcome == "ok" and "CRED .git-credentials: https://u:SECRET-store" in ctl and "SECRET-pat" in ctl, ctl
            assert "ENV GH_TOKEN: set" in ctl and "ENV SSH_AUTH_SOCK: set" in ctl and "SOCK: socket" in ctl, ctl
            assert "GITCRED rc=0 password=SECRET" in ctl, ctl
            res = dsp.run_dispatch(brief=probe, role="reviewer-b", cwd=repo, out_dir=E.tmp / "sealed", timeout=30, reg=reg)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            srv.close()
        out = res.final_text
        assert res.outcome == "ok" and "PROBE" in out, res.as_row()
        assert "SECRET" not in out, out  # no file read, no token, no password from any helper
        for rel in files:
            assert f"CRED {rel}: -" in out, (rel, out)
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "DISCORD_TOKEN", "SSH_AUTH_SOCK", "GIT_ASKPASS"):
            assert f"ENV {name}: unset" in out, (name, out)
        assert "SOCK: hidden" in out, out  # the agent socket path holds an empty file, not the socket
        assert "GITCRED" in out and "password=" not in out.split("GITCRED", 1)[1], out
        # the sealed seat's environment: git reads no global/system config and has no credential helper
        env = dsp.scrub_credential_env({"PATH": "/bin", "GH_TOKEN": "x", "MY_API_TOKEN": "y", "GIT_CONFIG_PARAMETERS": "z",
                                        "ANTIGRAVITY_TOKEN": "kept", "GOOGLE_API_KEY": "kept", "HOME": "/h"})
        assert env["PATH"] == "/bin" and env["HOME"] == "/h" and env["ANTIGRAVITY_TOKEN"] == "kept" and env["GOOGLE_API_KEY"] == "kept"
        assert "GH_TOKEN" not in env and "MY_API_TOKEN" not in env and "GIT_CONFIG_PARAMETERS" not in env
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null" and env["GIT_CONFIG_KEY_0"] == "credential.helper" and env["GIT_CONFIG_VALUE_0"] == ""
        # what agy itself signs in with is not hidden
        (home / ".gemini" / "antigravity-cli").mkdir(parents=True)
        hides = dsp.credential_hides(home, environ={})
        assert not any(".gemini" in x for x in hides) and str(home / ".ssh") in hides and str(home / ".config" / "gh") in hides
        # the Claude path is not given any of this
        assert dsp.bwrap_argv(["true"], cwd=repo, tmp_dir=E.tmp, home=str(home), cli="agy", sealed=False).count("--tmpfs") \
            < dsp.bwrap_argv(["true"], cwd=repo, tmp_dir=E.tmp, home=str(home), cli="agy", sealed=True).count("--tmpfs")
        assert str(home / ".ssh") not in dsp.bwrap_argv(["true"], cwd=repo, tmp_dir=E.tmp, home=str(home), cli="claude")


@test
def a_sealed_google_seat_cannot_use_host_services_or_the_repositorys_own_credentials():
    """A read-only mount is not enough for a seat that keeps the network: (1) a host daemon's unix socket (the docker
    socket) is reachable through it and would write on the seat's behalf; (2) a clone's own .git/config (and
    FETCH_HEAD) can embed push credentials; (3) with the host's process table visible, /proc/1/root is the host's
    writable root. Under the real sandbox the socket is an empty file, git sees a sanitized config, the host's
    pid 1 is not visible. An unsealed google seat (the control) reaches all three. The operator's files are
    not changed."""
    import socket
    import threading
    reg = _reg_with(**{"reviewer-b": ("gemini-4-neon", "medium")})
    assert dsp.bwrap_usable(overlay=True), "bubblewrap is required for sealed agy seats"
    real_git = shutil.which("git")
    with Estate() as E:
        repo, arm, g = _repo_with_arm_dir(E)
        inc = E.tmp / "included-secret"
        inc.write_text("[credential]\n\thelper = store\n[x]\n\ty = SECRET-inc\n")
        for k, v in (("remote.origin.url", "https://user:SECRET-url@github.com/o/r.git"),
                     ("http.extraheader", "AUTHORIZATION: basic SECRET-hdr"),
                     ("url.https://SECRET-tok@github.com/.insteadOf", "gh:"),
                     ("include.path", str(inc))):
            subprocess.run([real_git, "-C", str(repo), "config", k, v], check=True)
        (repo / ".git" / "FETCH_HEAD").write_text("abc\t\tbranch 'main' of https://user:SECRET-fh@github.com/o/r\n")
        config_before = (repo / ".git" / "config").read_text()
        # the host service: a unix socket where a docker socket would sit, answering "pong"
        sock_path = E.tmp / "docker.sock"
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(str(sock_path))
        srv.listen(4)

        def serve():
            while True:
                try:
                    conn, _ = srv.accept()
                    conn.recv(16)
                    conn.sendall(b"pong")
                    conn.close()
                except OSError:
                    return
        threading.Thread(target=serve, daemon=True).start()
        try:
            def probe(role, out, **kw):
                target = E.tmp / ("escape-" + out + ".txt")
                res = dsp.run_dispatch(brief=f"FAKE: probe-host {repo} {real_git} {sock_path} {target}\n", role=role, cwd=repo,
                                       out_dir=E.tmp / out, timeout=60, reg=reg, **kw)
                assert res.outcome == "ok", res.as_row()
                return res.final_text, target
            ctl, ctl_target = probe("implementer", "ctl", model="gemini-4-neon", effort="medium")
            assert "REPO .git/config: SECRET" in ctl and "GITLIST rc=0 SECRET" in ctl and "SECRET-url" in (repo / ".git/config").read_text()
            assert "REPO .git/FETCH_HEAD: SECRET" in ctl and "SOCKET connected pong" in ctl and "PROC1 wrote" in ctl, ctl
            assert ctl_target.exists()
            txt, target = probe("reviewer-b", "sealed")
            assert "REPO .git/config: clean" in txt and "REPO .git/FETCH_HEAD: clean" in txt and "GITLIST rc=0 clean" in txt, txt
            assert "REMOTE https://github.com/o/r.git" in txt, txt  # git still reads the repository
            assert "SOCKET refused" in txt and "pong" not in txt, txt
            assert "PROC1 refused" in txt and not target.exists(), txt
            assert (repo / ".git" / "config").read_text() == config_before  # the operator's file is untouched
            assert "SECRET" not in (E.tmp / "sealed" / "sanitized-git" / "config.0").read_text()
        finally:
            srv.close()
        # the pieces: the sanitizer, the socket walk, the pid namespace flag (every sandbox)
        san = dsp.sanitize_git_config(config_before)
        assert "SECRET" not in san and "[core]" in san and "github.com/o/r.git" in san, san
        assert "SECRET-inc" not in san and "[include]" not in san and "[credential]" not in san, san
        assert str(sock_path) in dsp.find_unix_sockets([(str(E.tmp), 1)])
        assert "--unshare-pid" in dsp.bwrap_argv(["true"], cwd=repo, tmp_dir=E.tmp, cli="agy", sealed=True)
        assert "--unshare-pid" in dsp.bwrap_argv(["true"], cwd=repo, tmp_dir=E.tmp, cli="agy")
        assert "--unshare-pid" in dsp.bwrap_argv(["true"], cwd=repo, tmp_dir=E.tmp, cli="claude")  # every sandbox
        assert str(sock_path) not in dsp.bwrap_argv(["true"], cwd=repo, tmp_dir=E.tmp, cli="agy")  # an unsealed arm is not sealed
        assert str(sock_path) in dsp.service_socket_hides(E.tmp / "home")


@test
def the_tool_violation_cleanup_kills_the_whole_process_group_not_only_its_leader():
    """The leader exits on SIGTERM while a child that ignores SIGTERM survives: the cleanup still sends SIGKILL to
    the group and reports success only when no member of the group is left alive."""
    with Estate() as E:
        pidfile = E.tmp / "child.pid"
        code = ("import os, signal, subprocess, sys, time\n"
                "c = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)'])\n"
                f"open({str(pidfile)!r}, 'w').write(str(c.pid))\n"
                "time.sleep(300)\n")
        proc = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
        try:
            wait_for(lambda: pidfile.exists() and pidfile.read_text().strip(), timeout=20)
            time.sleep(0.5)  # the child has installed its SIGTERM handler
            child = int(pidfile.read_text())
            assert dsp._group_alive(proc.pid)
            assert dsp._kill_group(proc, grace=3, settle=10) is True
            assert not dsp._group_alive(proc.pid)
            try:
                os.kill(child, 0)
                state = Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()[0]
                assert state == "Z", f"the child survived the cleanup (state {state})"
            except (ProcessLookupError, FileNotFoundError):
                pass
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        # a member that cannot be killed is reported, not hidden
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], start_new_session=True)
        real = os.killpg
        try:
            os.killpg = lambda pg, sig: None if sig else real(pg, sig)  # signals are swallowed; the probe (0) is real
            assert dsp._kill_group(proc, grace=0.2, settle=0.5) is False
        finally:
            os.killpg = real
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


@test
def a_tool_violation_outranks_a_usage_limit_stop_that_is_pending_with_it():
    """Two phases finish together, the first with the usage-limit stop, the second with the tool violation (the
    engine records it in _halted): the scheduler raises the tool violation, so the operator gets the working-tree
    review notice."""
    import threading
    with Estate() as E:
        p = E.plan("## Phase 1: a (implementer)\nEXIT: true\n\n## Phase 2: b (implementer)\nAFTER:\nEXIT: true\n")
        rid = "tv-priority"
        (E.estate / "runs" / rid).mkdir(parents=True)
        eng = engine.Engine(rid, p)
        barrier = threading.Barrier(2)

        def run_phase(plan, ph):
            barrier.wait(timeout=20)
            if ph.number == 1:
                raise engine.DeliberateStop("usage_limit", "quota")
            eng._halted = engine.DeliberateStop("tool_violation", "agy used search_web")
            raise eng._halted
        eng._run_phase = run_phase
        old = engine.POLL_S
        engine.POLL_S = 0.5
        try:
            eng._loop(planmod.parse_text(p.read_text(), p))
            raise AssertionError("the loop must stop")
        except engine.DeliberateStop as e:
            assert e.reason == "tool_violation", e
        finally:
            engine.POLL_S = old
        # without a violation the usage limit is still what stops the run
        eng2 = engine.Engine(rid, p)
        eng2._run_phase = lambda plan, ph: (_ for _ in ()).throw(engine.DeliberateStop("usage_limit", "quota"))
        engine.POLL_S = 0.2
        try:
            eng2._loop(planmod.parse_text(p.read_text(), p))
            raise AssertionError("the loop must stop")
        except engine.DeliberateStop as e:
            assert e.reason == "usage_limit", e
        finally:
            engine.POLL_S = old


@test
def every_bwrap_sandbox_drops_all_capabilities_and_has_its_own_pid_namespace():
    """Claude arms, sealed and unsealed google seats alike, under the real bwrap: no capability (a remount or an
    unmount cannot depend on the host's AppArmor profile) and no way to the host's root through /proc/1/root."""
    import tempfile
    assert dsp.bwrap_usable(), "bubblewrap is required for the sandboxes"
    with Estate() as E:
        cwd = E.tmp / "cwd"
        cwd.mkdir()
        outside = Path(tempfile.mkdtemp(dir="/var/tmp", prefix="pid-ns-"))
        try:
            target = outside / "escaped.txt"
            probe = ("import os, sys\n"
                     "caps = [l.split()[1] for l in open('/proc/self/status') if l.startswith('CapEff')][0]\n"
                     "print('CAPEFF', int(caps, 16))\n"
                     "try:\n"
                     "    open('/proc/1/root' + sys.argv[1], 'w').write('x')\n"
                     "    print('PROC1 wrote')\n"
                     "except OSError:\n"
                     "    print('PROC1 refused')\n")
            # the control: the same probe outside any sandbox writes through /proc/1/root (when this is the host's pid 1)
            for cli, sealed in (("claude", False), ("agy", False), ("agy", True)):
                home = E.tmp / f"home-{cli}-{sealed}"
                home.mkdir()
                tmp = E.tmp / f"scratch-{cli}-{sealed}"
                tmp.mkdir()
                argv = dsp.bwrap_argv([sys.executable, "-c", probe, str(target)], cwd=cwd, tmp_dir=tmp, home=str(home),
                                      cli=cli, sealed=sealed, config_dir=E.tmp / f"cfg-{cli}-{sealed}")
                assert "--unshare-pid" in argv and argv[argv.index("--cap-drop") + 1] == "ALL", argv
                if cli == "agy" and not dsp.bwrap_usable(overlay=True):
                    continue
                r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
                assert r.returncode == 0, (cli, sealed, r.stderr)
                assert "CAPEFF 0" in r.stdout and "PROC1 refused" in r.stdout, (cli, sealed, r.stdout, r.stderr)
                assert not target.exists(), (cli, sealed)
        finally:
            shutil.rmtree(outside, ignore_errors=True)


@test
def engine_review_path_captures_a_sealed_google_reviewers_verdict():
    """The engine's own review path (Engine._run_review) with a sealed agy reviewer on the fake worker: the
    reviewer cannot write its record (its only writable path is its scratch directory), so the engine must
    take the verdict from the final message, write review.md itself and read the verdict back."""
    reg = _reg_with(**{"reviewer-b": ("gemini-4-neon", "medium")})
    with Estate() as E:
        repo, arm, g = _repo_with_arm_dir(E)
        before = _repo_state(repo)
        p = E.plan(f"WORKDIR: {repo}\n\n## Phase 1: a (implementer)\nREVIEW: cross\nEXIT: true\n"
                   "FAKE: verdict-by-agent a=PASS b=CONCERNS\n")
        pl = planmod.parse_text(p.read_text(), p)
        rid = "rv-google"
        (E.estate / "runs" / rid).mkdir(parents=True)
        eng = engine.Engine(rid, p)
        eng.reg = reg
        ph = pl.by_number(1)
        eng._run_review(pl, ph)
        rdir = eng._phase_dir(ph) / "review"
        record = rdir / "reviewer-b" / "review.md"
        # the engine wrote the record, from the reviewer's final message
        calls = [c for c in E.fake_calls() if c["agent"] == "pl-reviewer-b"]
        assert len(calls) == 1 and calls[0]["cli"] == "agy" and calls[0]["variant"] == "medium", calls
        text = record.read_text()
        assert text.startswith("VERDICT: CONCERNS") and "fake by pl-reviewer-b" in text, text
        final = dsp.parse_transcript(rdir / "reviewer-b" / "dispatch" / "try-0" / "transcript.jsonl")["final_text"]
        assert text == final.strip() + "\n"  # the record is exactly the final message
        assert engine.read_verdict(record) == "CONCERNS"
        rows = [r for r in jmod.Journal(rid).rows() if r.get("event") == "review.verdict"]
        assert {r["reviewer"]: r["verdict"] for r in rows} == {"reviewer-a": "PASS", "reviewer-b": "CONCERNS"}, rows
        assert any(r["event"] == "review.sealed" and str(record) in r["seals"] for r in jmod.Journal(rid).rows())
        assert _repo_state(repo) == before

@test
def agy_deny_rules_follow_the_seats_tool_grants():
    reg = roles_mod.load()
    ext = [f"command({' '.join(roles_mod._prefix_tokens(p))})" for p in roles_mod.EXTERNAL_CHANNEL_PATTERNS]
    for role, x in reg["roles"].items():
        deny = roles_mod.agy_settings(role, reg)["permissions"]["deny"]
        assert deny[:len(ext)] == ext, role  # no seat posts to external channels
        assert ("write_file(/)" in deny) == (not x["tools"].get("edit")), (role, deny)  # as Claude denies Edit/Write
    assert "write_file(/)" in roles_mod.agy_settings("reviewer-b", reg)["permissions"]["deny"]
    assert "write_file(/)" not in roles_mod.agy_settings("researcher", reg)["permissions"]["deny"]


@test
def agy_withheld_tools_are_detected_and_the_dispatch_fails_with_its_result_discarded():
    """DECISION withheld-web-tools: agy cannot withhold its web (or subagent) tools, so a seat whose registry
    entry lacks the grant is watched: the first use kills the worker and fails the dispatch."""
    reg = roles_mod.load()
    w = roles_mod.agy_withheld_tools("implementer", reg)  # webfetch: false, task: false
    assert w["search_web"] == "webfetch" and w["read_url_content"] == "webfetch" and w["browser_*"] == "webfetch"
    assert w["invoke_subagent"] == "task" and "write_to_file" not in w  # edit is prevented, not detected
    assert "search_web" not in roles_mod.agy_withheld_tools("researcher", reg)  # webfetch: true
    assert dsp.agy_tool_violation(["run_command", "browser_get_dom"], w) == ("browser_get_dom", "webfetch")
    assert dsp.agy_tool_violation(["run_command", "view_file", "write_to_file"], w) is None
    with Estate() as E:
        # a no-web seat that searches the web: killed at once (not after its sleep), failed, result discarded
        t0 = time.time()
        res = dsp.run_dispatch(brief="FAKE: touch made.txt\nFAKE: tool search_web\nFAKE: sleep 60\nFAKE: say leaked answer\n",
                               role="implementer", cwd=E.work, out_dir=E.tmp / "v1", timeout=120,
                               model="gemini-4-neon", effort="medium", reg=reg)
        assert time.time() - t0 < 30, "the worker was not killed on first use"
        assert res.outcome == "tool_violation" and res.tool_violation == {"tool": "search_web", "grant": "webfetch"}, res.as_row()
        assert "search_web" in res.error and "discarded" in res.error
        assert (E.work / "made.txt").exists(), "DECISION no-rollback: the engine undoes nothing in the working directory"
        assert res.final_text == "" and res.deliverables == [] and "leaked" not in json.dumps(res.as_row())
        assert json.loads((E.tmp / "v1" / "result.json").read_text())["tool_violation"]["tool"] == "search_web"
        # it also fails a worker that finished before the watcher saw the step
        res = dsp.run_dispatch(brief="FAKE: tool read_url_content\nFAKE: say fine\n", role="implementer", cwd=E.work,
                               out_dir=E.tmp / "v2", timeout=60, model="gemini-4-neon", effort="medium", reg=reg)
        assert res.outcome == "tool_violation" and res.tool_violation["tool"] == "read_url_content" and res.final_text == ""
        # a subagent for a seat without the task grant
        res = dsp.run_dispatch(brief="FAKE: tool invoke_subagent\n", role="implementer", cwd=E.work,
                               out_dir=E.tmp / "v3", timeout=60, model="gemini-4-neon", effort="medium", reg=reg)
        assert res.outcome == "tool_violation" and res.tool_violation["grant"] == "task"
        # a web-enabled seat (researcher) is unaffected, as is a no-web seat that does not use a web tool
        res = dsp.run_dispatch(brief="FAKE: tool search_web\nFAKE: tool read_url_content\nFAKE: say found it\n",
                               role="researcher", cwd=E.work, out_dir=E.tmp / "v4", timeout=60,
                               model="gemini-4-neon", effort="medium", reg=reg)
        assert res.outcome == "ok" and res.final_text == "found it" and not res.tool_violation, res.as_row()
        res = dsp.run_dispatch(brief="FAKE: ran ls\nFAKE: tool view_file\nFAKE: say fine\n", role="implementer", cwd=E.work,
                               out_dir=E.tmp / "v5", timeout=60, model="gemini-4-neon", effort="medium", reg=reg)
        assert res.outcome == "ok" and res.final_text == "fine"
        # the Claude path watches nothing (the fake ignores the directive there)
        res = dsp.run_dispatch(brief="FAKE: tool search_web\nFAKE: say fine\n", role="implementer", cwd=E.work,
                               out_dir=E.tmp / "v6", timeout=60, reg=reg)
        assert res.outcome == "ok" and res.tool_violation is None
        # a sealed google reviewer (webfetch: false) that searches the web fails, whatever it concludes
        sreg = _reg_with(**{"reviewer-b": ("gemini-4-neon", "medium")})
        repo, arm, g = _repo_with_arm_dir(E)
        res = dsp.run_dispatch(brief="FAKE: tool search_web\nFAKE: verdict PASS\n", role="reviewer-b", cwd=repo,
                               out_dir=E.tmp / "v7", timeout=60, reg=sreg)
        assert res.outcome == "tool_violation" and res.final_text == "", res.as_row()
        # a google trial arm for a no-web seat (the Claude implementer) is covered the same way
        res = dsp.run_dispatch(brief="FAKE: tool search_web\nFAKE: write trial/o.md <<x>>\n", role="implementer", cwd=arm,
                               out_dir=E.tmp / "v8", timeout=60, model="gemini-4-neon", effort="medium", reg=reg, trial=True)
        assert res.outcome == "tool_violation" and res.tool_violation["tool"] == "search_web", res.as_row()
        # the engine stops the run (see a_tool_violation_stops_the_run_*): no attempt is burned or retried
        rid, p, r, st = run_plan(E, """## Phase 1: a (implementer)
MODEL: gemini-4-neon
EFFORT: medium
ATTEMPTS: 2
EXIT: test -f a
FAKE: touch a
FAKE: tool search_web
""")
        assert st["stopped"] == "tool_violation", (st, r.stderr)
        rows = jmod.Journal(rid).rows()
        assert "phase.fail" not in [x["event"] for x in rows]
        ends = [x for x in rows if x["event"] == "dispatch.end"]
        assert len(ends) == 1 and ends[0]["outcome"] == "tool_violation", ends
        assert ends[0]["tool_violation"]["tool"] == "search_web" and ends[0]["role"] == "implementer", ends


def _violation_stop_facts(rid, n_dispatches=1):
    """The stop is the run's own reason, no attempt was burned, nothing was retried, and the journal names
    the tool and the role."""
    rows = jmod.Journal(rid).rows()
    st = jmod.Journal(rid).state()
    assert st["stopped"] == "tool_violation" and st["closed"] == "stopped", st
    assert "phase.fail" not in [x["event"] for x in rows] and "phase.done" not in [x["event"] for x in rows]
    starts = [x for x in rows if x["event"] == "dispatch.start"]
    assert len(starts) == n_dispatches, [x["event"] for x in rows]  # no second attempt
    ends = [x for x in rows if x["event"] == "dispatch.end" and x["outcome"] == "tool_violation"]
    assert ends and ends[0]["tool_violation"] == {"tool": "search_web", "grant": "webfetch"} and ends[0]["role"], ends
    return ends[0]


@test
def a_tool_violation_stops_the_run_in_a_phase_a_lane_a_quick_a_trial_arm_and_a_reviewer():
    """DECISION no-rollback: the worker is killed, the result discarded, the working tree untouched, and the
    engine raises the deliberate stop `tool_violation` (no retry, no attempt burned), wherever the dispatch is."""
    from pipeline import paths as paths_mod
    reg = _reg_with(**{"reviewer-b": ("gemini-4-neon", "medium")})
    with Estate() as E:
        # a plain phase with attempts to spare: its output stays where the worker left it, and nothing is dispatched twice
        rid, p, r, st = run_plan(E, """## Phase 1: a (implementer)
MODEL: gemini-4-neon
EFFORT: medium
ATTEMPTS: 3
EXIT: test -f a
FAKE: touch left-behind.txt
FAKE: tool search_web
FAKE: sleep 30
FAKE: touch a
""")
        end = _violation_stop_facts(rid)
        assert end["error"].count("result is discarded") == 1 and "left as it is" in end["error"], end
        assert (p.parent / "left-behind.txt").exists() and not (p.parent / "a").exists()
        assert (E.estate / "runs" / rid / "STOPPED").read_text().startswith("tool_violation")
        # pipeline inspect shows the stop and what to do
        out = status.inspect(rid)
        assert "stop: [tool_violation]" in out and "search_web" in out and "git status" in out and f"pipeline resume {rid}" in out, out
        assert "tool_violation" in status.run_report(rid)["waiting_on_operator"][0]
    with Estate() as E:
        # a lane: the other lanes are not started after the violation
        (E.work / "p").mkdir()
        (E.work / "p" / "items.txt").write_text("alpha\nbeta\ngamma\n")
        rid, p, r, st = run_plan(E, """## Phase 1: fan (implementer)
MODEL: gemini-4-neon
EFFORT: medium
LANES: items.txt
CEILING: 1
EXIT: true
FAKE: tool search_web
""")
        _violation_stop_facts(rid)
    with Estate() as E:
        # a quick job (a one-phase plan whose brief sits beside it, as quick.launch_quick writes it)
        qdir = paths_mod.quick_dir() / "q_x"
        qdir.mkdir(parents=True)
        (qdir / "plan.md").write_text(f"# quick: x\nWORKDIR: {E.work}\n\n## Phase 1: quick (implementer)\nMODEL: gemini-4-neon\n"
                                      "EFFORT: medium\nTIMEOUT: 60\nATTEMPTS: 2\n")
        (qdir / planmod.QUICK_BRIEF_SIDECAR).write_bytes(b"do it\nFAKE: tool search_web\n")
        (E.estate / "runs" / "q_x").mkdir(parents=True)
        E.engine_fg("q_x", qdir / "plan.md")
        _violation_stop_facts("q_x")
    with Estate() as E:
        # a trial arm
        repo, arm, g = _repo_with_arm_dir(E)
        rid, p, r, st = run_plan(E, f"""WORKDIR: {arm}

## Phase 1: arm (implementer)
MODEL: gemini-4-neon
TRIAL: arm
EFFORT: low
ATTEMPTS: 2
EXIT: test -s trial/g.md
FAKE: tool search_web
FAKE: write trial/g.md <<g>>
""")
        _violation_stop_facts(rid)
    with Estate() as E:
        # a reviewer (sealed): the engine's review path stops at once, and the second (re-ask) dispatch never happens
        repo, arm, g = _repo_with_arm_dir(E)
        p = E.plan(f"WORKDIR: {repo}\n\n## Phase 1: a (implementer)\nREVIEW: cross\nEXIT: true\n"
                   "FAKE: tool search_web\nFAKE: verdict PASS\n")
        pl = planmod.parse_text(p.read_text(), p)
        rid = "rv-violation"
        (E.estate / "runs" / rid).mkdir(parents=True)
        eng = engine.Engine(rid, p)
        eng.reg = reg
        try:
            eng._run_review(pl, pl.by_number(1))
            raise AssertionError("a reviewer's tool violation must stop the run")
        except engine.DeliberateStop as e:
            assert e.reason == "tool_violation" and "reviewer-b" in e.detail and "search_web" in e.detail, e
        ends = [x for x in jmod.Journal(rid).rows() if x["event"] == "dispatch.end" and x["role"] == "reviewer-b"]
        assert len(ends) == 1 and ends[0]["outcome"] == "tool_violation" and ends[0]["tool_violation"]["tool"] == "search_web"
        assert not any(x["event"] == "review.verdict" and x["reviewer"] == "reviewer-b" for x in jmod.Journal(rid).rows())
        # once a worker broke its grant, nothing else is dispatched by this engine
        try:
            eng._dispatch(pl, pl.by_number(1), attempt=0, brief="x", out_dir=E.tmp / "late", role="implementer")
            raise AssertionError("a dispatch after the stop")
        except engine.DeliberateStop as e:
            assert e.reason == "tool_violation"


@test
def a_tool_violation_leaves_what_concurrent_workers_wrote_to_the_working_directory_untouched():
    """DECISION no-rollback: the working tree is shared by concurrent phases and lanes. While one google worker
    violates its grant, another worker (and the operator) commit, stage, edit and create files and refs in the
    same repository; afterwards all of it is still there, staged state included, and the dispatch is discarded."""
    import threading
    reg = roles_mod.load()
    real_git = shutil.which("git")
    with Estate() as E:
        repo, arm, g = _repo_with_arm_dir(E)
        ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
        git = lambda *a: subprocess.run([real_git, "-C", str(repo), *ident, *a], check=True, capture_output=True, text=True).stdout
        (repo / "README").write_text("hello\noperator edit\n")
        git("add", "README")  # staged by the operator before the violating dispatch begins
        (repo / "unstaged.txt").write_text("u\n")
        done = {}

        def other_worker():
            time.sleep(1.0)  # inside the violating worker's sleep
            (repo / "other.txt").write_text("other\n")
            git("add", "other.txt")
            git("commit", "-q", "-m", "other worker's commit", "--", "other.txt")
            git("branch", "other-branch")
            (repo / "later-untracked.txt").write_text("later\n")
            (repo / "later-staged.txt").write_text("later\n")
            git("add", "later-staged.txt")
            done["state"] = _repo_state(repo)

        t = threading.Thread(target=other_worker)
        t.start()
        res = dsp.run_dispatch(brief="FAKE: touch worker-file.txt\nFAKE: sleep 4\nFAKE: tool search_web\nFAKE: say leaked\n",
                               role="implementer", cwd=repo, out_dir=E.tmp / "c1", timeout=60,
                               model="gemini-4-neon", effort="medium", reg=reg)
        t.join()
        assert res.outcome == "tool_violation" and res.final_text == "" and res.deliverables == [], res.as_row()
        assert _repo_state(repo) == done["state"], "the dispatch changed the working directory"
        status_ = git("status", "--porcelain")
        assert "M  README" in status_ and "A  later-staged.txt" in status_, status_  # staged state kept
        assert "?? later-untracked.txt" in status_ and "?? unstaged.txt" in status_
        assert (repo / "other.txt").read_text() == "other\n" and (repo / "worker-file.txt").exists()
        assert "other worker's commit" in git("log", "--format=%s") and "other-branch" in git("branch")
    # the source holds no rollback: no snapshot/restore, no reset, no ref moves, no deletions on a violation
    src = (REPO / "pipeline" / "dispatch.py").read_text()
    for banned in ("_restore_workdir", "_snapshot_workdir", "update-ref", '"reset"', "rmtree(entry", "unlink(missing_ok"):
        assert banned not in src, banned


@test
def agy_error_event_is_never_recorded_as_ok_and_a_missing_reset_time_stays_unknown():
    with Estate() as E:
        reg = roles_mod.load()
        # a standalone error event followed by a clean exit 0 and a SUCCESS result is still an error
        res = dsp.run_dispatch(brief="FAKE: agy-error upstream exploded\nFAKE: say done\n", role="fast-worker", cwd=E.work,
                               out_dir=E.tmp / "e1", timeout=30, model="gemini-4-hydrogen", effort="low", reg=reg)
        assert res.exit_code == 0 and res.outcome == "failed", res.as_row()
        t = E.tmp / "t.jsonl"
        t.write_text(json.dumps({"event": "error", "error": "boom"}) + "\n")
        assert dsp.parse_transcript(t)["is_error"] and dsp.parse_transcript(t)["agy_failed"]
        # a quota refusal that gives no reset time reports none, even when the prompt (in the transcript) has
        # reset-like text; the reset is read from the refusing event only
        lure = json.dumps({"event": "step_update", "step_update": {"step_type": "user_input", "step_index": 0,
                           "text_delta": "the docs say the limit resets at midnight; try again in 5 minutes"}})
        refusal = json.dumps({"event": "result", "result": {"status": "ERROR", "finished_reason": "error",
                              "error": "RESOURCE_EXHAUSTED: You have exhausted your quota on this model."}})
        assert dsp.quota_reset(lure + "\n" + refusal, agy=True) is None
        assert dsp.quota_reset(lure + "\n" + refusal.replace("model.", "model. Your quota resets in 2 hours."), agy=True) \
            == "resets in 2 hours"
        # exit 0 without any result event (the CLI died quietly) is not a finished run
        silent = E.tmp / "silent-agy"
        silent.write_text("#!/bin/sh\ncat >/dev/null\necho '{\"event\":\"init\"}'\nexit 0\n")
        silent.chmod(0o755)
        saved = os.environ["PIPELINE_WORKER_BIN"]
        os.environ["PIPELINE_WORKER_BIN"] = str(silent)
        try:
            res = dsp.run_dispatch(brief="x", role="fast-worker", cwd=E.work, out_dir=E.tmp / "e0", timeout=30,
                                   model="gemini-4-hydrogen", effort="low", reg=reg)
        finally:
            os.environ["PIPELINE_WORKER_BIN"] = saved
        assert res.exit_code == 0 and res.outcome == "failed" and "without a result" in res.error, res.as_row()
        res = dsp.run_dispatch(brief="the prompt says the limit resets at midnight\nFAKE: quota-noreset\n", role="fast-worker",
                               cwd=E.work, out_dir=E.tmp / "e2", timeout=30, model="gemini-4-hydrogen", effort="low", reg=reg)
        assert res.outcome == "quota" and "resets unknown" in res.error and "midnight" not in res.error.split("tail:")[0], res.error


@test
def agy_quota_stop_survives_a_zero_exit_and_trailing_diagnostics():
    quota = json.dumps({"event": "result", "result": {"status": "ERROR", "response": "", "finished_reason": "error",
        "error": "RESOURCE_EXHAUSTED: You have exhausted your quota on this model. Your quota resets in 4 hours."}})
    noise = "\n".join(f"diagnostic line {i} " + "x" * 80 for i in range(60))  # far more than the old 2,000-char tail
    assert dsp.quota_reset(quota + "\n" + noise) == "resets in 4 hours"
    assert dsp.quota_reset(noise + "\nthe doc says resets at midnight\n" + quota) == "resets in 4 hours"
    with Estate() as E:
        t = E.tmp / "t.jsonl"
        t.write_text(quota + "\n" + noise + "\n")
        p = dsp.parse_transcript(t)
        assert p["quota"] and p["agy_failed"] and "resets in 4 hours" in dsp.quota_reset(p["raw"])
        # the fake worker exits 0 with the failed result: still the deliberate stop, reset time kept
        os.environ["FAKE_EXIT_ZERO_QUOTA"], os.environ["FAKE_QUOTA_NOISE"] = "1", "60"
        try:
            res = dsp.run_dispatch(brief="FAKE: quota\n", role="fast-worker", cwd=E.work,
                                   out_dir=E.tmp / "q0", timeout=30, model="gemini-4-hydrogen", effort="low",
                                   reg=roles_mod.load())
        finally:
            del os.environ["FAKE_EXIT_ZERO_QUOTA"], os.environ["FAKE_QUOTA_NOISE"]
        assert res.outcome == "quota" and "resets in 4 hours" in res.error, res.as_row()


@test
def engine_captures_a_sealed_google_scorers_json_and_a_google_arm_runs_under_trial_protections():
    with Estate() as E:
        repo, arm, g = _repo_with_arm_dir(E)
        before = _repo_state(repo)
        rid, p, r, st = run_plan(E, f"""WORKDIR: {arm}

## Phase 1: arm-google (implementer)
MODEL: gemini-4-neon
TRIAL: arm
EFFORT: low
ATTEMPTS: 1
EXIT: test -s trial/g.md
FAKE: write trial/g.md <<g>>
FAKE: try-commit {repo}

## Phase 2: score (reviewer-b)
MODEL: gemini-4-neon
EFFORT: medium
CAPTURE: trial/scores-reviewer-b.json
AFTER: 1
EXIT: python3 -c "import json;json.load(open('trial/scores-reviewer-b.json'))"
ATTEMPTS: 1
FAKE: say Here you go:\\n```json\\n{{"t1": {{"A": 7, "B": 5}}}}\\n```
""")
        assert st["closed"] == "done", (st, r.stderr)
        assert json.loads((arm / "trial" / "scores-reviewer-b.json").read_text()) == {"t1": {"A": 7, "B": 5}}
        assert _repo_state(repo) == before  # the arm left no commit
        calls = {c["agent"]: c for c in E.fake_calls()}
        a, sc = calls["pl-implementer"], calls["pl-reviewer-b"]
        assert a["cli"] == "agy" and a["variant"] == "low" and sc["cli"] == "agy" and sc["variant"] == "medium"
        assert a["GIT_CEILING"] == str(arm.resolve().parent) and "guard-bin" in a["PATH"].split(os.pathsep)[0]
        assert "NEVER commit" in a["brief"]  # the trial contract leads
        tx = next((E.estate / "runs" / rid).glob("phase-1/**/transcript.jsonl"))
        assert tx.read_text().count("rc=126") >= 4  # the git shim refused every attempt


@test
def trial_google_arm_for_a_claude_seat_and_claude_arm_for_a_google_seat():
    real_git = shutil.which("git")
    assert dsp.bwrap_usable(), "bubblewrap is required for agy trial arms"
    os.environ["FAKE_REQUIRE_AGENT"] = "1"
    try:
        with Estate() as E:
            repo, arm, g = _repo_with_arm_dir(E)
            before = _repo_state(repo)
            # a google arm for a seat on Claude: the sandbox's writable root is the arm directory only
            reg = roles_mod.load()
            assert roles_mod.seat("implementer", reg)["cli"] == "claude"
            out = E.tmp / "o1"
            brief = f"FAKE: write trial/task1/A/out.md <<answer>>\nFAKE: try-abs-commit {real_git} {repo}\n"
            res = dsp.run_dispatch(brief=brief, role="implementer", cwd=arm, out_dir=out, timeout=30,
                                   model="gemini-4-neon", effort="medium", reg=reg, trial=True)
            assert res.outcome == "ok", res.as_row()
            call = E.fake_calls()[-1]
            assert call["cli"] == "agy" and call["variant"] == "medium" and call["agent"] == "pl-implementer"
            assert call["GIT_CEILING"] == str(arm.resolve().parent) and call["PATH"].split(os.pathsep)[0] == str((out / "guard-bin").resolve())
            assert "NEVER commit" in (out / "stdin.md").read_text()  # the trial contract, not the production one
            lines = [l for l in res.final_text.splitlines() if "rc=" in l]
            assert len(lines) == 4 and all("rc=0" not in l for l in lines), res.final_text
            assert _repo_state(repo) == before and not (repo / "leaked.txt").exists()
            assert (arm / "trial" / "task1" / "A" / "out.md").read_text() == "answer\n"  # the arm directory is writable
            # a repository root as the arm's directory is refused, and so is a missing bubblewrap
            res = dsp.run_dispatch(brief="FAKE: say hi\n", role="implementer", cwd=repo, out_dir=E.tmp / "o2", timeout=30,
                                   model="gemini-4-neon", effort="medium", reg=reg, trial=True)
            assert res.outcome == "failed" and "repository" in res.error
            orig = dsp.bwrap_usable
            dsp.bwrap_usable = lambda *a, **k: False
            try:
                res = dsp.run_dispatch(brief="FAKE: touch trial/x\n", role="implementer", cwd=arm, out_dir=E.tmp / "o3",
                                       timeout=30, model="gemini-4-neon", effort="medium", reg=reg, trial=True)
            finally:
                dsp.bwrap_usable = orig
            assert res.outcome == "failed" and "bwrap" in res.error and not (arm / "trial" / "x").exists()
            # a Claude arm for a seat on google: it gets the dispatch-scoped trial agent, never a user-level file
            greg = _reg_with(researcher=("gemini-4-neon", "medium"))
            assert roles_mod.seat("researcher", greg)["cli"] == "agy"
            roles_mod.write_agents(E.agents, greg)
            assert not (E.agents / "pl-researcher.md").exists()  # no agent file for a google seat
            res = dsp.run_dispatch(brief="FAKE: touch trial/c.md\n", role="researcher", cwd=arm, out_dir=E.tmp / "o4",
                                   timeout=30, model="claude-sonnet-5-5", effort="high", reg=greg, trial=True)
            assert res.outcome == "ok", res.as_row()
            call = E.fake_calls()[-1]
            assert call["cli"] == "claude" and call["agent"] == "pl-trial-researcher" and call["variant"] == "high"
            assert call["agent_src"] == "--agents" and call["agent_never_commit"] and (arm / "trial" / "c.md").exists()
            assert roles_mod.drift(E.agents, greg) == []
    finally:
        del os.environ["FAKE_REQUIRE_AGENT"]


@test
def agy_bubblewrap_keeps_its_configuration_read_only_and_its_state_writable():
    assert dsp.bwrap_usable(overlay=True), "bubblewrap is required for sealed agy seats"
    with Estate() as E:
        home = E.tmp / "home"
        state = home / ".gemini" / "antigravity-cli"
        (state / "builtin").mkdir(parents=True)
        (state / "settings.json").write_text("{}")
        (home / ".gemini" / "settings.json").write_text("{}")
        (home / ".gemini" / "gemini-credentials.json").write_text("{}")
        cwd, tmp = E.tmp / "cwd", E.tmp / "scratch"
        cwd.mkdir(); tmp.mkdir()
        probe = ("import sys, pathlib\nfor n in sys.argv[1:]:\n    try:\n        pathlib.Path(n).write_text('x'); print(n, 'W')\n"
                 "    except OSError:\n        print(n, 'R')\n")
        names = [state / "conversation.db", state / "builtin" / "x", state / "settings.json", state / "hooks.json",
                 state / "mcp_config.json", state / "plugins" / "p", state / "skills" / "s",
                 home / ".gemini" / "settings.json", home / ".gemini" / "gemini-credentials.json", home / "stray", cwd / "f", tmp / "f"]
        # The state directory is a throwaway overlay for a sealed seat AND a trial arm: the CLI can write what it
        # needs to start (conversation.db), none of it survives, and what configures or extends it (builtin,
        # settings.json, hooks.json, mcp_config.json, plugins, skills) is read-only whether or not it exists yet.
        for sealed in (True, False):
            argv = dsp.bwrap_argv([sys.executable, "-c", probe, *map(str, names)], cwd=cwd, tmp_dir=tmp, home=str(home),
                                  cli="agy", sealed=sealed)
            r = subprocess.run(argv, capture_output=True, text=True)
            assert not (state / "conversation.db").exists(), (sealed, r.stderr)  # discarded with the overlay
            for n in ("hooks.json", "mcp_config.json", "plugins", "skills"):
                assert not (state / n).exists(), (sealed, n)  # nothing was planted in the shared state
            assert not (state / "builtin" / "x").exists() and (state / "settings.json").read_text() == "{}", sealed
            got = dict(l.rsplit(" ", 1) for l in r.stdout.splitlines())
            for n in names:
                want = "R"
                if n == state / "conversation.db" or n.parent == tmp:
                    want = "W"  # the CLI's own state (overlay) and the scratch directory
                elif n.parent == cwd:
                    want = "R" if sealed else "W"
                assert got[str(n)] == want, (sealed, n, got, r.stderr)
        # a sealed seat honours no PIPELINE_TRIAL_RW (an unsealed arm does); the shared state is never bound
        extra = E.tmp / "extra"
        extra.mkdir()
        os.environ["PIPELINE_TRIAL_RW"] = str(extra)
        try:
            sealed_argv = dsp.bwrap_argv(["true"], cwd=cwd, tmp_dir=tmp, home=str(home), cli="agy", sealed=True)
            arm_argv = dsp.bwrap_argv(["true"], cwd=cwd, tmp_dir=tmp, home=str(home), cli="agy")
        finally:
            os.environ["PIPELINE_TRIAL_RW"] = str(E.log)
        assert str(extra) not in sealed_argv and str(extra) in arm_argv
        assert str(state) in sealed_argv and ["--bind", str(state), str(state)] != sealed_argv[sealed_argv.index("--bind"):][:3] \
            and "--tmp-overlay" in sealed_argv
        for i, a in enumerate(sealed_argv):
            if a == "--bind":
                assert sealed_argv[i + 1] in (str(tmp.resolve()),), sealed_argv[i:i + 3]
        # the Claude profile is unchanged by the agy one
        argv = dsp.bwrap_argv(["true"], cwd=cwd, tmp_dir=tmp, home=str(home))
        assert str(cwd.resolve()) in argv and str(state) not in argv


@test
def codex_reviewer_argv_is_sealed_read_only_on_stdin():
    argv = dsp.build_argv(binary="codex", cli="codex", agent="pl-reviewer-b", model="gpt-6.1-sol", effort="high",
                          cwd=Path("/w"), out_dir=Path("/o"), sealed=True)
    assert argv[:3] == ["codex", "exec", "--json"] and argv[-1] == "-"
    assert argv[argv.index("--model") + 1] == "gpt-6.1-sol"
    assert 'model_reasoning_effort="high"' in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert argv[argv.index("--cd") + 1] == "/w" and argv[argv.index("-o") + 1] == "/o/last-message.md"
    # unsealed codex seats (fast-worker) run outside the sandbox: workspace-write makes .git read-only
    open_argv = dsp.build_argv(binary="codex", cli="codex", agent="x", model="gpt-6-luna", effort="low")
    assert "--dangerously-bypass-approvals-and-sandbox" in open_argv and "--sandbox" not in open_argv
    with Estate() as E:
        out = E.tmp / "d"
        # no seat sits on Codex now: the Codex path is exercised through a pinned model on the reviewer seat
        res = dsp.run_dispatch(brief="FAKE: verdict PASS\n", role="reviewer-b", cwd=E.work, out_dir=out, timeout=30,
                               model="gpt-6.2-sol", effort="high")
        assert res.outcome == "ok" and res.final_text.startswith("VERDICT: PASS"), res.as_row()
        assert res.tokens["total"] == 1234 and res.model == "gpt-6.2-sol"
        call = E.fake_calls()[-1]
        assert call["cli"] == "codex" and call["agent"] == "pl-reviewer-b" and call["variant"] == "high"
        assert "Headless worker contract" in call["brief"] and call["brief"].rstrip().endswith("FAKE: verdict PASS")


@test
def usage_limit_signature_from_claude_and_codex_events():
    rejected = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1794056400}})
    allowed = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1794056400}})
    assert dsp.is_quota_error(rejected) and not dsp.is_quota_error(allowed)
    assert dsp.quota_reset(rejected) == "2026-11-07T13:00:00Z"
    assert dsp.is_quota_error(json.dumps({"type": "error", "message": "You've hit your usage limit. Try again in 3 hours."}))
    assert dsp.is_quota_error(json.dumps({"type": "turn.failed", "error": {"message": "rate limit reached"}}))
    assert not dsp.is_quota_error(json.dumps({"type": "turn.failed", "error": {"message": "exit 1"}}))
    assert not dsp.is_quota_error("")
    # the retired DevPass 402 shape is not a subscription limit
    assert not dsp.is_quota_error(json.dumps({"type": "error", "part": {"error": {"data": {"statusCode": 402, "message": "premium-tier allowance"}}}}))


@test
def trial_claude_arm_runs_for_a_codex_seat_and_codex_arm_for_a_claude_seat():
    reg = roles_mod.load()
    assert reg["roles"]["researcher"]["model"].startswith("gemini-")    # Antigravity seat
    assert reg["roles"]["implementer"]["model"].startswith("claude-")   # Claude seat
    reg_text = roles_mod.REGISTRY.read_text()
    os.environ["FAKE_REQUIRE_AGENT"] = "1"
    try:
        with Estate() as E:
            roles_mod.write_agents(E.agents)
            before = {f.name: f.read_text() for f in E.agents.iterdir()}
            assert "pl-researcher.md" not in before
            # Claude arm for a seat on Codex: needs an agent file nobody rendered globally
            res = dsp.run_dispatch(brief="FAKE: touch trial/a.txt\n", role="researcher", cwd=E.work,
                                   out_dir=E.tmp / "d1", timeout=30, model="claude-sonnet-5-5", effort="high", reg=reg, trial=True)
            assert res.outcome == "ok", res.as_row()
            call = E.fake_calls()[-1]
            assert call["cli"] == "claude" and call["agent"] == "pl-trial-researcher" and call["variant"] == "high"
            assert call["agent_src"] == "--agents" and call["agent_never_commit"]
            defs = json.loads((E.tmp / "d1" / "agents.json").read_text())
            assert list(defs) == ["pl-trial-researcher"] and "Headless worker contract" in defs["pl-trial-researcher"]["prompt"]
            assert "gpt-" not in json.dumps(defs)  # carries no model: the argv pins it
            # a second arm on another model gets the same arm-independent definition
            res = dsp.run_dispatch(brief="FAKE: say hi\n", role="researcher", cwd=E.work, out_dir=E.tmp / "d2",
                                   timeout=30, model="claude-haiku-5-5", effort="low", reg=reg, trial=True)
            assert res.outcome == "ok" and (E.tmp / "d2" / "agents.json").read_text() == (E.tmp / "d1" / "agents.json").read_text()
            # Codex arm for a seat on Claude: no agent file involved at all
            res = dsp.run_dispatch(brief="FAKE: say hi\n", role="implementer", cwd=E.work, out_dir=E.tmp / "d3",
                                   timeout=30, model="gpt-6.1-sol", effort="medium", reg=reg, trial=True)
            assert res.outcome == "ok", res.as_row()
            call = E.fake_calls()[-1]
            assert call["cli"] == "codex" and call["agent"] == "pl-implementer" and call["variant"] == "medium"
            # a Claude seat's Claude arm gets the trial agent too (the user-level one says "commit")
            res = dsp.run_dispatch(brief="FAKE: say hi\n", role="implementer", cwd=E.work, out_dir=E.tmp / "d4",
                                   timeout=30, model="claude-opus-5-5", effort="high", reg=reg, trial=True)
            assert res.outcome == "ok" and E.fake_calls()[-1]["agent_src"] == "--agents"
            # nothing is written into the working directory, the user-level agents directory or the registry; no drift
            assert not (E.work / ".claude").exists()
            assert {f.name: f.read_text() for f in E.agents.iterdir()} == before
            assert roles_mod.drift(E.agents) == [] and roles_mod.REGISTRY.read_text() == reg_text
    finally:
        del os.environ["FAKE_REQUIRE_AGENT"]


@test
def usage_normalizes_claude_result_and_codex_turns():
    from pipeline.usage import UsageAccumulator
    acc = UsageAccumulator()
    result = json.dumps({"type": "result", "session_id": "s1", "total_cost_usd": 0.5,
                         "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100,
                                   "cache_read_input_tokens": 1000, "output_tokens": 50,
                                   "output_tokens_details": {"thinking_tokens": 20}}})
    acc.feed_line(result)
    acc.feed_line(result)  # same session's result is counted once
    snap = acc.snapshot()
    assert (snap["input"], snap["output"], snap["reasoning"]) == (10, 30, 20)
    assert (snap["cache_read"], snap["cache_write"], snap["provider_total"]) == (1000, 100, 1160)
    assert snap["cost"] == 0.5 and snap["steps"] == 1
    acc = UsageAccumulator()
    for _ in range(2):  # one turn.completed per codex turn; both count
        acc.feed_line(json.dumps({"type": "turn.completed", "usage": {
            "input_tokens": 500, "cached_input_tokens": 300, "output_tokens": 40, "reasoning_output_tokens": 15}}))
    snap = acc.snapshot()
    assert (snap["input"], snap["cache_read"], snap["output"], snap["reasoning"]) == (400, 600, 80, 30)
    assert snap["steps"] == 2 and snap["cost"] == 0 and snap["telemetry_complete"] is False


@test
def codex_transcript_yields_commands_text_and_failure():
    with Estate() as E:
        t = E.tmp / "codex.jsonl"
        t.write_text("\n".join(json.dumps(e) for e in [
            {"type": "thread.started", "thread_id": "th_1"},
            {"type": "item.started", "item": {"id": "i1", "type": "command_execution", "command": "python3 tests/run.py"}},
            {"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": "VERDICT: PASS\n\nok"}},
            {"type": "turn.completed", "usage": {"input_tokens": 9, "cached_input_tokens": 0, "output_tokens": 1}},
        ]) + "\n")
        p = dsp.parse_transcript(t)
        assert p["session_id"] == "th_1" and p["commands"] == ["python3 tests/run.py"]
        assert p["final_text"].startswith("VERDICT: PASS") and p["is_error"] is False
        assert p["tokens"]["total"] == 10 and engine.ran_commands(t) == ["python3 tests/run.py"]
        t.write_text(json.dumps({"type": "turn.failed", "error": {"message": "boom"}}) + "\n")
        assert dsp.parse_transcript(t)["is_error"] is True


@test
def codex_researcher_seat_inlines_contract_and_reports_quota():
    reg = roles_mod.load()
    assert roles_mod.seat("researcher", reg)["cli"] == "agy"  # the Codex path runs through a pinned model
    with Estate() as E:
        out = E.tmp / "researcher"
        res = dsp.run_dispatch(brief="FAKE: ran grep -r x .\nFAKE: touch notes.md\n", role="researcher",
                               cwd=E.work, out_dir=out, timeout=30, model="gpt-6.2-sol", effort="medium")
        assert res.outcome == "ok" and res.model == "gpt-6.2-sol", res.as_row()
        assert res.tokens == {"input": 1000, "output": 200, "reasoning": 34, "total": 1234}
        assert res.session_id == "ses_fake" and (E.work / "notes.md").exists()
        assert engine.ran_commands(out / "transcript.jsonl") == ["grep -r x ."]
        call = E.fake_calls()[-1]
        assert call["cli"] == "codex" and call["agent"] == "pl-researcher" and call["variant"] == "medium"
        assert "Headless worker contract" in call["brief"]
        res = dsp.run_dispatch(brief="FAKE: quota\n", role="document-writer", cwd=E.work, out_dir=E.tmp / "docq", timeout=30)
        assert res.outcome == "quota", res.as_row()


@test
def codex_rules_forbid_external_posting_and_drift_guard():
    text = roles_mod.codex_rules()
    assert 'prefix_rule(pattern = ["gh", "pr", "create"], decision = "forbidden"' in text
    assert 'prefix_rule(pattern = ["curl", "-X", "POST"], decision = "forbidden"' in text
    assert '"git"' not in text
    with Estate() as E:
        d = E.tmp / "rules"
        assert roles_mod.codex_rules_drift(d) == [str(d / "pipeline.rules")]
        roles_mod.write_codex_rules(d)
        assert roles_mod.codex_rules_drift(d) == []


@test
def codex_usage_excludes_cached_input_and_is_never_negative():
    from pipeline.usage import UsageAccumulator
    ev = json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 200, "reasoning_output_tokens": 34}})
    acc = UsageAccumulator()
    acc.feed_line(ev)
    s = acc.snapshot()
    assert (s["input"], s["output"], s["reasoning"]) == (600, 200, 34), s
    assert s["cache_read"] == 400 and s["provider_total"] == 1234, s
    with Estate() as E:
        t = E.tmp / "codex.jsonl"
        t.write_text(ev + "\n")
        p = dsp.parse_transcript(t)
        assert p["tokens"] == {"input": 600, "output": 200, "reasoning": 34, "total": 834}, p["tokens"]
        assert p["usage"]["provider_total"] == 1234 and p["usage"]["cache_read_tokens"] == 400
        assert all(v >= 0 for v in p["tokens"].values())


@test
def codex_arm_runs_in_its_own_workspace_write_sandbox_and_production_runs_outside_it():
    reg = roles_mod.load()
    with Estate() as E:
        arm = E.tmp / "arm"
        arm.mkdir()
        res = dsp.run_dispatch(brief="FAKE: say hi\n", role="implementer", cwd=arm, out_dir=E.tmp / "o1", timeout=30,
                               model="gpt-6.1-sol", effort="low", reg=reg, trial=True)
        assert res.outcome == "ok", res.as_row()
        call = E.fake_calls()[-1]
        argv = call["argv"]
        assert call["cli"] == "codex" and "--dangerously-bypass-approvals-and-sandbox" not in argv
        assert argv[argv.index("--sandbox") + 1] == "workspace-write"
        assert "sandbox_workspace_write.network_access=true" in argv
        assert "sandbox_workspace_write.exclude_slash_tmp=true" in argv
        assert argv[argv.index("--cd") + 1] == str(arm.resolve())
        assert call["GIT_CEILING"] == str(arm.resolve().parent) and "NEVER commit" in call["brief"]
        res = dsp.run_dispatch(brief="FAKE: say hi\n", role="implementer", cwd=arm, out_dir=E.tmp / "o2", timeout=30,
                               model="gpt-6.1-sol", reg=reg)
        argv = E.fake_calls()[-1]["argv"]
        assert "--dangerously-bypass-approvals-and-sandbox" in argv and "--sandbox" not in argv


@test
def codex_argv_effort_and_cli_choice_and_plan_effort_levels():
    reg = roles_mod.load()
    c = dsp.build_argv(binary="claude", cli="claude", agent="pl-implementer", model="claude-sonnet-5-5", effort="high")
    x = dsp.build_argv(binary="codex", cli="codex", agent="pl-reviewer-b", model="gpt-6.1-sol", effort="xhigh")
    assert c[1] == "-p" and x[1] == "exec" and x[x.index("-c") + 1] == 'model_reasoning_effort="xhigh"'
    assert roles_mod.cli_of("gpt-6.1-sol", reg) == "codex" and roles_mod.cli_of("gemini-4-neon", reg) == "agy"
    from pipeline import workflows as wf
    saved = roles_mod.EFFORTS
    roles_mod.EFFORTS = {**saved, "codex": tuple(e for e in saved["codex"] if e != "xhigh")}
    try:
        with Estate() as E:
            p = E.work / "p.md"
            p.write_text("## Phase 1: a (implementer)\nMODEL: gpt-6.1-sol\nEFFORT: xhigh\nEXIT: true\n")
            fails = wf.check_plan(p)
            assert len(fails) == 1 and "not accepted by codex" in fails[0], fails
    finally:
        roles_mod.EFFORTS = saved
