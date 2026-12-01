"""Build the replay fixture from this CloudOpsBench case."""
import argparse
import calendar
from collections import Counter
import csv
from datetime import datetime
import gzip
import json
import math
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile
from zoneinfo import ZoneInfo

import yaml

from tool_api import ToolError, command_key, parse_kubectl, timestamp_ns


CASE_PATH = re.compile(r"[a-z0-9]+/[a-z0-9_-]+/[0-9]+")
TIMEZONE = ZoneInfo("Asia/Shanghai")
TIMESTAMP = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)")
FILE_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
METRICS = {
    "cpu": ("CPU 使用量", None),
    "cpu_cfs": ("CPU CFS 限流", None),
    "mem": ("内存使用量", None),
    "rps": ("请求速率", "requests/s"),
    "success_rate": ("请求成功比例", "ratio"),
    "network_receive": ("网络接收", None),
    "network_transmit": ("网络发送", None),
    "p50latency": ("请求延迟 P50", None),
    "p90latency": ("请求延迟 P90", None),
    "p95latency": ("请求延迟 P95", None),
    "fs_write_bytes": ("文件系统写入", None),
    "tcp_retans": ("TCP 重传", None),
}


def write_json(path, obj):
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_source_map(path):
    if path is None:
        return {}
    locations = json.loads(path.read_text())
    if not isinstance(locations, dict) or any(
        not CASE_PATH.fullmatch(case) or not isinstance(source, str) or not CASE_PATH.fullmatch(source)
        for case, source in locations.items()
    ):
        raise ValueError("The source map must map case IDs to application/category/case paths.")
    return locations


def cache_items(cache):
    for key, value in cache.items():
        kind, sep, args = key.partition(":")
        if sep:
            yield kind, json.loads(args), value, key


def snapshot(raw, entries, output, default_namespace):
    records = {}
    unsupported = []
    for kind, args, value, evidence in entries:
        if kind not in {"GetResources", "DescribeResource"}:
            continue
        verb = "get" if kind == "GetResources" else "describe"
        view = "wide" if args.get("output_wide") else "table"
        name = args.get("name") or ""
        key = command_key(verb, args["resource_type"], args.get("namespace") or default_namespace,
                          name, view, bool(args.get("show_labels")), args.get("label_selector", ""))
        records[key] = dict(stdout=value, source="tool_cache.json", evidence=evidence)
    for command, value in raw.items():
        argv = shlex.split(command)[1:]
        coverage = None
        if "|" in argv:
            index = argv.index("|")
            tail = argv[index:]
            if len(tail) != 4 or tail[:3] != ["|", "tail", "-n"] or not tail[3].isdigit():
                unsupported.append(command)
                continue
            argv = argv[:index]
            coverage = f"Original capture retained only the last {tail[3]} event rows."
        if len(argv) >= 2 and argv[:2] == ["get", "events"]:
            argv = [arg for arg in argv if not arg.startswith("--sort-by=")]
        if "<none>" in argv:
            unsupported.append(command)
            continue
        try:
            key = command_key(*parse_kubectl(argv, default_namespace))
        except ToolError:
            unsupported.append(command)
            continue
        records[key] = dict(stdout=value, source="raw_data/k8s_states.json",
                            evidence=command, **({"coverage": coverage} if coverage else {}))
    write_json(output / "kubernetes.json", records)
    return dict(kubernetes_records=len(records), unsupported_kubernetes_commands=unsupported)


def metrics(path, nodes, output, case_id):
    if not path.is_file() or not path.stat().st_size:
        (output / "case.openmetrics").write_text(f"# No samples for {case_id}\n# EOF\n", encoding="utf-8")
        write_json(output / "metrics.json", [])
        return dict(status="not_captured", series=0, samples=0)
    times = []
    series = {}
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)
        for row in reader:
            stamp = int(datetime.fromisoformat(row.pop("time")).replace(tzinfo=TIMEZONE).timestamp())
            times.append(stamp)
            for column, value in row.items():
                name, metric = column.rsplit("-", 1)
                scope = "node" if name in nodes else "service"
                if value and math.isfinite(float(value)):
                    series.setdefault((scope, metric, name), []).append((stamp, value))
    intervals = {b - a for a, b in zip(times, times[1:])}
    if len(intervals) != 1 or min(intervals) <= 0:
        raise ValueError("Expected a regular sampling grid for this case")
    catalog = {}
    with (output / "case.openmetrics").open("w", encoding="utf-8") as file:
        for (scope, metric, name), samples in sorted(series.items()):
            stored_name = f"cloudopsbench_{scope}_{metric}"
            description, unit = METRICS.get(metric, (metric, None))
            item = catalog.setdefault((scope, metric), dict(metric=metric, scope=scope,
                description=description, unit=unit, prometheus_name=stored_name, targets=[]))
            item["targets"].append(name)
            labels = f'case_id="{case_id}",{scope}={json.dumps(name)}'
            for stamp, value in samples:
                file.write(f"{stored_name}{{{labels}}} {value} {stamp}\n")
        file.write("# EOF\n")
    write_json(output / "metrics.json", list(catalog.values()))
    return dict(status="ok", start=times[0], end=times[-1], step=intervals.pop(), series=len(series),
                samples=sum(map(len, series.values())))


def log_record(line):
    prefix, sep, body = line.partition(" ")
    match = TIMESTAMP.fullmatch(prefix)
    if sep and match:
        whole, fraction, zone = match.groups()
        dt = datetime.fromisoformat(whole + ("+00:00" if zone == "Z" else zone))
        stamp = calendar.timegm(dt.utctimetuple()) * 10**9 + int((fraction or "").ljust(9, "0"))
        return stamp, body
    if line.startswith("{"):
        try:
            value = json.loads(line)
        except ValueError:
            return None, line
        instant = value.get("instant")
        if isinstance(instant, dict) and type(instant.get("epochSecond")) is int:
            nanos = instant.get("nanoOfSecond")
            if type(nanos) is int and 0 <= nanos < 10**9:
                return instant["epochSecond"] * 10**9 + nanos, line
        for field in ("timestamp", "time", "@timestamp"):
            time = value.get(field)
            if isinstance(time, str) and TIMESTAMP.fullmatch(time):
                return timestamp_ns(time), line
    return None, line


def logs(path, output):
    raw = json.loads(path.read_bytes())
    lower = None
    upper = None
    counts = Counter()
    service_windows = {}
    untimed = {}
    with gzip.open(output / "logs.jsonl.gz", "wt", encoding="utf-8") as file:
        for service, lines in sorted(raw.items()):
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", service) or service in (".", ".."):
                raise ValueError(f"Invalid log source: {service!r}")
            entries = []
            undated = []
            for line in lines.splitlines() if isinstance(lines, str) else lines:
                stamp, body = log_record(line)
                if stamp is None:
                    undated.append(body)
                    continue
                lower = min(lower, stamp) if lower is not None else stamp
                upper = max(upper, stamp) if upper is not None else stamp
                entries.append((stamp, body))
            entries.sort(key=lambda entry: entry[0])
            for stamp, body in entries:
                file.write(json.dumps([service, str(stamp), body], ensure_ascii=False) + "\n")
            if entries:
                counts[service] = len(entries)
                service_windows[service] = {"start_ns": str(entries[0][0]), "end_ns": str(entries[-1][0] + 1)}
            if undated:
                relative = Path("untimed_logs", service + ".log")
                target = output / relative
                target.parent.mkdir(exist_ok=True)
                target.write_text("\n".join(undated) + "\n", encoding="utf-8")
                untimed[service] = {"path": relative.as_posix(), "entries": len(undated)}
    return dict(start_ns=str(lower) if lower is not None else None,
                end_ns=str(upper + 1) if upper is not None else None, counts=dict(counts),
                service_windows=service_windows, entries=sum(counts.values()), untimed=untimed)


def ancillary(case, entries, output):
    edges = set()
    manifests = []
    probes = []
    units = []
    allowed_files = set()
    for kind, args, observation, key in entries:
        if kind == "GetServiceDependencies":
            destination = args["service_name"]
            line = next((line for line in observation.splitlines() if line.startswith("[Upstream (Called By)]:")), "")
            if not line:
                continue
            upstream = line.split(":", 1)[1].strip()
            if upstream and not upstream.startswith("("):
                edges.update((name.strip(), destination) for name in upstream.split(","))
        elif kind == "GetAppYAML":
            for text in re.split(r"(?m)^---[ \t]*$", observation):
                obj = yaml.safe_load(text)
                if not isinstance(obj, dict) or not isinstance(obj.get("metadata"), dict) or "kind" not in obj:
                    continue
                info = obj["metadata"]
                name = info.get("name")
                if not name:
                    continue
                ns = str(info.get("namespace") or "").strip()
                resource = obj["kind"]
                if any(not FILE_COMPONENT.fullmatch(value) for value in (name, ns or "cluster", resource)):
                    raise ValueError(f"Invalid manifest identifiers in {key}")
                relative = Path("manifests", ns or "_cluster", resource.lower(), f"{name}.yaml")
                target = output / relative
                body = text.strip() + "\n"
                version = 1
                while target.exists() and target.read_text(encoding="utf-8") != body:
                    version += 1
                    target = target.with_name(f"{name}.variant-{version}.yaml")
                if target.exists():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(body, encoding="utf-8")
                manifests.append(dict(kind=resource, namespace=ns, name=name, path=target.relative_to(output).as_posix(), evidence=key))
        elif kind == "CheckServiceConnectivity":
            ending = observation.strip().splitlines()[-1].lower() if observation.strip() else ""
            state = {"connection succeeded": "succeeded", "connection failed": "failed"}.get(ending, "unknown")
            probes.append(dict(**args, status=state, probe_source=None, observed_at=None,
                               stdout=observation, evidence=key))
        elif kind == "CheckNodeServiceStatus":
            units.append(dict(node=args["node_name"], unit=args["service_name"], stdout=observation, evidence=key))
        elif kind == "ListCodeFiles":
            app_name = args["app_name"]
            if not FILE_COMPONENT.fullmatch(app_name):
                raise ValueError(f"Invalid code service name: {app_name!r}")
            code_root = (case / "code").resolve()
            service_root = (code_root / app_name).resolve()
            if not service_root.is_relative_to(code_root):
                raise ValueError(f"Source path outside case code: {service_root}")
            for record in observation.get("files", []):
                captured = Path(record["path"])
                if captured.is_absolute() or ".." in captured.parts:
                    raise ValueError(f"Invalid captured source path: {captured}")
                source = service_root / captured
                if not source.resolve().is_relative_to(service_root.resolve()):
                    raise ValueError(f"Source path outside service: {source}")
                relative = Path("code", app_name, captured)
                target = output / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                allowed_files.add(str(relative))
    topology = {
        "source": "CloudOpsBench code-derived topology",
        "edges": [{"caller": a, "callee": b} for a, b in sorted(edges)],
    }
    for name, value in (("topology", topology), ("manifests", manifests), ("probes", probes), ("units", units)):
        write_json(output / f"{name}.json", value)
    return dict(topology_edges=len(edges), manifests=len(manifests), probes=len(probes),
                node_units=len(units), code_files=len(allowed_files))


def convert(case, target, case_path):
    if target.exists():
        raise ValueError(f"Output already exists: {target}")
    cache = json.loads((case / "tool_cache.json").read_bytes())
    meta = json.loads((case / "metadata.json").read_bytes())
    raw = case / "raw_data"
    entries = list(cache_items(cache))
    cluster = cache.get("GetClusterConfiguration:{}", cache.get("GetClusterConfiguration", {}))
    nodes = {node["name"] for node in cluster.get("nodes", [])}
    case_id = case_path.replace("/", "-")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temporary:
        output = Path(temporary) / target.name
        output.mkdir()
        info = dict(case_id=case_id, namespace=meta["namespace"], symptom=meta["query"],
                    collection_timestamp=cache.get("collection_timestamp"), timezone=str(TIMEZONE),
                    **snapshot(json.loads((raw / "k8s_states.json").read_bytes()), entries, output, meta["namespace"]),
                    metrics=metrics(raw / "metrics.csv", nodes, output, case_id), logs=logs(raw / "logs.json", output),
                    **ancillary(case, entries, output))
        write_json(output / "case.json", info)
        output.rename(target)
    return info


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--case-list", type=Path, help="Treat source as the benchmark root and convert these case IDs into output.")
    parser.add_argument("--source-map", type=Path, help="Map case IDs to archived benchmark paths for a case list.")
    args = parser.parse_args()
    if args.source_map and not args.case_list:
        parser.error("--source-map requires --case-list.")
    try:
        sources = read_source_map(args.source_map)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    if args.case_list:
        ids = [line.strip() for line in args.case_list.read_text().splitlines() if line.strip()]
    else:
        ids = ["/".join(args.source.resolve().parts[-3:])]
    if not ids or len(ids) != len(set(ids)) or any(not CASE_PATH.fullmatch(case) for case in ids):
        parser.error("Use unique application/category/case IDs.")
    failures = []
    for case in ids:
        source, target = (args.source / sources.get(case, case), args.output / case) if args.case_list else (args.source, args.output)
        try:
            info = convert(source, target, case)
        except (ValueError, KeyError, OSError, yaml.YAMLError) as error:
            failures.append(case)
            print(f"{case}: {error}", file=sys.stderr, flush=True)
        else:
            print(json.dumps(info, ensure_ascii=False), flush=True)
    if failures:
        raise SystemExit(1)
