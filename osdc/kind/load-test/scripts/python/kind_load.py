"""Serialize load-test operations and keep recovery records separate from slow-tests."""

import argparse
import fcntl
import json
import os
import signal

import kind_load_cluster as cluster
from kind_load_cluster import STATE

SCENARIOS = ("normal", "stall", "timeout", "failure")


def interrupted(signum, frame):
    raise KeyboardInterrupt


def main():
    actions = {
        "create": cluster.create,
        "install-arc": cluster.install_arc,
        "guard": cluster.guard,
        "delete": cluster.delete,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=[*actions, "cleanup-github", "test"])
    parser.add_argument("scenario", nargs="?", default="normal", choices=[*SCENARIOS, "all"])
    args = parser.parse_args()
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    STATE.chmod(0o700)
    signal.signal(signal.SIGTERM, interrupted)
    with (STATE / "operation.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = STATE / "github-run.json"
        record = json.loads(path.read_text()) if path.exists() else {}
        pending = record and not record.get("cleanup_complete")
        if pending and args.action in {"test", "delete", "install-arc"}:
            parser.error("Run just kind-load-cleanup-github first")
        if args.action in actions:
            actions[args.action]()
            return
        import kind_load_monitor as monitor

        cluster.authenticate()
        if args.action == "cleanup-github":
            if record:
                monitor.cleanup(record)
            return
        for scenario in SCENARIOS if args.scenario == "all" else [args.scenario]:
            monitor.run(scenario)


if __name__ == "__main__":
    main()
