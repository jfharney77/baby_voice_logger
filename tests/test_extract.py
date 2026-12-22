"""Extraction accuracy on the 30 sample utterances. Calls the real Claude or OpenAI API.

Run with:  uv run pytest tests/test_extract.py -s
It is skipped when the chosen provider's API key is not set (in the environment or .env).

UTTERANCES=<file> scores another file of the same shape instead, such as the real sentences
`uv run voice-logger-cases` writes to data/real_utterances.yaml.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from api.config import has_api_key, load_settings
from api.extract import KEY_NAMES, ExtractionError, ProviderError, extract_events
from api.schema import ExtractedEvent

SHIPPED = Path(__file__).parent / "utterances.yaml"
CASES_FILE = Path(os.environ.get("UTTERANCES") or SHIPPED)
DATA = yaml.safe_load(CASES_FILE.read_text())
CASES = DATA["cases"]
REQUIRED_ACCURACY = 0.90


def _value_matches(expected, actual) -> bool:
    if isinstance(expected, str):
        return isinstance(actual, str) and expected.lower() in actual.lower()
    if isinstance(expected, bool) or expected is None:
        return actual is expected
    if isinstance(expected, (int, float)):
        return isinstance(actual, (int, float)) and abs(actual - expected) < 1e-6
    return actual == expected


def event_mismatch(expected: dict, actual: ExtractedEvent) -> str | None:
    """Return why `actual` doesn't satisfy `expected`, or None if it does."""
    if actual.type != expected["type"]:
        return f"type {actual.type} != {expected['type']}"
    want_at = datetime.fromisoformat(expected["at"])
    if abs((actual.at - want_at).total_seconds()) > 60:
        return f"at {actual.at.isoformat()} != {expected['at']}"
    if "replaces_id" in expected and actual.replaces_id != expected["replaces_id"]:
        return f"replaces_id {actual.replaces_id} != {expected['replaces_id']}"
    details = actual.details()
    for key, want in expected.get("details", {}).items():
        if not _value_matches(want, details.get(key)):
            return f"{key} {details.get(key)!r} != {want!r}"
    return None


def case_mismatch(case: dict, actual: list[ExtractedEvent]) -> str | None:
    expected = case["expect"]
    if len(actual) != len(expected):
        return f"{len(actual)} events, expected {len(expected)}"
    order = lambda e_type, e_at: (e_at, e_type)
    actual = sorted(actual, key=lambda e: order(e.type, e.at))
    expected = sorted(expected, key=lambda e: order(e["type"], datetime.fromisoformat(e["at"])))
    for want, got in zip(expected, actual):
        problem = event_mismatch(want, got)
        if problem:
            return problem
    return None


def test_utterance_file_has_30_cases():
    shipped = yaml.safe_load(SHIPPED.read_text())["cases"]
    assert len(shipped) == 30
    assert len({c["id"] for c in shipped}) == 30


def test_matcher_catches_differences():
    """The scoring itself, checked offline."""
    case = {"expect": [{"type": "feed", "at": "2026-11-24T02:10:00-05:00", "details": {"oz": 4, "side": "L"}}]}
    good = ExtractedEvent(type="feed", at="2026-11-24T02:10:00-05:00", confidence=0.9, oz=4, side="L")
    assert case_mismatch(case, [good]) is None
    assert case_mismatch(case, [good.model_copy(update={"side": "R"})]) is not None
    assert case_mismatch(case, [good.model_copy(update={"at": datetime.fromisoformat("2026-11-24T14:10:00-05:00")})]) is not None
    assert case_mismatch(case, []) is not None


@pytest.mark.live
def test_extraction_accuracy():
    settings = load_settings()  # also loads .env
    if not has_api_key(settings.provider):
        pytest.skip(f"no {KEY_NAMES[settings.provider]} set; add it to .env to run the accuracy test")
    if not CASES:
        pytest.skip(f"{CASES_FILE} has no cases")

    def run(case: dict) -> str | None:
        now = datetime.fromisoformat(case.get("now", DATA["default_now"])).astimezone(settings.tz)
        try:
            events = extract_events(
                case["say"], now, case.get("recent", []), model=settings.model, provider=settings.provider, effort=settings.effort
            )
        except (ExtractionError, ProviderError) as err:
            return f"extraction failed: {err}"
        return case_mismatch(case, events)

    with ThreadPoolExecutor(max_workers=6) as pool:
        problems = list(pool.map(run, CASES))

    passed = sum(p is None for p in problems)
    accuracy = passed / len(CASES)
    print(f"\n{CASES_FILE.name}")
    print(f"Extraction accuracy: {passed}/{len(CASES)} = {accuracy:.0%} ({settings.provider}, model {settings.model})")
    for case, problem in zip(CASES, problems):
        if problem:
            print(f"  FAIL {case['id']}: {case['say']!r} -> {problem}")

    assert accuracy >= REQUIRED_ACCURACY
