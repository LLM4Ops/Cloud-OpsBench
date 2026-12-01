"""Verify converted case data and optionally exercise each isolated Docker replay."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import gzip
import heapq
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from convert_case import CASE_PATH, log_record, read_source_map


ROOT = Path(__file__).resolve().parent
METRIC_SAMPLE = re.compile(r'([^\{]+)\{case_id="([^"]+)",(node|service)="([^"]+)"\} (\S+) (\d+)')


def read_json(path):
    return json.loads(path.read_bytes())


def samples(fixture, case_id):
    result = defaultdict(list)
    for line in (fixture / "case.openmetrics").read_text().splitlines():
        if line.startswith("#"):
            continue
        name, label, scope, target, value, stamp = METRIC_SAMPLE.fullmatch(line).groups()
        assert label == case_id
        result[name, scope, target].append((int(stamp), float(value)))
    return result


def verify_fixture(fixture, source, case):
    meta = read_json(fixture / "case.json")
    original = read_json(source / "metadata.json")
    assert meta["case_id"] == case.replace("/", "-")
    assert meta["namespace"] == original["namespace"] and meta["symptom"] == original["query"]
    assert not ({"result", "process"} & meta.keys())
    points = samples(fixture, meta["case_id"])
    assert len(points) == meta["metrics"]["series"]
    assert sum(map(len, points.values())) == meta["metrics"]["samples"]
    assert (meta["metrics"].get("status") == "not_captured") == (not (source / "raw_data/metrics.csv").is_file())

    captured = defaultdict(Counter)
    with gzip.open(fixture / "logs.jsonl.gz", "rt", encoding="utf-8") as file:
        for line in file:
            source_name, stamp, body = json.loads(line)
            captured[source_name][int(stamp), body] += 1
    assert {name: sum(rows.values()) for name, rows in captured.items()} == meta["logs"]["counts"]
    for name, raw in read_json(source / "raw_data/logs.json").items():
        timed, untimed = Counter(), []
        for line in raw.splitlines() if isinstance(raw, str) else raw:
            stamp, message = log_record(line)
            if stamp is None:
                untimed.append(message)
            else:
                timed[stamp, message] += 1
        assert captured.pop(name, Counter()) == timed, f"Timestamped log mismatch for {name}"
        if untimed:
            record = meta["logs"]["untimed"][name]
            assert record["entries"] == len(untimed)
            assert (fixture / record["path"]).read_bytes().decode() == "\n".join(untimed) + "\n"
    assert not captured

    manifests = read_json(fixture / "manifests.json")
    source_files = [path for path in (fixture / "code").rglob("*") if path.is_file()]
    assert len(manifests) == meta["manifests"] and len(source_files) == meta["code_files"]
    for entry in manifests:
        assert (fixture / entry["path"]).is_file()
    for file in source_files:
        assert file.read_bytes() == (source / file.relative_to(fixture)).read_bytes()
    assert len(read_json(fixture / "kubernetes.json")) == meta["kubernetes_records"]
    return meta


def request(api, path, arguments=None):
    body = json.dumps(arguments).encode() if arguments is not None else None
    with urlopen(Request(api + path, data=body, headers={"Content-Type": "application/json"}), timeout=40) as response:
        return json.load(response)


def verify_api(api, fixture, meta):
    def tool(name, **arguments):
        return request(api, "/tools/" + name, arguments)

    assert request(api, "/case") == meta
    assert {"list_files", "read_file", "query_logs", "query_metric"} <= {t["name"] for t in request(api, "/tools")}
    catalog = tool("list_metrics")
    assert catalog == read_json(fixture / "metrics.json")
    expected, observed = samples(fixture, meta["case_id"]), {}
    for entry in catalog:
        for series in tool("query_metric", metric=entry["metric"], scope=entry["scope"])["series"]:
            labels, scope = series["labels"], entry["scope"]
            assert labels["case_id"] == meta["case_id"]
            observed[labels["__name__"], scope, labels[scope]] = [(stamp, float(value)) for stamp, value in series["values"]]
    assert observed == expected
    if not catalog:
        assert tool("query_metric", metric="cpu")["status"] == "not_captured"

    logs = meta["logs"]
    discovered = {row["service"] for row in tool("list_log_services")["services"]}
    assert discovered == set(logs["service_windows"]) | set(logs.get("untimed", {}))
    if logs["counts"]:
        name = max(logs["counts"], key=logs["counts"].get)
        with gzip.open(fixture / "logs.jsonl.gz", "rt", encoding="utf-8") as file:
            lines = heapq.nlargest(4, ((int(stamp), message) for s, stamp, message in map(json.loads, file) if s == name))
        page = tool("query_logs", service=name, limit=2)
        actual = page["logs"]
        if page["next_cursor"]:
            actual += tool("query_logs", cursor=page["next_cursor"])["logs"]
        assert [(int(entry["timestamp_ns"]), entry["line"]) for entry in actual] == lines
        counts = tool("count_logs", service=name)
        assert sum(row["count"] for row in counts["buckets"]) == logs["counts"][name]

    for directory in ("manifests", "code", "untimed_logs"):
        paths = tool("list_files", directory=directory)["files"]
        assert paths == sorted(p.relative_to(fixture).as_posix() for p in (fixture / directory).rglob("*") if p.is_file())
        if paths:
            answer = tool("read_file", path=paths[0], limit=4)
            with (fixture / paths[0]).open(encoding="utf-8") as file:
                assert answer["content"] == "".join(file.readline() for _ in range(4))
    try:
        tool("read_file", path="case.json")
    except HTTPError as error:
        assert error.code == 400
    else:
        raise AssertionError("The case metadata was readable through the file tool")
    assert tool("kubectl_get", resource_type="pods")["status"] in {"ok", "empty"}
    assert tool("kubectl_get_events")["status"] in {"ok", "empty", "not_captured"}
    assert tool("query_topology")["edges"] == read_json(fixture / "topology.json")["edges"]


def docker_replay(fixture, meta, run):
    prefix = ["docker", "compose", "-p", f"suite-verify-{run}-{meta['case_id']}"]
    env = dict(os.environ, CLOUD_OPSBENCH_CASE_DIR=str(fixture), CLOUD_OPSBENCH_TOOL_PORT="0",
               CLOUD_OPSBENCH_PROMETHEUS_PORT="0", CLOUD_OPSBENCH_LOKI_PORT="0")
    def compose(*args, check=True):
        result = subprocess.run([*prefix, *args], cwd=ROOT, env=env, capture_output=True, text=True, timeout=170)
        if check and result.returncode:
            raise RuntimeError(result.stderr[-2500:])
        return result.stdout

    try:
        try:
            compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "130")
        except RuntimeError as error:
            diagnostic = compose("logs", "--no-color", "--tail", "8", "logs-import", "metrics-import", check=False)
            raise RuntimeError(f"{error}\n{diagnostic}") from error
        api = "http://" + compose("port", "tool-api", "18080").strip()
        verify_api(api, fixture, meta)
    finally:
        compose("down", "--volumes", check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("benchmark", type=Path)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("case_list", type=Path)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--source-map", type=Path, help="Map case IDs to archived benchmark paths.")
    parser.add_argument("--docker", action="store_true")
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()
    cases = [x.strip() for x in args.case_list.read_text().splitlines() if x.strip()]
    if not cases or len(cases) != len(set(cases)) or any(not CASE_PATH.fullmatch(case) for case in cases):
        parser.error("Use a unique list of application/category/case IDs.")
    try:
        sources = read_source_map(args.source_map)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    run = uuid4().hex[:8]
    if args.docker:
        subprocess.run(["docker", "compose", "build", "tool-api"], cwd=ROOT, check=True)

    def check(case):
        try:
            fixture = args.fixtures.resolve() / case
            meta = verify_fixture(fixture, args.benchmark.resolve() / sources.get(case, case), case)
            if args.docker:
                docker_replay(fixture, meta, run)
            return {"case": case, "ok": True, "metrics": meta["metrics"]["samples"],
                    "timestamped_logs": meta["logs"]["entries"], "untimed_logs": sum(x["entries"] for x in meta["logs"].get("untimed", {}).values())}
        except Exception as error:
            return {"case": case, "ok": False, "error": f"{type(error).__name__}: {error}"}

    mode = "docker" if args.docker else "fixture"
    with ThreadPoolExecutor(max_workers=args.jobs) as workers, args.report.open("w", encoding="utf-8") as file:
        futures = [workers.submit(check, case) for case in cases]
        failed = 0
        for done, future in enumerate(as_completed(futures), 1):
            result = future.result()
            failed += not result["ok"]
            file.write(json.dumps(result, ensure_ascii=False) + "\n")
            file.flush()
            print(f"{mode} {done}/{len(cases)} {result['case']} {'passed' if result['ok'] else 'failed'}", flush=True)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
