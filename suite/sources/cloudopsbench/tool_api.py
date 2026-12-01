"""Read-only interfaces for the Cloud-OpsBench Suite replay."""
import argparse
import base64
from collections import defaultdict
from datetime import datetime, timezone
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("CLOUD_OPSBENCH_DATA", ROOT / "case"))
PROMETHEUS = os.environ.get("CLOUD_OPSBENCH_PROMETHEUS", "http://127.0.0.1:19091")
LOKI = os.environ.get("CLOUD_OPSBENCH_LOKI", "http://127.0.0.1:13101")
CLUSTER_SCOPED = {"nodes", "namespaces", "persistentvolumes", "storageclasses"}
KINDS = dict(
    pods="pod po", services="service svc", deployments="deployment deploy",
    statefulsets="statefulset sts", daemonsets="daemonset ds", configmaps="configmap cm",
    secrets="secret", persistentvolumeclaims="persistentvolumeclaim pvc", replicasets="replicaset rs",
    ingresses="ingress ing", networkpolicies="networkpolicy netpol", serviceaccounts="serviceaccount sa",
    jobs="job", endpoints="endpoint ep", persistentvolumes="persistentvolume pv",
    resourcequotas="resourcequota quota", nodes="node no", rolebindings="rolebinding",
    storageclasses="storageclass sc", events="event ev", namespaces="namespace ns",
)
ALIASES = {alias: kind for kind, aliases in KINDS.items() for alias in [kind, *aliases.split()]}
LABEL_SELECTOR = re.compile(r"[A-Za-z0-9._/-]+=[A-Za-z0-9._-]*")
STRING = {"type": "string"}
STRINGS = {"type": "array", "items": STRING, "minItems": 1}
TIME_FIELDS = {"start": STRING, "end": STRING}
LOKI_MAX_LINES = 5000
NANOSECONDS = 10**9
NANOSECONDS_PER_MS = 10**6
EVIDENCE_DIRS = ("code", "manifests", "untimed_logs")


def schema(description, properties=None, required=()):
    return dict(description=description, inputSchema={
        "type": "object", "properties": properties or {},
        "required": list(required), "additionalProperties": False,
    })


TOOLS = {
    "list_metrics": schema("List saved metrics, meanings, units and dimensions. An empty list means no metrics were captured."),
    "query_metric": schema("Query precomputed metric series for the full captured case window.", {
        "metric": STRING, "scope": {"enum": ["service", "node"]},
        "services": STRINGS, "nodes": STRINGS,
    }, ("metric",)),
    "list_log_services": schema("List captured log sources, time ranges, and any untimestamped log files."),
    "query_logs": schema("Browse or search one captured log source, newest first. Pass only cursor to continue. Use read_file for any untimed_log_file.", {
        "service": STRING, **TIME_FIELDS, "keyword": dict(STRING, description="Optional case-sensitive substring of the log line."),
        "limit": {"type": "integer", "minimum": 1, "maximum": LOKI_MAX_LINES - 1, "default": 100},
        "cursor": dict(STRING, description="Pass next_cursor alone to continue the same query."),
    }),
    "count_logs": schema("Count one service's logs by time bucket, optionally counting only lines containing a keyword.", {
        "service": STRING, **TIME_FIELDS, "keyword": dict(STRING, description="Optional case-sensitive substring of the log line."),
        "interval": dict(STRING, description="Bucket width such as 10s, 1m, or 1h. Defaults to 1m for short windows and coarser buckets for long windows."),
    }, ("service",)),
    "kubectl": schema("Replay a recorded kubectl get or describe command.", {
        "args": STRINGS,
    }, ("args",)),
    "kubectl_get": schema("List or get resources from the historical snapshot. Returns the captured details and labels when available.", {
        "resource_type": dict(STRING, description="Resource type or kubectl alias, e.g. pods, svc, nodes."),
        "name": dict(STRING, description="Omit to list resources."),
        "namespace": dict(STRING, description="Defaults to the case namespace for namespaced resources."),
        "label_selector": dict(STRING, description="Single key=value selector, e.g. app=adservice."),
    }, ("resource_type",)),
    "kubectl_describe": schema("Read the saved kubectl describe output for one resource.", {
        "resource_type": dict(STRING, description="Resource type or kubectl alias, e.g. pod, deployment, node."),
        "name": STRING,
        "namespace": dict(STRING, description="Defaults to the case namespace for namespaced resources."),
    }, ("resource_type", "name")),
    "kubectl_get_events": schema("Read all captured events for the case namespace in the saved order."),
    "query_topology": schema("Inspect the code-derived service topology.", {"service": STRING}),
    "query_probe": schema("Read a captured service TCP probe.", {
        "service": STRING, "port": {"type": "integer", "minimum": 1, "maximum": 65535}, "namespace": STRING,
    }, ("service", "port")),
    "node_unit_status": schema("Read a captured systemctl status result.", {
        "node": STRING, "unit": STRING,
    }, ("node", "unit")),
    "list_files": schema("List read-only source, manifests, or untimestamped log files for this case.", {
        "directory": dict(STRING, description="Optional directory prefix. Roots: code, manifests, untimed_logs."),
    }),
    "read_file": schema("Read lines from a path returned by list_files. Use next_start_line to continue.", {
        "path": STRING,
        "start_line": {"type": "integer", "minimum": 1, "maximum": 10000000, "default": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 120},
    }, ("path",)),
}
TOOLS["query_logs"]["inputSchema"]["oneOf"] = [
    {"required": ["service"], "not": {"required": ["cursor"]}},
    {"required": ["cursor"], "maxProperties": 1},
]


class ToolError(ValueError):
    pass


def command_key(verb, kind, namespace, name, view, labels, selector):
    kind = ALIASES.get(kind, kind)
    return json.dumps([verb, kind, "" if kind in CLUSTER_SCOPED else namespace,
                       name, view, labels, selector], separators=(",", ":"))


def parse_kubectl(argv, default_namespace):
    if len(argv) >= 3 and argv[0] in {"-n", "--namespace"}:
        argv = [argv[2], *argv[:2], *argv[3:]]
    elif len(argv) >= 2 and argv[0].startswith("--namespace="):
        argv = [argv[1], argv[0], *argv[2:]]
    if not argv or argv[0] not in {"get", "describe"}:
        raise ToolError("Supported kubectl commands: get and describe.")
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("kind")
    parser.add_argument("name", nargs="?", default="")
    parser.add_argument("-n", "--namespace", default=default_namespace)
    parser.add_argument("-o", "--output", choices=("wide", "yaml", "json"), default="table")
    parser.add_argument("--show-labels", action="store_true")
    parser.add_argument("-l", "--selector", default="")
    try:
        parsed = parser.parse_intermixed_args(argv[1:])
    except SystemExit as error:
        raise ToolError("This kubectl argument or flag is not supported by the replay.") from error
    resource, slash, inline_name = parsed.kind.partition("/")
    if slash:
        if not inline_name or "/" in inline_name or parsed.name:
            raise ToolError("Use either kind/name or kind name.")
        parsed.name = inline_name
    kind = ALIASES.get(resource)
    if kind is None:
        raise ToolError(f"Unsupported resource type: {parsed.kind}")
    if parsed.selector and not LABEL_SELECTOR.fullmatch(parsed.selector):
        raise ToolError("The replay supports single key=value label selectors.")
    if parsed.show_labels and parsed.output in {"json", "yaml"}:
        raise ToolError("--show-labels requires table output.")
    if argv[0] == "describe" and (not parsed.name or parsed.selector or parsed.show_labels or parsed.output != "table"):
        raise ToolError("describe requires a resource name and supports namespace selection.")
    return argv[0], kind, parsed.namespace, parsed.name, parsed.output, parsed.show_labels, parsed.selector


def read_json(name):
    return json.loads((DATA / f"{name}.json").read_bytes())


def timestamp_ns(value):
    if value.isdigit():
        return int(value)
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})", value)
    if match is None:
        raise ToolError("Use an RFC3339 timestamp with timezone or an epoch nanosecond string.")
    base, fraction, zone = match.groups()
    seconds = int(datetime.fromisoformat(base + ("+00:00" if zone == "Z" else zone)).timestamp())
    return seconds * 10**9 + int((fraction or "").ljust(9, "0"))


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def bounds(start, end, first, last):
    lower = timestamp_ns(start) if start is not None else first
    upper = timestamp_ns(end) if end is not None else last
    if lower > upper:
        raise ToolError("start must be at or before end.")
    return max(first, lower), min(last, upper)


def backend(root, path, params=None, payload=None, method=None):
    if params is not None:
        path += "?" + urlencode(params, doseq=True)
    headers = {"Content-Type": "application/json", "Content-Encoding": "gzip"} if payload else {}
    try:
        with urlopen(Request(root + path, data=payload, method=method, headers=headers), timeout=25) as res:
            return res.read()
    except HTTPError as error:
        reason = error.read(1000).decode("utf-8", errors="replace")
        raise ToolError(f"Backend HTTP {error.code}: {reason}") from error
    except URLError as error:
        raise ToolError(f"Backend unavailable at {root}: {error.reason}") from error


def query_metric(metric, scope="service", services=None, nodes=None):
    meta = read_json("case")
    window = meta["metrics"]
    if window.get("status") == "not_captured":
        return {"status": "not_captured", "metric": metric, "scope": scope, "series": []}
    if (scope == "node" and services is not None) or (scope == "service" and nodes is not None):
        raise ToolError("Use services for service metrics and nodes for node metrics.")
    spec = next((m for m in read_json("metrics") if (m["scope"], m["metric"]) == (scope, metric)), None)
    if spec is None:
        raise ToolError(f"Metric {metric!r} was not recorded for scope {scope!r}.")
    targets = nodes if scope == "node" else services
    if targets is not None:
        unknown = sorted(set(targets) - set(spec["targets"]))
        if unknown:
            raise ToolError(f"No series for the requested {scope} targets: {', '.join(unknown)}")
    start, end = window["start"], window["end"]
    matches = [f'case_id={json.dumps(meta["case_id"])}']
    if targets and len(set(targets)) == 1:
        matches.append(f"{scope}={json.dumps(targets[0])}")
    elif targets:
        alternatives = "|".join(re.escape(name) for name in sorted(set(targets)))
        matches.append(f"{scope}=~{json.dumps(alternatives)}")
    query = spec["prometheus_name"] + "{" + ",".join(matches) + "}"
    data = json.loads(backend(PROMETHEUS, "/api/v1/query_range", {
        "query": query, "start": start, "end": end, "step": window["step"], "lookback_delta": "1ms",
    }))["data"]
    series = [{"labels": row["metric"], "values": row["values"]} for row in data["result"]]
    return {"metric": metric, "scope": scope, "unit": spec["unit"], "step_seconds": window["step"],
            "start": iso(start), "end": iso(end), "series": series}


def list_log_services():
    meta = read_json("case")
    window = meta["logs"]
    selector = "{case_id=" + json.dumps(meta["case_id"]) + "}"
    timed = window["service_windows"]
    untimed = window.get("untimed", {})
    observed = []
    if timed:
        observed = json.loads(backend(LOKI, "/loki/api/v1/label/service/values", {
            "query": selector, "start": window["start_ns"], "end": window["end_ns"],
        }))["data"]
    return {"services": [{"service": service, **timed.get(service, {}), **untimed_log_info(window, service)}
                         for service in sorted(set(observed).intersection(timed) | set(untimed))]}


def untimed_log_info(window, service):
    record = window.get("untimed", {}).get(service)
    return {"untimed_log_file": record["path"], "untimed_entries": record["entries"]} if record else {}


def log_expression(meta, service, keyword):
    window = meta["logs"]
    if service not in window["service_windows"] and service not in window.get("untimed", {}):
        raise ToolError(f"Unknown log service {service!r}. Use list_log_services to find captured services.")
    selector = "{" + f'case_id={json.dumps(meta["case_id"])},service={json.dumps(service)}' + "}"
    return selector if keyword is None else f"{selector} |= {json.dumps(keyword, ensure_ascii=False)}"


def log_window(meta, start, end, service=None):
    window = meta["logs"]
    if service is not None:
        window = window["service_windows"].get(service, window)
    first, last = int(window["start_ns"]), int(window["end_ns"])
    lower, upper = bounds(start, end, first, last)
    return min(lower, last), max(upper, first)


def loki_lines(expression, start, end, limit):
    if start >= end or limit <= 0:
        return []
    result = json.loads(backend(LOKI, "/loki/api/v1/query_range", {
        "query": expression, "start": str(start), "end": str(end), "limit": limit, "direction": "backward",
    }))["data"]
    rows = [(int(stamp), line) for stream in result["result"] for stamp, line, *_ in stream["values"]]
    return sorted(rows, reverse=True)


def lines_at_timestamp(expression, stamp):
    rows = loki_lines(expression, stamp, stamp + 1, LOKI_MAX_LINES)
    if len(rows) >= LOKI_MAX_LINES:
        raise ToolError("Loki's query limit prevents a complete read at this timestamp.")
    return rows


def log_page(expression, start, before, skip, limit):
    """Page backward, reading a complete timestamp group whenever it crosses a boundary."""
    resumed_group = lines_at_timestamp(expression, before - 1) if skip else []
    if skip and skip >= len(resumed_group):
        raise ToolError("Invalid log cursor position.")
    rows = resumed_group[skip:limit + skip + 1]
    older_end = before - 1 if skip else before
    rows += loki_lines(expression, start, older_end, limit + 1 - len(rows))
    if len(rows) <= limit:
        return rows, None
    boundary = rows[limit - 1][0]
    if rows[limit][0] != boundary:
        return rows[:limit], (boundary, 0)

    tied_start = next(i for i, row in enumerate(rows) if row[0] == boundary)
    same_group = bool(skip and boundary == before - 1)
    group = resumed_group if same_group else lines_at_timestamp(expression, boundary)
    prior = skip if same_group else 0
    consumed = limit - tied_start
    return rows[:tied_start] + group[prior:prior + consumed], (boundary + 1, prior + consumed)


def decode_log_cursor(cursor, meta):
    try:
        decoded = base64.b64decode(cursor, altchars=b"-_", validate=True)
        case, service, keyword, lower, upper, before, skip, limit = json.loads(decoded)
        first, last = log_window(meta, None, None)
        if (case != meta["case_id"] or not isinstance(service, str)
                or keyword is not None and not isinstance(keyword, str)
                or any(type(value) is not int for value in (lower, upper, before, skip, limit))
                or not first <= lower < before <= upper <= last
                or not 0 <= skip < LOKI_MAX_LINES or not 1 <= limit < LOKI_MAX_LINES):
            raise ValueError("Invalid cursor fields")
    except (ValueError, TypeError) as error:
        raise ToolError("Invalid log cursor. Use next_cursor from this case's query response.") from error
    return service, keyword, lower, upper, before, skip, limit


def query_logs(service=None, start=None, end=None, keyword=None, limit=None, cursor=None):
    meta = read_json("case")
    if cursor is not None:
        if any(value is not None for value in (service, start, end, keyword, limit)):
            raise ToolError("Pass cursor alone to continue the same query.")
        service, keyword, lower, upper, before, skip, limit = decode_log_cursor(cursor, meta)
    else:
        if service is None:
            raise ToolError("Provide service to start reading logs, or cursor to continue.")
        if service in meta["logs"].get("untimed", {}) and service not in meta["logs"]["service_windows"]:
            return {"status": "no_timestamped_records", "service": service, "logs": [],
                    "has_more": False, "next_cursor": None, **untimed_log_info(meta["logs"], service)}
        lower, upper = log_window(meta, start, end, service)
        before, skip = upper, 0
        limit = 100 if limit is None else limit

    expression = log_expression(meta, service, keyword)
    rows, position = log_page(expression, lower, before, skip, limit)
    next_cursor = None
    if position is not None:
        state = [meta["case_id"], service, keyword, lower, upper, *position, limit]
        next_cursor = base64.urlsafe_b64encode(json.dumps(state, ensure_ascii=False).encode()).decode()
    return {"service": service, "start_ns": str(lower), "end_ns": str(upper),
            "logs": [{"timestamp_ns": str(stamp), "line": line} for stamp, line in rows],
            "returned_first_ns": str(rows[-1][0]) if rows else None,
            "returned_last_ns": str(rows[0][0]) if rows else None,
            "has_more": position is not None, "next_cursor": next_cursor,
            **untimed_log_info(meta["logs"], service)}


def count_in_log_window(expression, start, end):
    # LogQL durations stop at millisecond precision. Read any sub-millisecond remainder directly.
    duration_ms = (end - start) // NANOSECONDS_PER_MS
    remainder_end = end - duration_ms * NANOSECONDS_PER_MS
    total = 0
    if duration_ms:
        result = json.loads(backend(LOKI, "/loki/api/v1/query", {
            "query": f"sum(count_over_time({expression} [{duration_ms}ms]))", "time": str(end - 1),
        }))["data"]["result"]
        if result:
            total = int(result[0]["value"][1])
    if remainder_end > start:
        remainder = loki_lines(expression, start, remainder_end, LOKI_MAX_LINES)
        if len(remainder) >= LOKI_MAX_LINES:
            raise ToolError("Loki's query limit prevents an exact count at the sub-millisecond boundary.")
        total += len(remainder)
    return total


def count_logs(service, start=None, end=None, interval=None, keyword=None):
    meta = read_json("case")
    expression = log_expression(meta, service, keyword)
    if service not in meta["logs"]["service_windows"]:
        return {"status": "no_timestamped_records", "service": service, "buckets": [],
                **untimed_log_info(meta["logs"], service)}
    lower, upper = log_window(meta, start, end, service)
    if interval is None:
        minutes = max(1, (upper - lower + 59 * 60 * NANOSECONDS - 1) // (59 * 60 * NANOSECONDS))
        interval = f"{minutes}m"
    amount = re.fullmatch(r"([1-9]\d*)([smh])", interval)
    if amount is None:
        raise ToolError("Use a positive interval such as 10s, 1m, or 1h.")
    width = int(amount[1]) * {"s": 1, "m": 60, "h": 3600}[amount[2]] * NANOSECONDS
    buckets = []
    first_boundary = lower // width * width
    if upper > lower and (upper - 1 - first_boundary) // width + 1 > 240:
        raise ToolError("This would return more than 240 buckets. Use a larger interval or a narrower time range.")
    for boundary in range(first_boundary, upper, width) if lower < upper else ():
        bucket_start, bucket_end = max(lower, boundary), min(upper, boundary + width)
        buckets.append({"start_ns": str(bucket_start), "end_ns": str(bucket_end),
                        "count": count_in_log_window(expression, bucket_start, bucket_end)})
    return {"service": service, "interval": interval, "start_ns": str(lower), "end_ns": str(upper), "buckets": buckets,
            **untimed_log_info(meta["logs"], service)}


def kubectl(args):
    verb, kind, ns, name, view, labels, selector = parse_kubectl(args, read_json("case")["namespace"])
    records = read_json("kubernetes")
    result = records.get(command_key(verb, kind, ns, name, view, labels, selector))
    if result is None and verb == "get" and view in {"table", "wide"} and (selector or labels):
        labels_record = records.get(command_key(verb, kind, ns, "", "table", True, ""))
        table = records.get(command_key(verb, kind, ns, name, view, False, ""))
        if labels_record and table and labels_record["stdout"]:
            label_rows = labels_record["stdout"].splitlines()
            table_rows = table["stdout"].splitlines()
            if table_rows and label_rows[0].split()[-1] == "LABELS":
                label_cells = {line.split()[0]: line.split()[-1] for line in label_rows[1:] if line.strip()}
                candidates = [line for line in table_rows[1:] if line.strip()]
                if all(line.split()[0] in label_cells for line in candidates):
                    filtered = []
                    for line in candidates:
                        cells = label_cells[line.split()[0]]
                        if not selector or selector in cells.split(","):
                            filtered.append(f"{line}   {cells}" if labels else line)
                    header = table_rows[0] + ("   LABELS" if labels else "")
                    result = {"stdout": "\n".join([header, *filtered]) + "\n" if filtered else "",
                              "source": "captured tables, joined by object name",
                              "evidence": [table["evidence"], labels_record["evidence"]]}
    if result is None:
        return {"status": "not_captured", "stdout": ""}
    body = result["stdout"]
    if body.startswith("Error from server (NotFound)"):
        status = "not_found"
    elif not body.strip() or body.startswith("No resources found"):
        status = "empty"
    else:
        status = "ok"
    return {"status": status, **result}


def kubectl_get(resource_type, name=None, namespace=None, label_selector=None):
    if resource_type not in ALIASES:
        raise ToolError(f"Unsupported resource type: {resource_type}")
    args = ["get", resource_type if name is None else f"{resource_type}/{name}"]
    if namespace is not None:
        args.append(f"--namespace={namespace}")
    if label_selector is not None:
        args.append(f"--selector={label_selector}")

    for view in (("-o", "wide", "--show-labels"), ("-o", "wide"), ("--show-labels",), ()):
        result = kubectl([*args, *view])
        if result["status"] != "not_captured":
            return result
    return result


def kubectl_describe(resource_type, name, namespace=None):
    if resource_type not in ALIASES:
        raise ToolError(f"Unsupported resource type: {resource_type}")
    args = ["describe", f"{resource_type}/{name}"]
    if namespace is not None:
        args.append(f"--namespace={namespace}")
    return kubectl(args)


def kubectl_get_events():
    ns = read_json("case")["namespace"]
    result = kubectl(["get", "events", "--namespace", ns])
    if result["status"] != "ok":
        return {**result, "namespace": ns, "events": []}

    events = []
    for line in result.pop("stdout").splitlines():
        if not line.strip() or line.lstrip().startswith("LAST SEEN "):
            continue
        fields = line.split(maxsplit=4)
        if len(fields) < 4 or fields[1] not in {"Normal", "Warning"}:
            raise ToolError("The captured event output has an unsupported format. Use kubectl get events for the original text.")
        age, kind, reason, ref = fields[:4]
        events.append({"age_at_capture": age, "type": kind, "reason": reason,
                       "object_ref": ref, "message": fields[4] if len(fields) == 5 else ""})
    return {**result, "status": "ok" if events else "empty", "namespace": ns, "events": events}


def query_topology(service=None):
    result = read_json("topology")
    if service is not None:
        result["edges"] = [edge for edge in result["edges"] if service in (edge["caller"], edge["callee"])]
    return result


def query_probe(service, port, namespace=None):
    ns = namespace or read_json("case")["namespace"]
    record = next((p for p in read_json("probes") if
                   (p["service_name"], p["port"], p["namespace"]) == (service, port, ns)), None)
    return record or {"status": "not_captured", "namespace": ns, "service_name": service, "port": port}


def node_unit_status(node, unit):
    record = next((row for row in read_json("units") if (row["node"], row["unit"]) == (node, unit)), None)
    return {"status": "ok", **record} if record else {"status": "not_captured", "node": node, "unit": unit}


def evidence_path(name):
    path = Path(name)
    if path.is_absolute() or not path.parts or path.parts[0] not in EVIDENCE_DIRS or ".." in path.parts:
        raise ToolError("Use a relative path starting with code, manifests, or untimed_logs.")
    root = DATA.resolve()
    result = (root / path).resolve()
    if result.parts[:len(root.parts) + 1] != (*root.parts, path.parts[0]):
        raise ToolError("The path leaves the requested evidence directory.")
    return result


def list_files(directory=None):
    directories = [evidence_path(directory)] if directory else [evidence_path(name) for name in EVIDENCE_DIRS]
    files = sorted(path.relative_to(DATA.resolve()).as_posix()
                   for base in directories for path in base.rglob("*") if path.is_file() and not path.is_symlink())
    return {"status": "ok" if files else "not_captured", "files": files}


def read_file(path, start_line=1, limit=120):
    target = evidence_path(path)
    if not target.is_file():
        return {"status": "not_captured", "path": path}
    try:
        with target.open(encoding="utf-8") as file:
            lines = list(islice(file, start_line - 1, start_line + limit))
    except UnicodeError as error:
        raise ToolError("The captured file is not UTF-8 text.") from error
    return {"status": "ok", "path": path, "start_line": start_line, "content": "".join(lines[:limit]),
            "next_start_line": start_line + limit if len(lines) > limit else None}


def validate(name, args):
    if name not in TOOLS or not isinstance(args, dict):
        raise ToolError("Provide a known tool and a JSON object.")
    spec = TOOLS[name]["inputSchema"]
    properties = spec["properties"]
    if set(args) - properties.keys() or set(spec["required"]) - args.keys():
        raise ToolError(f"Expected arguments for {name}: {list(properties)}; required: {spec['required']}.")
    for key, value in args.items():
        rule = properties[key]
        kind = rule.get("type")
        if (
            ("enum" in rule and value not in rule["enum"])
            or (kind == "string" and (not isinstance(value, str) or not value))
            or (kind == "array" and (not isinstance(value, list) or not value
                                     or any(not isinstance(item, str) or not item for item in value)))
            or (kind == "integer" and (type(value) is not int or not rule["minimum"] <= value <= rule["maximum"]))
        ):
            raise ToolError(f"Invalid {key} argument for {name}.")


HANDLERS = {function.__name__: function for function in (
    query_metric, list_log_services, query_logs, count_logs, kubectl, kubectl_get, kubectl_describe,
    kubectl_get_events, query_topology, query_probe, node_unit_status, list_files, read_file,
)}
HANDLERS["list_metrics"] = lambda: read_json("metrics")


def call(name, args):
    validate(name, args)
    return HANDLERS[name](**args)


class ToolServer(BaseHTTPRequestHandler):
    def reply(self, status, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/tools":
            self.reply(200, [dict(name=name, **schema) for name, schema in TOOLS.items() if name != "kubectl"])
        elif self.path == "/case":
            self.reply(200, read_json("case"))
        else:
            self.reply(404, {"error": "Unknown route."})

    def do_POST(self):
        prefix = "/tools/"
        if not self.path.startswith(prefix):
            self.reply(404, {"error": "Unknown route."})
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 1 <= length <= 65536:
                raise ToolError("Request body must be a JSON object of at most 65536 bytes.")
            args = json.loads(self.rfile.read(length))
            self.reply(200, call(self.path[len(prefix):], args))
        except ValueError as error:
            self.reply(400, {"error": str(error)})


def log_rows():
    with gzip.open(DATA / "logs.jsonl.gz", "rt", encoding="utf-8") as file:
        for line in file:
            yield json.loads(line)


def seed_logs():
    window = read_json("case")["logs"]
    if not window["counts"]:
        print("No timestamped logs captured; untimed files are available through the tool API.")
        return
    case_id = read_json("case")["case_id"]
    recent_error = None
    for _ in range(60):
        try:
            backend(LOKI, "/ready")
            break
        except ToolError as error:
            recent_error = error
            time.sleep(1)
    else:
        raise ToolError("Loki did not become ready.") from recent_error
    end = int(window["end_ns"]) + 1
    length_seconds = (end - int(window["start_ns"])) // 10**9 + 1
    count_query = "sum by (service) (count_over_time({case_id=" + json.dumps(case_id) + f"}}[{length_seconds}s]))"

    def counts():
        result = json.loads(backend(LOKI, "/loki/api/v1/query", {"query": count_query, "time": str(end)}))
        return {row["metric"]["service"]: int(row["value"][1]) for row in result["data"]["result"]}

    expected = window["counts"]
    first_counts = counts()
    if first_counts != expected:
        if first_counts.keys() - expected.keys() or any(n > expected[s] for s, n in first_counts.items()):
            raise ToolError("Loki contains unexpected data for this case.")
        service = None
        timestamp = None
        repetitions = defaultdict(int)
        batches = defaultdict(list)

        def push(current, copy, entries):
            labels = {"case_id": case_id, "service": current}
            if copy:
                labels["replay_copy"] = str(copy)
            request = {"streams": [{"stream": labels, "values": entries}]}
            backend(LOKI, "/loki/api/v1/push", payload=gzip.compress(json.dumps(request).encode("utf-8")))

        def flush_batches():
            for index, entries in batches.items():
                if entries:
                    push(service, index, entries)
            batches.clear()

        for name, stamp, body in log_rows():
            if name != service:
                flush_batches()
                service, timestamp = name, None
            if stamp != timestamp:
                timestamp = stamp
                repetitions.clear()
            # Loki merges identical timestamp/body entries inside one stream.
            # Keep repeated source records in distinct streams without altering the evidence.
            copy = repetitions[body]
            repetitions[body] += 1
            batch = batches[copy]
            batch.append([stamp, body])
            if len(batch) == 1000:
                push(service, copy, batch)
                batch.clear()
        flush_batches()
        backend(LOKI, "/flush", method="POST")
    for _ in range(30):
        if counts() == expected:
            break
        time.sleep(1)
    else:
        raise ToolError("Historical log count differed from the fixture after import.")
    print(f"Loki verified {sum(expected.values()):,} entries from {len(expected)} services.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    tool = sub.add_parser("tool")
    tool.add_argument("name", choices=TOOLS)
    tool.add_argument("arguments", nargs="?", default="{}")
    sub.add_parser("seed-logs")
    serve = sub.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=18080)
    if len(sys.argv) > 1 and sys.argv[1] == "kubectl":
        result = kubectl(sys.argv[2:])
        if result["status"] in {"not_captured", "not_found"}:
            print(result["stdout"] or "Command was not captured for this case.", file=sys.stderr)
            return 1
        if result.get("coverage"):
            print(result["coverage"], file=sys.stderr)
        sys.stdout.write(result["stdout"])
        return 0
    args = parser.parse_args()
    if args.mode == "tool":
        print(json.dumps(call(args.name, json.loads(args.arguments)), ensure_ascii=False, indent=2))
    elif args.mode == "seed-logs":
        seed_logs()
    else:
        ThreadingHTTPServer((args.host, args.port), ToolServer).serve_forever()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ToolError, ValueError) as error:
        print(error, file=sys.stderr)
        sys.exit(2)
