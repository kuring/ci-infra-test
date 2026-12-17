"""Exercise the real monitor import, adapter assertions and recovery without network access."""

import json
from unittest.mock import Mock

import kind_load_monitor as adapter
import pytest
import yaml
from kind_load_monitor import LABEL, REPO, monitor


@pytest.mark.parametrize("scenario", adapter.CASES)
def test_generated_workflow(scenario):
    text, allocation = adapter.workflow(scenario, "abc", "pinned", "amd64", "main")
    doc = yaml.safe_load(text)
    assert doc["name"] == "OSDC Load Test (kind-abc)"
    assert doc["on"] == {"pull_request": {"branches": ["main"]}}
    assert doc["permissions"] == {"contents": "read"}
    job = doc["jobs"][f"load-{LABEL}"]
    count, seconds, minutes = adapter.CASES[scenario]
    assert job["runs-on"] == LABEL
    assert monitor.parse_runner_type(f"load-{LABEL} (1)") == allocation.osdc_label
    assert allocation.job_count == count
    assert job["strategy"] == {
        "matrix": {"index": list(range(1, count + 1))},
        "max-parallel": 3,
        "fail-fast": False,
    }
    assert job["container"]["image"] == "pinned"
    assert job["steps"][-1]["run"] == f"sleep {seconds}"
    assert any(s["run"] == "exit 1" for s in job["steps"]) == (scenario == "failure")
    assert job["timeout-minutes"] * 60 > seconds
    if scenario == "stall":
        assert seconds > monitor.STALL_INTERVAL + monitor.PROGRESS_INTERVAL
    assert (minutes * 60 < seconds) == (scenario == "timeout")


def test_import_and_exception_restoration(tmp_path, monkeypatch):
    before = (monitor.CANARY_REPO, monitor.log.level, list(monitor.log.handlers))
    assert adapter.source_info()["path"] == str(adapter.SOURCE / "load_test_monitor.py")

    def fail():
        with adapter.capture(tmp_path):
            assert monitor.CANARY_REPO == REPO
            monitor.log.info("captured")
            raise RuntimeError

    with pytest.raises(RuntimeError):
        fail()
    assert "captured" in (tmp_path / "monitor.log").read_text()
    assert before == (monitor.CANARY_REPO, monitor.log.level, monitor.log.handlers)
    monkeypatch.setattr(adapter, "SOURCE", tmp_path)
    with pytest.raises(ValueError, match="Unexpected monitor"):
        adapter.source_info()


def fixture_data(scenario):
    count = adapter.CASES[scenario][0]
    timeout = scenario == "timeout"
    jobs = []
    for index in range(1, count + 1):
        failure = index == 1 and scenario == "failure"
        jobs.append(
            {
                "id": index,
                "name": f"load-{LABEL} ({index})",
                "runner_name": f"{LABEL}-{index}",
                "steps": [{"name": "Intentional failure", "conclusion": "failure"}] if failure else [],
                "status": "in_progress" if timeout else "completed",
                "conclusion": None if timeout else ("failure" if failure else "success"),
            }
        )
    run = {
        "id": 42,
        "head_sha": "commit",
        "html_url": "run-url",
        "status": "in_progress" if timeout else "completed",
        "conclusion": None if timeout else ("failure" if scenario == "failure" else "success"),
    }
    result = monitor.LoadTestResults(
        count,
        count,
        timeout,
        300,
        [monitor.JobResult(j["name"], j["conclusion"], LABEL) for j in jobs],
        [42],
    )
    nodes = {j["runner_name"]: "worker" for j in jobs}
    log = f"Jobs: 0/{count} completed (none), 3 running, 0 queued, 0 other pending, {count - 3} unobserved\n"
    done = int(scenario in ("failure", "normal"))
    log += f"Jobs: {done}/{count} completed ({'failure=1' if scenario == 'failure' else 'none'}), 3 running, 0 queued, 0 other pending, {count - 3 - done} unobserved\n"
    if scenario in ("stall", "timeout"):
        log += f"Outstanding: {LABEL} in_progress=3\nJob 1: load-{LABEL} (1) status=in_progress runner={LABEL}-1\n"
        log += (
            "Timeout reached after 5m00s\nLast progress sample was 1m00s ago"
            if timeout
            else "No new job completions observed for 10m00s"
        )
    return result, run, jobs, nodes, log


@pytest.mark.parametrize("scenario", adapter.CASES)
def test_contract_rejects_false_positives(scenario):
    result, run, jobs, nodes, log = fixture_data(scenario)
    adapter.validate(scenario, result, run, jobs, nodes, log)
    with pytest.raises(ValueError, match="workers"):
        adapter.validate(scenario, result, run, jobs, {}, log)
    with pytest.raises(ValueError, match="samples"):
        adapter.validate(scenario, result, run, jobs, nodes, "")
    with pytest.raises(ValueError, match="balance"):
        adapter.validate(scenario, result, run, jobs, nodes, log.replace("3 running", "6 running"))
    if scenario == "stall":
        log *= 2
    elif scenario == "failure":
        jobs[0]["steps"] = []
    elif scenario == "timeout":
        log = log.replace("Last progress sample was", "")
    else:
        result.jobs.pop()
    with pytest.raises(ValueError, match=r"stall warning|deliberate failure|timeout snapshot|collector"):
        adapter.validate(scenario, result, run, jobs, nodes, log)


def recovery():
    return {
        "repo": REPO,
        "branch": adapter.PREFIX + "a" * 32,
        "run_key": "a" * 32,
        "pr": 123,
        "sha": "commit",
        "run_ids": [],
        "cleanup_complete": False,
    }


def test_cleanup_discovers_late_run(tmp_path, monkeypatch):
    record = recovery()
    run = {"id": 42, "head_sha": "commit"}
    api = Mock(
        side_effect=[
            [{"ref": f"refs/heads/{record['branch']}", "object": {"sha": "commit"}}],
            {"head": {"ref": record["branch"], "sha": "commit"}},
            {"workflow_runs": []},
            {"workflow_runs": [run]},
            [],
            {"workflow_runs": [run]},
            {"state": "closed"},
            {"status": "completed", "conclusion": "cancelled"},
        ]
    )
    monkeypatch.setattr(adapter, "STATE", tmp_path)
    monkeypatch.setattr(adapter.shared, "api", api)
    cleanup = Mock()
    monkeypatch.setattr(adapter.shared, "cleanup_github", cleanup)
    adapter.cleanup(record)
    cleanup.assert_called_once_with(record, state=tmp_path)
    assert record["run_ids"] == [42]
    assert record["conclusions"] == {"42": "cancelled"}
    assert json.loads((tmp_path / "github-run.json").read_text())["cleanup_complete"]


def test_cleanup_never_deletes_foreign_branch(monkeypatch):
    record = recovery()
    api = Mock(return_value=[{"ref": f"refs/heads/{record['branch']}", "object": {"sha": "foreign"}}])
    monkeypatch.setattr(adapter.shared, "api", api)
    with pytest.raises(ValueError, match="ownership"):
        adapter.cleanup(record)
    with pytest.raises(ValueError, match="foreign"):
        adapter.cleanup(dict(record, branch="main"))
    api.assert_called_once()


def test_no_run_and_already_deleted_ref(tmp_path, monkeypatch):
    record = recovery()
    responses = [
        [],
        {"head": {"ref": record["branch"], "sha": record["sha"]}},
        {"workflow_runs": []},
        {"state": "closed"},
        RuntimeError("gh: Reference does not exist (HTTP 422)"),
        [],
        {"workflow_runs": []},
        {"state": "closed"},
    ]
    monkeypatch.setattr(adapter, "STATE", tmp_path)
    monkeypatch.setattr(adapter.shared, "api", Mock(side_effect=responses))
    monkeypatch.setattr(adapter.shared, "wait_for", Mock(side_effect=TimeoutError))
    adapter.cleanup(record)
    assert record["cleanup_complete"]
    assert record["run_ids"] == []


def test_cleanup_rechecks_recorded_run_and_refuses_late_job(tmp_path, monkeypatch):
    record = recovery()
    record.pop("pr")
    record["run_ids"] = [42]
    monkeypatch.setattr(adapter, "STATE", tmp_path)
    monkeypatch.setattr(adapter.shared, "cleanup_github", Mock())
    monkeypatch.setattr(
        adapter.shared,
        "api",
        Mock(
            side_effect=[
                [],
                {"workflow_runs": []},
                {"head_branch": record["branch"], "head_sha": "commit"},
                [],
                {"workflow_runs": [{"id": 43}]},
            ]
        ),
    )
    with pytest.raises(ValueError, match="Late workflow"):
        adapter.cleanup(record)
    assert not json.loads((tmp_path / "github-run.json").read_text())["cleanup_complete"]


@pytest.mark.parametrize("scenario", ["normal", "timeout"])
def test_run_saves_evidence(tmp_path, monkeypatch, scenario):
    result, run, jobs, nodes, log = fixture_data(scenario)
    scale = {
        "runnerScaleSetName": LABEL,
        "maxRunners": 3,
        "githubConfigUrl": f"https://github.com/{REPO}",
        "template": {"spec": {"containers": [{"name": "runner", "image": "pinned"}]}},
    }
    monkeypatch.setattr(adapter, "STATE", tmp_path)
    monkeypatch.setattr(adapter, "guard", Mock())
    monkeypatch.setattr(
        adapter,
        "get",
        Mock(
            side_effect=[
                {"spec": scale},
                {"metadata": {"labels": {"kubernetes.io/arch": "amd64"}}},
            ]
        ),
    )
    monkeypatch.setattr(adapter, "runner_nodes", lambda: nodes)
    monkeypatch.setattr(
        adapter.shared,
        "api",
        Mock(
            side_effect=[
                {"default_branch": "main"},
                {"created_at": "2026-01-01T00:00:00Z"},
                run,
                {"jobs": jobs},
            ]
        ),
    )

    def prepare(key, content, base, record, *, state, prefix):
        record.update(branch=prefix + key, sha="commit", pr=123)

    def wait(branch, created, allocations, timeout_minutes):
        assert monitor.CANARY_REPO == REPO
        assert created.tzinfo
        assert timeout_minutes == adapter.CASES[scenario][2]
        monitor.log.info(log)
        return result

    monkeypatch.setattr(adapter.shared, "prepare_pr", prepare)
    monkeypatch.setattr(monitor, "wait_for_load_test", wait)
    monkeypatch.setattr(
        adapter,
        "cleanup",
        lambda record: record.update(
            cleanup_complete=True,
            conclusions={"42": "cancelled" if scenario == "timeout" else "success"},
        ),
    )
    adapter.run(scenario)
    report = json.loads(next(tmp_path.glob("*/report.json")).read_text())
    assert report["passed"]
    assert report["github"]["cleanup_complete"]
    assert report["result"]["timed_out"] == (scenario == "timeout")


def test_preparation_failure_preserves_report(tmp_path, monkeypatch):
    scale = {
        "runnerScaleSetName": LABEL,
        "maxRunners": 3,
        "githubConfigUrl": f"https://github.com/{REPO}",
        "template": {"spec": {"containers": [{"name": "runner", "image": "pinned"}]}},
    }
    monkeypatch.setattr(adapter, "STATE", tmp_path)
    monkeypatch.setattr(adapter, "guard", Mock())
    monkeypatch.setattr(
        adapter,
        "get",
        Mock(
            side_effect=[
                {"spec": scale},
                {"metadata": {"labels": {"kubernetes.io/arch": "amd64"}}},
            ]
        ),
    )
    monkeypatch.setattr(adapter.shared, "api", Mock(return_value={"default_branch": "main"}))
    monkeypatch.setattr(adapter.shared, "prepare_pr", Mock(side_effect=RuntimeError("No PR created")))
    with pytest.raises(RuntimeError, match="No PR created"):
        adapter.run("stall")
    report = json.loads(next(tmp_path.glob("*/report.json")).read_text())
    assert not report["passed"]
    assert report["error"] == "No PR created"
