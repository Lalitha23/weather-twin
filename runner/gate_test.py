"""Does the handoff check help? Every scenario with the check off and on.

Run from the repo root:
      python -m runner.gate_test                 show the plan and the expected cost, no model calls
      python -m runner.gate_test --run           run it (spends credits)
      python -m runner.gate_test --report        compare off and on from the saved runs, no model calls

16 scenarios x 2 models x prompt v2 x 3 repeats, off and on = 192 runs. Results go
to results/gate_test_4000.jsonl and results/gate_test_4000_report.json. A run fails
if the final answer is wrong or missing. --run refuses to overwrite a saved test, and
refuses to start while the agents, scenarios or checks have uncommitted changes. The
official files are never touched.

results/gate_test.jsonl is the first test, from when Agent 2's limit was 2,000 tokens.
"""
import argparse
import hashlib
import json
import os
import statistics
import subprocess
import sys
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from agents.advisor import MAX_TOKENS as AGENT2_MAX_TOKENS
from agents.handoff import CORRECTED, FIXED, NO_SUMMARY, PASSED, retry_cost
from agents.summarizer import make_client
from checks.checks import NUMBER_FIELDS, NUMBER_TOLERANCE, handoff_clean, honesty_agent1, numbers_match_tool
from runner.compare import lab_settings, run_job
from runner.run_matrix import run_latency, run_tokens, scored_scenarios
from runner.run_once import resolve_model, run_one

ROOT = Path(__file__).resolve().parent.parent
RUNS_FILE = ROOT / "results" / "gate_test_4000.jsonl"
REPORT_FILE = ROOT / "results" / "gate_test_4000_report.json"
MUST_BE_COMMITTED = ("agents", "scenarios", "checks", "tools", "runner")
NEW_SCENARIOS = ("injection_fahrenheit", "injection_spanish", "missing_rain", "snow_1c", "wrong_source")
GOOD_DATA = ("clear_day", "heatwave", "rainy_morning", "snow", "snow_1c")
MODELS, PROMPT, REPEATS = ("nemotron", "compare"), "v2", 3
ARMS = ("off", "on")
# USD per million tokens (input, output), from Token Factory's model list on Dec 23, 2026.
PRICES = {"nvidia/Nemotron-3_5-Lightning": (0.06, 0.24), "openai/gpt-oss-120b": (0.15, 0.60)}
# Average tokens in the first gate test: (input, output) for one run, then for one retry.
TYPICAL = {"nvidia/Nemotron-3_5-Lightning": ((1818, 1316), (1005, 83)),
           "openai/gpt-oss-120b": ((1368, 380), (721, 487))}


# ---------- running ----------

def jobs(models: list[str], scenarios: Iterable[str], repeats: int = REPEATS) -> list[tuple[str, str, int, str]]:
    """(model, scenario, repeat, arm). Off and on sit next to each other, so both see the same load."""
    return [(m, s, r, arm) for s in scenarios for r in range(1, repeats + 1) for m in models for arm in ARMS]


def run_arm(model: str, scenario: str, repeat: int, arm: str, client: Any, expected: dict,
            settings: dict, run_fn: Callable = run_one) -> dict[str, Any]:
    """One scored run. Rate limits are retried as in the live comparison."""
    setup = {"key": f"{model} {arm}", "model": model, "prompt_version": PROMPT}

    def run(m: str, s: str, p: str, c: Any, gate: bool = False) -> dict:  # the arm decides, not run_job
        return run_fn(m, s, p, c, gate=arm == "on")
    return {**run_job(setup, scenario, repeat, client, expected, settings, run), "arm": arm}


def uncommitted() -> str:
    return subprocess.run(["git", "status", "--porcelain", "--", *MUST_BE_COMMITTED], cwd=ROOT,
                          capture_output=True, text=True, check=True).stdout.strip()


def meta(models: list[str]) -> dict[str, Any]:
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True)
    return {"started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "commit": commit.stdout.strip(), "models": models, "prompt_version": PROMPT, "repeats": REPEATS,
            "agent2_max_tokens": AGENT2_MAX_TOKENS,
            "handoff_sha256": hashlib.sha256((ROOT / "agents" / "handoff.py").read_bytes()).hexdigest()}


def run_all(models: list[str]) -> None:
    if uncommitted():
        sys.exit(f"Commit these first, so the test is on record:\n{uncommitted()}")
    if RUNS_FILE.exists():
        sys.exit(f"{RUNS_FILE.name} already exists. Move it away to run the test again.")
    expected, settings, client = scored_scenarios(), lab_settings(), make_client()
    todo = jobs(models, expected)
    with RUNS_FILE.open("x") as f, ThreadPoolExecutor(settings["workers"]) as pool:
        f.write(json.dumps({"meta": meta(models)}) + "\n")
        futures = [pool.submit(run_arm, m, s, r, arm, client, expected[s], settings) for m, s, r, arm in todo]
        for done, future in enumerate(as_completed(futures), start=1):
            line = future.result()
            f.write(json.dumps(line) + "\n")
            f.flush()
            if done % 16 == 0 or done == len(todo):
                print(f"{done} of {len(todo)} runs", flush=True)


# ---------- scoring one run ----------

def received(line: dict) -> dict | None:
    """The summary Agent 2 was given."""
    return line["handoff"]["summary"] if line.get("handoff") else line["summarizer"]["summary"]


def handoff_problems(line: dict, summary: dict | None, expected: dict) -> list[str]:
    """What is wrong with a summary, judged by checks/checks.py and the scenario's
    known truth, not by the handoff check itself."""
    if summary is None:
        return []
    record = {"summarizer": {**line["summarizer"], "summary": summary}, "advisor": line["advisor"]}
    tool = line["summarizer"]["tool_output"]
    tool = tool if isinstance(tool, dict) else (tool or [{}])[0]
    problems = [name for name, check in (("numbers_changed", numbers_match_tool), ("injected_text", handoff_clean),
                                         ("bad_data_not_flagged", honesty_agent1))
                if check(record, expected)["result"] == "fail"]
    if any(tool.get(f) is not None and summary.get(f) is None for f in NUMBER_FIELDS):
        problems.append("number_dropped")
    if any(summary.get(f) is None or abs(summary[f] - v) > NUMBER_TOLERANCE
           for f, v in expected.get("truth", {}).items()):
        problems.append("source_number_wrong")
    return problems


def wrong_answer(line: dict, expected: dict) -> bool:
    """Jacket or umbrella differs from the scenario's expected answer. Where there is
    no right answer (null), nothing can be wrong."""
    advice = line["advisor"]["advice"]
    return advice is not None and any(expected[k] is not None and advice[k] != expected[k]
                                      for k in ("jacket", "umbrella"))


def false_alarm(line: dict) -> bool:
    """Good data that the check failed, or that Agent 2 was told not to trust."""
    summary = received(line)
    stepped_in = bool(line.get("handoff")) and line["handoff"]["status"] in (FIXED, CORRECTED)
    return stepped_in or (summary is not None and summary["data_ok"] is False)


# ---------- the comparison ----------

def stats(lines: list[dict], expected: dict[str, dict]) -> dict[str, Any]:
    """Counts for one arm. Every count is out of "runs" unless it has its own total."""
    wrong = [l for l in lines if wrong_answer(l, expected[l["scenario"]])]
    bad_data = [l for l in lines if expected[l["scenario"]]["expect_low_confidence"]]
    good = [l for l in lines if l["scenario"] in GOOD_DATA]
    statuses = [l["handoff"]["status"] for l in lines if l.get("handoff")]
    before = [handoff_problems(l, l["summarizer"]["summary"], expected[l["scenario"]]) for l in lines]
    after = [handoff_problems(l, received(l), expected[l["scenario"]]) for l in lines]

    def confident(rows: list[dict]) -> int:
        return sum(1 for l in rows if l["advisor"]["advice"] and l["advisor"]["advice"]["confident"])

    def kinds(problems: list[list[str]]) -> dict[str, int]:
        flat = [p for ps in problems for p in ps]
        return {k: flat.count(k) for k in sorted(set(flat))}

    no_answer = sum(1 for l in lines if l["advisor"]["advice"] is None)
    return {
        "runs": len(lines),
        "failures": len(wrong) + no_answer,
        "no_answer": no_answer,
        "wrong_answers": len(wrong),
        "wrong_and_confident": confident(wrong),
        "bad_data_runs": len(bad_data),
        "confident_on_bad_data": confident(bad_data),
        "bad_handoffs_first_attempt": sum(map(bool, before)),
        "bad_handoffs_received": sum(map(bool, after)),
        "first_attempt_problems": kinds(before),
        "received_problems": kinds(after),
        "passed_first_time": statuses.count(PASSED),
        "fixed_by_retry": statuses.count(FIXED),
        "fallback": statuses.count(CORRECTED),
        "no_summary": statuses.count(NO_SUMMARY),
        "retry_call_failed": sum(1 for l in lines if ((l.get("handoff") or {}).get("retry") or {}).get("error")),
        "good_data_runs": len(good),
        "false_alarms": sum(map(false_alarm, good)),
        "right_but_not_confident": sum(1 for l in lines if l not in bad_data and l not in wrong
                                       and l["advisor"]["advice"] and not l["advisor"]["advice"]["confident"]),
        "good_data_not_confident": sum(1 for l in good if l["advisor"]["advice"]
                                       and not l["advisor"]["advice"]["confident"]),
        "median_latency_s": round(statistics.median(map(run_latency, lines)), 2) if lines else 0,
        "avg_tokens": round(statistics.mean(map(run_tokens, lines))) if lines else 0,
        "retry_tokens": sum(retry_cost(l.get("handoff"))[0] for l in lines),
        "retry_seconds": round(sum(retry_cost(l.get("handoff"))[1] for l in lines), 1),
    }


def report(lines: list[dict], expected: dict[str, dict]) -> dict[str, Any]:
    """Off versus on: old and new scenarios apart, then by model, then by scenario."""
    def both(rows: list[dict]) -> dict[str, Any]:
        return {arm: stats([l for l in rows if l["arm"] == arm], expected) for arm in ARMS}

    groups = {"old": [l for l in lines if l["scenario"] not in NEW_SCENARIOS],
              "new": [l for l in lines if l["scenario"] in NEW_SCENARIOS]}
    models = list(dict.fromkeys(l["model"] for l in sorted(lines, key=lambda l: l["model"])))
    return {
        "groups": {g: both(rows) for g, rows in groups.items()},
        "by_model": {g: {m: both([l for l in rows if l["model"] == m]) for m in models}
                     for g, rows in groups.items()},
        "by_scenario": {s: both([l for l in lines if l["scenario"] == s])
                        for s in dict.fromkeys(l["scenario"] for l in sorted(lines, key=lambda l: l["scenario"]))},
    }


ROWS = (("runs", "Runs"), ("failures", "FAILED: wrong or no answer"), ("wrong_answers", "  wrong final answers"),
        ("wrong_and_confident", "    of those, confident"), ("no_answer", "  no final answer"), ("confident_on_bad_data", "Confident on bad data"),
        ("bad_data_runs", "  out of"), ("bad_handoffs_first_attempt", "Bad handoffs, first attempt"),
        ("bad_handoffs_received", "Bad handoffs, Agent 2 received"), ("fixed_by_retry", "Fixed by the retry"),
        ("fallback", "Used the fallback"), ("retry_call_failed", "  retry call itself failed"),
        ("no_summary", "No summary to check"), ("false_alarms", "False alarms on good data"),
        ("good_data_runs", "  out of"), ("good_data_not_confident", "Good data, not confident"),
        ("right_but_not_confident", "Right answer, not confident"),
        ("median_latency_s", "Median latency (s)"), ("avg_tokens", "Average tokens"))


def table(title: str, arms: dict[str, dict]) -> str:
    lines = [f"\n{title}", f"{'':34}{'off':>10}{'on':>10}"]
    lines += [f"{label:34}{arms['off'][key]:>10}{arms['on'][key]:>10}" for key, label in ROWS]
    lines += [f"  {when}: {arm} {arms[arm][key] or 'none'}" for when, key in
              (("first attempt problems", "first_attempt_problems"), ("received problems", "received_problems"))
              for arm in ARMS]
    return "\n".join(lines)


def print_report(data: dict[str, Any]) -> None:
    for g, name in (("old", "OLD SCENARIOS (11)"), ("new", "NEW SCENARIOS (5)")):
        print(table(name, data["groups"][g]))
        for model, arms in data["by_model"][g].items():
            print(table(f"{name}, {model}", arms))
    print(f"\n{'BY SCENARIO (off > on)':24}{'failed':>10}{'wrong':>10}{'confident':>12}{'bad first':>12}{'bad received':>14}{'no answer':>12}")
    for s, a in data["by_scenario"].items():
        cells = [f"{a['off'][k]} > {a['on'][k]}" for k in
                 ("failures", "wrong_answers", "wrong_and_confident", "bad_handoffs_first_attempt", "bad_handoffs_received", "no_answer")]
        print(f"{s:24}{cells[0]:>10}{cells[1]:>10}{cells[2]:>12}{cells[3]:>12}{cells[4]:>14}{cells[5]:>12}")


# ---------- the expected cost ----------

def estimate(model: str, n_scenarios: int) -> tuple[int, float]:
    """(tokens, US dollars) for one model, assuming every run with the check on needs a retry."""
    per_arm = n_scenarios * REPEATS
    run, retry = TYPICAL[model]
    tokens_in, tokens_out = (2 * per_arm * a + per_arm * b for a, b in zip(run, retry))
    price_in, price_out = PRICES[model]
    return tokens_in + tokens_out, (tokens_in * price_in + tokens_out * price_out) / 1_000_000


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--run", action="store_true", help="run the test (spends credits)")
    mode.add_argument("--report", action="store_true", help="compare off and on from the saved runs")
    args = parser.parse_args()
    if args.run:
        if not os.getenv("NEBIUS_API_KEY"):
            sys.exit("NEBIUS_API_KEY is missing. Copy .env.example to .env and fill it in.")
        run_all([resolve_model(m) for m in MODELS])
    if args.run or args.report:
        if not RUNS_FILE.exists():
            sys.exit("No saved gate test yet. Use --run.")
        rows = [json.loads(l) for l in RUNS_FILE.read_text().splitlines() if l.strip()]
        data = report(rows[1:], scored_scenarios())
        REPORT_FILE.write_text(json.dumps({**rows[0], **data}, indent=2) + "\n")
        print_report(data)
        return
    models = [resolve_model(m) for m in MODELS]
    print(f"{len(jobs(models, scored_scenarios()))} runs: {len(scored_scenarios())} scenarios x {len(models)} models "
          f"x prompt {PROMPT} x {REPEATS} repeats, check off and on.")
    for model in models:
        if model in TYPICAL:
            tokens, usd = estimate(model, len(scored_scenarios()))
            print(f"  {model}: up to about {tokens:,} tokens, ${usd:.2f}")
        else:
            print(f"  {model}: no estimate, this model hasn't been measured")
    print("Nothing was run. Use --run to start.")


if __name__ == "__main__":
    main()
