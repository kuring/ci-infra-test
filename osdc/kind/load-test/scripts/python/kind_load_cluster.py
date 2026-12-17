"""Dedicated kind cluster. Never use the user's default kubectl context."""

import base64
import json
import os
import sys
from pathlib import Path

import yaml

LOCAL = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(LOCAL / "slow-tests/scripts/python"))
import kind_slow as shared  # noqa: E402
from kind_slow_config import REPO, runner_values  # noqa: E402

UPSTREAM = Path(os.environ["OSDC_UPSTREAM"]).resolve()
STATE = LOCAL / ".state/load-test"
KUBE = STATE / "kubeconfig"
CLUSTER = "osdc-load-local"
CONTEXT = f"kind-{CLUSTER}"
LABEL = "osdc-kind-load"
POOL = "kind-load"
WORKERS = {f"{CLUSTER}-worker", f"{CLUSTER}-worker2"}
HELM = ["helm", "--kubeconfig", str(KUBE), "--kube-context", CONTEXT]
SELECTOR = f"actions.github.com/scale-set-name={LABEL},app.kubernetes.io/component=runner-scale-set-listener"


def kube(*args, **kwargs):
    return shared.command(
        [
            "kubectl",
            "--kubeconfig",
            str(KUBE),
            "--context",
            CONTEXT,
            "--request-timeout=30s",
            *args,
        ],
        **kwargs,
    )


def get(*args):
    return json.loads(kube("get", *args, "-o", "json"))


def guard():
    if shared.command(["kubectl", "--kubeconfig", str(KUBE), "config", "current-context"]).strip() != CONTEXT:
        raise ValueError("Wrong load-test context")
    nodes = get("nodes")["items"]
    if {n["metadata"]["name"] for n in nodes} != WORKERS | {f"{CLUSTER}-control-plane"}:
        raise ValueError("Unexpected load-test nodes")
    for node in nodes:
        meta = node["metadata"]
        labels = meta["labels"]
        if labels.get("osdc.io/load-kind") != "true" or meta.get("deletionTimestamp"):
            raise ValueError("Invalid load-test node ownership or deletion in progress")
        if meta["name"] in WORKERS and labels.get("node-fleet") != POOL:
            raise ValueError("Wrong worker fleet")
        if not any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"]["conditions"]):
            raise ValueError(f"Node not Ready: {meta['name']}")
    print(f"{CONTEXT}: 3 Ready nodes")


def create():
    if CLUSTER not in shared.command(["kind", "get", "clusters"]).splitlines():
        config = LOCAL / "load-test/kubernetes/kind.yaml"
        shared.command(
            [
                "kind",
                "create",
                "cluster",
                "--name",
                CLUSTER,
                "--config",
                str(config),
                "--kubeconfig",
                str(KUBE),
                "--wait",
                "180s",
            ]
        )
    elif not KUBE.exists():
        shared.command(
            [
                "kind",
                "export",
                "kubeconfig",
                "--name",
                CLUSTER,
                "--kubeconfig",
                str(KUBE),
            ]
        )
    KUBE.chmod(0o600)
    kube(
        "wait",
        "nodes",
        "--all",
        "--for=condition=Ready",
        "--timeout=180s",
        "--request-timeout=190s",
    )
    guard()


def authenticate():
    path = os.environ.get("KIND_LOAD_TOKEN_FILE")
    if path:
        token = Path(path)
        if token.is_symlink() or not token.is_file() or token.stat().st_mode & 0o077:
            raise ValueError("Use a regular owner-only GitHub token file")
        os.environ["GH_TOKEN"] = token.read_text().strip()
    os.environ["GH_TOKEN"] = shared.gh_env()["GH_TOKEN"]


def install_arc():
    guard()
    authenticate()
    if not shared.api("")["permissions"].get("admin"):
        raise ValueError(f"ARC installation requires administration on {REPO}")
    controller = yaml.safe_load((LOCAL / "helm/controller.yaml").read_text())
    image = shared.RUNNER_IMAGE
    if os.environ.get("OSDC_KIND_ARC_PUBLIC_IMAGES") == "true":
        controller["image"]["repository"] = "ghcr.io/jeanschmidt/gha-runner-scale-set-controller"
        image = "ghcr.io/actions/actions-runner:2.338.0"
    values = runner_values(image, label=LABEL, pool=POOL)
    values["githubConfigSecret"] = "osdc-load-github"
    values["template"]["spec"]["volumes"][0]["configMap"]["name"] = "osdc-load-job-template"
    job = {
        "apiVersion": "v1",
        "kind": "Pod",
        "spec": {
            "nodeSelector": {"node-fleet": POOL},
            "containers": [
                {
                    "name": "$job",
                    "resources": {
                        "requests": {"cpu": "150m", "memory": "128Mi"},
                        "limits": {"cpu": "1", "memory": "512Mi"},
                    },
                }
            ],
        },
    }
    for kind, name, data in (
        ("Namespace", "arc-runners", {}),
        (
            "Secret",
            "osdc-load-github",
            {"github_token": base64.b64encode(os.environ["GH_TOKEN"].encode()).decode()},
        ),
        ("ConfigMap", "osdc-load-job-template", {"pod.yaml": yaml.safe_dump(job)}),
    ):
        doc = {"apiVersion": "v1", "kind": kind, "metadata": {"name": name}}
        if data:
            doc["metadata"]["namespace"] = "arc-runners"
            doc["data"] = data
        kube("apply", "-f", "-", input=json.dumps(doc))
    for manifest in ("capacity-monitor-rbac.yaml", "priority-classes.yaml"):
        kube("apply", "-f", str(UPSTREAM / "modules/arc/kubernetes" / manifest))
    version = controller["image"]["tag"]
    (STATE / "charts").mkdir(exist_ok=True)
    for chart, release, namespace, settings in (
        ("gha-runner-scale-set-controller", "arc", "arc-systems", controller),
        ("gha-runner-scale-set", LABEL, "arc-runners", values),
    ):
        directory = STATE / "charts" / chart
        if not (directory / "Chart.yaml").exists():
            shared.command(
                [
                    "helm",
                    "pull",
                    f"oci://ghcr.io/jeanschmidt/actions-runner-controller-charts/{chart}",
                    "--version",
                    version,
                    "--untar",
                    "--untardir",
                    str(directory.parent),
                ]
            )
        if yaml.safe_load((directory / "Chart.yaml").read_text())["version"] != version:
            raise ValueError("ARC chart and image version mismatch")
        print(
            shared.command(
                [
                    *HELM,
                    "upgrade",
                    "--install",
                    release,
                    str(directory),
                    "-n",
                    namespace,
                    "--create-namespace",
                    "--wait",
                    "--timeout",
                    "5m",
                    "-f",
                    "-",
                ],
                input=yaml.safe_dump(settings),
            )
        )
    shared.wait_for(
        "ARC listener",
        lambda: len(get("pod", "-n", "arc-systems", "-l", SELECTOR)["items"]) == 1,
    )
    kube(
        "wait",
        "pod",
        "-n",
        "arc-systems",
        "-l",
        SELECTOR,
        "--for=condition=Ready",
        "--timeout=180s",
        "--request-timeout=190s",
    )
    print(f"{LABEL}: listener Ready")


def delete():
    guard()
    shared.command([*HELM, "uninstall", LABEL, "-n", "arc-runners", "--wait", "--ignore-not-found"])
    shared.command(["kind", "delete", "cluster", "--name", CLUSTER, "--kubeconfig", str(KUBE)])


def runner_nodes():
    # Scheduled events survive ephemeral pod deletion. Keep the node as independent evidence.
    pods = get("pods", "-n", "arc-runners")["items"]
    nodes = {p["metadata"]["name"]: p["spec"].get("nodeName") for p in pods}
    for event in get("events", "-n", "arc-runners")["items"]:
        obj = event.get("involvedObject", {})
        if event.get("reason") == "Scheduled" and obj.get("kind") == "Pod":
            nodes[obj["name"]] = event.get("message", "").split(" to ")[-1]
    return {name: node for name, node in nodes.items() if name.startswith(f"{LABEL}-") and node in WORKERS}
