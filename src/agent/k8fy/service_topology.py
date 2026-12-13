"""service_topology.py — mine a service dependency graph out of log text
(service-topology brainstorm, Option 2 — see ROADMAP/ADR 0011).

Diagnosis today is scoped to one service at a time: `DiagnoseSkill` has no
way to know that a symptom in `payment-backend` might actually be caused by
`payment-prod`, one hop downstream. Building a full dependency graph properly
means distributed tracing or a service mesh (ADR 0011 already defers both
until "we need cross-service traces") — expensive, and requires instrumenting
every service. This is the cheap middle ground: scan log text already
flowing through `get_logs()` for K8s-DNS-shaped hostnames that match a
namespace's *real* known services, and record those as directed edges with
an evidence count. No new infrastructure, no app instrumentation — just
reading logs that already exist.

Deliberately precision-over-recall: a bare, unqualified service-name mention
(e.g. a log line saying "payment-backend restarted") is NOT enough evidence —
too many words could coincidentally match a real service name. Only mentions
shaped like `<service>.<namespace>` (optionally `.svc.cluster.local`), where
BOTH the service is a real known service in that namespace AND the namespace
segment matches, count as evidence. This is a deliberate, revisitable
precision/recall tradeoff, not an oversight — expect the graph to be sparse
against apps that don't log outbound hostnames, and expect it to say nothing
rather than something wrong.
"""

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx

from config.settings import gateway_auth_headers

logger = logging.getLogger(__name__)

# <label>.<label> optionally followed by the K8s in-cluster DNS suffix.
# Permissive on purpose — cross-validation against known_services/namespace
# (not this regex) is what keeps false positives out; see module docstring.
_HOSTNAME_RE = re.compile(
    r"\b([a-z0-9](?:[a-z0-9-]*[a-z0-9])?)\.([a-z0-9](?:[a-z0-9-]*[a-z0-9])?)(?:\.svc\.cluster\.local)?\b"
)

# Bare in-cluster hostnames, e.g. "http://agentify-backend:8080".
#
# Kubernetes resolves a short service name through the pod's search domain, so
# in-cluster callers almost never write the FQDN. That meant this miner could
# only ever see dependencies logged in a form nobody actually uses: confirmed
# 2026-09-01, the agentify namespace's own services address each other as
# "http://agentify-backend:8080" and produced ZERO edges, while the payments
# namespace produced five only because its test workloads were written to log
# FQDNs on purpose.
#
# A bare name counts ONLY in a hostname context — immediately after "//", or
# immediately before ":<port>" — because a service named "payment" would
# otherwise match the word "payment" in ordinary log prose. Validation against
# the live Service list is the second guard. The boundary is pinned by
# test_extract_rejects_bare_unqualified_mention: "payment-backend restarted due
# to OOMKilled" must still yield nothing.
#
# A bare name is namespace-local by construction (that is what the search domain
# does), so checking it against the scanned namespace's own Service list is
# exactly the right test.
_URL_HOST_RE = re.compile(r"//([a-z0-9][a-z0-9.-]*)")
_HOST_PORT_RE = re.compile(r"(?<![\w.-])([a-z0-9][a-z0-9-]*):(\d{2,5})(?![\w.])")


def extract_service_mentions(log_text: str, namespace: str, known_services: Set[str]) -> Set[str]:
    """Find candidate service hostnames in log text, in two forms:

      - qualified — `<service>.<namespace>[.svc.cluster.local]`, counted only
        when the namespace segment equals `namespace`;
      - bare — a short name in a hostname context (`//<name>` or
        `<name>:<port>`), which Kubernetes resolves within the pod's own
        namespace. This is the form in-cluster callers actually use.

    Either way the name must be in `known_services` — real ground truth, not
    just regex-shaped text. Returns the set of validated service names (never
    includes `namespace` itself, never raises on malformed input).

    Implemented in terms of extract_service_calls (ROADMAP P27 phase 2) —
    same matches, this just drops the port/outcome detail nothing here needs.
    """
    return {obs.service for obs in extract_service_calls(log_text, namespace, known_services)}


# ── Outcome and port capture (ROADMAP P27 phase 2) ───────────────────────────
#
# A mined edge today is four facts — from_service, to_service, evidence_count,
# first/last_seen — so a healthy call and a failed one produce identical rows.
# CallObservation and extract_service_calls add two fields already sitting in
# the log text and previously discarded: which port was called (bare host:port
# form only — a qualified FQDN mention carries no port in the matched text
# itself, and no attempt is made to guess one nearby), and whether that
# specific call succeeded, failed, or timed out.
#
# extract_service_mentions is NOT changed in place — it is pinned by ~26 tests
# across this file and its Discovery twin, and imported verbatim by
# dependency_miner.py. Instead it is reimplemented below in terms of this
# richer function, which is behavior-preserving: none of the regexes above can
# match across a newline (no character class includes "\n"), so scanning
# line-by-line here finds exactly the same mentions extract_service_mentions
# always has — line-splitting only adds per-line context for outcome
# inference, it does not change which hostnames are found.
@dataclass(frozen=True)
class CallObservation:
    """One validated service mention, plus what could be learned about that
    specific call from the same log line it appeared on."""
    service: str
    port: Optional[int] = None      # known only when a :<port> immediately follows the host
    outcome: Optional[str] = None   # "success" | "failure" | "timeout" | None (unknown)
    path: str = ""                  # normalized operation class, "" when not captured (ROADMAP P27 phase 4)
    # ROADMAP P27 phase 4 (provenance). "qualified" | "bare" — which of the
    # three match loops in extract_service_calls produced this observation.
    # Not a detection change, just a label on a distinction the matcher
    # already makes: _HOSTNAME_RE is the qualified FQDN form, _URL_HOST_RE/
    # _HOST_PORT_RE are both bare-name forms (weaker evidence — a short name
    # resolved via the pod's own search domain, not a fully-qualified one).
    match_kind: str = ""


# Trigger words/symbols that make a following 3-digit number a plausible HTTP
# status code rather than a coincidental number (a duration, a retry count, a
# port). Checked first, before any keyword, because it's the strongest signal
# available in ordinary log text.
_HTTP_STATUS_RE = re.compile(
    r"(?:->|status(?:=|\s*:\s*|\s+is\s+)?|responded|response|returned)\s*\**\b([1-5]\d{2})\b",
    re.IGNORECASE,
)
_TIMEOUT_RE = re.compile(r"\b(?:timeout|timed out)\b", re.IGNORECASE)
_FAILURE_WORDS_RE = re.compile(r"\b(?:unreachable|refused|failed|failure|unavailable)\b", re.IGNORECASE)
_SUCCESS_WORDS_RE = re.compile(r"\bok\b", re.IGNORECASE)


def _infer_outcome(line: str) -> Optional[str]:
    """Best-effort outcome classification for one log line. Deliberately
    conservative and ordered by confidence, so a weaker keyword elsewhere on
    the line never overrides a stronger signal. Returns None (unknown) far
    more often than a real APM would — that is by design: outcome vocabulary
    is per-logger, so a wrong guess here corrupts the confidence model this
    data feeds (evidence_count / coverage), while an honest "unknown" just
    stays out of the outcome counters and is visible as such."""
    m = _HTTP_STATUS_RE.search(line)
    if m:
        code = int(m.group(1))
        return "success" if code < 400 else "failure"
    if _TIMEOUT_RE.search(line):
        return "timeout"
    if _FAILURE_WORDS_RE.search(line):
        return "failure"
    if _SUCCESS_WORDS_RE.search(line):
        return "success"
    return None


# ── Path / operation class (ROADMAP P27 phase 4) ──────────────────────────────
#
# A raw path has unbounded cardinality (/orders/12345 vs /orders/67890), unlike
# port — storing it as-is would fragment evidence across effectively-infinite
# rows. Normalizing first turns it into a bounded "operation class":
# /orders/12345 -> /orders/:id. Deliberately simple and conservative, same
# spirit as the rest of this pipeline (no OpenAPI inference, no ML) — a
# segment becomes :id only when it is unambiguously an identifier shape.
_NUMERIC_SEGMENT_RE = re.compile(r"^\d+$")
_UUID_SEGMENT_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
_HEX_SEGMENT_RE = re.compile(r"^[0-9a-f]{16,}$", re.IGNORECASE)

# Matches immediately after a validated hostname (via re.match(line, pos), so
# no leading ^): an optional :<port>, then an optional /<path>. The path stops
# at the first whitespace/quote/bracket/comma/?, which keeps a query string or
# trailing log prose (" -> 200", attempt 3/3)") out of the capture entirely —
# there is no separate strip-the-query-string step because there is nothing to
# strip; it was never captured.
_PATH_SUFFIX_RE = re.compile(r"(?::(\d{2,5}))?(/[^\s\"'()<>,?]*)?")
_MAX_RAW_PATH_LEN = 200  # a longer capture is more likely log prose than a real path


def _normalize_path(raw: str) -> str:
    """/orders/12345 -> /orders/:id. Empty or unparseable input -> "" (the
    "not captured" sentinel everywhere else in this pipeline uses). A bare
    "/" with nothing after it normalizes to "" too — unlike "/health" or
    "/v1/pki/issue", it names no operation, so it carries no more
    diagnostic value than "no path captured" at all. Without this, a log
    line ending "host/" (no path) and one ending just "host" (also no
    path) would split the same edge's evidence across two rows instead of
    accumulating in one."""
    if not raw or raw == "/" or len(raw) > _MAX_RAW_PATH_LEN:
        return ""
    segments = raw.split("/")
    normalized = []
    for seg in segments:
        if seg and (
            _NUMERIC_SEGMENT_RE.match(seg)
            or _UUID_SEGMENT_RE.match(seg)
            or _HEX_SEGMENT_RE.match(seg)
        ):
            normalized.append(":id")
        else:
            normalized.append(seg)
    return "/".join(normalized)


def _peek_port_and_path(line: str, pos: int) -> "Tuple[Optional[int], str]":
    """Looks immediately after a validated hostname match for an optional
    `:<port>` and an optional `/<path>` — the shape a URL takes right after
    its host (`http://host:port/path`). Best-effort: a line with neither
    yields (None, "") rather than failing anything.
    """
    m = _PATH_SUFFIX_RE.match(line, pos)
    port = int(m.group(1)) if m.group(1) else None
    return port, _normalize_path(m.group(2) or "")


def extract_service_calls(log_text: str, namespace: str, known_services: Set[str]) -> List[CallObservation]:
    """Like extract_service_mentions, but keeps the port, the normalized path,
    and infers an outcome from the same line each mention appeared on.

    Iterates line-by-line — unlike extract_service_mentions, which scans the
    whole blob at once — because outcome context is local to one line; see
    the module note above for why this doesn't change which mentions are
    found. Returns one CallObservation per (line, mention): a repeated
    mention across multiple lines yields multiple entries, since each one may
    carry a different outcome. Callers that need "at most once per cycle"
    dedup (all three miners do) decide that policy themselves.
    """
    if not log_text or not known_services:
        return []

    observations: List[CallObservation] = []
    for line in log_text.split("\n"):
        outcome = _infer_outcome(line)

        for m in _HOSTNAME_RE.finditer(line):
            service_candidate, namespace_candidate = m.group(1), m.group(2)
            if namespace_candidate == namespace and service_candidate in known_services:
                port, path = _peek_port_and_path(line, m.end())
                observations.append(
                    CallObservation(
                        service=service_candidate, port=port, outcome=outcome, path=path, match_kind="qualified",
                    )
                )

        for m in _URL_HOST_RE.finditer(line):
            host = m.group(1)
            if "." in host:
                continue
            if host in known_services:
                port, path = _peek_port_and_path(line, m.end())
                observations.append(
                    CallObservation(service=host, port=port, outcome=outcome, path=path, match_kind="bare")
                )

        for m in _HOST_PORT_RE.finditer(line):
            name, port_str = m.group(1), m.group(2)
            if name in known_services:
                # Port is already known from this match itself; only the path
                # half of the peek is used here.
                _, path = _peek_port_and_path(line, m.end())
                observations.append(
                    CallObservation(
                        service=name, port=int(port_str), outcome=outcome, path=path, match_kind="bare",
                    )
                )

    return observations


# ── Beyond the namespace boundary (ROADMAP P27 phase 3) ──────────────────────
#
# extract_service_mentions deliberately returns only in-namespace targets
# validated against the live Service list. That makes every edge it produces
# trustworthy and every diagram built on it a claim about ONE namespace — which
# is false as architecture. The agent calls vault.vault, api.anthropic.com and
# an RDS endpoint; none of those can ever appear.
#
# This function captures the rest, in a SEPARATE and WEAKER trust tier. It is a
# separate function rather than a wider return from the one above because that
# one is duplicated in the agent, imported by the Glue miner, and pinned by 24
# tests; widening it would put every existing edge at risk for the benefit of a
# less certain one.
#
# THE WHOLE DIFFICULTY IS FALSE POSITIVES. A log line is full of dotted strings
# that are not hosts: version numbers ("1.2.3"), Java packages
# ("com.example.Foo"), file names ("config.yaml"), durations, JSON keys. The
# in-cluster miner is safe because it validates against a real Service list;
# there is no equivalent list for the public internet. So the guards are:
#
#   1. hostname CONTEXT only — immediately after "//" or before ":<port>";
#   2. the last label must look like a TLD: alphabetic, at least two chars,
#      which rejects "1.2.3", "config.yaml" (yaml passes shape but see 4),
#      and anything ending in a digit;
#   3. no IP addresses, no localhost, no *.local, no single-label names;
#   4. an explicit deny-list of file-ish and package-ish suffixes that pass the
#      TLD shape test but never name a service we call.
#
# A cross-namespace target is the one case that CAN be validated: its namespace
# segment must be one the Hub actually tracks.
_TLD_RE = re.compile(r"^[a-z]{2,}$")

# Suffixes that satisfy the "looks like a TLD" test and are never a host we
# called. Kept short and specific on purpose — a long speculative list would
# start hiding real egress.
_NOT_A_HOST_SUFFIX = frozenset({
    "yaml", "yml", "json", "log", "txt", "md", "conf", "ini", "toml", "pem",
    "crt", "key", "sql", "py", "go", "ts", "js", "tsx", "html", "css", "sh",
    "jar", "war", "class", "java", "so", "gz", "zip", "tar", "lock", "sum",
})

_PRIVATE_PREFIXES = ("10.", "127.", "192.168.", "169.254.", "0.")


def _looks_like_a_real_host(host: str) -> bool:
    """A conservative "is this a hostname we called" test — see the notes above."""
    if not host or len(host) > 253 or ".." in host:
        return False
    labels = host.split(".")
    if len(labels) < 2 or any(not lab for lab in labels):
        return False
    if not _TLD_RE.match(labels[-1]):
        return False                      # rejects 1.2.3, foo.bar2, trailing digits
    if labels[-1] in _NOT_A_HOST_SUFFIX:
        return False                      # config.yaml, Foo.class, go.sum
    if host.startswith(_PRIVATE_PREFIXES) or host == "localhost":
        return False
    # An all-numeric-label name is an IP, not a host we can name.
    if all(lab.isdigit() for lab in labels[:-1]):
        return False
    return True


def extract_external_mentions(
    log_text: str, namespace: str, services_by_namespace: Dict[str, Set[str]]
) -> Set[Tuple[str, str]]:
    """Targets OUTSIDE this namespace, as (kind, target) pairs.

    `services_by_namespace` maps every namespace this cluster has to its real
    Service names. BOTH segments of a cross-namespace target are checked
    against it — the namespace must exist AND the service must be a real
    Service in that namespace.

    Validating only the namespace was not enough, and the failure was live on
    2026-09-05: `_HOSTNAME_RE`'s character class accepts hex and hyphens, so a
    trace UUID followed by a dot and a real namespace ("c53b9dca-f4c0-….vault")
    passed as a service call and drew three phantom boxes. Requiring the
    service segment to be a real Service removes the entire class rather than
    pattern-matching UUIDs, which is what the same-namespace miner has always
    done and why it has never had this problem.

    "external" (a public hostname) remains unvalidatable and is gated off by
    default — see MINE_EXTERNAL_EGRESS.
    """
    if not log_text:
        return set()

    found: Set[Tuple[str, str]] = set()

    # Qualified in-cluster names pointing at a DIFFERENT namespace. The trailing
    # .svc.cluster.local is optional, exactly as in the same-namespace path.
    for service_candidate, namespace_candidate in _HOSTNAME_RE.findall(log_text):
        if namespace_candidate == namespace:
            continue                      # the same-namespace miner owns this
        # BOTH segments, not just the namespace. See the docstring.
        if service_candidate in services_by_namespace.get(namespace_candidate, frozenset()):
            found.add(("cross_namespace", f"{service_candidate}.{namespace_candidate}"))

    # Public hostnames, in a hostname context only.
    for host in _URL_HOST_RE.findall(log_text):
        h = host.rstrip(".").lower()
        if h.endswith(".svc.cluster.local") or h.endswith(".cluster.local") or h.endswith(".local"):
            continue                      # in-cluster; handled above
        if _looks_like_a_real_host(h):
            found.add(("external", h))

    return found


async def resolve_cross_cluster_target(
    host: str, backend_url: str, kinds: List[str], cache: Dict[str, List[str]],
) -> List[str]:
    """Which cluster_id(s), if any, run an ingress/route fronting `host` —
    the validation that promotes an "external"-shaped hostname mention to
    the stronger `cross_cluster` tier (ROADMAP P31 phase 1, ADR 0037).
    Wraps `GET /admin/ingress-lookup`, same best-effort/degrade-to-empty
    convention as every other Hub call here. `cache` memoizes per scan
    cycle (keyed by host) so N pods mentioning the same migrating host cost
    one HTTP call, not N.

    Mirrored from src/adapters/discovery/service_topology.py per ADR 0029's
    duplication convention — not currently wired into this module's own
    mine_service_dependencies (which never calls extract_external_mentions
    at all), kept in sync for consistency should that change later.
    """
    if host in cache:
        return cache[host]
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{backend_url.rstrip('/')}/admin/ingress-lookup",
                params={"host": host, "kinds": ",".join(kinds)},
                headers=gateway_auth_headers(),
            )
            resp.raise_for_status()
            cluster_ids = (resp.json() or {}).get("cluster_ids") or []
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("resolve_cross_cluster_target failed for host=%s: %s", host, e)
        cluster_ids = []
    cache[host] = cluster_ids
    return cluster_ids


async def fetch_tracked_pairs(backend_url: str) -> List[str]:
    """Every tracked `"namespace/service"` pair the Hub knows about.

    Same `GET /admin/tracked` endpoint `get_known_services` wraps, without the
    namespace filter — callers that do not yet know the namespace need the whole
    list to resolve one. Degrades to an empty list on any failure, like every
    other best-effort fetch here.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{backend_url.rstrip('/')}/admin/tracked", headers=gateway_auth_headers())
            resp.raise_for_status()
            return resp.json() or []
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("fetch_tracked_pairs failed: %s", e)
        return []


async def get_known_services(namespace: str, backend_url: str) -> Set[str]:
    """Real services tracked for this namespace — the ground truth
    `extract_service_mentions` cross-validates candidates against. Wraps the
    existing `GET /admin/tracked` endpoint (entries are `"namespace/service"`
    strings); degrades to an empty set on any failure, same as every other
    best-effort fetch in this codebase.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{backend_url.rstrip('/')}/admin/tracked", headers=gateway_auth_headers())
            resp.raise_for_status()
            entries: List[str] = resp.json() or []
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("get_known_services failed for namespace=%s: %s", namespace, e)
        return set()

    services = set()
    for entry in entries:
        ns, _, service = entry.partition("/")
        if ns == namespace and service:
            services.add(service)
    return services


async def upsert_service_dependency(
    namespace: str,
    from_service: str,
    to_service: str,
    backend_url: str,
    port: Optional[int] = None,
    outcome: Optional[str] = None,
    path: str = "",
    caller_pod: str = "",
    match_kind: str = "",
    source: str = "",
) -> None:
    """Record one piece of evidence for a from->to edge. Best-effort: any
    failure is logged and swallowed — losing one piece of evidence never
    surfaces as a diagnosis error.

    port/outcome/path (ROADMAP P27 phases 2 and 4) are sent as 0/""/"" when
    unknown, not omitted — the Hub's schema uses those as the "not captured"
    sentinels (NULL would break the UNIQUE constraint that accumulates
    evidence per port/path).

    caller_pod (phase 4, caller cardinality) is likewise sent explicitly as
    "" when this call has no pod identity to report — never omitted — but
    unlike port/outcome/path it is NOT a value the Hub stores as a sentinel
    on the edge row itself; an empty caller_pod means "nothing to upsert
    into service_dependency_callers this time," skipped there entirely
    rather than counted as a phantom caller.

    match_kind/source (phase 4, provenance): match_kind ("qualified" |
    "bare" | "") increments one of the edge row's two match-strength
    counters, same sentinel convention as outcome. source ("live" | "glue" |
    "agent_skill" | "") rides alongside caller_pod into
    service_dependency_callers — like caller_pod, an empty source means
    nothing to record there, never a phantom entry.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                f"{backend_url.rstrip('/')}/api/service-dependencies",
                json={
                    "namespace": namespace,
                    "from_service": from_service,
                    "to_service": to_service,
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
            "upsert_service_dependency failed for %s/%s->%s: %s", namespace, from_service, to_service, e
        )


async def fetch_service_dependencies(namespace: str, backend_url: str) -> List[Dict[str, Any]]:
    """Read the namespace's already-mined graph. Degrades to an empty list on
    any failure — a missing graph should never block diagnosis."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{backend_url.rstrip('/')}/api/service-dependencies", params={"namespace": namespace},
                headers=gateway_auth_headers(),
            )
            resp.raise_for_status()
            return resp.json() or []
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("fetch_service_dependencies failed for namespace=%s: %s", namespace, e)
        return []


async def fetch_cold_services(
    namespace: str, backend_url: str, stale_days: int = 14, scanned_within_days: int = 2,
) -> List[Dict[str, Any]]:
    """Read the namespace's "gone quiet, not just unscanned" services
    (ROADMAP P31 phase 2, ADR 0038). Degrades to an empty list on any
    failure, same convention as fetch_service_dependencies — a missing
    report should never block a turn, just mean "nothing to report"."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{backend_url.rstrip('/')}/api/cold-services",
                params={"namespace": namespace, "stale_days": stale_days, "scanned_within_days": scanned_within_days},
                headers=gateway_auth_headers(),
            )
            resp.raise_for_status()
            return resp.json() or []
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("fetch_cold_services failed for namespace=%s: %s", namespace, e)
        return []


async def fetch_services_by_label(label_key: str, label_value: str, backend_url: str) -> List[Dict[str, str]]:
    """Which (cluster_id, namespace, service) tuples carry label_key=label_value,
    fleet-wide (ROADMAP P32, ADR 0043) — the first half of a label-scoped
    dependency query. Degrades to an empty list on any failure, same
    convention as fetch_service_dependencies: a missing/unreachable lookup
    should never turn a chat answer into an error, just "nothing found"."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{backend_url.rstrip('/')}/api/service-labels",
                params={"label_key": label_key, "label_value": label_value},
                headers=gateway_auth_headers(),
            )
            resp.raise_for_status()
            return resp.json().get("services", []) or []
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("fetch_services_by_label failed for %s=%s: %s", label_key, label_value, e)
        return []


async def fetch_service_dependencies_for_services(
    services: List[Dict[str, str]], backend_url: str,
) -> List[Dict[str, Any]]:
    """The dependency graph scoped to an arbitrary SET of (cluster_id,
    namespace, service) tuples (ROADMAP P32, ADR 0043) — the second half
    of a label-scoped dependency query, called with
    fetch_services_by_label's own result. Degrades to an empty list on any
    failure, same convention as fetch_service_dependencies."""
    if not services:
        return []  # nothing to scope to — avoid a round trip for an answer already known
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{backend_url.rstrip('/')}/api/service-dependencies-for-services",
                params={"services": json.dumps(services)},
                headers=gateway_auth_headers(),
            )
            resp.raise_for_status()
            return resp.json() or []
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("fetch_service_dependencies_for_services failed for %d services: %s", len(services), e)
        return []


async def resolve_service_clusters(namespace: str, service: str, backend_url: str) -> List[str]:
    """Resolve which fleet cluster(s) run (namespace, service) — ROADMAP P16
    / ADR 0023 — via the Hub's cluster_services registry (populated by
    agentify-discovery's inventory push). Degrades to an empty list on any
    failure or when nothing matches, same convention as
    fetch_service_dependencies: callers fall back to today's single-cluster
    behavior, never block or raise on a missing/incomplete registry.
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(
                f"{backend_url.rstrip('/')}/api/resolve-cluster",
                params={"namespace": namespace, "service": service},
                headers=gateway_auth_headers(),
            )
            resp.raise_for_status()
            return resp.json().get("cluster_ids", []) or []
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("resolve_service_clusters failed for %s/%s: %s", namespace, service, e)
        return []


async def mine_service_dependencies(
    namespace: str, from_service: str, log_text: str, backend_url: str, pod_id: str = "",
) -> None:
    """Extract validated service mentions from `log_text` and record each as
    an edge `from_service -> mentioned_service`. Best-effort end-to-end —
    never raises; a failed mining pass just means the graph doesn't improve
    this time.

    pod_id (ROADMAP P27 phase 4, caller cardinality): the caller's own pod,
    when known. `log_text` here is already one pod's own log tail (DiagnoseSkill's
    _prefetch calls this once per sampled pod_id — see its own docstring), so
    unlike the per-cycle dedup above, no per-pod disambiguation is needed
    within this function; pod_id just rides straight through to every push.
    Defaults to "" for callers (tests, or any future caller) that don't have
    one — upsert_service_dependency already treats that as "nothing to
    report," not a phantom caller.
    """
    known_services = await get_known_services(namespace, backend_url)
    if not known_services:
        return

    # Last KNOWN outcome per (to_service, port, path) wins within this one
    # log_text (ROADMAP P27 phase 2; path joined the key in phase 4, since two
    # distinct paths on the same (service, port) are now two distinct rows,
    # not one — collapsing them here would silently discard one path's
    # evidence instead of accumulating it). extract_service_calls returns
    # observations in line order, so a later one reflects more recent state
    # than an earlier one for the same target. A line that mentions the
    # target again without a classifiable outcome must not erase an earlier
    # confident one.
    #
    # match_kind (ROADMAP P27 phase 4, provenance) follows a DIFFERENT rule
    # from outcome, deliberately: once a key has been seen via the qualified
    # FQDN form, it stays "qualified" for the rest of this window even if a
    # later line for the same key only matched the weaker bare form — the
    # strongest evidence seen wins, not whichever line happened to come
    # last. match_kind is never None (every real observation sets one), so
    # the "" default only ever appears before the first observation for a
    # key is seen.
    last_state: Dict[Tuple[str, int, str], Tuple[Optional[str], str]] = {}
    for obs in extract_service_calls(log_text, namespace, known_services):
        if obs.service == from_service:
            continue  # not a dependency, just the service mentioning itself
        key = (obs.service, obs.port or 0, obs.path)
        prev_outcome, prev_match_kind = last_state.get(key, (None, ""))
        outcome = obs.outcome if obs.outcome is not None else prev_outcome
        match_kind = "qualified" if "qualified" in (prev_match_kind, obs.match_kind) else obs.match_kind
        last_state[key] = (outcome, match_kind)

    for (to_service, port, path), (outcome, match_kind) in last_state.items():
        await upsert_service_dependency(
            namespace, from_service, to_service, backend_url,
            port=port, outcome=outcome, path=path, caller_pod=pod_id,
            match_kind=match_kind, source="agent_skill",
        )
