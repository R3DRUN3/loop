# Tools & networking

The worker is a sandboxed gVisor actor. Its *own* egress is deliberately constrained. The way
loop gives it real reach (the web, the network, scanners) without breaking the sandbox is the
**out-of-sandbox MCP tool server** pattern.

## External targets only

loop is an external scanner. Its tool pods run inside the cluster loop is deployed in, so every
tool refuses private, loopback, link-local/cloud-metadata (`169.254.169.254`), CGNAT and reserved
addresses: by hostname (resolved first), IP, CIDR or URL. Two layers enforce it:

- **`netguard`** (`app/loopkit/netguard.py`) checks every target before a tool runs, including the
  positional targets inside a raw `run_nmap` argument string. Refusals tell the agent why, so it
  records the fact and moves on.
- **`deploy/28-tool-egress.yaml`**, a NetworkPolicy on the tool pods (`loop-role: tool`): egress only
  to graphd, cluster DNS and public IPv4. It catches what a pre-flight check can't: DNS rebinding,
  redirects followed inside nuclei/katana, links a crawler finds, NSE scripts. It needs a CNI that
  enforces NetworkPolicy (k3s/k3d do); without one, netguard is the only layer.

There is deliberately no allowlist for internal targets: loop assesses external, authorized
services only. `LOOP_ALLOW_PRIVATE=1` turns the check off, for the offline tests only.

## The egress wall (why the sandbox alone isn't enough)

kagent substrate egress is **deny-by-default and per-origin**. An `EgressPolicy` grant lists
`scheme://host[:port]` origins; a wildcard may replace only the **leftmost** DNS label
(`https://*.example.com`). The API server rejects a catch-all (`*`, `https://*.com`). And "a
destination that redirects to another origin needs its own grant" so CNAME/edge-hosted apps
(Heroku, CloudFront, …) can't be reached by granting just their name.

That wall applies to connections the **sandboxed actor opens itself**. loop does **not** rely on
it for general reach.

## The pattern: a normal pod outside the gate

```
worker (gVisor, sandboxed)  --MCP, auto-allowed-->  tool pod (normal, full egress)  -->  anywhere
```

Each tool server is a **normal pod** (not a substrate actor), so it has ordinary pod networking and
reaches any host (CNAMEs included) and raw TCP/UDP. It's named in the worker's `AgentTemplate`, so
the worker→tool call is **auto-allowed** like `graphd`, no `EgressPolicy` needed. The tool runs the action
from outside the sandbox and returns output as **DATA**, which is exactly loop's untrusted-output
boundary. Sandbox intact, arbitrary reach, no egress juggling.

Prefer these tools over the worker's own shell for anything on the network.

Every tool on these servers takes the worker's **`lease`** as its first argument
(`app/loopkit/toolgate.py`). The server checks the lease with graphd before running, so dead or
forged leases get nothing, then records the output under it, which is what finding evidence is
grounded against. See [security.md](security.md#evidence-required-findings).

The lease check also enforces a **per-intent tool-call budget** (`MAX_TOOL_CALLS_PER_INTENT`,
default `12`). Once an intent has made that many fetch/scan/recon calls, further ones are refused
with a message telling the worker to record its findings and call `complete_intent`; writes
(`add_fact`/`add_finding`) and `complete_intent` are never blocked, so the worker always finishes
cleanly and the planner continues any leftover work in a fresh, short intent. This bounds the
dominant token cost (worker cost grows ~ with the *square* of the tool-call count, since kagent
re-sends the whole turn transcript on each step). It is a **soft** cap: under concurrent tool calls
an intent may overshoot by one or two before the count catches up. Set `0` to disable. See
[commands.md](commands.md#token--cost-knobs).

## fetchd: reach any web host

`app/loopkit/fetchd.py`, `deploy/25-fetchd.yaml`. Tools:

- `fetch_url(url, max_bytes)`: GET a URL (follows up to 5 redirects).
- `http_request(method, url, headers, body, max_bytes, follow_redirects, max_redirects)`: the
  worker's curl: any verb, caller-supplied headers (Cookie/Authorization/Origin/...), a raw body,
  and redirect handling **off by default** so a 301/302 is returned rather than chased.

Both return: `status`, `final_url`, `content_type`, **all** response `headers` (so CSP/HSTS/etc. are
auditable), `set_cookie` (one entry per cookie), `body` (or `body_base64` for binary), `bytes`,
`truncated`, `binary`, `elapsed_ms`, and the `redirects` hop chain.

Notes:
- **External only.** Every URL goes through netguard (see above). Redirects are followed
  **manually**, re-checking each hop against the same guard, so a 302 to an internal IP is refused
  too. (`FETCHD_ALLOW_PRIVATE=1` still works as an alias of `LOOP_ALLOW_PRIVATE=1`.)
- Caps response size: `max_bytes` defaults to 64 KB (`FETCHD_DEFAULT_MAX_BYTES`) and the worker can
  raise it per call up to the hard ceiling of 512 KB (`FETCHD_HARD_MAX_BYTES`). Both are env-tunable
  (see [commands.md](commands.md#token--cost-knobs)); a page body is re-sent on every later reasoning
  step of a turn, so keeping it small is a major token saver.
- Not curl-complete: no client certs, proxies, HTTP/2 prior-knowledge or raw request lines. If you
  need those, add a curl-subprocess tool (see the fetchd pattern) rather than widening this one.

## scand: network scanning (nmap)

`app/loopkit/scand.py`, `deploy/26-scand.yaml`. Runs as root with one capability,
`NET_RAW`, for SYN/UDP/OS-detection.

- `port_scan(target, ports, scan_type)`: `scan_type` ∈ connect | syn | udp | ping | version.
- `run_nmap(args)`: raw nmap arg string, tokenized with `shlex` and executed via argv (no shell).
  Its targets are found and checked like any other; options that touch pod files (`-iL`, `-oN`/`-oX`/…,
  `--datadir`, …) or send traffic elsewhere (`-iR`, `-b`, `--proxies`) are refused, `--script` takes
  script names/categories only, and abbreviated long options must be spelled out. Targets are
  hostnames, IPs or CIDRs (no `10.0.0.1-50` ranges).

## reconsd: recon (ProjectDiscovery + ffuf + wafw00f)

`app/loopkit/reconsd.py`, `deploy/27-reconsd.yaml`, built by `deploy/recon.Dockerfile`. Six tools
(ProjectDiscovery + ffuf + wafw00f, all userland HTTP/DNS, so they share this pod's privilege
profile rather than needing their own):

- `subfinder_enum(domain)`: passive subdomain enumeration.
- `httpx_probe(targets)`: fast HTTP fingerprint: status, title, tech-detect, web server, TLS.
- `wafw00f_detect(url)`: fingerprint the WAF/CDN in front of a URL (Azure Front Door, Cloudflare,
  AWS WAF, Akamai, …). A few crafted requests matched against known signatures; run it while
  fingerprinting, before active probing, so later `403/406/429` responses are read correctly.
- `katana_crawl(url)`: crawl for endpoints/URLs (JS + known files), bounded depth, standard crawler.
- `nuclei_scan(target, …)`: **targeted** templated scanning.
- `ffuf_fuzz(url, …)`: **active** content discovery — brute-force hidden paths/files/params from a
  bundled wordlist (what crawling can't see: `/.git`, `config.bak`, admin panels). See below.

Intended chain (encoded in the worker prompt): `subfinder → httpx (+ wafw00f) → katana + ffuf → nuclei`, passing
the detected technology as nuclei `tags`. katana finds what the app links to; ffuf finds what it
doesn't.

### ffuf is wordlist-bounded and path-safe

`ffuf_fuzz` takes a `url` containing the keyword `FUZZ` (if omitted, `/FUZZ` is appended) and a
`wordlist` **name** — `common` (~4700, default), `raft-small`, `raft-medium` — resolved against a
fixed in-image allowlist (`reconsd._WORDLISTS`). The agent picks a name, never a path, so `-w` can
never be pointed at an arbitrary file. The host is netguard-checked (external-only) with the `FUZZ`
keyword stripped first, so the authorization check runs against the real host. `match_codes` /
`filter_codes` / `filter_size` and `-ac` auto-calibration cut soft-404 noise; `threads` and
`rate_limit` bound load. Wordlists are baked by `recon.Dockerfile` from SecLists at build time, with
a small inline fallback so `common` is never empty if that fetch is blocked.

### nuclei is targeted by design

Running the full template set is slow and noisy, so `nuclei_scan` is bounded:

- Pass any of `tags`, `severity`, `template_ids`, `templates` to narrow the run. If you pass **none**,
  it defaults to `severity=critical,high`, a targeted, bounded run, **never** the whole set.
- `dos` templates are **always** force-excluded (no accidental denial-of-service).
- `rate_limit`, `concurrency` and a hard per-call timeout are all bounded; output is capped.
- `-no-interactsh` unless you set `oob=True` (out-of-band checks need an external callback).
- Inputs are validated (no shell metacharacters; known severities/scopes only).

### Templates

~14k nuclei templates are **baked into the image at build time** (`recon.Dockerfile` runs
`nuclei -update-templates` without `-disable-update-check`, which would suppress the
download). On startup reconsd re-checks the store and fetches once if it's empty, so a build that
shipped without templates still self-heals on a cluster with egress. Each exec is logged
(`[reconsd] exec: nuclei …`) for observability.

## searchd: web search (optional, Tavily)

`app/loopkit/searchd.py`, `deploy/29-searchd.yaml`. **Off by default.** Turn it on with
`WEB_SEARCH=tavily` and a [Tavily](https://tavily.com) API key in `TAVILY_API_KEY` (export it in your
shell or put it in `.env`), then run `scripts/30-deploy.sh`. The script stores the key in the
`loop-tavily` Secret, deploys searchd and binds one tool, `web_search`, to the **worker**. With
`WEB_SEARCH=off` it removes all of it, and neither agent's prompt mentions web search.

It is for **research**: known CVEs and advisories for a product/version the recon found, vendor docs,
default credentials, exploit write-ups. The planner is told to fold research into the intent that
tests it ("look up known CVEs for nginx 1.18.0, then check the target for them"), not to dispatch
research on its own.

Rules enforced in code, not prompts:

- **Not evidence.** Search output is recorded under the lease (audit trail), but graphd never grounds
  a finding's quote in it (`NON_EVIDENCE_TOOLS` in `store.py`). An advisory saying a version is
  vulnerable proves nothing about the target: the finding must quote fetch/scan/recon output.
- **Budgeted.** It is lease-gated like every tool, and each search counts toward
  `MAX_TOOL_CALLS_PER_INTENT`. Results are clipped (`SEARCHD_MAX_RESULTS`, default 5, max 10;
  `SEARCHD_MAX_CHARS` of snippet per result, default 1200) and full page content is never requested,
  to keep tokens down. `search_depth='advanced'` costs 2 Tavily credits instead of 1.
- **Queries leave the cluster.** They go to `api.tavily.com`, a third party. The worker is told to
  search for products, versions and CVE ids, never target hostnames, IPs, URLs or credentials;
  searchd refuses a query containing the lease. Don't enable it where engagement rules forbid
  sending anything to third-party services.
- **Same wall as the other tools.** searchd is a `loop-role: tool` pod (public egress only), with
  `TOOL_REPLICAS` replicas.

Tavily errors (bad key, rate limit, credits exhausted) reach the worker as a clear "continue without
web search" message, so a dead key degrades the run instead of failing it.

## sysreptord: publish the report to SysReptor (optional)

`app/loopkit/sysreptord.py`, `deploy/31-sysreptord.yaml`. **Off by default.** Turn it on with
`SYSREPTOR=cloud`, `SYSREPTOR_URL` (e.g. `https://demo.sysre.pt`) and a
[SysReptor](https://docs.sysreptor.com) API token in `SYSREPTOR_API_TOKEN` (create one at
`<url>/users/self/apitokens/`), then run `scripts/30-deploy.sh`. The script stores the token in the
`loop-sysreptor` Secret, deploys sysreptord and binds one tool, `publish_report`, to the **worker**.
With `SYSREPTOR=off` it removes all of it, and neither agent's prompt mentions publishing.

This is **delivery, not research**: `publish_report` pushes the task's consolidated report (findings
with evidence, facts, coverage, exploration lineage) into SysReptor as a **Markdown note**, so the
findings land in the human's reporting tool. The planner is told it may dispatch one final reporting
intent (after the goal is proven/exhausted) telling a worker to call it; it is never a substitute for
`judge_goal`.

How it works and what's enforced in code:

- **Gets the report by lease — no control-API creds in the pod.** `publish_report` is lease-gated
  like every tool. It fetches the report from graphd via `POST /api/leases/report` using the worker's
  lease and the shared `TOOL_TOKEN`; graphd resolves the lease to its task, so a worker can publish
  **only its own task's report** (a forged/dead lease is refused). The publish is recorded under the
  lease for audit but is a `NON_EVIDENCE_TOOL`, so a note URL never grounds a finding.
- **Where the note lands.** A project note at
  `POST <url>/api/v1/pentestprojects/{project_id}/notes/` when `SYSREPTOR_PROJECT_ID` is set (or a
  `project_id` arg is passed); otherwise a personal note at
  `POST <url>/api/v1/pentestusers/self/notes/`. Auth is `Authorization: Bearer <token>`. The create
  body is `{"order": null, "parent": null, "checked": null, "title": ..., "text": <markdown>}`.
- **Engagement data leaves the cluster — on purpose.** Unlike `web_search`, the report names the
  target and quotes evidence, and it goes to the SysReptor instance you configured (fixed,
  operator-set destination — nothing agent-controlled, so no target to netguard). Large reports are
  truncated at `SYSREPTOR_MAX_CHARS` (default 500000). Don't enable it where engagement rules forbid
  sending findings to that instance.
- **Same wall as the other tools.** sysreptord is a `loop-role: tool` pod (public egress only), with
  `TOOL_REPLICAS` replicas. SysReptor errors (bad token → 401, no project access → 403, unknown
  project → 404) reach the worker as a clear message.

## Cluster DNS quirk (k3d-on-Tailscale)

On k3d over Tailscale, pods can't reach the CoreDNS ClusterIP over UDP/53. `scripts/30-deploy.sh`
patches fetchd/scand/reconsd/searchd with `dnsPolicy: None` + public resolvers (`1.1.1.1`, `1.0.0.1`) for the
`k3d` flavor only (`deploy/flavors/k3d-dns-patch.yaml`). Other flavors use normal cluster DNS.

## The EgressPolicy still exists

`loop-egress` (generated from `.env` `EGRESS_ORIGINS`) grants the worker's **own** shell access to
specific stable origins, useful occasionally, but not the path for general web access. The tool-pod
pattern above is.

## Adding your own tool server

Copy `fetchd` as a template: a small MCP server (`app/loopkit/<name>.py`) whose tools take
`lease: str` first and are wrapped with `@leased` (from `toolgate`) and that pass every target through
`netguard.check_target`, a manifest with a Deployment + Service + `RemoteMCPServer`, the
`loop-role: tool` pod label (so the egress policy applies) and the `GRAPHD_URL`/`TOOL_TOKEN` env,
then add the server + its tool names to the worker in
`deploy/30-agents.yaml` and wire the build into `scripts/30-deploy.sh`. See
[extending.md](extending.md).

**MCP client timeout.** kagent defaults the `RemoteMCPServer` client timeout to **30s**, which is
shorter than a real scan — a filtered host makes nmap wait out every probe, and nuclei/katana runs
are longer still — so a scan gets cancelled mid-run and the agent sees a false failure. Set
`spec.timeout` on the `RemoteMCPServer` above the tool's own `timeout_s` and below the engine's
`INTENT_TIMEOUT_S` (420s, so a genuinely hung scan is still lease-reaped). The shipped values are
`fetchd: 90s`, `scand: 360s`, `reconsd: 360s`; give a new, slow tool server the same treatment.

## Scope & authorization

scand and reconsd are active tools. The external-only rule keeps them off loop's own
infrastructure, but on its own it is not an engagement scope: with no scope set, any public host is
reachable. Use them only against infrastructure you're authorized to assess. For a real engagement,
create the task with a `targets` allowlist (authorized hosts, `*.wildcards`, IPs or CIDRs); every
tool then enforces it alongside netguard. See [security.md](security.md).
