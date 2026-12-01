# Cloud-OpsBench incident replay

Investigate a recorded outage with the case's captured Kubernetes state, precomputed Prometheus series, Loki logs, and available source files. Each run mounts one converted case read-only and uses its own Docker Compose project, networks, and volumes. Pi and OpenCode receive the incident symptom and available tools, then write a diagnosis in their own words. Reference diagnoses and process annotations stay in the source dataset.

## Run one case

Use Python 3.10 or newer and Docker with Compose v2. Start Docker Desktop first on macOS. The example uses the public `boutique/codedefect/48` case, which contains metrics, logs, and source files.

```bash
git clone https://github.com/LLM4Ops/Cloud-OpsBench.git
cd Cloud-OpsBench
python3 -m venv .venv
source .venv/bin/activate
python -m pip install PyYAML
cd suite/sources/cloudopsbench

python convert_case.py ../../../benchmark/boutique/codedefect/48 cases/quickstart
run=$(python replay.py start boutique/codedefect/48 --data cases/quickstart)
run_id=$(printf '%s' "$run" | python -c 'import json,sys; print(json.load(sys.stdin)["run_id"])')
api=$(printf '%s' "$run" | python -c 'import json,sys; print(json.load(sys.stdin)["endpoints"]["tool_api"])')
python replay.py status "$run_id"
```

Query two of the tools the agent sees. Both commands return JSON.

```bash
curl -fsS -H 'Content-Type: application/json' -d '{"metric":"cpu_cfs","services":["frontend"]}' \
    "$api/tools/query_metric"
curl -fsS -H 'Content-Type: application/json' -d '{"service":"frontend","limit":3}' \
    "$api/tools/query_logs"
```

Check Pi's MCP connection. The first call builds the agent image. This check uses no model or API key.

```bash
python replay.py run-agent "$run_id" --agent pi --check
```

To run a diagnosis, set `AGENT_API_BASE` and `AGENT_MODEL_ID` to an OpenAI-compatible model endpoint and provide `AGENT_API_KEY` in your shell environment. The model receives the symptom and any evidence returned by its tool calls.

```bash
python replay.py run-agent "$run_id" --agent pi
```

Use `--agent opencode` to select OpenCode. Both clients run in Docker and save JSON events to `runs/replay/<run_id>/`. When finished, remove the run's containers, networks, and data volumes.

```bash
python replay.py stop "$run_id"
```

## Convert and verify the collection

From this directory, use the `benchmark/` data in the same Git checkout as the suite. The [public path map](case-ids/public-paths.json) resolves two archive paths while retaining the suite case IDs used by `replay.py`. `verify_cases.py` checks the converted fixtures against the source data. Add `--docker` to also verify data through the live tool API.

```bash
mkdir -p runs
python convert_case.py ../../../benchmark cases --case-list case-ids/core-81.txt \
    --source-map case-ids/public-paths.json
python verify_cases.py ../../../benchmark cases case-ids/core-81.txt \
    --source-map case-ids/public-paths.json --report runs/core-81-verification.jsonl
```

The converter requires an unused output directory for each case. After converting the collection, run `python replay.py start <case-id>` to use the corresponding fixture under `cases/`.

## Investigation tools

| Tool | Purpose |
| --- | --- |
| `list_metrics` | List captured metric keys and available service or node targets. |
| `query_metric` | Return a series over the full capture window. Omit targets for all matching services or nodes. |
| `list_log_services` | List log sources and their recorded windows. |
| `query_logs` | Read logs from one service, optionally filter by a case-sensitive substring, and continue with `next_cursor`. |
| `count_logs` | Count matches for one service in time buckets. |
| `kubectl_get` | Read captured resource lists or details. |
| `kubectl_describe` | Read the saved description of one resource. |
| `kubectl_get_events` | Read captured events for the case namespace. |
| `query_topology` | Read the available code-derived service edges. |
| `query_probe` | Read a recorded TCP connectivity check. |
| `node_unit_status` | Read captured systemd unit status. |
| `list_files` | List source files, manifests, and logs without absolute timestamps. |
| `read_file` | Read a page of lines from a captured file. |

The HTTP equivalent of tool discovery is `GET /tools`. Call tools with `POST /tools/<name>` and a JSON body. Metric series preserve the recorded sampling points. Loki stores timestamped log lines, and `read_file` provides the original untimed lines. When a case lacks a signal, the tool reports its capture status. This release runs investigations and records their output. Automated scoring is outside its scope.
