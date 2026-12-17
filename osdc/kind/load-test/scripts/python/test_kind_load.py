"""Cluster and CLI isolation tests. No access to a real kubeconfig or GitHub."""

import json
import sys
from unittest.mock import Mock

import kind_load as cli
import kind_load_cluster as cluster
import kind_load_monitor as adapter
import pytest
import yaml


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setattr(cluster, "STATE", tmp_path)
    monkeypatch.setattr(cli, "STATE", tmp_path)
    monkeypatch.setattr(cluster, "KUBE", tmp_path / "kubeconfig")
    monkeypatch.setattr(cluster.shared, "command", Mock(return_value=cluster.CONTEXT))
    monkeypatch.setattr(cluster.shared, "api", Mock(return_value={"permissions": {"admin": True}}))
    monkeypatch.setenv("GH_TOKEN", "test-only")
    monkeypatch.delenv("KIND_LOAD_TOKEN_FILE", raising=False)
    return tmp_path


def test_cluster_kubeconfig(local):
    cluster.shared.command.return_value = '{"items": []}'
    assert cluster.get("pods") == {"items": []}
    args = cluster.shared.command.call_args.args[0]
    assert args[1:5] == [
        "--kubeconfig",
        str(cluster.KUBE),
        "--context",
        "kind-osdc-load-local",
    ]
    assert args[-2:] == ["-o", "json"]


def test_guards(local, monkeypatch):
    spec = yaml.safe_load((cluster.LOCAL / "load-test/kubernetes/kind.yaml").read_text())
    names = [cluster.CLUSTER + "-control-plane", *sorted(cluster.WORKERS)]
    nodes = [
        {
            "metadata": {"name": name, "labels": dict(node["labels"])},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        for name, node in zip(names, spec["nodes"], strict=True)
    ]
    monkeypatch.setattr(cluster, "get", lambda *_: {"items": nodes})
    cluster.guard()
    nodes[1]["status"]["conditions"][0]["status"] = "False"
    with pytest.raises(ValueError, match="Ready"):
        cluster.guard()
    nodes[1]["metadata"]["labels"]["node-fleet"] = "kind-slow"
    with pytest.raises(ValueError, match="fleet"):
        cluster.guard()
    nodes[1]["metadata"]["labels"].clear()
    with pytest.raises(ValueError, match="ownership"):
        cluster.guard()
    nodes.pop()
    with pytest.raises(ValueError, match="nodes"):
        cluster.guard()
    cluster.shared.command.return_value = "kind-osdc-drain-local"
    with pytest.raises(ValueError, match="context"):
        cluster.delete()
    assert not any("uninstall" in c.args[0] for c in cluster.shared.command.call_args_list)


@pytest.mark.parametrize("existing", [True, False])
def test_create_delete(local, monkeypatch, existing):
    def command(args):
        if args[:3] == ["kind", "get", "clusters"]:
            return cluster.CLUSTER if existing else "osdc-drain-local"
        if args[0] == "kind":
            assert cluster.CLUSTER in args
            assert str(cluster.KUBE) in args
            cluster.KUBE.touch()
        return None

    cluster.shared.command.side_effect = command
    monkeypatch.setattr(cluster, "guard", Mock())
    cluster.create()
    assert cluster.KUBE.stat().st_mode & 0o777 == 0o600
    cluster.delete()
    calls = cluster.shared.command.call_args_list
    assert calls[1].args[0][1] == ("export" if existing else "create")
    assert "uninstall" in calls[-2].args[0]
    assert cluster.LABEL in calls[-2].args[0]
    assert "delete" in calls[-1].args[0]


def test_runner_nodes_filters(local, monkeypatch):
    name = cluster.LABEL + "-abc"
    worker = min(cluster.WORKERS)

    def event(pod, node):
        return {
            "reason": "Scheduled",
            "involvedObject": {"kind": "Pod", "name": pod},
            "message": f"Successfully assigned arc-runners/{pod} to {node}",
        }

    monkeypatch.setattr(
        cluster,
        "get",
        Mock(
            side_effect=[
                {"items": [{"metadata": {"name": name}, "spec": {"nodeName": worker}}]},
                {
                    "items": [
                        event(name + "2", worker),
                        event("foreign", worker),
                        event(name + "3", "foreign"),
                    ]
                },
            ]
        ),
    )
    assert cluster.runner_nodes() == {name: worker, name + "2": worker}


def test_token_file(local, monkeypatch):
    token = local / "token"
    token.write_text("test-only")
    monkeypatch.setenv("KIND_LOAD_TOKEN_FILE", str(token))
    token.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        cluster.authenticate()
    token.chmod(0o600)
    cluster.authenticate()


def test_install(local, monkeypatch):
    monkeypatch.setattr(cluster, "guard", Mock())
    monkeypatch.setattr(cluster, "get", Mock(return_value={"items": [{}]}))
    monkeypatch.setenv("OSDC_KIND_ARC_PUBLIC_IMAGES", "true")
    controller = yaml.safe_load((cluster.LOCAL / "helm/controller.yaml").read_text())
    version = controller["image"]["tag"]

    def command(args, **kwargs):
        assert "test-only" not in str(args)
        if args[:2] == ["helm", "pull"]:
            directory = local / "charts" / args[2].split("/")[-1]
            directory.mkdir()
            (directory / "Chart.yaml").write_text(f"version: {version}")
        return "ok"

    cluster.shared.command.side_effect = command
    cluster.install_arc()
    installs = [call for call in cluster.shared.command.call_args_list if "upgrade" in call.args[0]]
    assert len(installs) == 2
    assert all(cluster.CONTEXT in call.args[0] for call in installs)
    values = yaml.safe_load(installs[-1].kwargs["input"])
    assert values["runnerScaleSetName"] == "osdc-kind-load"
    assert values["maxRunners"] == 3
    assert values["minRunners"] == 0
    assert values["template"]["spec"]["nodeSelector"] == {"node-fleet": "kind-load"}
    assert "test-only" not in installs[-1].kwargs["input"]
    (local / "charts/gha-runner-scale-set-controller/Chart.yaml").write_text("version: unexpected")
    with pytest.raises(ValueError, match="version mismatch"):
        cluster.install_arc()
    cluster.shared.api.return_value = {"permissions": {}}
    with pytest.raises(ValueError, match="administration"):
        cluster.install_arc()


def test_dispatch_and_recovery(local, monkeypatch):
    monkeypatch.setattr(cli.os, "umask", Mock())
    monkeypatch.setattr(cli.signal, "signal", Mock())
    monkeypatch.setattr(cluster, "guard", Mock())
    monkeypatch.setattr(adapter, "run", Mock())
    monkeypatch.setattr(adapter, "cleanup", Mock())
    monkeypatch.setattr(sys, "argv", ["kind_load.py", "guard"])
    cli.main()
    cluster.guard.assert_called_once()
    sys.argv = ["kind_load.py", "test", "all"]
    cli.main()
    assert [c.args[0] for c in adapter.run.call_args_list] == list(adapter.CASES)
    record = {"cleanup_complete": False}
    (local / "github-run.json").write_text(json.dumps(record))
    with pytest.raises(SystemExit):
        cli.main()
    sys.argv = ["kind_load.py", "cleanup-github"]
    cli.main()
    adapter.cleanup.assert_called_once_with(record)
    with pytest.raises(KeyboardInterrupt):
        cli.interrupted(None, None)
