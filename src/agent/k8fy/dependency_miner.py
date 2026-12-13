"""dependency_miner.py — mines service-to-service dependency edges from
centralized Athena/Glue log data across every registered fleet cluster (ADR
0029, ROADMAP P15/P18 use case #2's Glue extension).

Complements, not replaces, agentify-discovery's existing live per-cluster
mining (src/adapters/discovery/main.py's _scan_namespace) — this runs
centrally, in the Agent process, alongside log_router.py's existing Athena
connector, querying the same shared Glue table Firehose already aggregates
across every onboarded cluster in one place. Reuses extract_service_calls
verbatim (the actual "does this log mention service X, on what port, with
what outcome" logic, ROADMAP P27 phase 2) — this miner is simply a third
caller of that function.

Runs as a periodic background task (app.py's startup event), not a Claude
tool or an on-demand HTTP handler — same "deterministic, not agentic"
posture as agentify-discovery's own scan cycle. boto3 is synchronous; the
Athena call runs via asyncio.to_thread so it never blocks the event loop
other tool calls share (same discipline as log_platform.py).
"""

import asyncio
import datetime
import logging
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import boto3
import httpx

from config.settings import gateway_auth_headers

from k8fy.service_topology import extract_service_calls

logger = logging.getLogger(__name__)

_MAX_ROWS = 500
_POLL_INTERVAL_SECONDS = 1.0
_MAX_POLL_SECONDS = 10.0

# Matches a Fargate Fluent Bit CRI log line: "<RFC3339 timestamp> <stream>
# <tag> <message>" (e.g. "2026-07-24T22:22:26Z stdout F <app log line>").
# Group 1 is the application's own message text — the only part
# extract_service_calls should ever see, not Fluent Bit's framing.
_CRI_LINE_RE = re.compile(r"^\S+\s+\S+\s+\S\s+(.*)$", re.DOTALL)


def _parse_cri_message(raw_log: str) -> str:
    """Strip a CRI log line's <timestamp> <stream> <tag> prefix. Returns the
    line unchanged if it doesn't match the expected shape — defensive; a
    malformed line just gets scanned as-is rather than dropped."""
    m = _CRI_LINE_RE.match(raw_log)
    return m.group(1) if m else raw_log


def _parse_athena_map(raw: str) -> Dict[str, str]:
    """Athena/Presto renders a map<string,string> column as "{k=v, k2=v2}"
    in query results, not JSON. Good enough for K8s labels (simple flat
    key=value strings, no embedded "=" or ", ") — a known simplification,
    not a general Presto-map parser."""
    raw = raw.strip()
    if not raw or raw in ("{}", "NULL"):
        return {}
    inner = raw.strip("{}")
    result: Dict[str, str] = {}
    for pair in inner.split(", "):
        if "=" in pair:
            k, _, v = pair.partition("=")
            result[k.strip()] = v.strip()
    return result


def _service_for_labels(labels: Dict[str, str], selectors: Dict[str, Dict[str, str]]) -> Optional[str]:
    """Which service (by name) a pod's labels match, via the same
    selector-to-label semantics K8s itself uses to build Service endpoints —
    ported from agentify-discovery's main.py::_service_for_pod, fed a stored
    selector map (this miner has no live cluster access) instead of a live
    Service list. A selector with no keys never matches (same as live)."""
    for name, selector in selectors.items():
        if selector and all(labels.get(k) == v for k, v in selector.items()):
            return name
    return None


def _partition_predicate(hours_back: int) -> str:
    """OR'd (year,month,day,hour) predicates covering the last `hours_back`
    hours (inclusive of the current one) — same partition-pruning shape as
    log_platform.py's own helper, deliberately duplicated rather than
    imported (this module and log_platform.py don't share private
    internals, same spirit as service_topology.py's two independent
    agent/discovery copies)."""
    now = datetime.datetime.now(datetime.timezone.utc)
    clauses = []
    for i in range(hours_back):
        t = now - datetime.timedelta(hours=i)
        clauses.append(
            f"(year='{t.year:04d}' AND month='{t.month:02d}' AND day='{t.day:02d}' AND hour='{t.hour:02d}')"
        )
    return "(" + " OR ".join(clauses) + ")"


def _build_query(database: str, table: str, cluster_id: str, namespace: str, hours_back: int, limit: int) -> str:
    where = [
        _partition_predicate(hours_back),
        f"cluster_id = '{cluster_id}'",
        f"kubernetes.namespace_name = '{namespace}'",
    ]
    return (
        f"SELECT kubernetes.pod_name AS pod_name, kubernetes.labels AS labels, log "
        f"FROM {database}.{table} WHERE {' AND '.join(where)} "
        f"ORDER BY year DESC, month DESC, day DESC, hour DESC LIMIT {limit}"
    )


def _run_query_sync(query: str, workgroup: str, database: str, region: str) -> Dict[str, Any]:
    """Synchronous start->poll->fetch — always called via asyncio.to_thread.
    Same shape as log_platform.py's _run_query_sync (a separate copy, not
    imported, for the same reason _partition_predicate is above). region is
    passed explicitly because this deployment's botocore version only reads
    AWS_DEFAULT_REGION, not the AWS_REGION env var the pod actually sets —
    confirmed live (2026-08-30) via NoRegionError despite AWS_REGION being set."""
    client = boto3.client("athena", region_name=region)
    start = client.start_query_execution(
        QueryString=query,
        QueryExecutionContext={"Database": database},
        WorkGroup=workgroup,
    )
    query_id = start["QueryExecutionId"]

    elapsed = 0.0
    while elapsed < _MAX_POLL_SECONDS:
        status = client.get_query_execution(QueryExecutionId=query_id)["QueryExecution"]["Status"]
        state = status["State"]
        if state == "SUCCEEDED":
            break
        if state in ("FAILED", "CANCELLED"):
            reason = status.get("StateChangeReason", "unknown error")
            return {"error": f"Athena query {state.lower()}: {reason}"}
        time.sleep(_POLL_INTERVAL_SECONDS)
        elapsed += _POLL_INTERVAL_SECONDS
    else:
        return {"error": f"Athena query timed out after {_MAX_POLL_SECONDS}s (query_id={query_id})"}

    results = client.get_query_results(QueryExecutionId=query_id, MaxResults=_MAX_ROWS)
    rows = results["ResultSet"]["Rows"]
    if not rows:
        return {"rows": []}
    data_rows = rows[1:]  # rows[0] is the header row
    parsed = []
    for row in data_rows:
        values = [c.get("VarCharValue", "") for c in row.get("Data", [])]
        if len(values) >= 3:
            parsed.append({"pod_name": values[0], "labels": values[1], "log": values[2]})
    return {"rows": parsed}


async def _fetch_registered_clusters(backend_url: str) -> List[Dict[str, Any]]:
    """Every registered fleet cluster (id + onboarded namespaces), read from
    the Hub's admin API. Degrades to an empty list on any failure (same
    convention as every other Hub-read helper in this codebase) — a failed
    cycle just mines nothing this time, not a crash."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{backend_url.rstrip('/')}/admin/integrations", headers=gateway_auth_headers(),
            )
            resp.raise_for_status()
            return resp.json() or []
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("dependency_miner: failed to list registered clusters: %s", e)
        return []


async def _fetch_selectors(backend_url: str, cluster_id: str, namespace: str) -> Dict[str, Dict[str, str]]:
    """One (cluster, namespace)'s known services and their selectors (ADR
    0029). Doubles as the known-services set extract_service_calls needs
    — its keys ARE the known service names, no separate fetch required."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{backend_url.rstrip('/')}/api/cluster-service-selectors",
                params={"cluster_id": cluster_id, "namespace": namespace},
                headers=gateway_auth_headers(),
            )
            resp.raise_for_status()
            return resp.json().get("selectors", {}) or {}
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("dependency_miner: failed to fetch selectors for %s/%s: %s", cluster_id, namespace, e)
        return {}


async def _push_edge(
    backend_url: str,
    cluster_id: str,
    namespace: str,
    from_service: str,
    to_service: str,
    port: Optional[int] = None,
    outcome: Optional[str] = None,
    path: str = "",
    caller_pod: str = "",
    match_kind: str = "",
    source: str = "",
) -> None:
    """Push one discovered edge — no bearer token (ADR 0029's trusted-
    internal-caller path; this miner is the Agent, on the same trusted,
    unauthenticated boundary every other Agent-to-Hub call already uses).
    Best-effort: log-and-swallow on failure, same as every other push_* in
    this codebase — one dropped edge never blocks the rest of the cycle.

    port/outcome/path (ROADMAP P27 phases 2 and 4) are sent as 0/""/"" when
    unknown — see service_topology.py's upsert_service_dependency for why
    those rather than omitting the fields (they're the Hub schema's "not
    captured" sentinels). caller_pod/match_kind/source (phase 4, caller
    cardinality and provenance) follow the identical "send explicit empty
    string, never omit" convention — see upsert_service_dependency's own
    note on why an empty caller_pod/source is skipped Hub-side rather than
    stored as a sentinel.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{backend_url.rstrip('/')}/api/service-dependencies",
                json={
                    "namespace": namespace,
                    "from_service": from_service,
                    "to_service": to_service,
                    "cluster_id": cluster_id,
                    "port": port or 0,
                    "outcome": outcome or "",
                    "path": path or "",
                    "caller_pod": caller_pod or "",
                    "match_kind": match_kind or "",
                    "source": source or "",
                },
                headers=gateway_auth_headers(),
            )
            resp.raise_for_status()
    except httpx.HTTPError as e:
        logger.warning(
            "dependency_miner: push_edge failed for %s/%s->%s in cluster=%s: %s",
            namespace, from_service, to_service, cluster_id, e,
        )


async def _push_service_labels(
    backend_url: str, cluster_id: str, namespace: str, service: str,
    labels: Dict[str, str], tracked_keys: Set[str],
) -> None:
    """Record every one of this pod's labels whose key is in `tracked_keys`
    (ROADMAP P32, ADR 0043) — one POST per tracked key found, mirroring
    _push_edge's own one-call-per-fact shape. Called once per pod that
    successfully resolved a from_service, by every miner that already does
    that resolution (this one, the Splunk miner, Discovery's live scan) —
    the label dict was already computed for _service_for_labels above; this
    is the only place in this codebase anything downstream of that match
    survives past the match itself. Best-effort, same log-and-swallow
    discipline as _push_edge: one dropped label observation never blocks
    the rest of the cycle, and an untracked key is simply never sent — no
    call, not a server-side rejection."""
    for key in tracked_keys:
        value = labels.get(key)
        if not value:
            continue
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.post(
                    f"{backend_url.rstrip('/')}/api/service-labels",
                    json={
                        "namespace": namespace,
                        "service": service,
                        "cluster_id": cluster_id,
                        "label_key": key,
                        "label_value": value,
                    },
                    headers=gateway_auth_headers(),
                )
                resp.raise_for_status()
        except httpx.HTTPError as e:
            logger.warning(
                "dependency_miner: push_service_labels failed for %s/%s (key=%s) in cluster=%s: %s",
                namespace, service, key, cluster_id, e,
            )


async def _mine_namespace(
    backend_url: str, athena_config: Dict[str, str], cluster_id: str, namespace: str, hours_back: int,
    tracked_label_keys: Optional[Set[str]] = None,
) -> None:
    """Mine one (cluster, namespace)'s recently-landed log partition for
    service-dependency edges, pushing each discovered (from, to, port, path)
    at most once PER CONTRIBUTING POD per cycle (evidence_count already
    accumulates cluster-side across cycles — no need to push a duplicate
    within one *pod's* own observations). port (phase 2) and path (phase 4)
    are both part of the per-pod dedup key, since a row is now split by both;
    the outcome pushed for that one push is the last KNOWN outcome seen for
    that (to, port, path) within this pod's own log window — a later
    unclassifiable line never erases an earlier confident one.

    pod_name is now ALSO part of the cross-pod `pushed` key (ROADMAP P27
    phase 4, caller cardinality) — deliberately changed from the original
    (from, to, port, path)-only key. That narrower key predates caller
    cardinality and was correct for its own purpose (evidence_count doesn't
    care which pod confirmed an edge), but it would silently suppress every
    pod after the first to confirm the same edge in one cycle, which is
    exactly the signal caller cardinality exists to capture. Each distinct
    contributing pod now gets its own push."""
    selectors = await _fetch_selectors(backend_url, cluster_id, namespace)
    if not selectors:
        return  # no known services (or the fetch failed) — nothing to attribute logs to

    known_services: Set[str] = set(selectors.keys())
    workgroup = athena_config.get("workgroup", "")
    database = athena_config.get("database", "")
    table = athena_config.get("table", "")
    region = athena_config.get("region", "")
    query = _build_query(database, table, cluster_id, namespace, hours_back, _MAX_ROWS)

    try:
        result = await asyncio.to_thread(_run_query_sync, query, workgroup, database, region)
    except Exception as e:  # noqa: BLE001 — boto3 raises many distinct exception types
        logger.warning("dependency_miner: Athena query failed for cluster=%s namespace=%s: %s", cluster_id, namespace, e)
        return
    if "error" in result:
        logger.warning("dependency_miner: %s (cluster=%s namespace=%s)", result["error"], cluster_id, namespace)
        return

    # Group each pod's log lines together so extract_service_calls sees that
    # pod's full recently-landed text at once (it splits by line internally
    # only for outcome context, ROADMAP P27 phase 2) — matches Discovery's
    # own live-mining unit of work (one pod's fetched tail as a whole).
    by_pod: Dict[str, List[str]] = {}
    pod_labels: Dict[str, Dict[str, str]] = {}
    for row in result.get("rows", []):
        pod_name = row["pod_name"]
        pod_labels.setdefault(pod_name, _parse_athena_map(row["labels"]))
        by_pod.setdefault(pod_name, []).append(_parse_cri_message(row["log"]))

    pushed: Set[Tuple[str, str, int, str, str]] = set()
    for pod_name, lines in by_pod.items():
        from_service = _service_for_labels(pod_labels.get(pod_name, {}), selectors)
        if not from_service:
            continue
        if tracked_label_keys:
            await _push_service_labels(
                backend_url, cluster_id, namespace, from_service, pod_labels.get(pod_name, {}), tracked_label_keys,
            )
        log_text = "\n".join(lines)

        # Last KNOWN outcome per (to_service, port, path) wins within this
        # pod's own log window (ROADMAP P27 phase 2; path joined the key in
        # phase 4 — two distinct paths on the same (service, port) are two
        # distinct rows, not one, so collapsing them here would silently
        # discard one path's evidence). extract_service_calls returns
        # observations in line order, so a later one reflects more recent
        # state than an earlier one for the same target. A line that
        # mentions the target again without a classifiable outcome must not
        # erase an earlier confident one.
        #
        # match_kind (ROADMAP P27 phase 4, provenance) follows a DIFFERENT
        # rule, deliberately: once a key has been seen via the qualified
        # FQDN form, it stays "qualified" for the rest of this pod's window
        # even if a later line only matched the weaker bare form — the
        # strongest evidence seen wins, not whichever line came last.
        last_state: Dict[Tuple[str, int, str], Tuple[Optional[str], str]] = {}
        for obs in extract_service_calls(log_text, namespace, known_services):
            if obs.service == from_service:
                continue
            key = (obs.service, obs.port or 0, obs.path)
            prev_outcome, prev_match_kind = last_state.get(key, (None, ""))
            outcome = obs.outcome if obs.outcome is not None else prev_outcome
            match_kind = "qualified" if "qualified" in (prev_match_kind, obs.match_kind) else obs.match_kind
            last_state[key] = (outcome, match_kind)

        for (to_service, port, path), (outcome, match_kind) in last_state.items():
            edge = (from_service, to_service, port, path, pod_name)
            if edge in pushed:
                continue
            pushed.add(edge)
            await _push_edge(
                backend_url, cluster_id, namespace, from_service, to_service,
                port=port, outcome=outcome, path=path, caller_pod=pod_name,
                match_kind=match_kind, source="glue",
            )


async def run_once(
    backend_url: str, athena_config: Dict[str, str], hours_back: int = 2,
    tracked_label_keys: Optional[Set[str]] = None,
) -> None:
    """One full mining cycle across every registered fleet cluster's
    onboarded namespaces. Never raises — a failure mining one
    (cluster, namespace) never blocks the others (same log-and-continue
    discipline as agentify-discovery's own _scan_once).

    tracked_label_keys (ROADMAP P32, ADR 0043): which pod label keys to
    also capture into service_labels this cycle, alongside the edges this
    function already mines — None/empty means "no label capture", not an
    error (TRACKED_LABEL_KEYS is an independent, optional config knob from
    ATHENA_*, same as Splunk mining's own config)."""
    if not (athena_config.get("workgroup") and athena_config.get("database") and athena_config.get("table")):
        logger.info("dependency_miner: Athena not configured, skipping this cycle")
        return

    clusters = await _fetch_registered_clusters(backend_url)
    for cluster in clusters:
        cluster_id = cluster.get("id", "")
        if not cluster_id:
            continue
        for namespace in cluster.get("namespaces") or []:
            try:
                await _mine_namespace(backend_url, athena_config, cluster_id, namespace, hours_back, tracked_label_keys)
            except Exception:
                logger.exception("dependency_miner: mining failed for cluster=%s namespace=%s", cluster_id, namespace)


async def run_forever(
    backend_url: str, athena_config: Dict[str, str], interval_seconds: int, shutdown: asyncio.Event,
    tracked_label_keys: Optional[Set[str]] = None,
) -> None:
    """Periodic background task — same shape as agentify-discovery's own
    scan-cycle ticker (main.py::_run): run once, then wait up to
    interval_seconds for shutdown before the next cycle. Never raises out of
    the loop; a failed cycle just tries again next time."""
    while not shutdown.is_set():
        try:
            await run_once(backend_url, athena_config, tracked_label_keys=tracked_label_keys)
        except Exception:
            logger.exception("dependency_miner: mining cycle failed")
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass  # normal: next cycle starts
