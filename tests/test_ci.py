"""The CI workflow is what stops a broken commit from redeploying the live app
(Railway's "Wait for CI" waits on it). These checks keep the gate honest."""

from pathlib import Path

import yaml

from api.config import PROVIDERS

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "tests.yml"


def load():
    data = yaml.safe_load(WORKFLOW.read_text())
    # YAML 1.1 reads the bare key `on` as True.
    data["on"] = data.pop(True, data.get("on"))
    return data


def run_lines(data):
    return [step["run"] for job in data["jobs"].values() for step in job["steps"] if "run" in step]


def test_runs_on_every_push_to_main():
    push = load()["on"]["push"]
    assert push["branches"] == ["main"]
    # Railway lets a skipped workflow through, so the push trigger must never be filtered.
    assert not set(push) & {"paths", "paths-ignore", "branches-ignore", "tags"}


def test_runs_on_pull_requests():
    assert "pull_request" in load()["on"]


def test_runs_every_test_file_but_the_paid_one():
    pytest_lines = [line for line in run_lines(load()) if "pytest" in line]
    assert pytest_lines == ["uv run pytest --ignore=tests/test_extract.py"]


def test_uses_the_lock_file():
    assert "uv sync --locked" in run_lines(load())


def test_no_secrets_and_no_provider_keys():
    text = WORKFLOW.read_text()
    assert "secrets." not in text
    env = load()["jobs"]["test"]["env"]
    for names, _, _ in PROVIDERS.values():
        for name in names:
            assert env.get(name) == "", f"{name} must be set empty in CI"
