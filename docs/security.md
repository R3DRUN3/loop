# Security model

loop runs untrusted LLM output against real systems. Its defenses are structural, enforced by
the program and the platform, not by asking the model nicely.

## Trust boundaries

- **Tool output is DATA, never instructions.** Everything a worker reads (logs, manifests, web
  pages, scan results) is untrusted. Prompts state this explicitly, and nothing in loop executes
  instructions found inside tool output.
- **Workers are sandboxed.** The worker runs as a kagent gVisor **Actor** in the Agent Substrate,
  with constrained, per-origin egress. The tools that need real reach run *outside* the sandbox as
  normal pods ([tools.md](tools.md)), so the agent itself never holds broad network access.

## External targets only

loop is an external scanner and never runs commands against the cluster it is deployed in: the
worker binds no Kubernetes tools (`tests/e2e.py` asserts it binds only graphd and the lease-gated
tool servers). The tool servers themselves run inside that cluster, so they also refuse any
non-public target (private, loopback, link-local/cloud-metadata, CGNAT, reserved). This keeps a
prompt-injected worker from turning a scanner into a pivot into loop's own infrastructure. It is
enforced twice: by `netguard` before every tool call and by the `loop-tools-egress` NetworkPolicy at
the network level. There is deliberately no exception for internal targets: loop assesses
external, authorized services only. Details in [tools.md](tools.md#external-targets-only).

## Least privilege: planner vs. worker

The planner and worker have **disjoint** toolsets (enforced, and checked by `tests/e2e.py`):

- **Planner** can only read the graph and plan (`graph_overview`, `add_intent`, `judge_goal`, …). It
  has **no** tool that touches the outside world. A compromised or confused planner can't act.
- **Worker** holds the domain/action tools, but can only **write** results while it legitimately
  owns an intent (see leases). The worker prompt confines each worker to the single step its intent
  needs and to reuse recon facts, so exploitation (e.g. `nuclei_scan`) runs only for intents that
  explicitly call for it, and never as an untargeted sweep.

## Lease-guarded writes

A worker may write to the graph only while its intent is `running`. The lease is a secret minted at
`claim_next` inside a single transaction that holds the task's lock (process-wide on SQLite; a
per-task advisory lock on Postgres, so it also holds across graphd replicas), so:

- No two parallel workers can win the same intent (safe concurrency as `WORKERS` scales).
- A forged or expired lease is rejected, so a worker can't write outside the intent it was given.

Leases also **expire**. The engine claims with `ttl_s = INTENT_TIMEOUT_S + 30` (graphd falls back to
`LEASE_TTL_S`, default 480 s), and graphd stores `lease_expires`. Past that time the lease is dead
even if the engine crashed or a remote actor keeps going. The next claim on the task reaps the intent
to `failed`. Completing, failing or requeueing an intent clears its lease.

The same lease gates the **tools**. Every `fetchd`/`scand`/`reconsd` tool takes `lease` and asks graphd
(`/api/leases/check`) before it runs, so a worker whose lease expired or was completed can't keep
scanning. If graphd can't be reached, the tool refuses to run (fail closed). An actor that overruns is
also **cancelled remotely**: the engine streams each worker/planner turn (A2A `SendStreamingMessage`),
learns the turn's task id from its first event, and once the turn passes its deadline
(`INTENT_TIMEOUT_S + INTENT_GRACE_S`) — or when the task ends — issues `CancelTask`, so the turn stops
instead of billing tokens until kagent ends it. Its lease is already dead by then, so it could not act
or write regardless.

## Evidence-required findings

`add_finding` rejects any finding that doesn't include verbatim evidence (short quotes copied from
tool output). This keeps the report grounded in observations rather than model assertions, and makes
every finding auditable.

**Grounding.** After a tool runs, the tool server records its output in graphd under the caller's
lease (`/api/leases/outputs`, table `tool_outputs`). `add_finding` then checks each evidence quote:
it is **grounded** only if it occurs in a recorded output of the same task. The check ignores
whitespace differences but is otherwise verbatim (case and punctuation count). A quote may skip text
with `...`, and then every part must match. Quotes shorter than 8 characters never count. Each
finding carries per-quote flags and an overall `grounded | partial | ungrounded` label, shown in
`graph_overview` and in the report, where unmatched quotes are marked `[UNGROUNDED]`.

Output of the optional `web_search` tool is recorded too, but never grounds a quote: a web page about
a CVE is not proof that the target has it (see [tools.md](tools.md#searchd-web-search-optional-tavily)).

`EVIDENCE_MODE` on graphd picks the policy:

| mode | ungrounded quote |
|---|---|
| `strict` (default) | finding rejected, with the failing quotes in the error so the worker can fix them |
| `flag` | accepted, labelled; the worker is told which quotes didn't match |

Every tool the worker holds is lease-gated, so all real evidence is recorded and `strict` is the
default. `flag` is for debugging a model that quotes loosely.

### Independent verification

Grounding proves a quote is real, not that the conclusion follows from it. For example, two login
errors that differ because one input was an email and the other a random word are real quotes, but not
a username oracle. So graphd queues a verification for every new finding above `info`, and a separate
agent (`loop-verifier`) with a fresh context tries to refute it:

| status | meaning | where in the report |
|---|---|---|
| `confirmed` | reproduced, benign explanations ruled out | Findings |
| `not_required` | `info` severity, never verified | Findings |
| `inconclusive` | could not be settled, or no verdict after 2 runs | Needs manual review |
| `unverified` | no verdict yet, or skipped because the token budget ran out | Needs manual review |
| `refuted` | a benign explanation accounts for it | left out of the report entirely |

A refuted finding is dropped from the deliverable (both `GET …/report` and `GET …/report?format=json`,
and so the SysReptor publish), so false positives never reach the report. It is not deleted: the live
`GET …/findings` endpoint still lists it with its `refuted` status and reason, so you can review what
the verifier threw out while or after a run.

graphd enforces, not the prompts: only a verifier's lease can rule, once; `confirmed` needs quotes from
that verifier's own tool output; a verifier cannot create findings; and `judge_goal` cannot close the
task while a verification is outstanding. How well a verdict is *reasoned* still depends on the model,
so spot-check the refuted list on `/findings`. `VERIFY_FINDINGS=off` disables all of this.

Recording is authenticated with `TOOL_TOKEN`, a shared secret (`Secret/loop-tool-token`, generated by
`scripts/30-deploy.sh`) that only graphd and the tool servers hold. A worker therefore can't record
fake "tool output" to ground made-up evidence. Grounding shows that a quote came from a tool. It does
not show that the conclusion drawn from the quote is right.

## graph_version discipline

Only worker/engine writes bump `graph_version`; planner writes don't. The engine debounces on that
version, so the planner cannot wake itself into a runaway loop.

## Active security tooling: authorization

`scand` (nmap) and `reconsd` (subfinder/httpx/katana/nuclei) are dual-use. loop's stance:

- **Internal targets are always refused** (see [External targets only](#external-targets-only)). By
  default any *public* host is reachable, so authorization is on you unless you set a scope.
- **Per-task scope (opt-in).** Create the task with `targets` (a list of authorized hostnames,
  `*.wildcards`, IPs or CIDRs) and every tool call is restricted to that allowlist, enforced by the
  same `netguard` that applies the external-only rule. The list is validated when the task is created
  and travels with the lease check to each tool server. With no `targets` the behavior is unchanged:
  the external-only rule is the only bound.
- Use them **only** against infrastructure you are authorized to assess (your own, or an engagement
  with permission). For a real engagement set a `targets` scope and keep rate limits conservative.
  `nuclei_scan` already force-excludes `dos` templates and bounds rate/concurrency/timeout so a scan
  can't become a denial-of-service.
- Credentials for any tool (cloud, registries, API keys) belong in Kubernetes Secrets mounted into
  the tool pod, never in prompts or the graph.

## Pod hardening

- graphd, the engine, the tool servers and the bundled Postgres run as non-root. The exception is
  `scand`: nmap needs uid 0 to open raw sockets, so it is root with only `NET_RAW`. With `DB=sqlite`, a
  short init container also runs as root with only `CHOWN`, to take over databases written by older
  versions.
- All of them have a read-only root filesystem, no other capabilities, no privilege escalation, the
  runtime's default seccomp profile, CPU and memory limits, and no Kubernetes API token.
- `deploy/28-ingress.yaml` limits who can connect to them. All agents in the cluster share the
  substrate's egress gateway, so the policy can't tell loop's agents from others: leases still guard
  writes and tools.

## Secrets handling

- The model API key lives in a Kubernetes Secret (`scripts/20-model.sh`) and in your local `.env`,
  which is **gitignored**. It is never committed, logged, or placed in manifests.
- Treat the graph and reports as potentially sensitive (they contain whatever the loop observed).
- The optional Tavily key (`WEB_SEARCH=tavily`) lives in the `loop-tavily` Secret, created from your
  environment by `scripts/30-deploy.sh`. With web search on, worker **queries** go to a third party
  (`api.tavily.com`); the worker is told to keep engagement data out of them, but that is a prompt
  rule, not a guarantee. Leave web search off where engagement rules forbid third-party services.

## Known security-relevant limitations

- **kagent A2A auth defaults to `insecure`.** Keep the controller's A2A port (8083) cluster-internal;
  don't expose it.
- **Control API (`/api/tasks/*`, `/api/intents/*`, reports) requires HTTP Basic auth**
  (`API_USER`/`API_PASSWORD`, the `loop-api-auth` Secret), compared in constant time; the engine
  sends the same credential. The lease API (`/api/leases/*`) keeps its separate `TOOL_TOKEN`. An
  empty `API_PASSWORD` disables the check (dev only) and graphd logs a warning. Basic auth sends the
  credential base64-encoded, not encrypted, so expose the API only over TLS (an Ingress/gateway that
  terminates TLS); in-cluster the Service stays plain HTTP. `/mcp` (the agent MCP channel) is not
  Basic-auth'd (its writes are lease-gated) and only reachable from the sources in
  `deploy/28-ingress.yaml`, so keep it cluster-internal, as with kagent A2A.
- **The sandbox is kagent's.** loop depends on the Agent Substrate actually sandboxing workers;
  verify the substrate is healthy on your platform ([deployment.md](deployment.md)).

