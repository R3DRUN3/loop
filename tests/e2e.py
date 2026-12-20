"""Offline end-to-end test: graphd + fake kagent controller + real engine. No cluster, no LLM.

Run:  python tests/e2e.py
"""
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
G_PORT, K_PORT, F_PORT = 18081, 18083, 18082
GRAPHD = f"http://127.0.0.1:{G_PORT}"
TOOL_TOKEN = "test-tool-token"
# Run the whole suite against Postgres by setting TEST_DATABASE_URL=postgresql://...; default SQLite.
# The suite DROPS loopkit's tables in that database between phases: point it at a throwaway one.
DB = os.environ.get("TEST_DATABASE_URL") or ":memory:"
LOOPKIT_TABLES = "tasks, assets, task_assets, nodes, edges, anchors, usage, tool_outputs"


def reset_db():
    """Postgres is shared by every Store in this run (':memory:' SQLite is not): start each phase
    empty so tasks left 'running' by one phase aren't picked up by a later phase's engine."""
    if DB.startswith(("postgres://", "postgresql://")):
        import psycopg
        with psycopg.connect(DB, autocommit=True) as c:
            c.execute(f"DROP TABLE IF EXISTS {LOOPKIT_TABLES}")
procs: list[subprocess.Popen] = []


def spawn(args, env_extra=None, name=""):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "app"), **(env_extra or {})}
    p = subprocess.Popen([PY, *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    p.name = name
    procs.append(p)
    return p


def wait_http(url, tries=60):
    for _ in range(tries):
        try:
            if httpx.get(url, timeout=1).status_code == 200:
                return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"{url} did not come up")


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        raise SystemExit(1)


def render_agents(web_search: str, sysreptor: str = "off") -> list[dict]:
    """deploy/30-agents.yaml as scripts/30-deploy.sh renders it for WEB_SEARCH=off|tavily and
    SYSREPTOR=off|cloud: the ${WEB_SEARCH_*}/${SYSREPTOR_*} values come from the script itself, so the
    test checks what really ships."""
    script = ROOT / "scripts/30-deploy.sh"
    out = subprocess.run(
        ["bash", "-c", 'set -eu; eval "$(sed -n \'/^WEB_SEARCH="/,/^esac/p\' "$1")"; '
         'eval "$(sed -n \'/^SYSREPTOR="/,/^esac/p\' "$1")"; '
         'printf "%s\\0%s\\0%s\\0%s\\0%s\\0%s" "$WEB_SEARCH_TOOL" "$WEB_SEARCH_PLANNER_HINT" '
         '"$WEB_SEARCH_WORKER_HINT" "$SYSREPTOR_TOOL" "$SYSREPTOR_PLANNER_HINT" "$SYSREPTOR_WORKER_HINT"',
         "_", str(script)],
        env={**os.environ, "WEB_SEARCH": web_search, "TAVILY_API_KEY": "test", "SYSREPTOR": sysreptor,
             "SYSREPTOR_URL": "https://sysreptor.example.com", "SYSREPTOR_API_TOKEN": "test"},
        capture_output=True, text=True, check=True).stdout.split("\0")
    text = (ROOT / "deploy/30-agents.yaml").read_text()
    for name, val in zip(("WEB_SEARCH_TOOL", "WEB_SEARCH_PLANNER_HINT", "WEB_SEARCH_WORKER_HINT",
                          "SYSREPTOR_TOOL", "SYSREPTOR_PLANNER_HINT", "SYSREPTOR_WORKER_HINT"), out):
        text = text.replace("${" + name + "}", val)
    return [d for d in yaml.safe_load_all(text) if d]


def contract_check():
    """Tool names bound in AgentTemplates must exist in graphd (kagent does not validate them)."""
    sys.path.insert(0, str(ROOT / "app"))
    import asyncio

    from loopkit import fetchd, graphd, reconsd, scand, searchd, sysreptord
    served = {"graphd": {t.name for t in asyncio.run(graphd.mcp.list_tools())},
              "fetchd": {t.name for t in asyncio.run(fetchd.mcp.list_tools())},
              "scand": {t.name for t in asyncio.run(scand.mcp.list_tools())},
              "reconsd": {t.name for t in asyncio.run(reconsd.mcp.list_tools())},
              "searchd": {t.name for t in asyncio.run(searchd.mcp.list_tools())},
              "sysreptord": {t.name for t in asyncio.run(sysreptord.mcp.list_tools())}}
    off, on = render_agents("off", "off"), render_agents("tavily", "cloud")

    def worker_of(ds):
        return next(d for d in ds if d["kind"] == "AgentTemplate" and d["metadata"]["name"] == "loop-worker")

    def servers_of(d):
        return {tl["mcp"]["server"]["name"] for tl in d["spec"]["tools"]}
    planner_on = next(d for d in on if d["kind"] == "AgentTemplate" and d["metadata"]["name"] == "loop-planner")
    check("searchd" not in servers_of(worker_of(off)) and "web_search" not in str(off)
          and "searchd" in servers_of(worker_of(on)) and "web_search" in worker_of(on)["spec"]["systemPrompt"]
          and "web_search" in planner_on["spec"]["systemPrompt"] and "searchd" not in servers_of(planner_on),
          "web search is opt-in: WEB_SEARCH=off binds/mentions nothing; tavily binds web_search to the worker only")
    on_sr = render_agents("off", "cloud")
    check("sysreptord" not in servers_of(worker_of(off)) and "publish_report" not in str(off)
          and "sysreptord" in servers_of(worker_of(on_sr)) and "sysreptord" not in servers_of(planner_on)
          and "publish_report" in worker_of(on_sr)["spec"]["systemPrompt"],
          "report publishing is opt-in: SYSREPTOR=off binds/mentions nothing; cloud binds publish_report to the worker only (planner never binds it)")
    docs = on  # the superset: every bound tool must exist
    ok = True
    for d in docs:
        if d and d["kind"] == "AgentTemplate":
            for tool in d["spec"]["tools"]:
                m = tool["mcp"]
                srv = m["server"]["name"]
                if srv in served:
                    missing = set(m["tools"]) - served[srv]
                    if missing:
                        print(f"  missing tools in {srv}:", d["metadata"]["name"], missing)
                        ok = False
    # planner must not hold worker tools and vice versa
    tpl = {d["metadata"]["name"]: {t for tl in d["spec"]["tools"] if tl["mcp"]["server"]["name"] == "graphd"
                                   for t in tl["mcp"]["tools"]} for d in docs if d and d["kind"] == "AgentTemplate"}
    ok &= not (tpl["loop-planner"] & tpl["loop-worker"]) and not (tpl["loop-planner"] & tpl["loop-verifier"])
    check("verify_finding" in tpl["loop-verifier"] and "verify_finding" not in tpl["loop-worker"]
          and not tpl["loop-verifier"] & {"add_finding", "add_intent", "judge_goal"},
          "only the verifier can rule on a finding, and it cannot create one")
    check(ok, "tool-binding contract: templates only bind tools graphd serves; planner/worker sets disjoint")
    unleased = [f"{srv}.{t.name}" for srv, mod in (("fetchd", fetchd), ("scand", scand), ("reconsd", reconsd),
                                                  ("searchd", searchd), ("sysreptord", sysreptord))
                for t in asyncio.run(mod.mcp.list_tools()) if "lease" not in t.input_schema.get("required", [])]
    check(not unleased, f"every fetchd/scand/reconsd/searchd/sysreptord tool requires a lease ({unleased or 'ok'})")
    # loop is an external scanner: the worker binds only graphd and lease-gated tool servers (no
    # kagent-tool-server / k8s tools that would read the cluster loop itself runs in)
    servers = servers_of(worker_of(on))
    check(servers <= {"graphd", "fetchd", "scand", "reconsd", "searchd", "sysreptord"},
          f"worker binds only graphd + lease-gated tool servers ({sorted(servers)})")


def api_auth_checks():
    """HTTP Basic auth on the control API: accepts the right creds, refuses the rest, open when unset."""
    import base64

    from loopkit import graphd

    class R:
        def __init__(self, h=""):
            self.headers = {"authorization": h} if h else {}

    def basic(u, pw):
        return "Basic " + base64.b64encode(f"{u}:{pw}".encode()).decode()

    graphd.API_USER, graphd.API_PASSWORD = "svc", "s3cr3t-pw"
    check(graphd._api_auth(R(basic("svc", "s3cr3t-pw"))), "basic auth accepts the correct credentials")
    bad = [R(), R(basic("svc", "wrong")), R(basic("other", "s3cr3t-pw")), R(basic("svc", "")),
           R("Bearer s3cr3t-pw"), R("Basic !!not-base64"), R("Basic " + base64.b64encode(b"svc").decode())]
    check(all(not graphd._api_auth(r) for r in bad),
          "basic auth refuses missing/wrong/malformed credentials")
    graphd.API_PASSWORD = ""
    check(graphd._api_auth(R()), "empty API_PASSWORD leaves the control API open (dev)")
    graphd.API_USER = "loop"


def netguard_checks():
    """External-only targets: every tool server refuses private/internal/metadata addresses."""
    from loopkit import netguard, scand

    def refused(fn, *a):
        try:
            fn(*a)
            return False
        except (PermissionError, ValueError):
            return True

    os.environ.pop("LOOP_ALLOW_PRIVATE", None)
    os.environ.pop("FETCHD_ALLOW_PRIVATE", None)
    bad = ["10.0.0.5", "127.0.0.1", "169.254.169.254", "http://169.254.169.254/latest/meta-data",
           "100.64.1.1", "172.20.0.1:8080", "[::1]:80", "::ffff:127.0.0.1", "fd00::1", "0.0.0.0/0",
           "203.0.113.0/16", "localhost", "http://localhost:8080/x", "10.0.0.1-50", "2130706433",
           "kubernetes.default/24", "graphd", "kubernetes.default.svc.cluster.local", "db.corp.internal",
           "printer.local"]
    leaked = [t for t in bad if not refused(netguard.check_target, t)]
    check(not leaked, f"netguard refuses private/loopback/metadata/CGNAT/ranges ({leaked or 'ok'})")
    good = ["8.8.8.8", "8.8.8.8:443", "1.1.1.0/28", "https://8.8.8.8/dns-query", "[2606:4700:4700::1111]:443",
            "unresolvable-host.invalid"]
    blocked = [t for t in good if refused(netguard.check_target, t)]
    check(not blocked, f"netguard allows public IPs/CIDRs and lenient unresolved names ({blocked or 'ok'})")
    # regression: a bare IP with a port must classify as an IP, not fall through to the hostname
    # path (which requires a letter) and get rejected as "expected a hostname".
    check(netguard.parse("8.8.8.8:443") == ("ip", ipaddress.ip_address("8.8.8.8")),
          "an IP with a port classifies as an IP (not rejected as a bad hostname)")
    check(refused(netguard.check_target, "unresolvable-host.invalid", True),
          "fetchd-style strict resolution refuses a name that doesn't resolve")
    # per-task scope (opt-in): when active, a target must also match the allowlist; outside the
    # block (the default) nothing is restricted beyond the external-only rule above.
    with netguard.scope(["example.com", "*.example.org", "8.8.8.0/24"]):
        in_scope = ["example.com", "https://example.com/path", "sub.example.org", "8.8.8.8", "8.8.8.0/26"]
        out_scope = ["example.net", "notexample.org", "1.1.1.1", "9.9.9.0/24"]
        blocked = [t for t in in_scope if refused(netguard.check_target, t)]
        leaked = [t for t in out_scope if not refused(netguard.check_target, t)]
        check(not blocked and not leaked,
              f"task scope allows listed targets and refuses others (blocked={blocked or 'ok'} leaked={leaked or 'ok'})")
    check(not refused(netguard.check_target, "example.net"),
          "scope restriction lifts outside its block (default is no restriction)")
    # regression: check_targets fans out across threads; the scope contextvar must reach them, or
    # reconsd (httpx/katana/nuclei) would skip the allowlist on its parallel path.
    with netguard.scope(["example.com"]):
        check(refused(netguard.check_targets, ["example.net", "evil.example.org"]),
              "scope is enforced through the parallel check_targets path (reconsd)")
        check(not refused(netguard.check_targets, ["example.com"]),
              "check_targets still allows an in-scope target")
    from loopkit import fetchd
    check(refused(fetchd._guard_host, "http://127.0.0.1:18083/page") and refused(fetchd._guard_host, "file:///etc/passwd"),
          "fetchd refuses loopback and non-http URLs (each redirect hop goes through the same guard)")

    def nmap_refused(args):
        try:
            for t in scand._nmap_targets(args.split()):
                scand._check_target(t)
            return False
        except (PermissionError, ValueError):
            return True
    leaks = [a for a in ("-sV -p 80 10.0.0.1", "-Pn 127.0.0.1", "-iL /etc/hosts", "-iR 100", "-oN /tmp/x 8.8.8.8",
                         "--excludef /x 8.8.8.8", "--proxies http://1.2.3.4:8080 8.8.8.8", "-b ftp 8.8.8.8",
                         "-sI 10.0.0.9 8.8.8.8", "--dns-servers 10.43.0.10 8.8.8.8", "--script /tmp/x.nse 8.8.8.8",
                         "-sV -- 192.168.1.1", "--top-p 10 8.8.8.8") if not nmap_refused(a)]
    check(not leaks, f"run_nmap refuses internal targets, file I/O and off-target options ({leaks or 'ok'})")
    ok = [a for a in ("-sV -p 80,443 8.8.8.8", "-Pn -sS -p- --min-rate 500 8.8.8.8", "-p80 -T4 8.8.8.8",
                      "--data 41 --exclude 8.8.8.9 8.8.8.0/29", "--script=http-title,ssl-cert --top-ports 100 8.8.8.8",
                      "-sC --script-args http.useragent=x 1.1.1.1") if nmap_refused(a)]
    check(not ok, f"run_nmap accepts normal scans of public targets ({ok or 'ok'})")
    check(scand._nmap_targets("-p 80 --top-ports 10 -e eth0 8.8.8.8 1.1.1.1".split()) == ["8.8.8.8", "1.1.1.1"],
          "run_nmap finds the positional targets, not option values")
    # nmap can't use a ':port' target (ports go via -p); reject it with guidance rather than letting
    # nmap fail to resolve "host:port". The idle-scan zombie's probe port is stripped before the
    # check, so '-sI zombie:port' stays valid.
    port_targets = ["8.8.8.8:443", "example.com:8443", "[2606:4700:4700::1111]:443"]
    leaked = [t for t in port_targets if not refused(scand._check_target, t)]
    bare_ok = [t for t in ("8.8.8.8", "example.com", "8.8.8.0/24", "2606:4700:4700::1111", "[2606:4700:4700::1111]")
               if refused(scand._check_target, t)]
    check(not leaked and not bare_ok,
          f"scand rejects ':port' targets and keeps bare host/IP/CIDR (leaked={leaked or 'ok'} bare={bare_ok or 'ok'})")
    check(not refused(lambda: [scand._check_target(t) for t in scand._nmap_targets("-sI 8.8.4.4:80 8.8.8.8".split())]),
          "run_nmap keeps the idle-scan zombie's probe port (stripped before the target check)")


def store_unit_checks():
    """In-process checks of lease expiry and evidence grounding (no servers)."""
    from loopkit.store import Store
    s = Store(DB, evidence_mode="flag")  # flag: exercise the labelling path
    tid = s.create_task("unit")["task_id"]
    s.add_intent(tid, "a", "x")
    s.add_intent(tid, "b", "x")
    a = s.claim_next(tid, ttl_s=0.2)
    s.record_output(a["lease"], "fetch_url", {"status": 200, "body": "Server: nginx/1.18.0\nX-Powered-By: PHP/7.2.1\n"})
    r = s.add_finding(a["lease"], "old php", "medium", "d",
                      ["X-Powered-By: PHP/7.2.1", "nginx/1.18.0 ... PHP/7.2.1", "PHP 7.2", "200"],
                      impact="attacker learns exact versions", poc="curl -sI http://target/")
    check(r["evidence_grounded"] == [True, True, False, False],
          f"grounding: verbatim + '...' fragments pass; paraphrase and too-short quotes fail ({r['evidence_grounded']})")
    check("partial" in str(s.overview(tid)["findings"]) and "[UNGROUNDED] PHP 7.2" in s.report(tid),
          "flag mode keeps the finding but labels ungrounded quotes")
    # re-recording the finding fills fields left empty (remediation) without clobbering set ones.
    s.add_finding(a["lease"], "old php", "medium", "d", ["200"],
                  impact="SHOULD NOT CLOBBER", remediation="suppress version banners")
    time.sleep(0.3)
    try:
        s.add_fact(a["lease"], "too late")
        expired_ok = False
    except PermissionError:
        expired_ok = True
    # report_json / findings: same data as report(), structured; report_json must be terminal-safe
    # (JSON escapes the raw evidence bytes that make the markdown report trip curl's binary guard).
    rj = s.report_json(tid)
    check({"task", "counts", "coverage", "summary", "findings", "facts", "exploration_lineage"} <= rj.keys()
          and any(f["title"] == "old php" and f["evidence"] for f in rj["findings"]),
          "report_json: structured report carrying findings with their evidence quotes")
    # pentest-report shape: impact / poc / remediation render in markdown and JSON; poc is fenced and
    # NOT grounded (it holds commands); re-recording filled remediation but kept the first impact.
    rep = s.report(tid)
    fj = next(f for f in rj["findings"] if f["title"] == "old php")
    check("**Impact**" in rep and "**PoC**" in rep and "curl -sI http://target/" in rep
          and "**Remediation**" in rep and "suppress version banners" in rep
          and fj["impact"] == "attacker learns exact versions" and fj["poc"] == "curl -sI http://target/"
          and fj["remediation"] == "suppress version banners" and "SHOULD NOT CLOBBER" not in rep,
          "findings carry impact/poc/remediation (rendered + JSON); re-recording fills empty fields without clobbering")
    fv = s.findings(tid)
    check(fv["count"] == len(fv["findings"]) and all("evidence" not in f for f in fv["findings"])
          and all({"title", "severity", "status", "grounded_count", "evidence_count", "grounding"} <= f.keys()
                  for f in fv["findings"]),
          "findings(): counted list with grounding but no raw evidence quotes")
    tz = Store(DB, evidence_mode="flag")
    tzid = tz.create_task("binary-evidence", seed=False)["task_id"]
    tz.add_intent(tzid, "bin", "x")
    bl = tz.claim_next(tzid)
    tz.record_output(bl["lease"], "fetch_url", {"body": "esc=A\x1b[31mB bel=\x07end"})
    tz.add_finding(bl["lease"], "bin", "low", "d", ["esc=A\x1b[31mB bel=\x07end"])
    rendered = json.dumps(tz.report_json(tzid), ensure_ascii=False)  # as Starlette's JSONResponse renders it
    check(not any(ord(ch) < 0x20 and ch not in "\t\n\r" for ch in rendered) and "\\u001b" in rendered,
          "report_json escapes raw control bytes in evidence (terminal-safe JSON)")
    check(expired_ok and not s.check_lease(a["lease"])["valid"], "expired lease rejected for writes and tool checks")
    b = s.claim_next(tid)  # reaps the expired intent as a side effect
    check(s.intent_status(a["id"]) == "failed" and b and b["lease_expires"] > time.time() + 400,
          "claim reaps expired intent to failed; default TTL applies to new leases")
    # seeding: a fresh task starts with one claimable recon intent, so work begins without the planner
    seeded = Store(DB)
    ts = seeded.create_task("audit example.com", seed_assets=["host:example.com"])["task_id"]
    first = seeded.claim_next(ts)
    check(first is not None and "survey" in first["title"].lower() and seeded.state(ts)["pending"] == 0,
          f"seed: a new task has one survey intent ready to claim ({first and first['title']!r})")
    check(seeded.create_task("no seed", seed=False)["task_id"] and
          seeded.claim_next(seeded.create_task("no seed", seed=False)["task_id"]) is None,
          "seed=False leaves the graph empty (no auto intent)")
    strict = Store(DB, evidence_mode="strict")
    t2 = strict.create_task("unit")["task_id"]
    strict.add_intent(t2, "a", "x")
    c = strict.claim_next(t2)
    try:
        strict.add_finding(c["lease"], "x", "low", "d", ["never seen in any output"])
        rejected = False
    except ValueError:
        rejected = True
    check(rejected, "strict mode rejects a finding with ungrounded evidence")
    # per-task scope: stored on the task, validated at creation, and handed to tool servers with the
    # lease check so the gate can enforce it; the default (no targets) is an empty allowlist.
    sc = Store(DB)
    scoped = sc.create_task("scoped", seed_assets=["host:example.com"], targets=["example.com", "*.example.org"])["task_id"]
    sl = sc.claim_next(scoped)
    check(sc.check_lease(sl["lease"])["targets"] == ["example.com", "*.example.org"],
          "task scope is stored and travels with the lease check")
    plain = sc.create_task("unscoped")["task_id"]
    check(sc.check_lease(sc.claim_next(plain)["lease"])["targets"] == [],
          "a task with no scope reports an empty allowlist (no restriction)")
    try:
        sc.create_task("bad scope", targets=["not a valid target!!"])
        bad_rejected = False
    except ValueError:
        bad_rejected = True
    check(bad_rejected, "an invalid scope entry is rejected when the task is created")


def verification_checks():
    """Every finding above info is re-tested by a verifier intent before the task can close."""
    from loopkit.store import Store

    def raises(exc, fn, *a, **k):
        try:
            fn(*a, **k)
            return ""
        except exc as e:
            return str(e) or "raised"

    def worker(st, goal):
        tid = st.create_task(goal, seed=False)["task_id"]
        st.add_intent(tid, "w", "x")
        w = st.claim_next(tid)["lease"]
        st.record_output(w, "fetch_url", {"body": "Wrong email or password | Invalid email format"})
        return tid, w
    ev = ["Wrong email or password"]
    s = Store(DB, verify_max_tool_calls=2)
    tid, w = worker(s, "verify")
    s.add_finding(w, "banner", "info", "d", ev, ["host:a"])
    check(s.state(tid)["pending"] == 0 and s.findings(tid)["by_status"] == {"not_required": 1},
          "info findings are not verified")
    fid = s.add_finding(w, "enum", "medium", "d", ev, ["host:a"])["finding_id"]
    s.add_finding(w, "enum", "medium", "d", ev)
    check(s.state(tid)["pending"] == 1, "a finding above info queues exactly one verification (merges add none)")
    check("only a verifier" in raises(PermissionError, s.verify_finding, w, "refuted", "r"),
          "a worker lease cannot rule on a finding")
    s.complete_intent(w, "done", "ok")
    before = s.coverage(tid)
    check("being verified" in raises(ValueError, s.judge, tid, "proven", "x")
          and "being verified" in raises(ValueError, s.judge, tid, "exhausted", "x"),
          "judge_goal cannot close the task while a verification is outstanding")
    v = s.claim_next(tid)
    gi = s.get_intent(v["lease"])
    check(v["role"] == "verifier" and gi["finding"]["id"] == fid and gi["assets"],
          "the verifier intent carries its role, the finding and the finding's assets")
    check(raises(PermissionError, s.add_finding, v["lease"], "new", "low", "d", ev) != "",
          "a verifier cannot add findings")
    check("YOU made" in raises(ValueError, s.verify_finding, v["lease"], "confirmed", "r", ev)
          and "YOU made" in raises(ValueError, s.verify_finding, v["lease"], "confirmed", "r"),
          "'confirmed' rejects the original quotes and missing evidence")
    check("no verdict" in raises(ValueError, s.complete_intent, v["lease"], "done", "x"),
          "a verifier cannot finish 'done' without a verdict")
    for _ in range(2):
        s.record_output(v["lease"], "fetch_url", {"body": "fresh: Wrong email or password"})
    chk = s.check_lease(v["lease"])
    check(not chk["valid"] and "verify_finding" in chk["reason"], "verifier intents have their own tool-call budget")
    s.verify_finding(v["lease"], "confirmed", "reproduced", ev)
    check("already" in raises(ValueError, s.verify_finding, v["lease"], "refuted", "r"), "a verdict is final")
    s.complete_intent(v["lease"], "done", "ok")
    check(s.coverage(tid) == before, "verification does not count as testing an asset in the coverage ledger")
    check(s.state(tid)["pending"] == 0 and s.judge(tid, "proven", "x")["task_status"] == "done",
          "the task closes once every verdict is in")

    # info re-recorded with a real severity must not stay unverified
    tid, w = worker(s, "upgrade")
    s.add_finding(w, "x", "info", "d", ev)
    s.add_finding(w, "x", "high", "d", ev)
    check(s.findings(tid)["findings"][0]["severity"] == "high" and s.state(tid)["pending"] == 1,
          "an info finding re-recorded with a higher severity is upgraded and verified")

    # crash, then lease expiry: retried once, then inconclusive
    s.complete_intent(w, "done", "ok")
    s.finish_intent(s.claim_next(tid)["id"], "failed", "crashed")
    check(s.state(tid)["pending"] == 1, "a verifier that dies without a verdict is retried")
    s.claim_next(tid, ttl_s=0.05)
    time.sleep(0.1)
    check(s.claim_next(tid) is None and s.findings(tid)["by_status"] == {"inconclusive": 1}
          and "## Needs manual review" in s.report(tid),
          "after the last attempt the finding is inconclusive and listed for manual review")

    # a refuted finding is dropped from the deliverable (report + report_json), and a worker
    # re-recording one is told why
    tid, w = worker(s, "refute")
    s.add_finding(w, "enum", "medium", "d", ev)
    v = s.claim_next(tid)["lease"]
    s.verify_finding(v, "refuted", "input format differs")
    rep = s.report(tid)
    check("## Findings\n_none_" in rep and "Refuted" not in rep
          and "input format differs" not in rep  # the verification reason is only in the dropped section
          and not s.report_json(tid)["findings"],
          "a refuted finding is left out of the report and report_json")
    check("input format differs" in s.add_finding(w, "enum", "medium", "d", ev)["verification"]
          and s.findings(tid)["by_status"] == {"refuted": 1},
          "the refuted finding still exists (live /findings shows it); re-recording returns the reason")

    # a finding recorded while draining (task already closed) is still accepted and verified
    s.set_status(tid, "done")
    s.add_finding(w, "late", "low", "d", ev)
    check(s.claim_next(tid)["role"] == "verifier", "a finding recorded during drain is verified too")

    # budget wrap-up: queued verifications are dropped and no longer block closing
    tid, w = worker(s, "budget")
    s.add_finding(w, "a", "low", "d", ev)
    s.wrapup(tid)
    s.add_finding(w, "b", "low", "d", ev)
    check(s.state(tid)["pending"] == 0 and s.findings(tid)["by_status"] == {"unverified": 2}
          and s.judge(tid, "proven", "x")["task_status"] == "done" and "## Needs manual review" in s.report(tid),
          "budget wrap-up skips verification; unverified findings need manual review")

    off = Store(DB, verify_findings=False)
    tid, w = worker(off, "off")
    off.add_finding(w, "a", "low", "d", ev)
    check(off.state(tid)["pending"] == 0 and "## Needs manual review" not in off.report(tid),
          "VERIFY_FINDINGS=off keeps the old behaviour")


def reconsd_ffuf_checks():
    """ffuf_fuzz argument validation, offline (ffuf is never executed). Covers the security-relevant
    logic: the wordlist is a NAME resolved against a fixed allowlist (never an arbitrary file path),
    the target host is netguard-checked with the FUZZ keyword stripped first (external-only), shell
    metacharacters are rejected, and a valid call builds a well-formed argv with FUZZ appended."""
    import tempfile

    from loopkit import reconsd

    def refused(fn, *a, **k):
        try:
            fn(*a, **k)
            return False
        except (PermissionError, ValueError):
            return True

    os.environ.pop("LOOP_ALLOW_PRIVATE", None)
    raw = reconsd.ffuf_fuzz.__wrapped__           # undecorated body: no lease gate, no graphd call
    captured, orig_run = {}, reconsd._run
    reconsd._run = lambda argv, timeout, **kw: captured.update(argv=argv) or {"command": " ".join(argv)}
    wl = None
    try:
        # path-safety: a wordlist outside the fixed allowlist (including any path) is refused.
        check(refused(raw, "lease", "https://8.8.8.8/FUZZ", wordlist="/etc/passwd")
              and refused(raw, "lease", "https://8.8.8.8/FUZZ", wordlist="../common")
              and refused(raw, "lease", "https://8.8.8.8/FUZZ", wordlist="nope"),
              "ffuf_fuzz refuses any wordlist not in the fixed allowlist (no arbitrary file paths)")
        # external-only: internal/metadata hosts are refused even with FUZZ in the URL (the keyword
        # is stripped before the netguard check so the real host is what's authorized).
        check(refused(raw, "lease", "http://169.254.169.254/FUZZ", wordlist="common")
              and refused(raw, "lease", "http://127.0.0.1/FUZZ", wordlist="common"),
              "ffuf_fuzz refuses internal/metadata hosts (FUZZ stripped before the netguard check)")
        # shell metacharacters in the URL are rejected before anything runs.
        check(refused(raw, "lease", "https://8.8.8.8/FUZZ;id", wordlist="common"),
              "ffuf_fuzz rejects shell metacharacters in the url")
        # happy path: a valid external URL + an allow-listed wordlist builds a well-formed argv.
        f = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
        f.write("admin\nlogin\n"); f.close(); wl = f.name
        reconsd._WORDLISTS["_test"] = wl
        raw("lease", "https://8.8.8.8", wordlist="_test")          # no FUZZ given -> /FUZZ appended
        argv = captured.get("argv", [])
        check(argv[:1] == ["ffuf"] and "https://8.8.8.8/FUZZ" in argv and wl in argv and "-ac" in argv,
              f"ffuf_fuzz builds a well-formed ffuf argv with FUZZ appended ({argv})")
    finally:
        reconsd._run = orig_run
        reconsd._WORDLISTS.pop("_test", None)
        if wl:
            try:
                os.unlink(wl)
            except OSError:
                pass


def searchd_checks():
    """searchd against a mocked Tavily: request shape, result clipping, error mapping, input guards;
    and graphd's rule that web_search output is recorded but never grounds a finding."""
    import httpx as _httpx

    from loopkit import searchd
    seen: list = []

    def tavily(req: _httpx.Request) -> _httpx.Response:
        body = json.loads(req.content)
        seen.append((req.headers.get("authorization"), body))
        code = {"err401": 401, "err432": 432, "err429": 429}.get(body["query"], 200)
        if code != 200:
            return _httpx.Response(code, json={"detail": {"error": "nope"}})
        return _httpx.Response(200, json={
            "query": body["query"], "answer": "nginx 1.18.0 is affected by CVE-2021-23017.",
            "results": [{"title": f"r{i}", "url": f"https://example.org/{i}", "content": "x" * 5000,
                         "score": 0.9, "raw_content": "SHOULD NOT LEAK"} for i in range(15)],
            "images": [], "response_time": 0.1})
    searchd._transport = _httpx.MockTransport(tavily)
    old_key = os.environ.get("TAVILY_API_KEY")
    os.environ["TAVILY_API_KEY"] = "tvly-test"
    try:
        r = searchd.search("lease-abc", "  nginx 1.18.0   CVE ", max_results=50, include_answer=True,
                           include_domains=["NVD.nist.gov"])
        auth, body = seen[-1]
        check(auth == "Bearer tvly-test" and body["query"] == "nginx 1.18.0 CVE" and body["max_results"] == 10
              and body["include_domains"] == ["nvd.nist.gov"] and body["include_raw_content"] is False,
              "searchd: Bearer auth, normalized query, max_results capped at 10, no raw page content requested")
        check(r["count"] == 10 and all(len(x["content"]) <= searchd.MAX_CHARS + 6 for x in r["results"])
              and "SHOULD NOT LEAK" not in json.dumps(r) and "CVE-2021-23017" in r["answer"]
              and "NOT evidence" in r["note"],
              "searchd: results clipped (count, snippet size), answer on request, marked as non-evidence")
        errs = {}
        for q in ("err401", "err432", "err429"):
            try:
                searchd.search("l", q)
            except ValueError as e:
                errs[q] = str(e)
        check("key missing or invalid" in errs.get("err401", "") and "credit limit" in errs.get("err432", "")
              and "rate limit" in errs.get("err429", "") and all("continue without" in v for v in errs.values()),
              "searchd: Tavily 401/432/429 become clear 'continue without web search' errors")
        bad = []
        for args in ((("lease-abc", "nginx lease-abc"),), (("l", ""),), (("l", "x" * 500),),
                     (("l", "q"), {"search_depth": "deep"}), (("l", "q"), {"time_range": "decade"}),
                     (("l", "q"), {"include_domains": [f"d{i}.com" for i in range(30)]})):
            a, kw = args[0], (args[1] if len(args) > 1 else {})
            try:
                searchd.search(*a, **kw)
                bad.append((a, kw))
            except ValueError:
                pass
        os.environ["TAVILY_API_KEY"] = ""
        try:
            searchd.search("l", "nginx")
            bad.append("no key")
        except ValueError as e:
            if "not configured" not in str(e):
                bad.append("no key msg")
        check(not bad, f"searchd refuses the lease in a query, empty/long queries, bad options and a missing key ({bad or 'ok'})")
    finally:
        searchd._transport = None
        if old_key is None:
            os.environ.pop("TAVILY_API_KEY", None)
        else:
            os.environ["TAVILY_API_KEY"] = old_key
    # graphd: a quote found only in web_search output is NOT evidence; the same quote from a target
    # tool is. The search still counts toward the per-intent tool budget.
    from loopkit.store import Store
    st = Store(DB, evidence_mode="strict", max_tool_calls_per_intent=2)
    try:
        tid = st.create_task("websearch-evidence", seed=False)["task_id"]
        st.add_intent(tid, "research", "x")
        lease = st.claim_next(tid)["lease"]
        st.record_output(lease, "web_search", {"results": [{"content": "nginx 1.18.0 is vulnerable to CVE-2021-23017"}]})
        try:
            st.add_finding(lease, "vulnerable nginx", "high", "d", ["vulnerable to CVE-2021-23017"])
            rejected = False
        except ValueError as e:
            rejected = "web_search" in str(e)
        st.record_output(lease, "fetch_url", {"body": "banner says vulnerable to CVE-2021-23017 indeed"})
        ok = st.add_finding(lease, "vulnerable nginx", "high", "d", ["vulnerable to CVE-2021-23017"])
        check(rejected and ok["evidence_grounded"] == [True],
              "web_search output never grounds a finding; the same quote from target output does")
        check(not st.check_lease(lease)["valid"], "web_search calls count toward the per-intent tool budget")
    finally:
        st.close()


def sysreptord_checks():
    """sysreptord against a mocked SysReptor: Bearer auth, note endpoint (project vs personal), the
    exact create body, title default/normalization, text cap, error mapping and config guards; plus
    graphd's report_for_lease (a worker can publish only its OWN task's report, and never on a dead
    lease). No ffuf/network: the SysReptor call is a MockTransport and the report comes from a Store."""
    import httpx as _httpx

    from loopkit import sysreptord
    seen: list = []

    def sysrep(req: _httpx.Request) -> _httpx.Response:
        body = json.loads(req.content)
        seen.append((req.url.path, req.headers.get("authorization"), body))
        if "/pentestprojects/err403/" in req.url.path:
            return _httpx.Response(403, json={"detail": "forbidden"})
        if "/pentestprojects/err404/" in req.url.path:
            return _httpx.Response(404, json={"detail": "not found"})
        return _httpx.Response(201, json={"id": "note-123", "title": body["title"]})

    sysreptord._transport = _httpx.MockTransport(sysrep)
    env = {k: os.environ.get(k) for k in ("SYSREPTOR_URL", "SYSREPTOR_API_TOKEN", "SYSREPTOR_PROJECT_ID")}
    os.environ.update(SYSREPTOR_URL="https://sysreptor.example.com", SYSREPTOR_API_TOKEN="sysrep-tok")
    os.environ.pop("SYSREPTOR_PROJECT_ID", None)
    try:
        r = sysreptord.publish("l", "# Report\n\nbody", "pentest juice shop", "task-1", project_id="proj-abc")
        path, auth, body = seen[-1]
        check(path.endswith("/api/v1/pentestprojects/proj-abc/notes/") and auth == "Bearer sysrep-tok"
              and body == {"order": None, "parent": None, "checked": None,
                           "title": "loop: pentest juice shop", "text": "# Report\n\nbody"}
              and r["published"] and r["note_id"] == "note-123" and "project proj-abc" in r["target"],
              "sysreptord: project-note endpoint, Bearer auth, exact create body, default title from goal")
        r = sysreptord.publish("l", "x", "g", "task-2", title="  my   title ", personal=True)
        path, _, body = seen[-1]
        check(path.endswith("/api/v1/pentestusers/self/notes/") and body["title"] == "my title"
              and r["target"] == "personal notes",
              "sysreptord: personal-note endpoint and normalized custom title")
        os.environ["SYSREPTOR_PROJECT_ID"] = "env-proj"
        sysreptord.publish("l", "x", "g", "t")
        check(seen[-1][0].endswith("/pentestprojects/env-proj/notes/"),
              "sysreptord: SYSREPTOR_PROJECT_ID is the default note target")
        os.environ.pop("SYSREPTOR_PROJECT_ID", None)
        sysreptord.publish("l", "A" * (sysreptord.MAX_CHARS + 1000), "g", "t", personal=True)
        txt = seen[-1][2]["text"]
        check(len(txt) <= sysreptord.MAX_CHARS + 60 and "truncated" in txt,
              "sysreptord: an oversized report is truncated before publishing")
        errs = {}
        for pid in ("err403", "err404"):
            try:
                sysreptord.publish("l", "x", "g", "t", project_id=pid)
            except ValueError as e:
                errs[pid] = str(e)
        check("lacks permission" in errs.get("err403", "") and "project was not found" in errs.get("err404", ""),
              "sysreptord: SysReptor 403/404 become clear messages")
        bad = []
        try:
            sysreptord.publish("l", "x", "g", "t", project_id="../evil"); bad.append("pid")
        except ValueError:
            pass
        try:
            sysreptord.publish("l", "   ", "g", "t", personal=True); bad.append("empty")
        except ValueError:
            pass
        os.environ["SYSREPTOR_API_TOKEN"] = ""
        try:
            sysreptord.publish("l", "x", "g", "t", personal=True); bad.append("unconfigured")
        except ValueError as e:
            if "not configured" not in str(e):
                bad.append("unconfigured-msg")
        check(not bad, f"sysreptord refuses a path-unsafe project_id, an empty report, and an unconfigured deploy ({bad or 'ok'})")
    finally:
        sysreptord._transport = None
        for k, v in env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    # graphd side: report_for_lease resolves a LIVE lease to ITS task's report, and refuses a forged one.
    from loopkit.store import Store
    st = Store(DB, evidence_mode="strict")
    try:
        tid = st.create_task("publish me", seed=False)["task_id"]
        st.add_intent(tid, "do the thing", "x")
        lease = st.claim_next(tid)["lease"]
        rep = st.report_for_lease(lease)
        forged = False
        try:
            st.report_for_lease("forged-lease")
            forged = True
        except PermissionError:
            pass
        check(rep["task_id"] == tid and rep["goal"] == "publish me" and "# Report: publish me" in rep["report"]
              and not forged,
              "graphd: report_for_lease returns the lease's own task report and refuses a forged lease")
    finally:
        st.close()


def concurrency_checks():
    """Two Store instances on one database = two graphd replicas. Racing writers must not hand out
    the same intent twice, create a duplicate intent, or duplicate a finding."""
    import tempfile
    import threading
    from loopkit.store import Store
    tmp = None
    if DB == ":memory:":  # an in-memory SQLite db is private to its connection: share a file instead
        tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        url = tmp.name
    else:
        url = DB
    a, b = Store(url, evidence_mode="flag"), Store(url, evidence_mode="flag")
    try:
        tid = a.create_task("race", seed=False)["task_id"]
        for i in range(20):
            a.add_intent(tid, f"intent {i}", "x")
        claimed, errors = [], []

        def claim(st):
            try:
                while (c := st.claim_next(tid)) is not None:
                    claimed.append(c["id"])
            except Exception as e:  # noqa: BLE001 - surfaced below
                errors.append(repr(e))
        ts = [threading.Thread(target=claim, args=(st,)) for st in (a, b, a, b)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        check(not errors and len(claimed) == 20 and len(set(claimed)) == 20,
              f"racing claimers on two stores: every intent claimed exactly once ({len(claimed)}, {errors[:1]})")
        created, errors = [], []

        def dup(st):
            try:
                created.append(st.add_intent(tid, "Same Title", "x")["created"])
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))
        ts = [threading.Thread(target=dup, args=(st,)) for st in (a, b) * 4]
        [t.start() for t in ts]
        [t.join() for t in ts]
        check(not errors and created.count(True) == 1,
              f"racing duplicate add_intent on two stores creates exactly one intent ({created}, {errors[:1]})")
        lease = a.claim_next(tid)["lease"]
        a.record_output(lease, "fetch_url", {"body": "Server: nginx/1.18.0 exposed"})
        merged, errors = [], []

        def finding(st):
            try:
                merged.append(st.add_finding(lease, "old nginx", "low", "d", ["Server: nginx/1.18.0"])["merged_into_existing"])
            except Exception as e:  # noqa: BLE001
                errors.append(repr(e))
        ts = [threading.Thread(target=finding, args=(st,)) for st in (a, b) * 3]
        [t.start() for t in ts]
        [t.join() for t in ts]
        check(not errors and merged.count(False) == 1 and a.findings(tid)["count"] == 1,
              f"racing duplicate add_finding on two stores keeps one finding ({merged}, {errors[:1]})")
    finally:
        a.close()
        b.close()
        if tmp:
            os.unlink(tmp.name)


def run_task(goal, timeout=90, **engine_env):
    # seed=False: these scripted-planner cases drive intent creation themselves (seeding is covered
    # separately in store_unit_checks and seed_flow_check).
    t = httpx.post(f"{GRAPHD}/api/tasks",
                   json={"goal": goal, "seed_assets": ["pod:demo/seed"], "seed": False}).json()["task_id"]
    env = {"GRAPHD_URL": GRAPHD, "KAGENT_URL": f"http://127.0.0.1:{K_PORT}", "DEBOUNCE_S": "0.3",
           "POLL_S": "0.2", "WORKERS": "2", **{k: str(v) for k, v in engine_env.items()}}
    eng = spawn(["-m", "loopkit.engine"], env, "engine")
    try:
        end = time.time() + timeout
        while time.time() < end:
            st = httpx.get(f"{GRAPHD}/api/tasks/{t}/state", timeout=10).json()
            if st["status"] != "running":
                return t, st
            time.sleep(0.3)
        return t, httpx.get(f"{GRAPHD}/api/tasks/{t}/state", timeout=10).json()
    finally:
        # stop this run's engine so engines don't pile up and race graphd across cases
        eng.terminate()
        try:
            eng.wait(timeout=5)
        except Exception:
            eng.kill()
        if eng in procs:
            procs.remove(eng)


def main():
    contract_check()
    api_auth_checks()
    netguard_checks()
    reset_db()
    store_unit_checks()
    reset_db()
    verification_checks()
    reset_db()
    reconsd_ffuf_checks()
    searchd_checks()
    reset_db()
    sysreptord_checks()
    reset_db()
    concurrency_checks()
    reset_db()
    try:
        spawn(["-m", "loopkit.graphd"], {"PORT": str(G_PORT), "DATABASE_URL": DB, "EVIDENCE_MODE": "strict",
                                         "TOOL_TOKEN": TOOL_TOKEN}, "graphd")
        wait_http(f"{GRAPHD}/healthz")
        spawn(["-m", "loopkit.fetchd"], {"PORT": str(F_PORT), "GRAPHD_URL": GRAPHD, "TOOL_TOKEN": TOOL_TOKEN,
                                         "LOOP_ALLOW_PRIVATE": "1"}, "fetchd")
        wait_http(f"http://127.0.0.1:{F_PORT}/healthz")
        spawn([str(ROOT / "tests/fake_kagent.py"), str(K_PORT)],
              {"GRAPHD_URL": GRAPHD, "FETCHD_URL": f"http://127.0.0.1:{F_PORT}"}, "fake")
        time.sleep(1.0)

        # --- 0 fetchd is curl-grade: full headers, controllable + re-guarded redirects
        def mcp(base, tool, args):
            r = httpx.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": tool, "arguments": args}},
                           headers={"Accept": "application/json, text/event-stream"}, timeout=20).json()["result"]
            if r.get("isError"):
                return {"_error": r["content"][0]["text"]}
            sc = r.get("structuredContent")
            return sc if sc is not None else json.loads(r["content"][0]["text"])
        tcap = httpx.post(f"{GRAPHD}/api/tasks", json={"goal": "cap", "seed": False}).json()["task_id"]
        mcp(GRAPHD, "add_intent", {"task_id": tcap, "title": "cap", "instructions": "x"})
        lease = httpx.post(f"{GRAPHD}/api/tasks/{tcap}/claim").json()["intent"]["lease"]
        FAKE = f"http://127.0.0.1:{K_PORT}"
        nof = mcp(f"http://127.0.0.1:{F_PORT}", "http_request",
                  {"lease": lease, "method": "GET", "url": f"{FAKE}/redir", "follow_redirects": False})
        check(nof["status"] == 302 and nof["redirects"] == [] and nof["headers"].get("location") == "/page",
              f"http_request shows a 302 + Location instead of chasing it ({nof.get('status')})")
        yesf = mcp(f"http://127.0.0.1:{F_PORT}", "http_request",
                   {"lease": lease, "method": "GET", "url": f"{FAKE}/redir", "follow_redirects": True})
        check(yesf["status"] == 200 and len(yesf["redirects"]) == 1 and yesf["redirects"][0]["status"] == 302
              and yesf["headers"].get("x-powered-by") == "fake/1.0",
              f"follow_redirects chases the hop (re-guarded) and returns ALL headers ({yesf.get('status')}, hops={len(yesf.get('redirects', []))})")
        httpx.post(f"{GRAPHD}/api/tasks/{tcap}/status", json={"status": "done", "summary": "cap done"})

        # --- 1 happy path
        t, st = run_task("find what is wrong")
        check(st["status"] == "done" and st["verdict"] == "proven", f"happy path ends done/proven ({st})")
        check(st["done"] >= 2 and st["failed"] == 1, f"2 intents done, crash intent failed ({st['done']}/{st['failed']})")
        check(st["tokens_used"] > 0, f"usage recorded ({st['tokens_used']} tokens)")
        rep = httpx.get(f"{GRAPHD}/api/tasks/{t}/report").text
        check("[MEDIUM] No limits" in rep and "resources: {}" in rep, "report has finding with verbatim evidence")
        check("**PoC**" in rep and "kubectl -n demo get pod web-1" in rep and "**Remediation**" in rep
              and "**Impact**" in rep, "report renders the finding's impact / PoC / remediation sections")
        check("evidence grounded" in rep and "1/1 grounded" in rep,
              "finding evidence grounded in fetchd output recorded under the lease (strict mode)")
        check(re.search(r"coverage: \d+/\d+", rep) is not None, "report has coverage ledger")
        g = httpx.get(f"{GRAPHD}/api/tasks/{t}/graph").json()
        check({"goal", "intent", "fact", "finding"} <= {n["type"] for n in g["nodes"]}, "graph has goal/intent/fact/finding nodes")
        check(any(e["rel"] == "spawns" for e in g["edges"]) and any(e["rel"] == "proves" for e in g["edges"]), "graph has spawns/proves edges")

        # --- 1c live read endpoints: structured /findings and /report?format=json (same data, terminal-safe)
        fj = httpx.get(f"{GRAPHD}/api/tasks/{t}/findings").json()
        order = {s: i for i, s in enumerate(("critical", "high", "medium", "low", "info"))}
        sevs = [f["severity"] for f in fj["findings"]]
        check(fj["count"] >= 1 and fj["count"] == len(fj["findings"]) and sum(fj["by_severity"].values()) == fj["count"]
              and sevs == sorted(sevs, key=lambda s: order.get(s, 99))
              and all("evidence" not in f for f in fj["findings"]),
              f"/findings: counted, severity-ordered, no raw evidence bytes ({fj['count']})")
        check(httpx.get(f"{GRAPHD}/api/tasks/nope_task/findings").status_code == 404,
              "/findings 404s on an unknown task")
        rj = httpx.get(f"{GRAPHD}/api/tasks/{t}/report?format=json").json()
        fnd = next((f for f in rj["findings"] if "No limits" in f["title"]), None)
        check({"task", "counts", "coverage", "summary", "findings", "facts", "exploration_lineage"} <= rj.keys()
              and fnd is not None and fnd["severity"] == "medium"
              and any("resources: {}" in e["quote"] for e in fnd["evidence"])
              and "runaway pod" in fnd["impact"] and "kubectl -n demo" in fnd["poc"]
              and "resources.requests" in fnd["remediation"],
              "/report?format=json: full structure, findings WITH verbatim evidence + impact/poc/remediation")
        raw = httpx.get(f"{GRAPHD}/api/tasks/{t}/report?format=json").content
        check(not any(b < 0x20 and b not in (9, 10, 13) for b in raw),
              "/report?format=json is terminal-safe (no raw control bytes in the response)")
        check(httpx.get(f"{GRAPHD}/api/tasks/{t}/report").text.startswith("# Report"),
              "default /report (no format) still returns markdown")

        check(fnd["status"] == "confirmed" and fnd["verification"]["grounded"] == [True],
              "the finding was confirmed by the verifier agent before the planner could close the task")

        # --- 1d false positive: email vs random word reported as username enumeration -> refuted
        te, ste = run_task("ENUM check the login")
        fe = httpx.get(f"{GRAPHD}/api/tasks/{te}/findings").json()
        check(ste["status"] == "done" and fe["by_status"] == {"refuted": 1}
              and "## Findings\n_none_" in httpx.get(f"{GRAPHD}/api/tasks/{te}/report").text,
              f"email-vs-word 'username enumeration' is refuted and not reported as a finding ({fe['by_status']})")

        # --- 1b planner whiffs its first 2 wakes, then dispatches: retries must keep the task alive
        t1b, st1b = run_task("LATE_DISPATCH find it", PLANNER_RETRIES=2)
        check(st1b["status"] == "done" and st1b["verdict"] == "proven",
              f"empty early planner turns don't kill the task; it recovers ({st1b['status']}/{st1b['verdict']})")

        # --- 2 planner never judges -> stalled
        t2, st2 = run_task("NEVER_JUDGE please")
        check(st2["status"] == "stalled", f"quiescent without verdict -> stalled ({st2['status']})")

        # --- 3 budget
        t3, st3 = run_task("BURN tokens", TASK_BUDGET_TOKENS=100000, RESERVE_TOKENS=10000)
        check(st3["status"] == "timeout", f"budget exceeded -> timeout ({st3['status']})")

        # --- 3b remote cancellation: a worker that overruns its deadline has its A2A turn cancelled
        # remotely (not just locally abandoned), so an overrunning actor stops instead of billing on.
        before = httpx.get(f"{FAKE}/cancels").json()["count"]
        tov, stov = run_task("OVERRUN hang", timeout=40, INTENT_TIMEOUT_S=1, INTENT_GRACE_S=1, PLANNER_RETRIES=0)
        after = httpx.get(f"{FAKE}/cancels").json()["count"]
        check(after > before and stov["failed"] >= 1,
              f"overrunning worker's A2A turn is cancelled remotely and its intent fails ({after - before} cancel(s), {stov['failed']} failed)")

        # --- 4 forged lease
        r = httpx.post(f"{GRAPHD}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "add_fact", "arguments": {"lease": "forged", "text": "x"}}},
            headers={"Accept": "application/json, text/event-stream"}).json()
        check(r["result"].get("isError") is True, "forged lease rejected")

        # --- 5 tool-server API needs the shared token (a worker can't forge tool output)
        r = httpx.post(f"{GRAPHD}/api/leases/outputs", json={"lease": "x", "tool": "t", "result": "forged"})
        check(r.status_code == 401, f"recording tool output without the tool token -> 401 ({r.status_code})")
        print("\nALL PASS")
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                out = p.communicate(timeout=5)[0]
                if "Traceback" in (out or "") or "FAKE AGENT ERROR" in (out or ""):
                    print(f"--- {p.name} log ---\n{out[-2500:]}")
            except Exception:
                p.kill()


if __name__ == "__main__":
    main()
