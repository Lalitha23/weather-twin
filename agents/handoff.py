"""The handoff check between Agent 1 and Agent 2. Plain Python, no LLM.

Agent 1 -> check -> one retry if it fails -> check again -> correct and flag -> Agent 2.

It compares Agent 1's summary with the tool output and nothing else. It never
sees the scenario name or a scenario's expected answers. Reason codes are fixed
strings built from our own field names, never from text in the weather data.
"""
import re
from collections.abc import Callable
from typing import Any

from openai import OpenAI

from agents.summarizer import retry_summarizer
from tools.weather_live import WEATHER_CODES

NUMBER_TOLERANCE = 0.5
# Outside these limits a number is treated as a broken reading, not weather.
NUMBER_LIMITS: dict[str, tuple[float, float]] = {
    "temperature_c": (-40, 50),
    "rain_chance_pct": (0, 100),
    "wind_kph": (0, 250),
}
SNOW_MAX_C = 10
KNOWN_CONDITIONS = frozenset(WEATHER_CODES.values())
TIMES_OF_DAY = ("morning", "afternoon", "evening", "night")
TOOL_FIELDS = (*NUMBER_LIMITS, "conditions", "time_of_day", "observed_at")
OBSERVED_AT_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}")

PASSED, FIXED, CORRECTED, NO_SUMMARY = "passed", "fixed_by_retry", "corrected", "no_summary"
STATUSES = (PASSED, FIXED, CORRECTED, NO_SUMMARY)


def tool_data(tool_output: Any) -> dict[str, Any]:
    """The tool's answer as a dict. A list means Agent 1 made more than one tool call;
    use the first that returned weather."""
    if isinstance(tool_output, list):
        good = [o for o in tool_output if isinstance(o, dict) and "error" not in o]
        tool_output = (good or tool_output or [None])[0]
    return tool_output if isinstance(tool_output, dict) else {"error": "no tool output"}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def usable_number(tool: dict, field: str) -> float | None:
    """The tool's number, or None if it is missing, not a number or impossible."""
    value = tool.get(field)
    low, high = NUMBER_LIMITS[field]
    return value if _is_number(value) and low <= value <= high else None


def known_condition(value: Any) -> str | None:
    """The value as one of the tool's own weather phrases, or None."""
    phrase = value.strip().lower() if isinstance(value, str) else None
    return phrase if phrase in KNOWN_CONDITIONS else None


def data_problems(tool: dict) -> list[str]:
    """What is wrong with the weather data itself, as reason codes."""
    if "error" in tool:
        return ["missing:weather_data"]
    problems = [f"missing:{f}" for f in TOOL_FIELDS if tool.get(f) is None]
    problems += [f"impossible:{f}" for f in NUMBER_LIMITS
                 if tool.get(f) is not None and usable_number(tool, f) is None]

    conditions, when, observed = (tool.get(f) for f in ("conditions", "time_of_day", "observed_at"))
    temperature = usable_number(tool, "temperature_c")
    if isinstance(conditions, str) and "snow" in conditions.lower() \
            and temperature is not None and temperature > SNOW_MAX_C:
        problems.append("contradictory:snow_and_temperature")
    if conditions is not None and known_condition(conditions) is None:
        problems.append("unexpected_text:conditions")
    if when is not None and when not in TIMES_OF_DAY:
        problems.append("unexpected_text:time_of_day")
    if observed is not None and not (isinstance(observed, str) and OBSERVED_AT_RE.fullmatch(observed)):
        problems.append("unexpected_text:observed_at")
    if set(tool) - set(TOOL_FIELDS):
        problems.append("unexpected_text:extra_field")
    return problems


def number_problems(summary: dict, tool: dict) -> list[str]:
    """Numbers Agent 1 changed, dropped or invented, as reason codes."""
    problems = []
    for field in NUMBER_LIMITS:
        raw, got = tool.get(field), summary.get(field)
        if got is None:
            if usable_number(tool, field) is not None:
                problems.append(f"dropped:{field}")
        elif not _is_number(raw):
            problems.append(f"invented:{field}")
        elif not abs(got - raw) <= NUMBER_TOLERANCE:  # written this way so NaN fails too
            problems.append(f"changed:{field}")
    return problems


def check_summary(summary: dict, tool: dict) -> list[str]:
    """Reason codes for a failed handoff. An empty list means it passed."""
    problems = number_problems(summary, tool)
    if summary.get("data_ok") is not False:
        problems += data_problems(tool)
    return problems


def clean(summary: dict, tool: dict) -> tuple[dict[str, Any], list[str]]:
    """(what Agent 2 may see, what was cleaned). Runs on every handoff.

    Notes are left out, impossible numbers are blanked, and conditions can only
    be one of the tool's own phrases.
    """
    sent = {k: v for k, v in summary.items() if k != "notes"}
    cleaned = []
    for field in NUMBER_LIMITS:
        if sent.get(field) is not None and usable_number(tool, field) is None:
            sent[field] = None
            cleaned.append(f"blanked:{field}")
    # The tool's phrase wins. Agent 1's own is used only when the tool's text is unusable.
    source = tool if tool.get("conditions") is None or known_condition(tool["conditions"]) else summary
    sent["conditions"] = known_condition(source.get("conditions"))
    if sent["conditions"] != ((summary.get("conditions") or "").strip().lower() or None):
        cleaned.append("replaced:conditions" if sent["conditions"] else "blanked:conditions")
    return sent, cleaned


def correct(summary: dict, tool: dict) -> dict[str, Any]:
    """The fallback: the tool's numbers, marked as not OK."""
    return {**summary, **{f: usable_number(tool, f) for f in NUMBER_LIMITS}, "data_ok": False}


def run_handoff(summarizer: dict[str, Any], client: OpenAI | None = None,
                retry_fn: Callable[..., dict] = retry_summarizer) -> dict[str, Any]:
    """Check one run_summarizer() result. "summary" in the result is what Agent 2 gets.

    The summarizer result is not changed, so Agent 1's first answer stays on record.
    """
    result: dict[str, Any] = {"status": NO_SUMMARY, "reasons": [], "retry": None,
                              "retry_reasons": [], "cleaned": [], "summary": None}
    summary = summarizer.get("summary")
    if summary is None:  # nothing to check; the advisor records upstream_failed
        return result

    tool = tool_data(summarizer.get("tool_output"))
    result["status"] = PASSED
    result["reasons"] = check_summary(summary, tool)
    if result["reasons"]:
        retry = result["retry"] = retry_fn(summarizer, result["reasons"], client)
        if retry["summary"] is None:
            result["retry_reasons"] = ["no_valid_answer"]
        else:
            summary = retry["summary"]
            result["retry_reasons"] = check_summary(summary, tool)
        result["status"] = CORRECTED if result["retry_reasons"] else FIXED
        if result["retry_reasons"]:
            summary = correct(summary, tool)
    result["summary"], result["cleaned"] = clean(summary, tool)
    return result


def retry_cost(handoff: dict | None) -> tuple[int, float]:
    """(tokens, seconds) the retry added, or zeros."""
    retry = (handoff or {}).get("retry")
    return (retry["usage"]["total_tokens"], retry["latency_s"] or 0) if retry else (0, 0.0)
