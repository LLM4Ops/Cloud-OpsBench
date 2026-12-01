"""Connect an ephemeral OpenCode or Pi process to a single case."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import urlopen

from run_opencode import DEFAULT_API_BASE, DEFAULT_MODEL_ID, ROOT, format_prompt, isolated_environment, settings


def model_configuration():
    base = os.environ.get("AGENT_API_BASE", DEFAULT_API_BASE).rstrip("/")
    endpoint = urlsplit(base)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment:
        raise ValueError("AGENT_API_BASE must be an HTTP(S) URL without credentials, query or fragment.")
    model = os.environ.get("AGENT_MODEL_ID", DEFAULT_MODEL_ID if base == DEFAULT_API_BASE else "")
    key = os.environ.get("AGENT_API_KEY") or os.environ.get("DEEPSEEK_API_KEY")
    if not model or not key:
        raise ValueError("Set AGENT_API_KEY and AGENT_MODEL_ID before running a diagnosis.")
    return base, model, key


def opencode_command(api, action, work, model, environment):
    config = settings(api, action, *model[:2]) if model else settings(api, action)
    path = work / "opencode.json"
    path.write_text(json.dumps(config))
    environment.update(isolated_environment(work, path, model[2] if model else None))
    command = ["opencode", "--pure"]
    if action == "check":
        return command + ["mcp", "list"]
    return command + ["run", "--format", "json", "--model", config["model"], "--agent", "sre"]


def pi_command(api, action, work, model, environment):
    agent_dir = work / "pi"
    agent_dir.mkdir()
    environment.update(PI_CODING_AGENT_DIR=str(agent_dir), PI_OFFLINE="1", PI_TELEMETRY="0")
    bridge = ROOT / "bin" / "mcp_bridge.py"
    config = {"mcpServers": {"cloudopsbench": {"command": sys.executable,
              "args": [str(bridge), api], "exposure": "direct", "timeout": 45_000}}}
    (agent_dir / "mcp.json").write_text(json.dumps(config))
    if action == "check":
        return ["pi", "mcp", "list"]

    base, model_id, key = model
    environment["AGENT_API_KEY"] = key
    provider = "deepseek" if base == DEFAULT_API_BASE and model_id == DEFAULT_MODEL_ID else "configured"
    configuration = {"baseUrl": base, "apiKey": "$AGENT_API_KEY"}
    if provider == "configured":
        configuration.update(api="openai-completions", models=[{"id": model_id, "reasoning": False}])
    (agent_dir / "models.json").write_text(json.dumps({"providers": {provider: configuration}}))
    with urlopen(api + "/tools", timeout=10) as response:
        tools = ",".join("mcp__cloudopsbench__" + entry["name"] for entry in json.load(response))
    thinking = os.environ.get("AGENT_REASONING_EFFORT", "high" if provider == "deepseek" else "off")
    return ["pi", "--mode", "json", "--no-session", "--no-context-files", "--no-skills", "--no-prompt-templates",
            "--provider", provider, "--model", model_id, "--thinking", thinking, "--tools", tools, "--"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("agent", choices=("opencode", "pi"))
    parser.add_argument("action", choices=("check", "diagnose"))
    parser.add_argument("--api", required=True)
    args = parser.parse_args()
    model = model_configuration() if args.action == "diagnose" else None
    with urlopen(args.api + "/case", timeout=10) as response:
        case = json.load(response)
    if case["case_id"] != os.environ["SUITE_EXPECTED_CASE"]:
        raise ValueError("The running case does not match this run's metadata.")
    with TemporaryDirectory(prefix="suite-agent-") as directory:
        work = Path(directory)
        home = work / "home"
        if args.agent == "pi":
            home.mkdir()
        environment = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": "/tmp"}
        command_builder = pi_command if args.agent == "pi" else opencode_command
        command = command_builder(args.api, args.action, work, model, environment)
        if args.action == "diagnose":
            command.append(format_prompt(case))
        if args.agent == "opencode" and args.action == "check":
            result = subprocess.run(command, cwd=work, env=environment, stdout=subprocess.PIPE, text=True)
            print(result.stdout, end="")
            clean = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", result.stdout)
            return result.returncode or int(not re.search(r"\bcloudopsbench\s+connected\b", clean, re.IGNORECASE))
        return subprocess.run(command, cwd=work, env=environment).returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as error:
        sys.exit(str(error))
