"""Run the selected upstream monitor against real kind-backed GitHub Actions jobs."""

import hashlib
import logging
import re
import sys
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

import yaml
from kind_load_cluster import (
    LABEL,
    REPO,
    STATE,
    UPSTREAM,
    WORKERS,
    get,
    guard,
    runner_nodes,
    shared,
)

SOURCE = UPSTREAM / "integration-tests/load-test/scripts/python"
sys.path[:0] = [str(SOURCE), str(UPSTREAM / "integration-tests/scripts/python")]
import load_test_monitor as monitor  # noqa: E402
from distribution import RunnerAllocation  # noqa: E402
from workflow_generator import generate_workflow  # noqa: E402

PREFIX = "osdc-load-test-kind-"
# Matrix size, controlled work (seconds), upstream monitor timeout (minutes).
CASES = {
    "normal": (12, 50, 20),
    "stall": (3, 780, 25),
    "timeout": (6, 480, 5),
    "failure": (6, 155, 15),
}


def source_info():
    path = Path(monitor.__file__).resolve()
    if path != SOURCE / "load_test_monitor.py":
        raise ValueError(f"Unexpected monitor import: {path}")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def workflow(scenario, key, image, arch, base):
    count, seconds, _ = CASES[scenario]
    allocation = RunnerAllocation(LABEL, count, count, 1.0, False, arch == "arm64", 0)
    doc = yaml.safe_load(generate_workflow([allocation], "", f"kind-{key}"))
    # PyYAML reads the unquoted YAML 1.1 key 'on' as True.
    doc.pop(True, None)
    doc["on"] = {"pull_request": {"branches": [base]}}
    doc["permissions"] = {"contents": "read"}
    job = doc["jobs"][f"load-{LABEL}"]
    job["container"]["image"] = image
    job["strategy"]["max-parallel"] = 3
    job["timeout-minutes"] = 20 if scenario == "stall" else 10
    # Use a controlled duration instead of downloading the PyTorch repository.
    job["steps"] = [s for s in job["steps"] if "uses" not in s]
    if scenario == "failure":
        job["steps"].append({"name": "Intentional failure", "if": "matrix.index == 1", "run": "exit 1"})
    job["steps"].append({"name": "Controlled workload", "run": f"sleep {seconds}"})
    return yaml.safe_dump(doc, sort_keys=False), allocation


@contextmanager
def capture(directory):
    logger = monitor.log
    previous = monitor.CANARY_REPO, logger.level
    with closing(logging.FileHandler(directory / "monitor.log")) as handler:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        monitor.CANARY_REPO = REPO
        logger.setLevel(logging.INFO)
        try:
            yield
        finally:
            logger.removeHandler(handler)
            monitor.CANARY_REPO, level = previous
            logger.setLevel(level)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def validate(scenario, result, run_data, jobs, nodes, log):
    count = CASES[scenario][0]
    names = {f"load-{LABEL} ({i})" for i in range(1, count + 1)}
    require(
        result.run_ids == [run_data["id"]] and result.total_expected == count,
        "Wrong upstream run or total",
    )
    require(result.timed_out == (scenario == "timeout"), "Unexpected timeout result")
    require(len(jobs) == len({j["id"] for j in jobs}), "Duplicate GitHub jobs")
    require(all(j["name"] in names for j in jobs), "Unexpected job name")
    assigned = {j["runner_name"] for j in jobs if j.get("runner_name")}
    require(
        assigned and assigned <= nodes.keys(),
        "Runner does not belong to the load-test workers",
    )
    samples = re.findall(
        r"Jobs: (\d+)/(\d+) completed .*?, (\d+) running, (\d+) queued, (\d+) other pending, (\d+) unobserved",
        log,
    )
    require(len(samples) >= 2, "Missing progress samples")
    for row in samples:
        done, total, running, queued, other, unseen = map(int, row)
        require(
            total == count == done + running + queued + other + unseen,
            "Progress counts do not balance",
        )
    require(any(int(row[2]) > 0 for row in samples), "No running jobs observed")
    warnings = log.count("No new job completions observed for")
    require(warnings == int(scenario == "stall"), "Unexpected stall warning count")
    if scenario in ("stall", "timeout"):
        require(f"Outstanding: {LABEL} in_progress=" in log, "Missing outstanding jobs")
        require(
            any(f"status=in_progress runner={runner}" in log for runner in assigned),
            "Missing real runner detail",
        )
    if scenario == "timeout":
        require(
            "Timeout reached after" in log and "Last progress sample was" in log,
            "Missing timeout snapshot",
        )
        require(
            run_data["status"] != "completed" and any(j["status"] == "in_progress" for j in jobs),
            "Expected live work before cancellation",
        )
        return
    conclusion = "failure" if scenario == "failure" else "success"
    require(run_data["conclusion"] == conclusion, "Wrong workflow conclusion")
    require(
        len(jobs) == count and {j["name"] for j in jobs} == names,
        "Incomplete job matrix",
    )
    require(
        all(j["runner_name"] and j["status"] == "completed" for j in jobs),
        "Unassigned or incomplete job",
    )
    expected = Counter(
        (
            name,
            "failure" if scenario == "failure" and name.endswith(" (1)") else "success",
        )
        for name in names
    )
    require(
        Counter((j["name"], j["conclusion"]) for j in jobs) == expected,
        "Wrong GitHub job results",
    )
    require(
        Counter((j.name, j.conclusion) for j in result.jobs if j.runner_type == LABEL) == expected
        and result.completed_jobs == count,
        "Upstream collector disagrees with GitHub",
    )
    if scenario == "failure":
        require(
            "failure=1" in log
            and any(
                step["name"] == "Intentional failure" and step["conclusion"] == "failure"
                for job in jobs
                for step in job["steps"]
            ),
            "Missing deliberate failure",
        )
    if scenario == "normal":
        require(
            any(0 < int(row[0]) < count for row in samples),
            "Missing intermediate completions",
        )


def cleanup(record):
    key = record["run_key"]
    branch = record.get("branch")
    require(
        record["repo"] == REPO and re.fullmatch("[0-9a-f]{32}", key) and branch == PREFIX + key,
        "Refusing foreign recovery record",
    )
    refs = f"git/matching-refs/heads/{branch}"
    for ref in shared.api(refs):
        if ref["ref"] == f"refs/heads/{branch}":
            require(
                ref["object"]["sha"] == record["sha"],
                "Temporary branch changed ownership",
            )
    if record.get("pr"):
        pr = shared.api(f"pulls/{record['pr']}")
        require(
            pr["head"]["ref"] == branch and pr["head"]["sha"] == record["sha"],
            "Wrong PR head",
        )

    def discover():
        return shared.api(f"actions/runs?branch={branch}&per_page=100")["workflow_runs"]

    runs = discover()
    if not runs and record.get("pr") and not record.get("run_ids"):
        # A failure just after PR creation can race GitHub's workflow indexing.
        try:
            runs = shared.wait_for("workflow discovery", discover, timeout=45, interval=5)
        except TimeoutError:
            runs = []
    require(all(r["head_sha"] == record["sha"] for r in runs), "Unexpected workflow commit")
    record["run_ids"] = sorted({r["id"] for r in runs} | set(record.get("run_ids", [])))
    for run_id in set(record["run_ids"]) - {r["id"] for r in runs}:
        run_data = shared.api(f"actions/runs/{run_id}")
        require(
            run_data["head_sha"] == record["sha"] and run_data["head_branch"] == branch,
            "Unexpected recovery run",
        )
    shared.cleanup_github(record, state=STATE)
    record["cleanup_complete"] = False
    try:
        require(not shared.api(refs), "Branch still present")
        require(
            all(r["id"] in record["run_ids"] for r in discover()),
            "Late workflow discovered. Run just kind-load-cleanup-github",
        )
        if record.get("pr"):
            require(
                shared.api(f"pulls/{record['pr']}")["state"] == "closed",
                "PR still open",
            )
        record["conclusions"] = {}
        for run_id in record["run_ids"]:
            final = shared.api(f"actions/runs/{run_id}")
            require(final["status"] == "completed", "Workflow still active")
            record["conclusions"][str(run_id)] = final["conclusion"]
        record["cleanup_complete"] = True
    finally:
        shared.write_json(STATE / "github-run.json", record)


def run(scenario):
    guard()
    scale = get("autoscalingrunnerset", LABEL, "-n", "arc-runners")["spec"]
    require(
        scale["runnerScaleSetName"] == LABEL
        and scale["maxRunners"] == 3
        and scale["githubConfigUrl"] == f"https://github.com/{REPO}",
        "Unexpected ARC profile",
    )
    image = next(c["image"] for c in scale["template"]["spec"]["containers"] if c["name"] == "runner")
    arch = get("node", min(WORKERS))["metadata"]["labels"]["kubernetes.io/arch"]
    key = uuid.uuid4().hex
    directory = STATE / f"{scenario}-{key}"
    directory.mkdir()
    base = shared.api("")["default_branch"]
    content, allocation = workflow(scenario, key, image, arch, base)
    (directory / "workflow.yaml").write_text(content)
    record = {
        "repo": REPO,
        "run_key": key,
        "scenario": scenario,
        "run_ids": [],
        "cleanup_complete": False,
    }
    report = {
        "scenario": scenario,
        "source": source_info(),
        "github": record,
        "passed": False,
    }
    print(f"Evidence: {directory} | {report['source']}")
    try:
        try:
            shared.prepare_pr(key, content, base, record, state=STATE, prefix=PREFIX)
            created = shared.api(f"pulls/{record['pr']}")["created_at"]
            with capture(directory):
                result = monitor.wait_for_load_test(
                    record["branch"],
                    datetime.fromisoformat(created),
                    [allocation],
                    timeout_minutes=CASES[scenario][2],
                )
            report["result"] = asdict(result)
            require(len(result.run_ids) == 1, "Expected exactly one workflow")
            endpoint = f"actions/runs/{result.run_ids[0]}"
            data = shared.api(endpoint)
            require(data["head_sha"] == record["sha"], "Wrong workflow commit")
            record["run_ids"] = result.run_ids
            shared.write_json(STATE / "github-run.json", record)
            report["run_url"] = data["html_url"]
            report["jobs"] = shared.api(f"{endpoint}/jobs?per_page=100")["jobs"]
            report["runner_nodes"] = runner_nodes()
            validate(
                scenario,
                result,
                data,
                report["jobs"],
                report["runner_nodes"],
                (directory / "monitor.log").read_text(),
            )
        finally:
            if record.get("branch"):
                cleanup(record)
        if scenario == "timeout":
            require(
                record["conclusions"].get(str(result.run_ids[0])) == "cancelled",
                "Timeout run not cancelled",
            )
        require(source_info() == report["source"], "Upstream monitor changed during test")
        report["passed"] = True
        print(f"PASS {scenario}: {report['run_url']}")
    except BaseException as exc:
        report["error"] = str(exc)
        raise
    finally:
        report["finished_at"] = datetime.now(UTC).isoformat()
        shared.write_json(directory / "report.json", report)
