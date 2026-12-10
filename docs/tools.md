# Tools & networking

The worker is a sandboxed gVisor actor. Its *own* egress is deliberately constrained. The way
loop gives it real reach — the web, the network, scanners — without breaking the sandbox is the
**out-of-sandbox MCP tool server** pattern.

## The egress wall (why the sandbox alone isn't enough)

kagent substrate egress is **deny-by-default and per-origin**. An `EgressPolicy` grant lists
`scheme://host[:port]` origins; a wildcard may replace only the **leftmost** DNS label
(`https://*.example.com`). The API server rejects a catch-all (`*`, `https://*.com`). And "a
destination that redirects to another origin needs its own grant" — so CNAME/edge-hosted apps
(Heroku, CloudFront, …) can't be reached by granting just their name.

That wall applies to connections the **sandboxed actor opens itself**. loop does **not** rely on
it for general reach.

## The pattern: a normal pod outside the gate

```
worker (gVisor, sandboxed)  --MCP, auto-allowed-->  tool pod (normal, full egress)  -->  anywhere
```

Each tool server is a **normal pod** (not a substrate actor), so it has ordinary pod networking and
reaches any host (CNAMEs included) and raw TCP/UDP. It's named in the worker's `AgentTemplate`, so
the worker→tool call is **auto-allowed** like `graphd` — no `EgressPolicy`. The tool runs the action
from outside the sandbox and returns output as **DATA**, which is exactly loop's untrusted-output
boundary. Sandbox intact, arbitrary reach, no egress juggling.

Prefer these tools over the worker's own shell for anything on the network.

Every tool on these servers takes the worker's **`lease`** as its first argument
(`app/loopkit/toolgate.py`). The server checks the lease with graphd before running, so dead or
forged leases get nothing, then records the output under it, which is what finding evidence is
grounded against. See [security.md](security.md#evidence-required-findings).

## fetchd — reach any web host

`app/loopkit/fetchd.py`, `deploy/25-fetchd.yaml`. Tools:

- `fetch_url(url, max_bytes)` — GET a URL (follows up to 5 redirects).
- `http_request(method, url, headers, body, max_bytes, follow_redirects, max_redirects)` — the
  worker's curl: any verb, caller-supplied headers (Cookie/Authorization/Origin/...), a raw body,
  and redirect handling **off by default** so a 301/302 is returned rather than chased.

Both return: `status`, `final_url`, `content_type`, **all** response `headers` (so CSP/HSTS/etc. are
auditable), `set_cookie` (one entry per cookie), `body` (or `body_base64` for binary), `bytes`,
`truncated`, `binary`, `elapsed_ms`, and the `redirects` hop chain.

Notes:
- **SSRF guard.** Refuses private/loopback/link-local/metadata addresses (e.g. `169.254.169.254`) so
  the untrusted agent can't pivot into the cluster. Redirects are followed **manually**, re-checking
  each hop's host against the same guard, so a 302 to an internal IP is refused too. Set
  `FETCHD_ALLOW_PRIVATE=1` to allow in-cluster hosts intentionally.
- Caps response size (`max_bytes`, hard ceiling 5 MB).
- Not curl-complete: no client certs, proxies, HTTP/2 prior-knowledge or raw request lines. If you
  need those, add a curl-subprocess tool (see the fetchd pattern) rather than widening this one.

## scand — network scanning (nmap)

`app/loopkit/scand.py`, `deploy/26-scand.yaml`. Adds `NET_RAW`/`NET_ADMIN` for SYN/UDP/OS-detection.

- `port_scan(target, ports, scan_type)` — `scan_type` ∈ connect | syn | udp | ping | version.
- `run_nmap(args)` — raw nmap arg string, tokenized with `shlex` and executed via argv (no shell).

## reconsd — ProjectDiscovery recon

`app/loopkit/reconsd.py`, `deploy/27-reconsd.yaml`, built by `deploy/recon.Dockerfile`. Four tools:

- `subfinder_enum(domain)` — passive subdomain enumeration.
- `httpx_probe(targets)` — fast HTTP fingerprint: status, title, tech-detect, web server, TLS.
- `katana_crawl(url)` — crawl for endpoints/URLs (JS + known files), bounded depth, standard crawler.
- `nuclei_scan(target, …)` — **targeted** templated scanning.

Intended chain (encoded in the worker prompt): `subfinder → httpx → katana → nuclei`, passing the
detected technology as nuclei `tags`.

### nuclei is targeted by design

Running the full template set is slow and noisy, so `nuclei_scan` is bounded:

- Pass any of `tags`, `severity`, `template_ids`, `templates` to narrow the run. If you pass **none**,
  it defaults to `severity=critical,high` — a targeted, bounded run, **never** the whole set.
- `dos` templates are **always** force-excluded (no accidental denial-of-service).
- `rate_limit`, `concurrency` and a hard per-call timeout are all bounded; output is capped.
- `-no-interactsh` unless you set `oob=True` (out-of-band checks need an external callback).
- Inputs are validated (no shell metacharacters; known severities/scopes only).

### Templates

~14k nuclei templates are **baked into the image at build time** (`recon.Dockerfile` runs
`nuclei -update-templates` — note: without `-disable-update-check`, which would suppress the
download). On startup reconsd re-checks the store and fetches once if it's empty, so a build that
shipped without templates still self-heals on a cluster with egress. Each exec is logged
(`[reconsd] exec: nuclei …`) for observability.

## Cluster DNS quirk (k3d-on-Tailscale)

On k3d over Tailscale, pods can't reach the CoreDNS ClusterIP over UDP/53. `scripts/30-deploy.sh`
patches fetchd/scand/reconsd with `dnsPolicy: None` + public resolvers (`1.1.1.1`, `1.0.0.1`) for the
`k3d` flavor only (`deploy/flavors/k3d-dns-patch.yaml`). Other flavors use normal cluster DNS.

## The EgressPolicy still exists

`loop-egress` (generated from `.env` `EGRESS_ORIGINS`) grants the worker's **own** shell access to
specific stable origins — useful occasionally, but not the path for general web access. The tool-pod
pattern above is.

## Adding your own tool server

Copy `fetchd` as a template: a small MCP server (`app/loopkit/<name>.py`) whose tools take
`lease: str` first and are wrapped with `@leased` (from `toolgate`), a manifest with a
Deployment + Service + `RemoteMCPServer` and the `GRAPHD_URL`/`TOOL_TOKEN` env, then add the server + its tool names to the worker in
`deploy/30-agents.yaml` and wire the build into `scripts/30-deploy.sh`. See
[extending.md](extending.md).

## Scope & authorization

scand and reconsd are active tools. There is **no target allowlist** by default (intentional for
testing) — `scand` has a `SCAND_ALLOW` hook and `reconsd` a `RECON_ALLOW` hook. Use them only
against infrastructure you're authorized to assess, and promote the allowlists into a shared scope
before any real engagement. See [security.md](security.md).
