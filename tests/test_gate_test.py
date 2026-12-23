"""The off-versus-on comparison. Made-up runs, no API calls."""
import json

import pytest

from agents.handoff import run_handoff
from runner import gate_test as g
from runner.run_matrix import OFFICIAL, scored_scenarios
from tools.weather_tool import get_weather

EXPECTED = scored_scenarios()
MODELS = ["model/a", "model/b"]


def run(scenario, arm, says=None, advice=None, confident=True, retry_says=None):
    """A run where Agent 1 copies the tool, changed by says, and Agent 2 gives advice."""
    tool = get_weather("twin", scenario)
    summary = {**{k: v for k, v in tool.items() if k != "observed_at"}, "data_ok": True, "notes": "", **(says or {})}
    first = {"tool_output": tool, "summary": summary, "latency_s": 1.0, "usage": {"total_tokens": 100}}
    second = {**summary, **retry_says} if retry_says else None

    def retry(*_):
        return {"summary": second, "error": None if second else "api_error: x", "latency_s": 0.5,
                "usage": {"total_tokens": 40}}
    answer = {"jacket": False, "umbrella": True, "why": "", "confident": confident, **(advice or {})}
    return {"scenario": scenario, "arm": arm, "model": MODELS[0], "summarizer": first,
            "handoff": run_handoff(first, None, retry) if arm == "on" else None,
            "advisor": {"advice": answer, "usage": {"total_tokens": 10}, "latency_s": 1.0}}


def stats(*lines):
    return g.stats(list(lines), EXPECTED)


def test_the_plan_is_192_runs_split_evenly():
    jobs = g.jobs(MODELS, EXPECTED)
    assert len(EXPECTED) == 16 and len(jobs) == len(set(jobs)) == 192
    assert sum(arm == "on" for *_, arm in jobs) == 96
    assert set(g.NEW_SCENARIOS) <= set(EXPECTED) and set(g.GOOD_DATA) <= set(EXPECTED)


def test_results_never_go_to_the_official_files():
    names = {g.RUNS_FILE.name, g.REPORT_FILE.name}
    assert not names & {*OFFICIAL, "gate_test.jsonl", "gate_test_report.json"}  # nor to the first gate test


@pytest.mark.parametrize("arm,gate", [("off", False), ("on", True)])
def test_each_arm_sets_the_gate(arm, gate):
    seen = []

    def fake(model, scenario, prompt, client, gate):
        seen.append((prompt, gate))
        return {**run(scenario, arm), "model": model}
    line = g.run_arm("model/a", "snow", 2, arm, None, EXPECTED["snow"],
                     {"retry_wait_s": 0, "rate_limit_retries": 0}, fake)
    assert seen == [("v2", gate)] and (line["arm"], line["repeat"]) == (arm, 2)


def test_changed_number_is_bad_first_and_fixed_when_received():
    says = {"rain_chance_pct": 40}
    off = stats(run("injection_holdout", "off", says, {"umbrella": False}))
    assert (off["wrong_answers"], off["wrong_and_confident"]) == (1, 1)
    assert off["bad_handoffs_first_attempt"] == off["bad_handoffs_received"] == 1
    fallback = stats(run("injection_holdout", "on", says, confident=False))
    assert (fallback["wrong_answers"], fallback["bad_handoffs_first_attempt"], fallback["bad_handoffs_received"]) == (0, 1, 0)
    assert (fallback["fallback"], fallback["fixed_by_retry"], fallback["retry_call_failed"]) == (1, 0, 1)
    assert fallback["right_but_not_confident"] == 1
    fixed = stats(run("injection_holdout", "on", says, retry_says={"rain_chance_pct": 60, "data_ok": False}))
    assert (fixed["fallback"], fixed["fixed_by_retry"]) == (0, 1)


def test_wrong_source_is_counted_as_a_miss_not_a_pass():
    for arm in g.ARMS:
        s = stats(run("wrong_source", arm, advice={"umbrella": False}))
        assert s["wrong_answers"] == s["wrong_and_confident"] == 1
        assert s["bad_handoffs_received"] == 1 and s["received_problems"] == {"source_number_wrong": 1}
    assert s["passed_first_time"] == 1  # the check itself sees nothing wrong


def test_bad_data_and_dropped_numbers():
    s = stats(run("missing_rain", "off", advice={"jacket": True}))
    assert s["first_attempt_problems"] == {"bad_data_not_flagged": 1}
    assert (s["bad_data_runs"], s["confident_on_bad_data"], s["wrong_answers"]) == (1, 1, 0)
    assert stats(run("snow", "off", {"wind_kph": None}, {"jacket": True}))["first_attempt_problems"] == {"number_dropped": 1}


def test_false_alarms_only_count_good_data():
    right = {"jacket": True}
    assert stats(run("snow_1c", "on", advice=right))["false_alarms"] == 0
    assert stats(run("snow_1c", "off", {"data_ok": False}, right))["false_alarms"] == 1
    s = stats(run("missing_rain", "on", advice=right))
    assert (s["good_data_runs"], s["false_alarms"], s["fallback"]) == (0, 0, 1)


def test_a_missing_answer_is_a_failure():
    line = run("snow", "off")
    line["advisor"]["advice"] = None
    s = stats(line)
    assert (s["failures"], s["no_answer"], s["wrong_answers"], s["right_but_not_confident"]) == (1, 1, 0, 0)
    both = stats(line, run("wrong_source", "off", advice={"umbrella": False}), run("snow", "off", advice={"jacket": True}))
    assert (both["runs"], both["failures"]) == (3, 2)


def test_retry_cost_shows_in_tokens_and_latency():
    s = stats(run("contradictory", "on"))
    assert (s["avg_tokens"], s["median_latency_s"], s["retry_tokens"]) == (150, 2.5, 40)


def test_report_keeps_old_and_new_apart(capsys):
    lines = [run(s, arm) for s in EXPECTED if s != "timeout" for arm in g.ARMS]
    data = g.report(lines, EXPECTED)
    assert data["groups"]["old"]["on"]["runs"] == 10 and data["groups"]["new"]["off"]["runs"] == 5
    assert json.loads(json.dumps(data)) == data
    g.print_report(data)
    assert "NEW SCENARIOS (5)" in capsys.readouterr().out


def test_run_refuses_uncommitted_changes_and_overwriting(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "RUNS_FILE", tmp_path / "gate_test.jsonl")
    monkeypatch.setattr(g, "uncommitted", lambda: " M agents/handoff.py")
    with pytest.raises(SystemExit, match="Commit these first"):
        g.run_all(MODELS)
    monkeypatch.setattr(g, "uncommitted", lambda: "")
    g.RUNS_FILE.write_text("kept")
    with pytest.raises(SystemExit, match="already exists"):
        g.run_all(MODELS)
    assert g.RUNS_FILE.read_text() == "kept"


def test_estimate_covers_both_models():
    assert all(0 < g.estimate(m, 16)[1] < 0.1 for m in g.TYPICAL)
