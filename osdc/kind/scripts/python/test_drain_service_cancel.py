"""Check generated Actions semantics before publishing a temporary workflow."""

import subprocess

import drain_service_cancel as module
import pytest
import yaml
from drain_test_run import is_canary_run


def test_workflow_preserves_formal_cancel_and_recovery_conditions(tmp_path):
    source = module.formal_job()
    workflow = yaml.safe_load(module.generate_workflow("abc123", tmp_path, ["dedicated-drain", "dedicated-next"]))
    assert is_canary_run(workflow)
    job = workflow["jobs"]["drain"]
    assert "!cancelled() && !failure()" in job["if"]
    assert "always()" not in job["if"]
    assert "inputs.cluster" not in job["if"]
    assert job["timeout-minutes"] == source["timeout-minutes"]
    for step_id in ("drain", "restore"):
        expected = next(s for s in source["steps"] if s.get("id") == step_id)
        actual = next(s for s in job["steps"] if s.get("id") == step_id)
        assert actual["if"] == expected["if"]
        assert actual["timeout-minutes"] == expected["timeout-minutes"]
        assert actual["env"]["CLUSTER"] == module.kind.LOCAL_CLUSTER
        assert "${{ runner.temp }}" in actual["env"]["OSDC_DRAIN_RECOVERY_FILE"]
        assert actual["env"]["OSDC_DRAIN_RECOVERY_FILE"] == expected["env"]["RECOVERY_FILE"]
        assert '--recovery-file "$RECOVERY_FILE"' in expected["run"]
        assert actual["env"]["OSDC_DRAIN_TEST_LIVE"] == expected["env"]["OSDC_DRAIN_TEST_LIVE"]
    assert "env" not in job
    assert job["runs-on"] == ["dedicated-drain"]
    follow = workflow["jobs"]["successor"]
    assert follow["runs-on"] == ["dedicated-next"]
    assert follow["concurrency"] == job["concurrency"]
    assert follow["concurrency"]["cancel-in-progress"] is False
    assert "synchronize" in follow["if"]
    assert "opened" in job["if"]
    assert "meta-staging" not in job["concurrency"]["group"]


@pytest.mark.parametrize("cluster", ["meta-staging-aws-uw1", "meta-staging-aws-ue1", "future-staging"])
def test_workflow_adapts_cluster_boundary_and_preserves_other_conditions(tmp_path, monkeypatch, cluster):
    source = module.formal_job()
    source["if"] = "${{ inputs.cluster == '" + cluster + "' && !cancelled() && !failure() && success() }}"
    monkeypatch.setattr(module, "formal_job", lambda: source)
    workflow = yaml.safe_load(module.generate_workflow("abc123", tmp_path, ["drain", "next"]))
    assert workflow["jobs"]["drain"]["if"] == (
        "${{ !cancelled() && !failure() && success() && github.event.action == 'opened' }}"
    )


@pytest.mark.parametrize("condition", ["${{ always() }}", "${{ inputs.cluster != 'other' && success() }}"])
def test_workflow_refuses_unknown_cluster_condition(tmp_path, monkeypatch, condition):
    source = module.formal_job()
    source["if"] = condition
    monkeypatch.setattr(module, "formal_job", lambda: source)
    with pytest.raises(ValueError, match="Unsupported formal drain job cluster condition"):
        module.generate_workflow("abc123", tmp_path, ["drain", "next"])


@pytest.mark.parametrize("argument", ["$RECOVERY_FILE", "${RECOVERY_FILE}", "${{ runner.temp }}/recovery.json"])
def test_recovery_path_resolves_step_environment(argument):
    path = "${{ runner.temp }}/recovery.json"
    assert (
        module.recovery_path({"run": f'command --recovery-file "{argument}"', "env": {"RECOVERY_FILE": path}}) == path
    )


@pytest.mark.parametrize("path", [None, "", "$UNKNOWN", "${RUNNER_TEMP}/recovery.json"])
def test_recovery_path_refuses_unresolved_environment(path):
    with pytest.raises(ValueError, match="must resolve from step env"):
        module.recovery_path({"run": 'command --recovery-file "$RECOVERY_FILE"', "env": {"RECOVERY_FILE": path}})


def test_workflow_refuses_different_restore_path(tmp_path, monkeypatch):
    source = module.formal_job()
    next(s for s in source["steps"] if s.get("id") == "restore")["env"]["RECOVERY_FILE"] = "different.json"
    monkeypatch.setattr(module, "formal_job", lambda: source)
    with pytest.raises(ValueError, match="paths differ"):
        module.generate_workflow("abc123", tmp_path, ["drain", "next"])


def test_generated_shell_handles_paths_with_spaces(tmp_path):
    workflow = yaml.safe_load(module.generate_workflow("abc123", tmp_path / "with space", ["drain", "next"]))
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)
            assert "'" in step["run"]
    assert "secrets." not in module.generate_workflow("abc123", tmp_path, ["drain", "next"])
    assert "inputs.cluster" not in module.generate_workflow("abc123", tmp_path, ["drain", "next"])


def test_workflow_refuses_missing_formal_recovery_argument(tmp_path, monkeypatch):
    source = module.formal_job()
    drain = next(step for step in source["steps"] if step.get("id") == "drain")
    drain["run"] = "just drain-test example"
    monkeypatch.setattr(module, "formal_job", lambda: source)
    with pytest.raises(ValueError, match="missing its recovery-file argument"):
        module.generate_workflow("abc123", tmp_path, ["drain", "next"])


def test_successor_refuses_lock_release_without_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("OSDC_DRAIN_RECOVERY_FILE", str(tmp_path / "intent.json"))
    with pytest.raises(RuntimeError, match="lock released before recovery"):
        module.worker("successor", tmp_path, "abc123")
    assert (tmp_path / "successor-start.json").exists()
    assert not (tmp_path / "successor-finished.json").exists()
