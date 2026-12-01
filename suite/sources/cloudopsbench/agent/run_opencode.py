"""Run OpenCode in an isolated directory against one Cloud-OpsBench Suite case."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_API_BASE = "https://api.deepseek.com"
DEFAULT_MODEL_ID = "deepseek-flash"
API_KEY = "DEEPSEEK_API_KEY"
PING = "Reply with exactly OK."


def settings(api_url, action, api_base=DEFAULT_API_BASE, model_id=DEFAULT_MODEL_ID):
    config = {
        "permission": {"*": "deny"}, "plugin": [],
        "share": "disabled", "autoupdate": False, "snapshot": False,
        "agent": {"sre": {"mode": "primary", "description": "SRE diagnosis", "steps": 25}},
    }
    if action != "ping":
        config["permission"]["cloudopsbench_*"] = "allow"
        config["mcp"] = {"cloudopsbench": {
            "type": "local", "enabled": True, "timeout": 45000,
            "command": [sys.executable, str(ROOT / "bin" / "mcp_bridge.py"), api_url],
        }}
    if action != "check":
        deepseek = api_base == DEFAULT_API_BASE
        provider = "deepseek" if deepseek else "configured"
        model = f"{provider}/{model_id}"
        details = {"name": model_id, "tool_call": True}
        if deepseek and model_id == DEFAULT_MODEL_ID:
            details.update(reasoning=True, limit={"context": 1_000_000, "output": 384_000})
        config.update(model=model, small_model=model, enabled_providers=[provider])
        config["provider"] = {provider: {
            "npm": "@ai-sdk/deepseek" if deepseek else "@ai-sdk/openai-compatible",
            "name": "DeepSeek" if deepseek else "Configured API",
            "options": {"baseURL": api_base, "apiKey": "{env:DEEPSEEK_API_KEY}"},
            "models": {model_id: details},
        }}
    return config


def isolated_environment(run, config, key):
    keep = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR", "SHELL")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    locations = {"HOME": "home", "XDG_CONFIG_HOME": "config", "XDG_DATA_HOME": "data",
                 "XDG_CACHE_HOME": "cache", "XDG_STATE_HOME": "state"}
    for name, folder in locations.items():
        path = run / folder
        path.mkdir(mode=0o700)
        env[name] = str(path)
    env["OPENCODE_CONFIG"] = str(config)
    for name in ("PROJECT_CONFIG", "DEFAULT_PLUGINS", "EXTERNAL_SKILLS", "LSP_DOWNLOAD",
                 "AUTOUPDATE", "SHARE", "CLAUDE_CODE", "MODELS_FETCH"):
        env[f"OPENCODE_DISABLE_{name}"] = "1"
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost"
    if key:
        env[API_KEY] = key
    return env


def diagnosis_prompt(api_url):
    with urlopen(api_url + "/case", timeout=10) as reply:
        return format_prompt(json.load(reply))


def format_prompt(case):
    availability = "\nMetrics were not captured for this case." if case["metrics"].get("status") == "not_captured" else ""
    return ("You are the on-call SRE. Investigate the reported incident with the available tools. "
            "Report the most likely root cause, affected component, evidence, and material uncertainty.\n\n"
            f"Reported symptom: {case['symptom']}{availability}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "ping", "diagnose"),
                        help="check: local tools; ping: synthetic model request; diagnose: send a case to DeepSeek")
    parser.add_argument("--api", default="http://127.0.0.1:18080")
    parser.add_argument("--opencode", default="opencode", help="OpenCode CLI name or path")
    parser.add_argument("--timeout", type=int, default=360)
    args = parser.parse_args()
    binary = shutil.which(args.opencode)
    if not binary:
        parser.error("OpenCode not found. Install it or provide --opencode /path/to/opencode.")
    key = None if args.action == "check" else os.environ.get(API_KEY)
    if args.action != "check" and not key:
        parser.error(f"Set {API_KEY} before calling DeepSeek.")

    api = args.api.rstrip("/")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    run = ROOT / "runs" / f"{args.action}-{stamp}"
    run.mkdir(mode=0o700, parents=True)
    workspace = run / "workspace"
    workspace.mkdir(mode=0o700)
    config = run / "opencode.json"
    configuration = settings(api, args.action)
    config.write_text(json.dumps(configuration, indent=2) + "\n")
    env = isolated_environment(run, config, key)

    command = [str(Path(binary).resolve()), "--pure"]
    if args.action == "check":
        command += ["mcp", "list"]
        output = run / "mcp-status.txt"
    else:
        prompt = diagnosis_prompt(api) if args.action == "diagnose" else PING
        command += ["run", "--format", "json", "--model", configuration["model"], "--agent", "sre", prompt]
        (run / "prompt.txt").write_text(prompt + "\n")
        output = run / "events.jsonl"
    errors = run / "stderr.log"
    print(f"Run directory: {run}", flush=True)
    with output.open("w") as stdout, errors.open("w") as stderr:
        try:
            code = subprocess.run(command, cwd=workspace, env=env, stdout=stdout, stderr=stderr,
                                  timeout=args.timeout).returncode
        except subprocess.TimeoutExpired:
            code = 124
    if key:
        for path in (output, errors):
            path.write_text(path.read_text(errors="replace").replace(key, "[REDACTED]"))
    if args.action == "check" and code == 0:
        listing = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output.read_text())
        if not re.search(r"\bcloudopsbench\s+connected\b", listing, re.IGNORECASE):
            print(f"MCP connection failed. See {output}", file=sys.stderr)
            code = 1
        else:
            print("OpenCode MCP connected.")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
