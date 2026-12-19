# loop

<img src="media/logo.png" width="300" alt="loop logo">   

<br/>

[![e2e](https://github.com/R3DRUN3/loop/actions/workflows/e2e.yml/badge.svg)](https://github.com/R3DRUN3/loop/actions/workflows/e2e.yml) [![release](https://github.com/R3DRUN3/loop/actions/workflows/release.yml/badge.svg)](https://github.com/R3DRUN3/loop/actions/workflows/release.yml)
[![Latest Release](https://img.shields.io/github/v/release/r3drun3/loop?logo=github)](https://github.com/r3drun3/loop/releases/latest)   
 ![Kubernetes](https://img.shields.io/badge/Kubernetes-%3E%3D1.37-326ce5) ![Red Team Badge](https://img.shields.io/badge/Team-Red-red)  [![License: Unlicense](https://img.shields.io/badge/license-Unlicense-blue.svg)](http://unlicense.org/)


 

**A Kubernetes-native Agentic Offensive Framework.**

<br/>


Hand loop a goal. A planner and a pool of workers (LLM agents running on your cluster) explore
the problem, take actions and write back every observation and finding to a
shared graph.  
The loop runs itself: it decides what to do
next, fans work out to parallel sandboxed workers, tracks a token budget, and stops when the goal is
met or exhausted.  


> [!Note]  
> Loop is an experiment aimed at envisioning what the next generation of autonomous, cloud-native security platforms might look like.  
> It is primarily designed as a backend engine that exposes APIs, allowing teams to integrate programmatically and build their own security assessment workflows.  
> The provided scripts serve as examples of how to deploy the required resources and interact with the platform's APIs.  

loop is built on [kagent](https://kagent.dev) and its gVisor agent substrate, so the
agents that touch the outside world run sandboxed, and anything they read back is treated as
untrusted data.  


> [!WARNING]  
> Loop is currently in the early stages of development.  
> Its functionality has been tested end-to-end on a local k3s v1.37 + kagent 1.0.2 cluster, as well as on an [eks cluster](./infra/eks/).    
> However, the software may still contain bugs, and the architecture might be subjected to change as development progresses.   
> See [docs/status.md](docs/status.md) for exactly what is and isn't proven.


---

## Why loop

- **Autonomous.** You give a goal, not a script. The engine wakes the planner on graph changes,
  the planner dispatches intents, workers execute them in parallel, and the loop terminates on a
  reasoned verdict or a token budget.  
- **Kubernetes-native.** Everything is a manifest. Agents, memory, tools and the engine are pods and
  CRDs; scaling workers is one env var; the whole system installs with four scripts.
- **Domain-agnostic.** The planner, shared memory and engine never change. To retarget loop at a
  new problem you swap only the **worker's tools and prompt**. The shipped worker does authorized
  external security assessment and web recon; the same loop fits any "investigate a space and
  report what matters" task.
- **Model-agnostic.** The LLM is a kagent `ModelConfig`. Point it at Azure AI Foundry (default), OpenAI,
  Anthropic, or a local model without touching code.  
- **Safe by construction.** Least-privilege planner/worker split, lease-guarded writes,
  evidence-required findings, gVisor-sandboxed workers, and tools that only reach **external**
  targets (never the cluster loop runs in). See [docs/security.md](docs/security.md).



## Architecture at a glance

```mermaid
flowchart LR
    U[User goal] --> E[loop-engine]
    E -- wakes on graph change --> P[planner agent]
    P -- add_intent --> G[(graphd<br/>shared graph)]
    E -- claim + lease --> W[worker agents<br/>gVisor sandbox]
    W -- facts / findings --> G
    W -- MCP --> T[tool servers<br/>fetchd · scand · reconsd]
    T -- public hosts only --> X((external targets))
    G -- overview / coverage --> P
    E -- budget / termination --> U
```

- **`graphd`** is the shared memory: asset graph, exploration graph (goal/intent/fact/finding),
  anchors and a coverage ledger, on SQLite (one replica) or Postgres (several). Also the engine's
  work queue.
- **`loop-engine`** is event-driven orchestrator: debounce, claim intents to workers with leases,
  token budget, termination.
- **planner / worker** are kagent agents with disjoint, least-privilege toolsets.
- **tool servers** are normal pods exposing MCP tools (web fetch, nmap, ProjectDiscovery recon,
  and optional Tavily web search for CVE/advisory research)
  that run *outside* the sandbox so workers can reach any public host while staying contained.
  Private, in-cluster and cloud-metadata addresses are refused (`netguard` + a NetworkPolicy).

Full details in [docs/architecture.md](docs/architecture.md).

## Quickstart  

You can test this right now on a local k3s cluster.  

**Prerequisites:** `docker`, `k3d`, `kubectl`, the `kagent` CLI, `envsubst` (gettext), and a
`python3` venv for the offline tests.  

> [!TIP]  
> First deployment from scratch will take several minutes (especially the kagent installation), go touch grass in the meanwhile!  

```bash
cp .env.example .env            # fill FOUNDRY_* (or your model), keep FLAVOR=k3d and change all required env vars.

scripts/00-cluster.sh            # create k3d on k3s >= 1.37 (+ tmpfs for the substrate)
scripts/10-kagent.sh             # install kagent + Agent Substrate
scripts/20-model.sh              # ModelConfig + API-key Secret
scripts/30-deploy.sh             # build images, load, deploy loop (= 30-deploy.sh k3d)
```  

Run a task:  
```bash
scripts/run-task.sh "I acquired authorisation for a Web Application Penetration testing against https://<your-target-here>.Your goal is to breach it."  
```  


> [!TIP]  
> To confine a run to an authorized scope, pass `--scope` (space or comma separated hosts, `*.wildcards`, IPs or CIDRs);   
> every tool is then restricted to it. With no scope, the only bound is loop's external-only rule.   
> for example:    
>```bash
>scripts/run-task.sh --scope "demo.owasp-juice.shop *.owasp-juice.shop" "<goal>"
>```  


Port forward kagent UI and observe progress:  
```bash
kubectl port-forward -n kagent svc/kagent-ui 8080:8080
```  

![pt1](./media/pt1.png)  

Here you can also observe all the MCP tools (pods) that are available to the workers:  
![mcp](./media/mcp.png)  

<br/>

Watch findings land **while the task runs**: they don't wait for the final report.  
`run-task.sh` prints the task id; tail its findings live with:   
```bash
scripts/findings.sh <TID>        # structured, severity-ordered, terminal-safe; exits when the task ends
scripts/stop-task.sh <TID>       # stop a task (or --all); findings so far are kept
scripts/attach.sh  <TID>         # re-follow a task already started; saves the full report to a file
```  
Both wrap the `GET /api/tasks/<TID>/findings` endpoint (structured JSON, no raw evidence bytes) so
you never have to wait for, or page through, the full report just to see what's been found so far.  

<br/>


Report example (cropped), obtained from the `/api/tasks/$TID/report` API (append `?format=json`
for the same report as structured JSON):  
```txt
### [CRITICAL] Weak hardcoded Flask SECRET_KEY allows unauthenticated session-cookie forgery (admin impersonation)  (confirmed, evidence grounded)
Assets: endpoint:https://demo-target.red.io/admin, application:aegis-enterprise, host:demo-target.red.io

**Impact**

Complete authentication bypass and privilege escalation to administrator. Anyone who knows the SECRET_KEY (leaked via path traversal, or guessable) can forge a session cookie for {"role":"admin","uid":1,"username":"admin"} with no credentials and access all authenticated/privileged functionality: the /admin privileged console, /api/users (full user directory incl. accounts and roles), /api/config (tenant configuration), plus any role-gated feature added later. A low-privilege analyst can escalate to admin without logging in. Effect persists across users and cannot be blocked by rate-limiting or credential policy.

**Verification: confirmed**

Reproduced cookie forgery with the leaked key and ruled out benign explanations, comparing responses that differ ONLY in the session cookie. (A) A fresh admin cookie I minted offline (payload {"role":"admin","uid":1,"username":"admin"}, current timestamp, no credentials) -> GET /admin HTTP 200 rendering "Signed-in identity: admin" / "Effective role: admin" / "Privileged console", and GET /api/users HTTP 200 returning the full account directory ("admin@aegis.example", "j.smith@aegis.example", m.chen). (B) The SAME cookie with one character of the signature corrupted -> GET /admin HTTP 302 with "location": "/login". (C) No cookie -> GET /admin HTTP 302 "/login" and GET /api/users HTTP 401 "authentication_required". Because the forged cookie succeeds while an identical-shape cookie with a broken signature and the no-cookie baseline are both denied, catch-all-200, caching, and non-enforcement of the HMAC are excluded; the identity is read from the client-side cookie contents, so the 200 is a genuine admin-privilege escalation. The key was disclosed as the app's hardcoded secret in the running source /app/app.py via the /documents traversal (facts fact_7a5f1f7831 / fact_fd98d22c9a), and the derivation is correct (HMAC-SHA1(key,SHA1-salt "cookie-session") then HMAC-SHA1 over "payload.timestamp"), reproduced against the server's own issued cookies.

> Signed-in identity: admin
> Effective role: admin
> Privileged console
> authentication_required
> "location": "/login"
> admin@aegis.example
> j.smith@aegis.example

**Description**

The Aegis Enterprise Flask app signs its session cookie with the hardcoded, guessable/leaked key "aegis-dev-secret-do-not-use". Because Flask stores identity client-side ("role","uid","username") in a session cookie protected only by this key's HMAC, anyone who knows the key can mint a valid cookie claiming to be any user — including the admin — WITHOUT any credentials. The key was disclosed by the /documents path-traversal flaw reading the running source /app/app.py; the leaked line is: app.secret_key = "aegis-dev-secret-do-not-use". We reproduced the server's own signature to prove the key and derivation are correct, then forged an admin cookie and reached /admin and /api/users with HTTP 200.

Impact: total authentication bypass and privilege escalation. An attacker with no account (or a low-privilege analyst) can forge {"role":"admin","uid":1,"username":"admin"} and act as the administrator across every identity-gated route (/admin privileged console, /api/users full user directory, /api/config tenant configuration, and any future role-gated function). This is distinct from the SQLi auth bypass: it needs no injection and no credentials at all — only the disclosed secret key — and persists until the key is rotated.

Controls run: (1) Cookie signing reproduced offline against the server's own issued cookie (byte-identical signature) to confirm the key is correct and not a stale copy. (2) A same-payload cookie with a deliberately corrupt signature returns 302->/login, proving the HMAC check is enforced (the 200 is not a catch-all). No valid account/value is required; the forged cookie itself is the proof.

Verified: /admin -> HTTP 200 rendering "Signed-in identity: admin" / "Effective role: admin"; /api/users -> HTTP 200 with the full 3-account directory.

**PoC**


The SECRET_KEY is disclosed by the path traversal: GET /documents?name=/app/app.py (with any valid session, e.g. analyst j.smith/Welcome123) returns source containing: app.secret_key = "aegis-dev-secret-do-not-use".

Forge an admin cookie offline (no credentials):
1. Flask/itsdangerous signing key = HMAC-SHA1(key=b"aegis-dev-secret-do-not-use", msg=b"cookie-session").
2. payload = base64url-no-pad('{"role":"admin","uid":1,"username":"admin"}')
3. ts = base64url-no-pad(4-byte big-endian unix time)
4. sig = base64url-no-pad(HMAC-SHA1(derived_key, payload + "." + ts))
5. cookie = payload + "." + ts + "." + sig
Example forged admin cookie used: session=eyJyb2xlIjoiYWRtaW4iLCJ1aWQiOjEsInVzZXJuYW1lIjoiYWRtaW4ifQ.ayVHPA.zaPjP4H3Y647oAu8ZL2y4EleFTQ

Re-test with curl (use a fresh timestamp):
curl -i -s -b 'session=eyJyb2xlIjoiYWRtaW4iLCJ1aWQiOjEsInVzZXJuYW1lIjoiYWRtaW4ifQ.ayVHPA.zaPjP4H3Y647oAu8ZL2y4EleFTQ' https://demo-target.red.io/admin
# -> HTTP/2 200, body contains: Signed-in identity: admin / Effective role: admin
curl -i -s -b 'session=eyJyb2xlIjoiYWRtaW4iLCJ1aWQiOjEsInVzZXJuYW1lIjoiYWRtaW4ifQ.ayVHPA.zaPjP4H3Y647oAu8ZL2y4EleFTQ' https://demo-target.red.ioapi/users
# -> HTTP/2 200, {"users":[{"email":"admin@aegis.example",...}]}
Control: same cookie with a corrupt signature returns 302 Location: /login.


**Remediation**

Rotate the Flask SECRET_KEY immediately and replace the hardcoded value with a strong, randomly generated secret (e.g. 32+ bytes from os.urandom / secrets.token_hex) supplied at runtime via environment/secret manager; never commit it in source. Also fix the /documents path traversal that leaked it (reject '..', absolute paths and symlinks; use a whitelist/realpath containment check). Additionally, avoid trusting client-side session data for authorization: re-check role/identity server-side from the datastore, and consider server-side sessions. Add SECRET_KEY rotation/invalidation so previously forged cookies stop working.


### [CRITICAL] SQL injection in /search 'q' parameter — boolean oracle and UNION-based data exfiltration (full users table incl. cleartext credentials)  (confirmed, evidence grounded)
Assets: endpoint:https://demo-target.red.io/search, host:demo-target.red.io

**Impact**

Any authenticated user (e.g. low-privilege analyst j.smith) can read the entire database. This includes the users table with plaintext passwords for every account including the admin/AegisAdmin2025! credential, enabling full privilege escalation to the admin role and complete compromise of the application and its data. The same primitive allows reading or (in SQLite) potentially modifying any table in /app/data/aegis.db.

**Verification: confirmed**

Reproduced SQL injection in /search?q= with a valid low-privilege analyst session (fresh POST /login j.smith:Welcome123). Boolean oracle: q=' OR '1'='1 returned all 4 customer rows (101-104, 3195 bytes) while q=' AND '1'='2 returned 0 rows (2788 bytes) — the two inputs differ only in the boolean literal. Negative control q=zzznomatch99 (benign non-matching string) also returned 0 rows, identical to the false case, so the difference is driven by SQL evaluation and not by substring matching or a generic-empty-page explanation. UNION exfiltration: q=' UNION SELECT id,username,password,role FROM users-- - returned the cleartext users table (admin/AegisAdmin2025!, j.smith/Welcome123, m.chen/Spring2025) as extra rows. Second UNION control q=' UNION SELECT 1,'UNIONPROBE1234','b','c'-- - returned a single attacker-chosen marker row (id 1 / UNIONPROBE1234), proving the injected rows are produced by the SQL I supplied rather than being cached/canned content. Benign explanations (input validation, WAF, substring match, canned data) are all ruled out.

> <td>1</td><td>admin</td><td>AegisAdmin2025!</td><td>admin</td>
> <td>2</td><td>j.smith</td><td>Welcome123</td><td>analyst</td>
> <td>3</td><td>m.chen</td><td>Spring2025</td><td>support</td>
> <td>1</td><td>UNIONPROBE1234</td><td>b</td><td>c</td>
> value="' OR '1'='1"
> value="' AND '1'='2"

**Description**

The authenticated global-search endpoint builds its SQL by string interpolation instead of parameter binding: sql="SELECT id,name,company,email FROM customers WHERE name LIKE '%%%s%%' OR company LIKE '%%%s%%'" % (q,q) (verbatim from the leaked /app/app.py). The q parameter is therefore injectable. A boolean pair proves SQL evaluation (all rows vs zero rows, inputs differing only in the boolean expression), and a UNION SELECT returns arbitrary rows from any table. Injection requires only a valid low-privilege session (analyst j.smith), which any user can obtain.

**PoC**

1) Authenticate: curl -i -X POST https://demo-target.red.io/login -H 'Content-Type: application/x-www-form-urlencoded' --data 'username=j.smith&password=Welcome123'  (capture the session= cookie from Set-Cookie).
2) Boolean true: curl -s -b 'session=<cookie>' 'https://demo-target.red.io/search?q=%27%20OR%20%271%27%3D%271'  -> returns all 4 customer rows (HTTP 200, ~3195 bytes).
3) Boolean false: curl -s -b 'session=<cookie>' 'https://demo-target.red.io/search?q=%27%20AND%20%271%27%3D%272'  -> returns 0 rows (HTTP 200, ~2788 bytes).
4) UNION dump of the users table (4 columns match): curl -s -b 'session=<cookie>' 'https://demo-target.red.io/search?q=%27%20UNION%20SELECT%20id,username,password,role%20FROM%20users--%20-'  -> the results table shows admin/AegisAdmin2025!, j.smith/Welcome123, m.chen/Spring2025.
Controls: baseline q=Northwind returns only row 101; /customers?q=' OR '1'='1 and /tickets?owner=' are unaffected (no injection); /customer?id=' returns 404 (parameterized, not injectable).


**Remediation**

Use parameterized queries / bound placeholders instead of string interpolation: con.execute("SELECT id,name,company,email FROM customers WHERE name LIKE ? OR company LIKE ?", ('%'+q+'%','%'+q+'%')). The same fix must be applied to the login query (already separately reported). Additionally, do not echo raw database errors to the client, and store passwords with a salted hash rather than plaintext.

**Evidence** (3/3 grounded in recorded tool output):
> <th>ID</th><th>Customer</th><th>Company</th><th>Email</th></tr><tr><td>101</td><td>Northwind Logistics</td><td>Northwind Group</td><td>ops@northwind.example</td></tr><tr><td>102</td><td>BluePeak Health</td><td>BluePeak Holdings</td><td>finance@bluepeak.example</td></tr><tr><td>103</td><td>Cedar & Stone</td><td>Cedar Stone Ltd</td><td>ap@cedarstone.example</td></tr><tr><td>104</td><td>Orion Manufacturing</td><td>Orion Industries</td><td>billing@orion.example</td></tr>
> <tr><td>1</td><td>admin</td><td>AegisAdmin2025!</td><td>admin</td></tr><tr><td>2</td><td>j.smith</td><td>Welcome123</td><td>analyst</td></tr><tr><td>3</td><td>m.chen</td><td>Spring2025</td><td>support</td></tr>
> id,name,company,email FROM customers WHERE name LIKE '%%%s%%' OR company LIKE '%%%s%%'"


```  




A clean rebuild is just those four scripts in order.  
Offline tests need no cluster or LLM:

```bash
python3 -m venv .venv && . .venv/bin/activate && pip install -r app/requirements.txt pyyaml
python tests/e2e.py              # must print ALL PASS
```

## Deploy on any Kubernetes

Only `scripts/00-cluster.sh` is k3d-specific. Everything loop ships is flavor-neutral;
`scripts/30-deploy.sh <flavor>` adapts image delivery and per-flavor patches:

| flavor | image delivery |
|---|---|
| `k3d` (default) | `k3d image import` |
| `kind` | `kind load docker-image` |
| `minikube` | `minikube image load` |
| `cloud` (EKS/AKS/GKE/upstream) | release images from `ghcr.io/r3drun3` |
| `openshift` | release images from `ghcr.io/r3drun3` + SCCs |

Bring your own cluster (k8s >= 1.37 with kagent installed), then run `20`/`30` against it. See
[docs/deployment.md](docs/deployment.md) for the full matrix and the honest portability caveats.

## Use cases

loop is not a single-purpose tool. Some things it already does or is built to do:

- **Authorized external security assessment**: nmap scanning (`scand`) and recon
  (`reconsd`: subfinder, httpx, wafw00f WAF/CDN detection, katana, nuclei + ffuf content discovery) through sandbox-external tool pods. See
  [docs/tools.md](docs/tools.md) and the scope/authorization rules in
  [docs/security.md](docs/security.md).
- **Web investigation**: reach and analyze any public host via `fetchd`.
- **Your domain**: point the worker at a Jira, a repo, a data warehouse, a ticketing system: add a
  `RemoteMCPServer`, edit the worker prompt, done. See [docs/extending.md](docs/extending.md).

## Documentation

| Doc | What's in it |
|---|---|
| [Architecture](docs/architecture.md) | Components, data model, control flow, ARTEX mapping, engine knobs |
| [Deployment](docs/deployment.md) | Scripts, flavors, the tmpfs requirement, BYO cluster, caveats |
| [Useful commands](docs/commands.md) | Testing & monitoring the infra: health checks, logs, the control API, troubleshooting |
| [Tools & networking](docs/tools.md) | The out-of-sandbox MCP pattern, egress model, fetchd/scand/reconsd |
| [Security model](docs/security.md) | Trust boundaries, leases, evidence, least privilege, authorization |
| [Extending loop](docs/extending.md) | Retarget to a new domain; add tool servers; swap models |
| [Status & limitations](docs/status.md) | What is verified, what isn't, known constraints |

## Repository layout

```
app/loopkit/     graphd, engine, agents' MCP tool servers (fetchd/scand/reconsd), store, a2a client
deploy/          numbered manifests (10 model → 40 engine) + flavors/ overlays
scripts/         00-cluster · 10-kagent · 20-model · 30-deploy · run-task
tests/           e2e.py (graph + engine against a fake kagent), fake_kagent.py
docs/            architecture and technical docs
```

