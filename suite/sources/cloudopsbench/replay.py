"""Manage an isolated incident replay and attach a disposable agent container."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.request import urlopen
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
RUNS = ROOT / "runs" / "replay"
AGENT_IMAGE = "cloud-opsbench-suite-agent:1"
CASE_ID = re.compile(r"[a-z0-9]+/[a-z0-9_-]+/[0-9]+")
RUN_ID = re.compile(r"[0-9a-f]{16}")


def load(path):
    return json.loads(path.read_text())


def describe(api):
    with urlopen(api + "/case", timeout=6) as response:
        return json.load(response)


def docker(*args, check=True, **kwargs):
    return subprocess.run(["docker", *args], check=check, **kwargs)


def compose(state, *args, **kwargs):
    env = dict(os.environ, CLOUD_OPSBENCH_CONFIG_DIR=state["config_path"],
               CLOUD_OPSBENCH_CASE_DIR=state["case_path"], CLOUD_OPSBENCH_TOOL_PORT="0",
               CLOUD_OPSBENCH_PROMETHEUS_PORT="0", CLOUD_OPSBENCH_LOKI_PORT="0")
    return docker("compose", "--project-name", state["project"], "--file", str(ROOT / "compose.yaml"),
                  "--file", str(ROOT / "compose.agent.yaml"), *args, cwd=ROOT, env=env, **kwargs)


def save_runtime(state):
    path = RUNS / state["run_id"] / "runtime.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2) + "\n")
    temporary.replace(path)


def start(case_id, data):
    if not CASE_ID.fullmatch(case_id):
        raise ValueError("Use an application/category/case ID.")
    local_runtime = ROOT / ".runtime-directory"
    configured = local_runtime.read_text().strip() if local_runtime.is_file() else str(ROOT)
    runtime = Path(os.environ.get("CLOUD_OPSBENCH_RUNTIME_DIR", configured)).resolve()
    fixture = (data or runtime / "cases" / case_id).resolve()
    captured = load(fixture / "case.json")
    if captured["case_id"] != case_id.replace("/", "-"):
        raise ValueError("The provided fixture does not match the selected case ID.")

    run_id = uuid4().hex[:16]
    project = f"suite-{run_id}"
    run = RUNS / run_id
    run.mkdir(mode=0o700, parents=True)
    state = {"schema_version": 1, "backend": "cloudopsbench", "run_id": run_id, "case_id": case_id,
             "snapshot_case_id": captured["case_id"], "status": "starting", "project": project,
             "agent_network": project + "_agent", "case_path": str(fixture),
             "config_path": os.environ.get("CLOUD_OPSBENCH_CONFIG_DIR", str(runtime)),
             "capabilities": {"kubernetes": "snapshot", "logs": "loki", "files": "captured",
                              "metrics": "precomputed" if captured["metrics"]["samples"] else "not_captured"}}
    save_runtime(state)
    try:
        compose(state, "up", "--build", "--wait", "--wait-timeout", "150", stdout=sys.stderr)
        port = compose(state, "port", "tool-api", "18080", capture_output=True, text=True).stdout.strip()
        state["endpoints"] = {"tool_api": "http://" + port, "agent_tool_api": "http://tool-api:18080"}
        if describe(state["endpoints"]["tool_api"])["case_id"] != captured["case_id"]:
            raise ValueError("The tool API returned a different case than expected.")
    except (Exception, KeyboardInterrupt):
        state["status"] = "failed"
        save_runtime(state)
        print(f"Failed run: {run}", file=sys.stderr)
        try:
            compose(state, "down", "--volumes", stdout=sys.stderr)
        except (OSError, subprocess.CalledProcessError) as error:
            print(f"Cleanup failed: {error}. Retry stop {run_id}.", file=sys.stderr)
        raise
    state["status"] = "ready"
    save_runtime(state)
    return state


def open_runtime(run_id):
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("Use the run ID returned by start.")
    return load(RUNS / run_id / "runtime.json")


def check_ready(state):
    if state["status"] != "ready":
        raise ValueError(f"Run is {state['status']}.")
    if describe(state["endpoints"]["tool_api"])["case_id"] != state["snapshot_case_id"]:
        raise ValueError("The tool API returned a different case than expected.")


def build_agent():
    docker("build", "--file", "agent/Dockerfile", "--tag", AGENT_IMAGE, ".", cwd=ROOT)


def run_agent(state, agent, action, timeout):
    check_ready(state)
    key = os.environ.get("AGENT_API_KEY") or os.environ.get("DEEPSEEK_API_KEY")
    if action == "diagnose" and not key:
        raise ValueError("Set AGENT_API_KEY before running a diagnosis.")
    try:
        docker("image", "inspect", AGENT_IMAGE, capture_output=True)
    except subprocess.CalledProcessError:
        build_agent()
    attempt = uuid4().hex[:8]
    name = f"{state['project']}-{agent}-{attempt}"
    run = RUNS / state["run_id"] / f"{agent}-{action}-{attempt}"
    run.mkdir(mode=0o700)
    env = dict(os.environ, SUITE_EXPECTED_CASE=state["snapshot_case_id"])
    variables = ["SUITE_EXPECTED_CASE"]
    if action == "diagnose":
        env["AGENT_API_KEY"] = key
        variables.extend(["AGENT_API_KEY", "AGENT_API_BASE", "AGENT_MODEL_ID", "AGENT_REASONING_EFFORT"])
    flags = [argument for var in variables if var in env for argument in ("--env", var)]
    output = run / ("mcp-status.txt" if action == "check" else "events.jsonl")
    errors = run / "stderr.log"
    try:
        with output.open("w") as stdout, errors.open("w") as stderr:
            docker("run", "--rm", "--init", "--name", name, "--network", state["agent_network"],
                   "--cap-drop=ALL", "--security-opt=no-new-privileges:true", "--read-only",
                   "--tmpfs", "/tmp:exec,mode=1777", *flags, AGENT_IMAGE, agent, action,
                   "--api", state["endpoints"]["agent_tool_api"],
                   env=env, stdout=stdout, stderr=stderr, timeout=timeout)
    except (KeyboardInterrupt, subprocess.TimeoutExpired):
        docker("rm", "-f", name, capture_output=True, check=False, timeout=30)
        raise
    except subprocess.CalledProcessError as error:
        raise ValueError(f"{agent} exited with status {error.returncode}. See {errors}") from error
    finally:
        if action == "diagnose":
            for path in (output, errors):
                path.write_text(path.read_text(errors="replace").replace(key, "[REDACTED]"))
        print(f"Agent output: {run}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    launch = commands.add_parser("start")
    launch.add_argument("case_id")
    launch.add_argument("--data", type=Path)
    commands.add_parser("build-agent")
    commands.add_parser("status").add_argument("run_id")
    commands.add_parser("stop").add_argument("run_id")
    agent = commands.add_parser("run-agent")
    agent.add_argument("run_id")
    agent.add_argument("--agent", choices=("opencode", "pi"), default="opencode")
    agent.add_argument("--check", action="store_true", help="Check the MCP connection without contacting a model.")
    agent.add_argument("--timeout", type=int, default=420)
    args = parser.parse_args()
    if args.action == "run-agent" and args.timeout <= 0:
        parser.error("--timeout must be positive.")
    if args.action == "start":
        print(json.dumps(start(args.case_id, args.data), indent=2))
    elif args.action == "build-agent":
        build_agent()
    else:
        state = open_runtime(args.run_id)
        if args.action == "status":
            if state["status"] == "ready":
                check_ready(state)
            print(json.dumps(state, indent=2))
        elif args.action == "stop":
            if state["status"] != "stopped":
                compose(state, "down", "--volumes")
                state["status"] = "stopped"
                save_runtime(state)
        else:
            run_agent(state, args.agent, "check" if args.check else "diagnose", args.timeout)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        sys.exit(str(error))
