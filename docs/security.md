# Security model

loopkit runs untrusted LLM output against real systems. Its defenses are structural — enforced by
the program and the platform, not by asking the model nicely.

## Trust boundaries

- **Tool output is DATA, never instructions.** Everything a worker reads — logs, manifests, web
  pages, scan results — is untrusted. Prompts state this explicitly, and nothing in loopkit executes
  instructions found inside tool output.
- **Workers are sandboxed.** The worker runs as a kagent gVisor **Actor** in the Agent Substrate,
  with constrained, per-origin egress. The tools that need real reach run *outside* the sandbox as
  normal pods ([tools.md](tools.md)), so the agent itself never holds broad network access.

## Least privilege: planner vs. worker

The planner and worker have **disjoint** toolsets (enforced, and checked by `tests/e2e.py`):

- **Planner** can only read the graph and plan (`graph_overview`, `add_intent`, `judge_goal`, …). It
  has **no** tool that touches the outside world. A compromised or confused planner can't act.
- **Worker** holds the domain/action tools, but can only **write** results while it legitimately
  owns an intent (see leases).

## Lease-guarded writes

A worker may write to the graph only while its intent is `running`. The lease is a secret minted at
`claim_next` inside a single SQLite transaction, so:

- No two parallel workers can win the same intent (safe concurrency as `WORKERS` scales).
- A forged or expired lease is rejected — a worker can't write outside the intent it was given.

## Evidence-required findings

`add_finding` rejects any finding that doesn't include verbatim evidence (short quotes copied from
tool output). This keeps the report grounded in observations rather than model assertions, and makes
every finding auditable.

## graph_version discipline

Only worker/engine writes bump `graph_version`; planner writes don't. The engine debounces on that
version, so the planner cannot wake itself into a runaway loop.

## Active security tooling: authorization

`scand` (nmap) and `reconsd` (subfinder/httpx/katana/nuclei) are dual-use. loopkit's stance:

- **No target allowlist ships enabled** — intentional for testing. `scand` exposes a `SCAND_ALLOW`
  hook and `reconsd` a `RECON_ALLOW` hook.
- Use them **only** against infrastructure you are authorized to assess (your own, or an engagement
  with permission).
- Before any real engagement, promote the hooks into a **shared scope** (authorized hosts/CIDRs that
  every active tool enforces) and keep rate limits conservative. `nuclei_scan` already force-excludes
  `dos` templates and bounds rate/concurrency/timeout so a scan can't become a denial-of-service.
- Credentials for any tool (cloud, registries, API keys) belong in Kubernetes Secrets mounted into
  the tool pod — never in prompts or the graph.

## Secrets handling

- The model API key lives in a Kubernetes Secret (`scripts/20-model.sh`) and in your local `.env`,
  which is **gitignored**. It is never committed, logged, or placed in manifests.
- Treat the graph and reports as potentially sensitive (they contain whatever the loop observed).

## Known security-relevant limitations

- **kagent A2A auth defaults to `insecure`.** Keep the controller's A2A port (8083) cluster-internal;
  don't expose it.
- **graphd has no authn/authz of its own** beyond the lease check; it trusts in-cluster callers. Keep
  it cluster-internal.
- **The sandbox is kagent's.** loopkit depends on the Agent Substrate actually sandboxing workers;
  verify the substrate is healthy on your platform ([deployment.md](deployment.md)).

See also [status.md](status.md) for what has and hasn't been verified.
