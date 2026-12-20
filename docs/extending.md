# Extending loop

The shipped worker is an external security scanner, but the planner, shared memory (`graphd`) and
engine are domain-neutral. To point loop at a new problem you change the **worker**, and, if the
new domain needs new capabilities, add a tool server.

## Retarget to a new domain

Edit `deploy/30-agents.yaml` → `loop-worker`:

1. **`systemPrompt`**: describe the domain, the tools, and what a good finding looks like.
2. **`tools:`**: bind the `RemoteMCPServer`(s) the worker should use (keep the `graphd` write tools).

The planner, graphd and engine stay identical. Asset kinds are free-form `kind:key`, so a new domain
just uses new kinds (`ticket:PROJ-123`, `repo:org/name`, `table:warehouse.events`) with no schema
change.

Examples of worker retargets:

- **Issue triage**: a Jira/Linear `RemoteMCPServer`; intents enumerate and classify issues; findings
  are mislabeled/stale/duplicate tickets with the issue text as evidence.
- **Code/repo audit**: a Git or code-search MCP server; findings cite file:line.
- **Data quality**: a warehouse MCP server; facts are row counts/schema, findings are anomalies.

## Add a tool server

Use `fetchd` as the template (smallest example). Four steps:

1. **MCP server**: `app/loopkit/<name>.py`. Define `mcp = MCPServer("<name>", …)`, decorate functions
   with `@mcp.tool()`, add a `/healthz` route, and serve with `mcp.streamable_http_app(...)` (copy
   `build_app()`/`main()` from `fetchd.py`). Validate inputs; return output as data; cap sizes and
   set timeouts. If it shells out, execute via argv, never a shell string. If it touches the
   network, pass every target through `netguard.check_target` and wrap tools with `@leased`.
2. **Image** (only if it needs extra binaries): a Dockerfile like `deploy/scand.Dockerfile` or
   `deploy/recon.Dockerfile`. Otherwise reuse `loop:dev` and just set the `command`.
3. **Manifest**: `deploy/NN-<name>.yaml` with a Deployment + Service + `RemoteMCPServer` (copy
   `25-fetchd.yaml`), including the `loop-role: tool` pod label so `28-tool-egress.yaml` and
   `28-ingress.yaml` apply, and its security context and resource limits. The root filesystem is
   read-only: mount an `emptyDir` wherever the tool writes. Add `NET_RAW` only if it needs raw sockets. Parameterize the image
   with `${…}` for `envsubst`.
4. **Wire it in**: add the server + tool names to `loop-worker` in `30-agents.yaml`; add the build +
   `envsubst` + rollout in `scripts/30-deploy.sh`; add the server to the `served` map in
   `tests/e2e.py` so the tool-binding contract covers it.

The out-of-sandbox rationale (why tool pods, not worker-shell) is in [tools.md](tools.md).

## Swap the model

The LLM is a kagent `ModelConfig` (rendered from `deploy/providers/<MODEL_PROVIDER>.yaml`) referenced by
both agent templates as the stable name `loop-model`. Pick a provider with `MODEL_PROVIDER` in `.env`,
fill that provider's block, and re-run `scripts/20-model.sh` (no code changes). The agents never change
because the ModelConfig name and its `loop-model-api-key` Secret are provider-neutral. Keep the API key
in your shell / gitignored `.env`, never in a manifest.

Shipped providers: `foundry` (default, Azure AI Foundry) and `openrouter`. Adding one is a new
`deploy/providers/<name>.yaml` that renders a `ModelConfig` named `loop-model` backed by
`loop-model-api-key`, plus a `KEY_VAR` case in `scripts/20-model.sh`.

### OpenRouter (sweep many models with one key)

OpenRouter is OpenAI-API-compatible, so it uses kagent's generic `provider: OpenAI` with
`openAI.baseUrl` (lowercase `l` — the CRD prunes `baseURL` silently). One key reaches dozens of models
by changing a single slug:

```bash
# .env
MODEL_PROVIDER=openrouter
OPENROUTER_MODEL=deepseek/deepseek-chat     # or anthropic/claude-sonnet-4, openai/gpt-4o, google/gemini-2.0-flash
OPENROUTER_BASE_URL=https://openrouter.ai/api/v1
OPENROUTER_API_KEY=sk-or-...                # or export it in your shell; `.env` is gitignored
```

loop's control flow depends on reliable tool-calling (the planner emits `add_intent`; workers call
lease-gated tools), and models vary widely here, so pick a model that tool-calls well.

## Tune the loop

Engine behavior is env on `loop-engine` (`deploy/40-engine.yaml`) > parallelism (`WORKERS`), budget
(`TASK_BUDGET_TOKENS`), timeouts, debounce. See the table in [architecture.md](architecture.md).

## Scale the memory

Deploy with `DB=postgres` (bundled Postgres) or `DB=external` (your own, via `DATABASE_URL`) to run
several graphd replicas; see [deployment.md](deployment.md#storage-sqlite-or-postgres). The MCP/REST
surface is the same on both backends.

If you change `store.py`, keep its SQL in the subset both backends accept (`?` placeholders,
`INSERT ... ON CONFLICT DO NOTHING`, no SQLite-only functions besides `instr`, which is rewritten to
`strpos`), and take the task's lock (`tx(tid)`, or `_lease` inside `tx()`) before any check-then-write.
Run the suite on both: `python tests/e2e.py` and
`TEST_DATABASE_URL=postgresql://... python tests/e2e.py` (point it at a throwaway database: the suite
drops loopkit's tables there).

## Test your changes offline

`python tests/e2e.py` runs graphd + the real engine against a fake kagent (`tests/fake_kagent.py`):  
no cluster, no LLM. It covers the happy path, stalls, budget, forged leases, duplicate intents, the
evidence requirement, lease expiry, evidence grounding, task seeding, planner-retry recovery from an
empty turn, and the tool-binding contract (including that every fetchd/scand/reconsd tool requires a
lease, that the worker binds no non-gated server, and the external-only target rules). Keep it green.
