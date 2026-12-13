"""K8fy eval harness — runs the k8fy-regression Langfuse dataset against a
deployed agentify backend and fails if the mean score falls below the gate.

Usage (local):
    export LANGFUSE_PUBLIC_KEY=pk-lf-...
    export LANGFUSE_SECRET_KEY=sk-lf-...
    export LANGFUSE_BASE_URL=https://us.cloud.langfuse.com
    export BACKEND_URL=http://localhost:8080

    python scripts/run_evals.py

Usage (CI — called from deploy.yml after rollout):
    python scripts/run_evals.py \\
        --backend-url http://localhost:18080 \\
        --run-name ci-$IMAGE_TAG \\
        --pass-threshold 0.85

Exit codes:
    0  All items scored at or above the pass threshold
    1  Mean score below threshold OR eval run itself errored
"""

import argparse
import os
import sys
import time
import urllib.parse
import uuid
from typing import Any

import requests
from langfuse import Langfuse

def _item_id(item) -> str:
    """Dataset item id — must match how the main scoring loop derives it."""
    return getattr(item, "id", None) or "unknown"


class PreconditionError(RuntimeError):
    """The run cannot be trusted, so it must not run at all (exit code 2)."""


# Which prompt answers each intent (mirrors SkillRouter in
# src/agent/k8fy/skills/router.py). Needed because the gate must judge a
# candidate on the items that actually USE it: the dataset spans ten intents, so
# a mean over all of them can pass while the one item exercising the candidate
# fails. Keep in step with the router.
INTENT_TO_PROMPT = {
    "health_check":          "k8fy/health-check",
    "cert_check":            "k8fy/cert-audit",
    "diagnose":              "k8fy/diagnose",
    "change_history":        "k8fy/change-history",
    "metrics_history":       "k8fy/restart-trend",
    "vault_cert":            "k8fy/vault-cert",
    "renew_cert":            "k8fy/vault-cert",
    "incident_respond":      "k8fy/incident-responder",
    "deploy_guardian_check": "k8fy/deployment-guardian",
    "general_query":         "k8fy/system",
    "chat":                  "k8fy/chat",
}

DATASET_NAME   = "k8fy-regression"
SCORE_NAME     = "eval-regression"
DEFAULT_THRESHOLD = 0.85


# ---------------------------------------------------------------------------
# Scoring logic
# ---------------------------------------------------------------------------

def _required_detail_present(details: dict, key: str) -> bool:
    """Return True when details[key] is present and non-empty."""
    val = details.get(key)
    if val is None:
        return False
    if isinstance(val, (list, str)):
        return len(val) > 0
    return True


def score_response(
    response: dict,
    expected: dict,
    latency_ms: float,
) -> tuple[float, str]:
    """Score a single response against expected ground truth.

    Returns (score 0.0–1.0, human-readable detail string).

    status='error' scores 0.0 unconditionally — see below. Otherwise penalties
    stack, floor 0.0:
      -0.40  wrong intent    (routing failure — most severe)
      -0.25  wrong tier      (tier1/tier2 mismatch)
      -0.20  wrong status    (status not in expected list, when list non-empty)
      -0.05  each missing required_details field (max 4 fields → max -0.20)
      -0.10  latency exceeded (when latency_ms_max > 0)
    """
    # An errored answer is worth nothing, whatever else it got right.
    #
    # This is unconditional rather than per-item because intent and tier are
    # decided by deterministic Go-side routing BEFORE Claude is called, so an
    # item asserting only those two scores 1.00 on a totally failed model call.
    # Three of five Tier-2 items were in exactly that state, and on 2026-08-30
    # the suite reported mean 0.935 with 8/10 passing while EVERY Tier-2 call
    # was returning 401 invalid x-api-key, then "insufficient credits". Checking
    # it here rather than in ground truth means a newly added item cannot
    # reintroduce the blindness by omission.
    if response.get("status") == "error":
        why = (response.get("answer") or response.get("error") or "").strip()
        return 0.0, f"agent returned status='error'" + (f": {why[:120]}" if why else "")

    score  = 1.0
    issues = []

    # Intent check
    got_intent = response.get("intent", "")
    exp_intent = expected.get("intent", "")
    if exp_intent and got_intent != exp_intent:
        score -= 0.40
        issues.append(f"intent={got_intent!r} (want {exp_intent!r})")

    # Tier check
    got_tier = response.get("tier", "")
    exp_tier = expected.get("tier", "")
    if exp_tier and got_tier != exp_tier:
        score -= 0.25
        issues.append(f"tier={got_tier!r} (want {exp_tier!r})")

    # Status check
    exp_statuses = expected.get("status", [])
    got_status   = response.get("status", "")
    if exp_statuses and got_status not in exp_statuses:
        score -= 0.20
        issues.append(f"status={got_status!r} (want one of {exp_statuses})")

    # Required detail fields
    details = response.get("details") or {}
    for field in expected.get("required_details", []):
        if not _required_detail_present(details, field):
            score -= 0.05
            issues.append(f"details.{field} missing or empty")

    # Latency gate
    max_ms = expected.get("latency_ms_max", 0)
    if max_ms > 0 and latency_ms > max_ms:
        score -= 0.10
        issues.append(f"latency={latency_ms:.0f}ms > {max_ms}ms")

    score = max(0.0, round(score, 4))
    detail_str = "; ".join(issues) if issues else "all checks passed"
    return score, detail_str


# ---------------------------------------------------------------------------
# Main eval loop
# ---------------------------------------------------------------------------

def _ask(session, backend_url: str, item_input: dict, *, prompt_name: str = "",
         prompt_label: str = "", prompt_version: int = 0):
    """Send one dataset item to agentify. Returns (result, latency_ms).

    Pinned requests go to /admin/eval/query — the same handler as /api/query, but
    resolving the named prompt version instead of `production`, and marking their
    traces is_eval. Unpinned requests hit the public endpoint, which is the
    production baseline.
    """
    body = {
        "question": item_input.get("question", ""),
        "context":  item_input.get("context", {}),
    }
    pinned = bool(prompt_label or prompt_version)
    if pinned:
        url = f"{backend_url}/admin/eval/query"
        body["prompt_name"] = prompt_name
        if prompt_version:
            body["prompt_version"] = prompt_version
        else:
            body["prompt_label"] = prompt_label
    else:
        url = f"{backend_url}/api/query"

    t0 = time.time()
    try:
        http_resp = session.post(
            url, json=body,
            headers=_eval_auth_headers() if pinned else _gateway_auth_headers(),
            timeout=90,   # Tier-2 Opus calls can take 30-90s
        )
        http_resp.raise_for_status()
        result = http_resp.json()
    except Exception as exc:
        # raise_for_status()'s message is just "<code> Client Error: <reason> for
        # url: ...", with no body — indistinguishable between "no credential sent"
        # (checkGatewayAuth) and "credential sent but unrecognized"
        # (resolveTenantContext/errInvalidCredential). Append the body so a 401
        # here says which one without needing to reproduce it by hand.
        body_text = getattr(getattr(exc, "response", None), "text", "")
        detail = f"{exc} | body: {body_text[:300]}" if body_text else str(exc)
        result = {"error": detail, "status": "error", "answer": ""}
    return result, (time.time() - t0) * 1000


def _eval_auth_headers() -> dict:
    """Bearer header for /admin/eval/query, when a token is configured.

    EVAL_AUTH_TOKEN must match the backend's. Absent means the endpoint is open
    (dev only), matching the collector/remediation posture — so an empty header
    set is valid rather than an error.
    """
    token = os.environ.get("EVAL_AUTH_TOKEN", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


def _gateway_auth_headers() -> dict:
    """Bearer header for /api/query, which the blanket gateway-auth middleware
    now guards (ADR 0045 follow-up — checkGatewayAuth). GATEWAY_AUTH_TOKEN must
    match the backend's. Absent means dev (open), same convention as
    _eval_auth_headers above.
    """
    token = os.environ.get("GATEWAY_AUTH_TOKEN", "")
    return {"Authorization": f"Bearer {token}"} if token else {}


def run_evals(
    backend_url: str,
    run_name: str,
    pass_threshold: float,
    prompt_name: str = "",
    prompt_label: str = "",
    prompt_version: int = 0,
) -> bool:
    """Run the full dataset and return True if the gate passes."""
    public_key = os.environ.get("LANGFUSE_PUBLIC_KEY", "")
    secret_key = os.environ.get("LANGFUSE_SECRET_KEY", "")
    base_url   = os.environ.get("LANGFUSE_BASE_URL", "https://us.cloud.langfuse.com")
    if not public_key or not secret_key:
        print(
            "ERROR: LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY must be set.",
            file=sys.stderr,
        )
        return False

    lf = Langfuse(public_key=public_key, secret_key=secret_key, host=base_url)

    try:
        dataset = lf.get_dataset(DATASET_NAME)
    except Exception as exc:
        print(f"ERROR: could not fetch dataset '{DATASET_NAME}': {exc}", file=sys.stderr)
        print("       Run scripts/seed_eval_dataset.py first.", file=sys.stderr)
        return False

    items = list(dataset.items)
    if not items:
        print(f"ERROR: dataset '{DATASET_NAME}' has no items.", file=sys.stderr)
        return False

    print(f"Running {len(items)} eval items against {backend_url}")
    # A pin that does not resolve is the dangerous case: the agent falls back to
    # its local prompt string, produces perfectly good answers, and the gate
    # reports "candidate cleared" for a candidate that was never used. Verified
    # up front, before spending any model budget.
    #
    # Checked over the REST API rather than through the SDK on purpose. CI pins
    # this script to langfuse<3 (it uses the v2 dataset API), and the v2 SDK's
    # prompt endpoint predates the current /api/public/v2/prompts path — against
    # Langfuse Cloud it lands on the web app and returns an HTML 404, so an
    # SDK-based check can never succeed here. The REST path is stable across SDK
    # majors. Seen for real 2026-08-30.
    if prompt_label or prompt_version:
        if not prompt_name:
            raise PreconditionError(
                "--prompt-name is required when pinning a label or version."
            )
        target = f"version {prompt_version}" if prompt_version else f"label '{prompt_label}'"
        # The name contains a slash ("k8fy/diagnose"), so it must be encoded or it
        # becomes an extra path segment and 404s for the wrong reason.
        encoded = urllib.parse.quote(prompt_name, safe="")
        url = f"{base_url.rstrip('/')}/api/public/v2/prompts/{encoded}"
        params = {"version": prompt_version} if prompt_version else {"label": prompt_label}
        try:
            resp = requests.get(
                url, params=params, auth=(public_key, secret_key), timeout=20
            )
        except Exception as exc:
            raise PreconditionError(f"could not reach Langfuse at {base_url}: {exc}")

        if resp.status_code == 404:
            raise PreconditionError(
                f"{prompt_name} does not exist at {target} in Langfuse.\n"
                "       Publish the candidate first:\n"
                f"         python3 scripts/migrate_prompts_to_langfuse.py "
                f"--label {prompt_label or 'staging'} {prompt_name}\n"
                "       Refusing to run: the agent would fall back to its local prompt "
                "string and the gate would pass without testing anything."
            )
        if resp.status_code >= 400:
            raise PreconditionError(
                f"Langfuse returned {resp.status_code} for {prompt_name} at {target}. "
                f"Check LANGFUSE_BASE_URL ({base_url}) — projects are region-scoped, "
                "and a wrong region returns 401 even with correct keys."
            )
        try:
            pinned_version = resp.json().get("version")
        except Exception:
            pinned_version = None
        print(f"Gating   : {prompt_name} {target} (resolved to version {pinned_version})")

    print(f"Run name : {run_name}")
    print(f"Gate     : mean score ≥ {pass_threshold}\n")

    scores: list[float] = []
    # Every item's outcome, so per-item failures can be surfaced even when the
    # mean clears the gate.
    all_results: list = []
    # Scores for the items that actually exercise the pinned prompt.
    gated_scores: list = []
    session = requests.Session()
    session.headers["Content-Type"] = "application/json"

    for item in items:
        item_input: dict[str, Any] = item.input or {}
        expected: dict[str, Any]   = item.expected_output or {}
        item_id: str               = item.id or "unknown"

        # ------------------------------------------------------------------
        # 1. Generate a trace ID.
        #    We use the agentify trace_id from the response when available
        #    so the Langfuse score links back to the production trace.
        #    A local UUID is used as fallback before the query runs.
        # ------------------------------------------------------------------
        local_trace_id = str(uuid.uuid4())

        # ------------------------------------------------------------------
        # 2. Call agentify
        # ------------------------------------------------------------------
        query_body = {
            "question": item_input.get("question", ""),
            "context":  item_input.get("context", {}),
        }
        # Gate a CANDIDATE prompt before its label is promoted (ADR 0030): the
        # pinned run goes to /admin/eval/query, which is the same handler as
        # /api/query but resolves the named version instead of `production`, and
        # marks its traces is_eval so quality sampling excludes them. Unpinned
        # runs keep hitting the public endpoint exactly as before.
        pinned = bool(prompt_label or prompt_version)
        if pinned:
            url = f"{backend_url}/admin/eval/query"
            query_body["prompt_name"] = prompt_name
            if prompt_version:
                query_body["prompt_version"] = prompt_version
            else:
                query_body["prompt_label"] = prompt_label
        else:
            url = f"{backend_url}/api/query"
        t0 = time.time()
        try:
            http_resp = session.post(
                url,
                json=query_body,
                headers=_eval_auth_headers() if pinned else _gateway_auth_headers(),
                timeout=90,   # Tier-2 Opus calls can take 30-90s
            )
            http_resp.raise_for_status()
            result = http_resp.json()
        except Exception as exc:
            # See _ask()'s matching comment: the body distinguishes "no
            # credential" from "credential sent but unrecognized" on a 401,
            # which the bare raise_for_status() message can't.
            body_text = getattr(getattr(exc, "response", None), "text", "")
            detail = f"{exc} | body: {body_text[:300]}" if body_text else str(exc)
            result = {"error": detail, "status": "error", "answer": ""}
            print(f"  FAIL {item_id}  HTTP error: {detail}")

        latency_ms = (time.time() - t0) * 1000
        # Prefer the agentify trace_id — it links to the Query History entry.
        trace_id = result.get("trace_id") or local_trace_id

        # ------------------------------------------------------------------
        # 3. Score (local — this drives the CI gate, never fails on Langfuse)
        # ------------------------------------------------------------------
        score_val, detail = score_response(result, expected, latency_ms)
        scores.append(score_val)
        all_results.append((item_id, score_val, detail))
        if prompt_name and INTENT_TO_PROMPT.get(expected.get("intent", "")) == prompt_name:
            gated_scores.append((item_id, score_val, detail))

        # ------------------------------------------------------------------
        # 4. Report to Langfuse (optional — warn but never block the gate)
        # ------------------------------------------------------------------
        try:
            # Create a trace in Langfuse so the score has something to attach to.
            # lf.trace() is a Langfuse v2 API; wrapped in try/except so that
            # any v3 SDK changes don't break the CI gate.
            lf_trace = lf.trace(
                id=trace_id,
                name=f"eval.{item_id}",
                input=item_input,
                output=result,
                session_id=run_name,
                tags=["eval", "ci"],
                metadata={
                    "agentify_trace_id": result.get("trace_id", ""),
                    "score": score_val,
                    "latency_ms": round(latency_ms),
                },
            )
            item.link(lf_trace, run_name)  # positional — v2 doesn't accept trace= kwarg
            # create_score() is a v3+ name; the v2 SDK this script is pinned to
            # calls it score(). Without this, every item logged
            # "'Langfuse' object has no attribute 'create_score'" and the
            # experiment ended up with linked traces but NO scores — the run
            # looked empty in Langfuse while the gate passed.
            score_kwargs = dict(
                name=SCORE_NAME,
                value=score_val,
                trace_id=lf_trace.id,
                data_type="NUMERIC",
                comment=f"[{item_id}] {detail} | latency={latency_ms:.0f}ms",
            )
            if hasattr(lf, "create_score"):
                lf.create_score(**score_kwargs)
            else:
                lf.score(**score_kwargs)
        except Exception as lf_exc:
            # Langfuse reporting failed — log it but don't fail the eval gate.
            print(f"  WARN Langfuse reporting skipped for {item_id}: {lf_exc}")

        symbol = "✓" if score_val >= pass_threshold else "✗"
        print(
            f"  {symbol}  {score_val:.2f}  {item_id:<45}"
            f"  {detail}  ({latency_ms:.0f}ms)"
        )
        # For a failing item, show what the agent actually said. The agent
        # sanitises its error text (_user_error_message) so this never leaks a raw
        # API response, but it does classify the failure — rate limit, billing,
        # timeout, overloaded, or "unexpected" — which is often enough to locate
        # the cause without cluster access. result["error"] is present only when
        # the HTTP call itself failed, and does carry the raw reason.
        if score_val < pass_threshold:
            if result.get("error"):
                print(f"        transport error: {str(result['error'])[:300]}")
            answer = (result.get("answer") or "").strip()
            if answer:
                print(f"        agent said: {answer[:300]}")
            print(f"        status={result.get('status')!r} "
                  f"tier={result.get('tier')!r} intent={result.get('intent')!r} "
                  f"trace_id={result.get('trace_id')!r}")

    # Flush to ensure all scores reach Langfuse before CI exits
    lf.flush()

    mean = sum(scores) / len(scores) if scores else 0.0
    passed = mean >= pass_threshold
    symbol = "✓ PASS" if passed else "✗ FAIL"

    # Report-only per-item failures.
    #
    # The gate is a threshold on the MEAN (ADR 0019), which hides a single bad
    # item: diagnose-payment-crash-001 returned status='error' on production
    # while every deploy passed at mean 0.935. These annotations make that
    # impossible to miss without turning a pre-existing failure into a
    # deployment freeze. Tighten to a hard per-item gate once the dataset is
    # clean — that is a policy decision, not a bug fix.
    if os.environ.get("GITHUB_ACTIONS") == "true":
        below = [(i, v, d) for i, v, d in all_results if v < pass_threshold]
        for item_id, val, detail in below:
            print(
                f"::warning title=Eval item below threshold::{item_id} scored "
                f"{val:.2f} (threshold {pass_threshold}) — {detail}"
            )
        if below and passed:
            print(
                "::warning title=Eval gate passed with failing items::"
                f"{len(below)} of {len(all_results)} items scored below "
                f"{pass_threshold}, but the mean ({mean:.3f}) cleared the gate. "
                "These are not blocking the deploy — they are also not fixed."
            )

    print(f"\n{'─' * 72}")
    print(f"  {symbol}  mean={mean:.3f}  threshold={pass_threshold}")
    print(f"  {len([s for s in scores if s >= pass_threshold])}/{len(scores)} items at or above threshold")
    print(f"  Langfuse run: {run_name}")

    # A candidate must pass on the items that USE it. Without this the mean over
    # ten intents can clear the threshold while the single item exercising the
    # candidate fails outright — which is exactly what happened on
    # prompt-gate-33305278654 (mean 0.935 PASS, diagnose item status='error').
    if prompt_name:
        if not gated_scores:
            print(f"{'─' * 72}")
            print(
                f"  ✗ FAIL  the dataset has NO item exercising {prompt_name}, so this run\n"
                f"          tested the candidate on nothing. Add a dataset item for it\n"
                f"          before gating this prompt."
            )
            print(f"{'─' * 72}")
            return False

        failed_gated = [(i, v, d) for i, v, d in gated_scores if v < pass_threshold]
        ok = len(gated_scores) - len(failed_gated)
        print(f"  Gated prompt {prompt_name}: {ok}/{len(gated_scores)} of its own items passed")
        for item_id, val, detail in failed_gated:
            print(f"    ✗ {val:.2f}  {item_id}  {detail}")

        if failed_gated:
            # Re-run ONLY the failing gated items against production, unpinned.
            # Without this the gate cannot distinguish "the candidate broke it"
            # from "it was already broken", and those demand opposite actions:
            # one blocks the candidate, the other blocks nothing and needs a
            # separate fix. Cheap — one or two extra calls.
            print(f"{'─' * 72}")
            print("  Comparing against production (unpinned) to tell regression from"
                  " pre-existing failure...")
            regressions, pre_existing = [], []
            for item_id, cand_val, _detail in failed_gated:
                item = next((i for i in items if _item_id(i) == item_id), None)
                if item is None:
                    continue
                base_result, base_latency = _ask(session, backend_url, item.input or {})
                base_val, base_detail = score_response(
                    base_result, (item.expected_output or {}), base_latency
                )
                verdict = "REGRESSION" if base_val >= pass_threshold else "pre-existing"
                print(f"    {item_id}: candidate={cand_val:.2f}  production={base_val:.2f}"
                      f"  -> {verdict}")
                if base_val >= pass_threshold:
                    regressions.append(item_id)
                else:
                    pre_existing.append((item_id, base_detail))

            print(f"{'─' * 72}")
            if regressions:
                print(
                    "  ✗ FAIL  the candidate REGRESSED "
                    f"{', '.join(regressions)} — production passes these and the\n"
                    "          candidate does not. Do not promote."
                )
                print(f"{'─' * 72}")
                return False

            print(
                "  ⚠ PASS with warning: the failing items fail on production too, so the\n"
                "          candidate did not cause them. Promoting is defensible, but these\n"
                "          are pre-existing failures worth their own fix:"
            )
            for item_id, detail in pre_existing:
                print(f"            {item_id}: {detail}")
            print(f"{'─' * 72}")
            return passed

    print(f"{'─' * 72}")
    return passed


def main() -> None:
    parser = argparse.ArgumentParser(description="K8fy eval harness")
    parser.add_argument(
        "--backend-url",
        default=os.environ.get("BACKEND_URL", "http://localhost:8080"),
        help="Base URL of the agentify backend (default: http://localhost:8080)",
    )
    parser.add_argument(
        "--run-name",
        default=os.environ.get("IMAGE_TAG", f"local-{int(time.time())}"),
        help="Name for this eval run in Langfuse (default: IMAGE_TAG env var)",
    )
    parser.add_argument(
        "--prompt-name",
        default="",
        help="the ONE prompt being gated, e.g. k8fy/diagnose. Required when pinning: "
             "the dataset spans several prompts, and an unscoped pin would resolve the "
             "others to their local fallbacks instead of production.",
    )
    parser.add_argument(
        "--prompt-label",
        default="",
        help="gate this Langfuse prompt label (e.g. 'staging') instead of production",
    )
    parser.add_argument(
        "--prompt-version",
        type=int,
        default=0,
        help="gate this exact Langfuse prompt version; wins over --prompt-label",
    )
    parser.add_argument(
        "--pass-threshold",
        type=float,
        default=float(os.environ.get("EVAL_PASS_THRESHOLD", DEFAULT_THRESHOLD)),
        help=f"Minimum mean score to pass (default: {DEFAULT_THRESHOLD})",
    )
    args = parser.parse_args()

    try:
        passed = run_evals(
            backend_url=args.backend_url,
            run_name=args.run_name,
            pass_threshold=args.pass_threshold,
            prompt_name=args.prompt_name,
            prompt_label=args.prompt_label,
            prompt_version=args.prompt_version,
        )
    except PreconditionError as exc:
        # Exit 2 = the gate refused to run, which is NOT "scored below threshold".
        # Conflating them makes the CI message actively misleading.
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(2)
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
