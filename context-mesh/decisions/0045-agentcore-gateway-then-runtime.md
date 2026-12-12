# 0045 – AWS Bedrock AgentCore adoption: Gateway first (IAM/SigV4), Runtime migration deferred

## Status

Accepted · (date: 2026-12-06)

## Context

Two separate asks prompted this decision: (1) move agentify's hosting toward AWS
Bedrock AgentCore instead of self-hosting everything on EKS ([ADR 0017](0017-all-on-eks-topology.md)),
and (2) expose agentify's capabilities as an MCP server so engineers across the
org can reach it from a terminal or VS Code, not just the web UI.

A fit review against the current architecture ([ADR 0017](0017-all-on-eks-topology.md),
[ADR 0022](0022-multi-tenant-fleet-hub.md)) found the two asks are not one
migration:

- **AgentCore Runtime** (serverless, session-isolated container host; contract
  is `POST /invocations` + `GET /ping` on port 8080) is a good fit for
  `src/agent/` — it's already stateless-per-call FastAPI, no server-side
  session state between calls (the Go backend sends the full message history
  each time).
- Runtime is a **poor fit** for `src/backend/` as it stands today: the
  `gorilla/websocket` chat relay and the Collector Hub's held-open *outbound*
  connections from per-cluster collectors ([ADR 0022](0022-multi-tenant-fleet-hub.md)
  Decision #7) are long-lived bidirectional connections, not
  request/response-with-session-header calls. Moving the backend would mean
  redesigning that connection model, not just repackaging it.
- **AgentCore Gateway** (turns an existing API into MCP tools, with IAM/SigV4
  or JWT+Cedar inbound auth) is the right AWS-native primitive for ask #2, and
  it can front the **existing** EKS-hosted Go backend's REST API today,
  independent of whether or when the agent ever moves to Runtime.

Given that, moving the agent to Runtime and exposing tools via Gateway are
independently useful and don't need to ship together.

## Decision

1. **Sequence Gateway before Runtime.** Stand up AgentCore Gateway in front of
   the current EKS-hosted `agentify-backend` API now. This is usable
   immediately and does not block on, or get blocked by, any Runtime work.
2. **Gateway inbound auth: IAM/SigV4**, not JWT+Cedar. Any IAM principal in
   the AWS account/org with `bedrock-agentcore:InvokeGateway` can call it.
   Chosen for simplicity to start; accepted that this gives access control at
   the Gateway level only, not per-tool or per-user. Revisit (see below) if
   finer-grained control becomes necessary (e.g. gating remediation actions
   separately from read-only questions).
3. **The agent's move to AgentCore Runtime is deferred, not rejected.** When
   it happens:
   - `src/backend/internal/api/agent_client.go` changes from a plain
     `http.Client.Post` to in-cluster DNS into a SigV4-signed
     `bedrock-agentcore:InvokeAgentRuntime` call — a real code change, not
     just a config change.
   - The backend's pod ServiceAccount (IRSA) needs
     `bedrock-agentcore:InvokeAgentRuntime` scoped to the specific Runtime ARN.
   - If any agent code reaches Postgres/DynamoDB/Secrets Manager directly,
     Runtime's VPC-egress config (available since April 2026) replaces the
     IRSA path, since Runtime pods aren't EKS-scheduled.
   - `ANTHROPIC_API_KEY` needs to move from its current K8s Secret mount to
     however Runtime containers consume Secrets Manager.
4. **Model-call path stays direct-to-Anthropic, not Bedrock-hosted Claude.**
   This migration does not require switching model providers. Switching to
   Bedrock-hosted Claude is a separate, later decision — it would touch
   `claude_client.py`'s redaction wrapper, prompt-caching assumptions, and the
   existing cost-tracking columns, and should get its own ADR if proposed.
5. **`agentify-discovery` (per-cluster collectors) and the EKS cluster itself
   are unaffected.** The collectors are RBAC-bound to their monitored cluster
   regardless of Hub compute placement; EKS keeps running the Go backend,
   the WebSocket relay, and the Collector Hub's persistent connections either
   way.

**Amendment (2026-12-06), found while provisioning TLS for Gateway's
required `https://` target:** the original domain choice, `agentify.io`,
could not be registered — Route53 Domains rejected it with `UnsupportedTLD`,
a real API error (not a quota/account issue), plausibly tied to the ongoing
UK–Mauritius sovereignty dispute over the British Indian Ocean Territory
that `.io` is assigned to. `agentify-io.dev` was registered instead,
manually via the Route53 console rather than through Terraform (Route53
Domains auto-creates the hosted zone at registration regardless of how the
registration happened). `infra/terraform/aws/domain.tf` was written to only
look up that already-existing zone (`data "aws_route53_zone"`) and layer the
ACM cert + DNS record on top — it does not register or purchase a domain
itself.

## Consequences

- **Positive:** the org gets terminal/VS-Code MCP access to agentify soon,
  without waiting on a harder backend-connection-model redesign; the Runtime
  migration (when it happens) is scoped to the one component that actually
  fits Runtime's contract, not forced onto the WebSocket/collector-hub pieces
  that don't.
- **Negative / cost accepted:** IAM/SigV4-only inbound auth means no
  per-tool/per-user policy at the Gateway layer until a JWT+Cedar follow-up is
  built; every IAM principal with `InvokeGateway` sees the full tool surface.
- **Negative / cost accepted:** this ADR does not resolve the backend's
  WebSocket/Collector-Hub-on-Runtime question — if a future need arises to
  move the Go backend off EKS too, that requires its own design (e.g.
  redesigning the collector's persistent connection as a different
  AWS-native pattern) and its own ADR, not an extension of this one.
- **Revisit if:** per-tool/per-user access control becomes a real requirement
  (switch Gateway inbound auth to JWT+Cedar); or EKS's ~$73/month base cost
  becomes worth eliminating entirely, which would force confronting the
  backend's connection-model mismatch with Runtime head-on.

## Coupled decisions

- Builds on [ADR 0017](0017-all-on-eks-topology.md) (all workloads on EKS) —
  not superseded; the backend/collector-hub portion of that decision still
  holds. Only the agent's future placement is newly open.
- Does not reopen [ADR 0022](0022-multi-tenant-fleet-hub.md)'s collector
  push model or persistent-connection design.
