"""Dual-graph store: the single source of truth for the loop.

Two graphs, linked by anchors (same idea as ARTEX, domain-agnostic):

  * ASSET graph       what exists   (kind:key entities, deduplicated by the program)
  * EXPLORATION graph what was tried (goal / intent / fact / finding nodes + edges)
  * ANCHORS           which assets an intent targeted or observed

Agents are stateless. Everything they know comes from here and everything
they learn goes back here through MCP tools (see graphd.py).

Design rules enforced in this file, not in prompts:
  - Workers write only through a *lease*: a secret minted when the engine claims
    an intent. A lease is valid only while its intent is `running`.
  - `graph_version` is bumped only by worker/engine-originated changes. Planner
    writes (add_intent, set_todolist, judge_goal) never bump it, so the planner
    cannot wake itself in a loop.
  - Duplicate intents are rejected by the program (normalized title).
  - Leases expire (`lease_expires`, set at claim time). An expired lease is rejected
    and its intent is reaped to `failed` on the next claim, so a worker that outlives
    its timeout can neither write here nor (via toolgate) keep running tools.
  - Evidence grounding: tool servers record every output under the caller's lease
    (`tool_outputs`). A finding's evidence quote is *grounded* only if it occurs
    verbatim in a recorded output of the same task. EVIDENCE_MODE=strict rejects
    ungrounded quotes (the default); flag accepts them but labels them. Output of research tools
    (NON_EVIDENCE_TOOLS: web_search) is recorded too, but never grounds a quote.
  - Independent verification: grounding proves a quote is real, not that the conclusion follows.
    So every new finding above `info` queues a verifier intent (body role=verifier), run by a
    separate agent that tries to refute it. Only that intent's lease can set the verdict,
    'confirmed' needs quotes from the verifier's OWN tool output, and the planner cannot close the
    task while a verification is outstanding.

Two backends, one set of SQL (written in the common subset, see _pg_sql for the two rewrites):
  * SQLite   (a file path or ':memory:')     one process, one writer: a process-wide RLock plus
                                             BEGIN IMMEDIATE serializes every write.
  * Postgres (a postgres:// / postgresql:// URL)  any number of graphd replicas. Writes that
                                             check-then-insert (duplicate intents, finding merge, claim)
                                             are serialized per task by a transaction-scoped advisory
                                             lock (tx(tid) / _lease(..., lock=True)), and asset upserts
                                             per scope, so replicas can't race each other.
"""
from __future__ import annotations

import functools
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from . import netguard

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, goal TEXT NOT NULL, brief TEXT DEFAULT '', scope TEXT DEFAULT 'default',
  targets TEXT NOT NULL DEFAULT '[]',          -- authorized-target allowlist (JSON); [] = no restriction
  status TEXT NOT NULL DEFAULT 'running',      -- running|done|exhausted|stalled|timeout|failed
  verdict TEXT DEFAULT '', summary TEXT DEFAULT '', todolist TEXT DEFAULT '',
  graph_version INTEGER NOT NULL DEFAULT 0, tokens_used INTEGER NOT NULL DEFAULT 0,
  created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS assets(
  id TEXT PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
  parent_id TEXT, attrs TEXT DEFAULT '{}', created REAL, UNIQUE(scope, kind, key));
CREATE TABLE IF NOT EXISTS task_assets(
  task_id TEXT, asset_id TEXT, PRIMARY KEY(task_id, asset_id));
CREATE TABLE IF NOT EXISTS nodes(
  id TEXT PRIMARY KEY, task_id TEXT NOT NULL, type TEXT NOT NULL,   -- goal|intent|fact|finding
  title TEXT NOT NULL, body TEXT DEFAULT '{}', status TEXT DEFAULT '', lease TEXT,
  severity TEXT DEFAULT '', created REAL, updated REAL, lease_expires REAL);
CREATE INDEX IF NOT EXISTS nodes_task ON nodes(task_id, type, status);
CREATE TABLE IF NOT EXISTS edges(
  src TEXT, dst TEXT, rel TEXT, PRIMARY KEY(src, dst, rel));      -- spawns|yields|proves|derived_from
CREATE TABLE IF NOT EXISTS anchors(
  node_id TEXT, asset_id TEXT, role TEXT, PRIMARY KEY(node_id, asset_id, role)); -- target|observed
CREATE TABLE IF NOT EXISTS usage(
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, role TEXT, tokens INTEGER, ts REAL);
CREATE TABLE IF NOT EXISTS tool_outputs(                          -- whitespace-normalized haystacks
  id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, intent_id TEXT, tool TEXT,
  text TEXT NOT NULL, created REAL);
CREATE INDEX IF NOT EXISTS tool_outputs_task ON tool_outputs(task_id);
CREATE INDEX IF NOT EXISTS tool_outputs_intent ON tool_outputs(intent_id);   -- per-intent tool budget
CREATE INDEX IF NOT EXISTS nodes_lease ON nodes(lease);                      -- every leased call
"""


def _pg_schema(sqlite_schema: str) -> str:
    """The same tables in Postgres types: REAL is float4 there (too coarse for epoch seconds) and
    AUTOINCREMENT is SQLite-only."""
    s = sqlite_schema.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY")
    s = re.sub(r"\bREAL\b", "DOUBLE PRECISION", s)
    return re.sub(r"\bINTEGER\b", "BIGINT", s)


@functools.lru_cache(maxsize=512)
def _pg_sql(sql: str) -> str:
    """Store SQL -> psycopg: '?' placeholders become '%s' (a literal '%' is escaped first), and
    SQLite's instr(h, n) becomes strpos(h, n). Everything else is already common SQL."""
    return sql.replace("%", "%%").replace("?", "%s").replace("instr(", "strpos(")


class _DB:
    """One connection as the Store sees it: execute() with '?' placeholders, rows readable as
    r["col"] on both backends, and lock(key) to serialize a check-then-write inside a transaction."""

    def __init__(self, raw, pg: bool):
        self.raw, self.pg, self.in_tx = raw, pg, False

    def execute(self, sql: str, params: tuple | list = ()):
        return self.raw.execute(_pg_sql(sql) if self.pg else sql, params)

    def lock(self, key: str) -> None:
        """Hold `key` until this transaction ends. SQLite needs nothing (its writes are already
        serialized process-wide); Postgres takes a transaction-scoped advisory lock."""
        if self.pg and self.in_tx:
            self.raw.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))

    @contextmanager
    def begin(self) -> Iterator[None]:
        if self.pg:
            with self.raw.transaction():
                yield
            return
        self.raw.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.raw.execute("COMMIT")
        except BaseException:
            self.raw.execute("ROLLBACK")
            raise


class _SQLite:
    pg = False

    def __init__(self, path: str):
        raw = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA journal_mode=WAL")
        raw.execute("PRAGMA busy_timeout=5000")
        raw.executescript(SCHEMA)
        # forward-migrate databases created before lease expiry existed
        if "lease_expires" not in {r["name"] for r in raw.execute("PRAGMA table_info(nodes)")}:
            raw.execute("ALTER TABLE nodes ADD COLUMN lease_expires REAL")
        # ... and before the per-task authorized-target allowlist existed
        if "targets" not in {r["name"] for r in raw.execute("PRAGMA table_info(tasks)")}:
            raw.execute("ALTER TABLE tasks ADD COLUMN targets TEXT NOT NULL DEFAULT '[]'")
        self.db, self.lock = _DB(raw, pg=False), threading.RLock()

    @contextmanager
    def conn(self) -> Iterator[_DB]:
        with self.lock:
            yield self.db

    def close(self) -> None:
        self.db.raw.close()


class _Postgres:
    pg = True

    def __init__(self, url: str):
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
        except ImportError as e:  # pragma: no cover - only without the optional dependency
            raise RuntimeError("a postgres DATABASE_URL needs psycopg[binary] and psycopg-pool") from e
        self.pool = ConnectionPool(url, min_size=1, max_size=int(os.environ.get("DB_POOL_SIZE", "10")),
                                   kwargs={"autocommit": True, "row_factory": dict_row}, open=False,
                                   check=ConnectionPool.check_connection)  # drop connections a DB restart killed
        self.pool.open(wait=True, timeout=float(os.environ.get("DB_CONNECT_TIMEOUT_S", "60")))
        self.local = threading.local()
        with self.pool.connection() as c:
            # Replicas start together: serialize the DDL so concurrent CREATE ... IF NOT EXISTS
            # can't collide on the catalog.
            c.execute("SELECT pg_advisory_lock(hashtext('loopkit:schema'))")
            try:
                c.execute(_pg_schema(SCHEMA))
            finally:
                c.execute("SELECT pg_advisory_unlock(hashtext('loopkit:schema'))")

    @contextmanager
    def conn(self) -> Iterator[_DB]:
        """A pooled connection, reused by nested calls on the same thread (so a read inside a
        transaction sees that transaction's writes, as on SQLite)."""
        cur = getattr(self.local, "db", None)
        if cur is not None:
            yield cur
            return
        with self.pool.connection() as raw:
            self.local.db = _DB(raw, pg=True)
            try:
                yield self.local.db
            finally:
                self.local.db = None

    def close(self) -> None:
        self.pool.close()

# Finding statuses: 'unverified' until a verifier rules; 'not_required' = info severity, never verified.
VERDICTS = ("confirmed", "refuted", "inconclusive")
VERIFY_ATTEMPTS = 2  # verifier runs that may end without a verdict before it becomes 'inconclusive'
VERIFIER_ROLE = "verifier"
# matches the role as json.dumps writes it in an intent body (quotes inside values are escaped, so
# instructions text can never match)
VERIFIER_LIKE = f'%"role": "{VERIFIER_ROLE}"%'
VERIFY_INSTRUCTIONS = (
    "Try to REFUTE the finding in `finding` with your own fresh requests, then call verify_finding "
    "once with your verdict and complete_intent.")
SEVERITIES = ("info", "low", "medium", "high", "critical")
OPEN = ("pending", "running", "done")  # statuses that block a duplicate intent
EVIDENCE_MODES = ("flag", "strict")
# The one intent every task starts with (unless disabled): recon/inventory only, no exploitation,
# so the first worker runs the enumeration chain ONCE and the planner then dispatches targeted
# follow-ups off its facts. Domain-agnostic on purpose (works for k8s audits, web, repos, ...).
SEED_INTENT_TITLE = "Survey the target and record an initial inventory"
SEED_INTENT_INSTRUCTIONS = (
    "This is the opening reconnaissance pass for the goal. Read the goal, identify the concrete "
    "target(s) it names (domain, host, URL, IP, ...), and use your read/enumeration tools to "
    "discover what exists. Record every entity with add_asset and every concrete, verifiable "
    "observation with add_fact (reachable endpoints, services, technologies, versions, config, "
    "exposed surface). For a web target the chain is subfinder_enum -> httpx_probe -> katana_crawl, "
    "plus a light port_scan of the hosts it finds. Do NOT run active exploitation or vulnerability "
    "scans here (no nuclei, no intrusive nmap) and do NOT record findings: this pass only builds the "
    "inventory the planner will dispatch targeted tests against. Stop once you have a first inventory "
    "of assets and facts.")
# Recorded (audit trail, per-intent tool budget) but never evidence: a web page or advisory saying a
# version is vulnerable proves nothing about the target. Findings must quote the target's own output.
NON_EVIDENCE_TOOLS = ("web_search", "publish_report")
MIN_QUOTE_CHARS = 8          # shorter quotes prove nothing (e.g. "200", "open")
OUTPUT_MAX_CHARS = 2_000_000  # per recorded tool output
_ELLIPSIS = re.compile(r"\s*(?:\.\.\.|\u2026)\s*")
_QUOTE_EDGES = "\"'`\u201c\u201d\u2018\u2019 "


def _now() -> float:
    return time.time()


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def _ws(s: str) -> str:
    """Whitespace-insensitive but otherwise verbatim (case and punctuation are kept)."""
    return re.sub(r"\s+", " ", s).strip()


def _haystack(result: Any) -> str:
    """Searchable text of a tool result: every string/scalar leaf, plus the JSON form so a quote
    copied from the serialized result (e.g. '"status": 200') also matches."""
    leaves: list[str] = []

    def walk(x):
        if isinstance(x, str):
            leaves.append(x)
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v)
        elif x is not None:
            leaves.append(str(x))
    walk(result)
    if isinstance(result, (dict, list)):
        leaves.append(json.dumps(result, ensure_ascii=False))
    return _ws("\n".join(leaves))[:OUTPUT_MAX_CHARS]


def _fragments(quote: str) -> list[str]:
    """A quote may elide text with '...'; each remaining fragment must occur verbatim."""
    q = _ws(quote).lstrip(">").strip(_QUOTE_EDGES)
    return [f.strip(_QUOTE_EDGES) for f in _ELLIPSIS.split(q) if f.strip(_QUOTE_EDGES)]


def _grounding(flags: list[bool]) -> str:
    if not flags:
        return "unchecked"
    return "grounded" if all(flags) else "ungrounded" if not any(flags) else "partial"


def _split_key(ref: str) -> tuple[str, str]:
    """'pod:demo/web-1' -> ('pod', 'demo/web-1'). No prefix -> kind 'thing'."""
    ref = ref.strip()
    if ":" in ref:
        kind, key = ref.split(":", 1)
        return kind.strip().lower() or "thing", key.strip()
    return "thing", ref


class Store:
    def __init__(self, path: str = ":memory:", evidence_mode: str = "strict", lease_ttl_s: float = 480,
                 max_tool_calls_per_intent: int = 0, verify_findings: bool = True,
                 verify_max_tool_calls: int = 6):
        if evidence_mode not in EVIDENCE_MODES:
            raise ValueError(f"evidence_mode must be one of {EVIDENCE_MODES}")
        self.evidence_mode, self.lease_ttl_s = evidence_mode, float(lease_ttl_s)
        # Deterministic per-intent budget for EXPENSIVE (lease-gated) tool calls: fetch/scan/recon.
        # kagent re-sends the whole turn transcript on every reasoning step, so one worth of tool
        # output is paid again on each later step -- worker cost grows ~ (tool calls)^2. Once an intent
        # hits this many recorded tool outputs, check_lease refuses further expensive calls (writes and
        # complete_intent still work), so the worker wraps up and the planner continues the rest in a
        # fresh, short turn. 0 = unlimited (old behavior). Does not gate add_fact/add_finding.
        self.max_tool_calls_per_intent = int(max_tool_calls_per_intent)
        self.verify_findings = bool(verify_findings)
        self.verify_max_tool_calls = int(verify_max_tool_calls)  # same budget, for verifier intents
        # `path` is a SQLite file / ':memory:', or a postgres:// URL (see the module docstring).
        self.backend = _Postgres(path) if path.startswith(("postgres://", "postgresql://")) else _SQLite(path)

    def close(self) -> None:
        self.backend.close()

    def ping(self) -> None:
        """Raises if the database is unreachable (graphd's readiness probe)."""
        with self.conn() as db:
            db.execute("SELECT 1").fetchone()

    def conn(self):
        """Context: a connection for reads (autocommit)."""
        return self.backend.conn()

    @contextmanager
    def tx(self, tid: str | None = None) -> Iterator[_DB]:
        """Context: one transaction. With `tid`, also hold that task's lock until commit, which on
        Postgres serializes this write against every other replica's writes to the same task.
        Nested calls join the outer transaction."""
        with self.backend.conn() as db:
            if db.in_tx:
                if tid:
                    db.lock(f"task:{tid}")
                yield db
                return
            with db.begin():
                db.in_tx = True
                try:
                    if tid:
                        db.lock(f"task:{tid}")
                    yield db
                finally:
                    db.in_tx = False

    # ------------------------------------------------------------------ tasks
    def create_task(self, goal: str, brief: str = "", scope: str = "default",
                    seed_assets: list[str] | None = None, seed: bool = True,
                    seed_intent: dict | None = None, targets: list[str] | None = None) -> dict:
        """Create a task. Unless `seed` is false, one survey intent is queued immediately so a worker
        starts at once and the planner gets a real inventory to plan from, instead of being asked to
        dispatch work against an empty graph on its very first wake (which it often fluffs). Pass a
        custom `seed_intent` ({title, instructions, asset_keys}) to override the default survey.
        `targets` is the optional authorized-target allowlist (hostnames, `*.wildcards`, IPs or
        CIDRs); when set, every tool call under this task must match it (see netguard). Default is
        none: an empty allowlist restricts nothing, so the external-only rule is the only bound."""
        targets = list(targets or [])
        netguard.compile_scope(targets)  # validate now; a bad entry raises ValueError
        tid = _id("task")
        with self.tx() as db:
            db.execute("INSERT INTO tasks(id,goal,brief,scope,targets,created,updated) VALUES(?,?,?,?,?,?,?)",
                       (tid, goal, brief, scope, json.dumps(targets), _now(), _now()))
            db.execute("INSERT INTO nodes(id,task_id,type,title,status,created,updated) VALUES(?,?,?,?,?,?,?)",
                       (_id("goal"), tid, "goal", goal, "open", _now(), _now()))
            for ref in seed_assets or []:
                kind, key = _split_key(ref)
                aid = self._upsert_asset(db, scope, kind, key)
                db.execute("INSERT INTO task_assets VALUES(?,?) ON CONFLICT DO NOTHING", (tid, aid))
        if seed:
            si = seed_intent or {}
            self.add_intent(tid, si.get("title") or SEED_INTENT_TITLE,
                            si.get("instructions") or SEED_INTENT_INSTRUCTIONS,
                            si.get("asset_keys") or (seed_assets or None))
        return {"task_id": tid}

    def _task(self, db, tid: str):
        row = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not row:
            raise KeyError(f"unknown task_id {tid!r}")
        return row

    def list_tasks(self, status: str | None = None) -> list[dict]:
        q = "SELECT id,goal,status,verdict,tokens_used,created FROM tasks"
        args: tuple = ()
        if status:
            q += " WHERE status=?"
            args = (status,)
        with self.conn() as db:
            return [dict(r) for r in db.execute(q + " ORDER BY created", args)]

    def _bump(self, db, tid: str) -> None:
        db.execute("UPDATE tasks SET graph_version=graph_version+1, updated=? WHERE id=?", (_now(), tid))

    def set_status(self, tid: str, status: str, summary: str = "") -> dict:
        with self.tx(tid) as db:
            self._task(db, tid)
            db.execute("UPDATE tasks SET status=?, summary=CASE WHEN ?<>'' THEN ? ELSE summary END, updated=? WHERE id=?",
                       (status, summary, summary, _now(), tid))
        return {"task_id": tid, "status": status}

    def state(self, tid: str) -> dict:
        with self.conn() as db:
            t = self._task(db, tid)
            counts = {r["status"]: r["n"] for r in db.execute(
                "SELECT status, COUNT(*) n FROM nodes WHERE task_id=? AND type='intent' GROUP BY status", (tid,))}
            return {"task_id": tid, "status": t["status"], "verdict": t["verdict"],
                    "graph_version": t["graph_version"], "tokens_used": t["tokens_used"],
                    "pending": counts.get("pending", 0), "running": counts.get("running", 0),
                    "done": counts.get("done", 0), "failed": counts.get("failed", 0)}

    def record_usage(self, tid: str, role: str, tokens: int) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO usage(task_id,role,tokens,ts) VALUES(?,?,?,?)", (tid, role, tokens, _now()))
            db.execute("UPDATE tasks SET tokens_used=tokens_used+? WHERE id=?", (tokens, tid))

    # ----------------------------------------------------------------- assets
    def _upsert_asset(self, db, scope: str, kind: str, key: str,
                      parent: str | None = None, attrs: dict | None = None) -> str:
        db.lock(f"scope:{scope}")  # assets are shared by every task in a scope: one upsert at a time
        row = db.execute("SELECT id, attrs FROM assets WHERE scope=? AND kind=? AND key=?",
                         (scope, kind, key)).fetchone()
        parent_id = None
        if parent:
            pk, pkey = _split_key(parent)
            prow = db.execute("SELECT id FROM assets WHERE scope=? AND kind=? AND key=?", (scope, pk, pkey)).fetchone()
            parent_id = prow["id"] if prow else self._upsert_asset(db, scope, pk, pkey)
        if row:
            merged = {**json.loads(row["attrs"] or "{}"), **(attrs or {})}
            db.execute("UPDATE assets SET attrs=?, parent_id=COALESCE(?, parent_id) WHERE id=?",
                       (json.dumps(merged), parent_id, row["id"]))
            return row["id"]
        aid = _id("asset")
        db.execute("INSERT INTO assets(id,scope,kind,key,parent_id,attrs,created) VALUES(?,?,?,?,?,?,?)",
                   (aid, scope, kind, key, parent_id, json.dumps(attrs or {}), _now()))
        return aid

    def _asset_ids(self, db, scope: str, refs: list[str], create: bool) -> tuple[list[str], list[str]]:
        found, missing = [], []
        for ref in refs or []:
            kind, key = _split_key(ref)
            row = db.execute("SELECT id FROM assets WHERE scope=? AND kind=? AND key=?", (scope, kind, key)).fetchone()
            if row:
                found.append(row["id"])
            elif create:
                found.append(self._upsert_asset(db, scope, kind, key))
            else:
                missing.append(ref)
        return found, missing

    def _asset_view(self, db, ids: list[str]) -> list[dict]:
        out = []
        for aid in ids:
            r = db.execute("SELECT a.kind,a.key,a.attrs,p.kind pk,p.key pkey FROM assets a "
                           "LEFT JOIN assets p ON p.id=a.parent_id WHERE a.id=?", (aid,)).fetchone()
            if r:
                out.append({"ref": f"{r['kind']}:{r['key']}", "parent": f"{r['pk']}:{r['pkey']}" if r["pk"] else None,
                            "attrs": json.loads(r["attrs"] or "{}")})
        return out

    # ---------------------------------------------------- planner-side writes
    def add_intent(self, tid: str, title: str, instructions: str, asset_refs: list[str] | None = None,
                   based_on_facts: list[str] | None = None) -> dict:
        title, instructions = title.strip(), instructions.strip()
        if not title or not instructions:
            raise ValueError("title and instructions are required")
        with self.tx(tid) as db:
            t = self._task(db, tid)
            if t["status"] != "running":
                raise ValueError(f"task is {t['status']}, cannot add intents")
            same = [r for r in db.execute("SELECT id,title,status FROM nodes WHERE task_id=? AND type='intent'", (tid,))
                    if _norm(r["title"]) == _norm(title)]
            live = [r for r in same if r["status"] in OPEN]
            if live:
                return {"created": False, "intent_id": live[0]["id"], "status": live[0]["status"],
                        "note": "duplicate of an existing intent; not created"}
            if sum(1 for r in same if r["status"] == "failed") >= 3:
                return {"created": False, "note": "this intent failed 3 times; rethink the approach"}
            iid = _id("intent")
            db.execute("INSERT INTO nodes(id,task_id,type,title,body,status,created,updated) VALUES(?,?,?,?,?,?,?,?)",
                       (iid, tid, "intent", title, json.dumps({"instructions": instructions}), "pending", _now(), _now()))
            goal = db.execute("SELECT id FROM nodes WHERE task_id=? AND type='goal'", (tid,)).fetchone()
            db.execute("INSERT INTO edges VALUES(?,?,?) ON CONFLICT DO NOTHING", (goal["id"], iid, "spawns"))
            ids, missing = self._asset_ids(db, t["scope"], asset_refs or [], create=False)
            for aid in ids:
                db.execute("INSERT INTO anchors VALUES(?,?,?) ON CONFLICT DO NOTHING", (iid, aid, "target"))
            bad = []
            for fid in based_on_facts or []:
                if db.execute("SELECT 1 FROM nodes WHERE id=? AND task_id=? AND type='fact'", (fid, tid)).fetchone():
                    db.execute("INSERT INTO edges VALUES(?,?,?) ON CONFLICT DO NOTHING", (fid, iid, "derived_from"))
                else:
                    bad.append(fid)
        out: dict[str, Any] = {"created": True, "intent_id": iid}
        if missing:
            out["unknown_assets_ignored"] = missing
        if bad:
            out["unknown_facts_ignored"] = bad
        return out

    def set_todolist(self, tid: str, text: str) -> dict:
        with self.tx(tid) as db:
            self._task(db, tid)
            db.execute("UPDATE tasks SET todolist=?, updated=? WHERE id=?", (text, _now(), tid))
        return {"ok": True}

    def judge(self, tid: str, verdict: str, summary: str) -> dict:
        if verdict not in ("proven", "continue", "exhausted"):
            raise ValueError("verdict must be one of: proven, continue, exhausted")
        with self.tx(tid) as db:
            t = self._task(db, tid)
            st = self.state(tid)
            waiting = self._verifying(db, tid)
            if verdict != "continue" and waiting and not self._wrapping_up(db, tid):
                raise ValueError(
                    f"cannot close the task yet: {waiting} finding(s) are still being verified by an independent "
                    "verifier. End your turn now (do not poll); you are woken when a verdict lands.")
            if verdict == "exhausted" and (st["pending"] or st["running"]):
                raise ValueError("cannot declare exhausted while intents are still pending/running")
            status = {"proven": "done", "exhausted": "exhausted"}.get(verdict, t["status"])
            db.execute("UPDATE tasks SET verdict=?, summary=?, status=?, updated=? WHERE id=?",
                       (verdict, summary, status, _now(), tid))
        return {"task_status": status}

    # -------------------------------------------------- finding verification
    def _verifying(self, db, tid: str) -> int:
        return db.execute("SELECT COUNT(*) c FROM nodes WHERE task_id=? AND type='intent' "
                          "AND status IN ('pending','running') AND body LIKE ?", (tid, VERIFIER_LIKE)).fetchone()["c"]

    def _wrapping_up(self, db, tid: str) -> bool:
        return db.execute("SELECT 1 FROM nodes WHERE task_id=? AND type='goal' AND status='wrapup'",
                          (tid,)).fetchone() is not None

    def wrapup(self, tid: str) -> dict:
        """Engine: the budget is nearly gone and nothing more will be claimed. Drop queued
        verifications and stop queueing new ones, so they can't block the final verdict. Those
        findings stay 'unverified' and are reported as needing manual review."""
        with self.tx(tid) as db:
            self._task(db, tid)
            db.execute("UPDATE nodes SET status='wrapup' WHERE task_id=? AND type='goal'", (tid,))
            rows = db.execute("SELECT id,body FROM nodes WHERE task_id=? AND type='intent' AND status='pending' "
                              "AND body LIKE ?", (tid, VERIFIER_LIKE)).fetchall()
            for r in rows:
                body = {**json.loads(r["body"]), "summary": "skipped: token budget nearly exhausted"}
                db.execute("UPDATE nodes SET status='failed', body=?, updated=? WHERE id=?",
                           (json.dumps(body), _now(), r["id"]))
        return {"verifications_skipped": len(rows)}

    def _queue_verification(self, db, tid: str, fid: str, title: str, attempt: int = 1) -> None:
        """Inserted directly rather than through add_intent: a worker finishing during the engine's
        drain phase may record a finding after the task left 'running', and it is verified too."""
        if not self.verify_findings or self._wrapping_up(db, tid):
            return
        iid = _id("intent")
        suffix = f" (attempt {attempt})" if attempt > 1 else ""
        db.execute("INSERT INTO nodes(id,task_id,type,title,body,status,created,updated) VALUES(?,?,?,?,?,?,?,?)",
                   (iid, tid, "intent", f"Verify {fid}: {title.strip()}{suffix}",
                    json.dumps({"instructions": VERIFY_INSTRUCTIONS, "role": VERIFIER_ROLE,
                                "finding_id": fid, "attempt": attempt}), "pending", _now(), _now()))
        db.execute("INSERT INTO edges VALUES(?,?,?) ON CONFLICT DO NOTHING", (fid, iid, "spawns"))

    def _verifier_ended(self, db, tid: str, body: dict) -> None:
        """A running intent just ended. If it was a verifier that left no verdict (crash, timeout,
        gave up), retry, then settle on 'inconclusive' so a finding never waits forever."""
        if body.get("role") != VERIFIER_ROLE:
            return
        f = db.execute("SELECT * FROM nodes WHERE id=?", (body["finding_id"],)).fetchone()
        if not f or f["status"] != "unverified":
            return
        if body.get("attempt", 1) < VERIFY_ATTEMPTS:
            self._queue_verification(db, tid, f["id"], f["title"], body.get("attempt", 1) + 1)
            return
        self._set_verdict(db, f, "inconclusive",
                          f"no verdict after {VERIFY_ATTEMPTS} verifier runs: {body.get('summary', '')}", [], [])

    def _set_verdict(self, db, f, verdict: str, reason: str, evidence: list[str], flags: list[bool]) -> None:
        body = json.loads(f["body"])
        body["verification"] = {"reason": reason, "evidence": evidence, "grounded": flags}
        db.execute("UPDATE nodes SET status=?, body=?, updated=? WHERE id=?",
                   (verdict, json.dumps(body), _now(), f["id"]))

    def verify_finding(self, lease: str, verdict: str, reason: str, evidence: list[str] | None = None) -> dict:
        verdict, reason = verdict.strip().lower(), reason.strip()
        if verdict not in VERDICTS:
            raise ValueError(f"verdict must be one of {VERDICTS}")
        if not reason:
            raise ValueError("reason is required: what you tested and why it supports this verdict")
        evidence = [e.strip() for e in (evidence or []) if e and e.strip()]
        with self.tx() as db:
            it, t = self._lease(db, lease)
            body = json.loads(it["body"])
            if body.get("role") != VERIFIER_ROLE:
                raise PermissionError("only a verifier intent may rule on a finding")
            f = db.execute("SELECT * FROM nodes WHERE id=?", (body["finding_id"],)).fetchone()
            if f["status"] != "unverified":
                raise ValueError(f"this finding is already {f['status']}; call complete_intent and stop")
            # only output of THIS intent counts: re-quoting the original evidence is not a re-test
            flags = [self._grounded(db, t["id"], e, it["id"]) for e in evidence]
            if verdict == "confirmed" and not (flags and all(flags)):
                bad = "; ".join(repr(e[:160]) for e, ok in zip(evidence, flags) if not ok) or "no quotes given"
                raise ValueError(
                    f"'confirmed' needs evidence quoted verbatim from tool calls YOU made under this lease "
                    f"(the original finding's quotes do not count): {bad}. Re-run the proof and quote its output, "
                    "or use 'inconclusive'.")
            self._set_verdict(db, f, verdict, reason, evidence, flags)
            self._bump(db, t["id"])
        return {"finding_id": f["id"], "status": verdict, "evidence_grounded": flags}

    # --------------------------------------------------- engine-side lifecycle
    def _reap_expired(self, db, tid: str) -> int:
        """Running intents whose lease ran out -> failed (the worker is gone or overran)."""
        rows = db.execute("SELECT id, body FROM nodes WHERE task_id=? AND type='intent' AND status='running' "
                          "AND lease_expires IS NOT NULL AND lease_expires<=?", (tid, _now())).fetchall()
        for r in rows:
            body = json.loads(r["body"])
            body["summary"] = "lease expired before the worker called complete_intent"
            db.execute("UPDATE nodes SET status='failed', lease=NULL, lease_expires=NULL, body=?, updated=? "
                       "WHERE id=?", (json.dumps(body), _now(), r["id"]))
            self._verifier_ended(db, tid, body)
        if rows:
            self._bump(db, tid)
        return len(rows)

    def claim_next(self, tid: str, ttl_s: float | None = None) -> dict | None:
        ttl = float(ttl_s) if ttl_s else self.lease_ttl_s
        if ttl <= 0:
            raise ValueError("ttl_s must be > 0")
        with self.tx(tid) as db:
            t = self._task(db, tid)
            self._reap_expired(db, tid)
            row = db.execute("SELECT * FROM nodes WHERE task_id=? AND type='intent' AND status='pending' "
                             "ORDER BY created LIMIT 1", (tid,)).fetchone()
            if not row:
                return None
            lease = uuid.uuid4().hex
            expires = _now() + ttl
            db.execute("UPDATE nodes SET status='running', lease=?, lease_expires=?, updated=? WHERE id=?",
                       (lease, expires, _now(), row["id"]))
            ids = [r["asset_id"] for r in db.execute(
                "SELECT asset_id FROM anchors WHERE node_id=? AND role='target'", (row["id"],))]
            return {"id": row["id"], "lease": lease, "lease_expires": expires, "title": row["title"],
                    "role": json.loads(row["body"]).get("role", "worker"),  # which agent the engine runs
                    "instructions": json.loads(row["body"]).get("instructions", ""),
                    "assets": self._asset_view(db, ids), "goal": t["goal"]}

    def finish_intent(self, intent_id: str, status: str, summary: str) -> dict:
        if status not in ("done", "failed"):
            raise ValueError("status must be done or failed")
        with self.tx() as db:
            row = db.execute("SELECT task_id FROM nodes WHERE id=? AND type='intent'", (intent_id,)).fetchone()
            if not row:
                raise KeyError("unknown intent")
            db.lock(f"task:{row['task_id']}")
            row = db.execute("SELECT * FROM nodes WHERE id=? AND type='intent'", (intent_id,)).fetchone()
            body = json.loads(row["body"])
            body["summary"] = summary
            db.execute("UPDATE nodes SET status=?, body=?, lease=NULL, lease_expires=NULL, updated=? WHERE id=?",
                       (status, json.dumps(body), _now(), intent_id))
            if row["status"] == "running":
                self._verifier_ended(db, row["task_id"], body)
            self._bump(db, row["task_id"])
        return {"intent_id": intent_id, "status": status}

    def intent_status(self, intent_id: str) -> str:
        with self.conn() as db:
            r = db.execute("SELECT status FROM nodes WHERE id=? AND type='intent'", (intent_id,)).fetchone()
            return r["status"] if r else "unknown"

    def requeue_running(self, tid: str) -> int:
        """After an engine restart: orphaned leases go back to pending."""
        with self.tx(tid) as db:
            cur = db.execute("UPDATE nodes SET status='pending', lease=NULL, lease_expires=NULL WHERE task_id=? AND type='intent' "
                             "AND status='running'", (tid,))
            return cur.rowcount

    # ---------------------------------------------------- worker-side (leased)
    def _lease(self, db, lease: str) -> tuple[Any, Any]:
        """The running intent holding `lease`, and its task. Inside a transaction this also takes the
        task's lock and, on Postgres, re-reads the intent under it: another replica may have finished
        or reaped it between the first read and the lock."""
        q = ("SELECT * FROM nodes WHERE lease=? AND type='intent' AND status='running' "
             "AND (lease_expires IS NULL OR lease_expires>?)")
        row = db.execute(q, (lease, _now())).fetchone() if lease else None
        if row and db.in_tx:
            db.lock(f"task:{row['task_id']}")
            if db.pg:
                row = db.execute(q, (lease, _now())).fetchone()
        if not row:
            raise PermissionError("invalid or expired lease: you may only write while your intent is running")
        return row, self._task(db, row["task_id"])

    def check_lease(self, lease: str) -> dict:
        """For tool servers: may this lease run a tool right now?"""
        with self.conn() as db:
            try:
                it, t = self._lease(db, lease)
            except PermissionError:
                return {"valid": False}
            verifier = json.loads(it["body"]).get("role") == VERIFIER_ROLE
            cap = self.verify_max_tool_calls if verifier else self.max_tool_calls_per_intent
            if cap:
                n = db.execute("SELECT COUNT(*) c FROM tool_outputs WHERE intent_id=?",
                                    (it["id"],)).fetchone()["c"]
                if n >= cap and verifier:
                    return {"valid": False, "reason": (
                        f"tool-call budget for this verification reached ({n}/{cap} fetch/scan/recon calls). "
                        "Do NOT retry this tool. Call verify_finding now with what you have ('inconclusive' "
                        "if it is not settled), then complete_intent.")}
                if n >= cap:
                    return {"valid": False, "reason": (
                        f"tool-call budget for this intent reached ({n}/{cap} "
                        "fetch/scan/recon calls). Do NOT retry this tool. Record what you found with "
                        "add_fact/add_finding (verbatim evidence) and call complete_intent now; the "
                        "planner will dispatch a focused follow-up intent if more work is needed.")}
            return {"valid": True, "task_id": t["id"], "intent_id": it["id"],
                    "lease_expires": it["lease_expires"],
                    "targets": json.loads(t["targets"] or "[]")}  # scope travels with the lease check

    def report_for_lease(self, lease: str) -> dict:
        """For sysreptord: the consolidated report of the task whose RUNNING intent holds `lease`.
        Resolving lease->task (raises on a dead/forged lease) means a worker can publish only its
        OWN task's report, authenticated by the same lease every tool server already holds -- no
        separate control-API credentials in the tool pod."""
        with self.conn() as db:
            _, t = self._lease(db, lease)
            tid, goal, status = t["id"], t["goal"], t["status"]
        return {"task_id": tid, "goal": goal, "status": status, "report": self.report(tid)}

    def record_output(self, lease: str, tool: str, result: Any) -> dict:
        """Called by tool servers (not agents) after a tool ran under `lease`."""
        text = _haystack(result)
        with self.tx() as db:
            it, t = self._lease(db, lease)
            db.execute("INSERT INTO tool_outputs(task_id,intent_id,tool,text,created) VALUES(?,?,?,?,?)",
                       (t["id"], it["id"], tool[:80], text, _now()))
        return {"recorded": True, "chars": len(text)}

    def _grounded(self, db, tid: str, quote: str, intent_id: str | None = None) -> bool:
        """Does `quote` occur in recorded tool output of the task (or only of `intent_id`)?"""
        frags = _fragments(quote)
        if sum(len(f) for f in frags) < MIN_QUOTE_CHARS:
            return False
        skip = ",".join("?" * len(NON_EVIDENCE_TOOLS))
        only, args = (" AND intent_id=?", (intent_id,)) if intent_id else ("", ())
        return all(db.execute(f"SELECT 1 FROM tool_outputs WHERE task_id=? AND tool NOT IN ({skip}){only} "
                              "AND instr(text, ?)>0 LIMIT 1", (tid, *NON_EVIDENCE_TOOLS, *args, f)).fetchone()
                   for f in frags)

    def task_of_lease(self, lease: str) -> str:
        with self.conn() as db:
            _, t = self._lease(db, lease)
            return t["id"]

    def get_intent(self, lease: str) -> dict:
        with self.conn() as db:
            it, t = self._lease(db, lease)
            body = json.loads(it["body"])
            # a verifier works on its finding's assets. They are not 'target' anchors of its intent,
            # or re-checking one finding would mark the asset as tested in the coverage ledger.
            verifying = body.get("finding_id") if body.get("role") == VERIFIER_ROLE else None
            targets = [r["asset_id"] for r in db.execute(
                "SELECT asset_id FROM anchors WHERE node_id=? AND role=?",
                (verifying or it["id"], "observed" if verifying else "target"))]
            prior = []
            if targets:
                q = ",".join("?" * len(targets))
                prior = [{"fact_id": r["id"], "text": r["title"]} for r in db.execute(
                    f"SELECT DISTINCT n.id, n.title, n.created FROM nodes n JOIN anchors a ON a.node_id=n.id "
                    f"WHERE n.type='fact' AND n.task_id=? AND a.asset_id IN ({q}) ORDER BY n.created DESC LIMIT 20",
                    (t["id"], *targets))]
            out = {"goal": t["goal"], "brief": t["brief"], "intent_id": it["id"], "title": it["title"],
                   "instructions": body.get("instructions", ""),
                   "assets": self._asset_view(db, targets), "known_facts_about_these_assets": prior}
            if verifying:
                f = db.execute("SELECT * FROM nodes WHERE id=?", (verifying,)).fetchone()
                fb = json.loads(f["body"])
                out["finding"] = {"id": f["id"], "title": f["title"], "severity": f["severity"],
                                  **{k: fb.get(k, "") for k in ("description", "impact", "poc", "evidence")}}
            return out

    def add_asset(self, lease: str, kind: str, key: str, parent: str = "", attrs: dict | None = None) -> dict:
        with self.tx() as db:
            it, t = self._lease(db, lease)
            aid = self._upsert_asset(db, t["scope"], kind.strip().lower(), key.strip(), parent or None, attrs)
            db.execute("INSERT INTO task_assets VALUES(?,?) ON CONFLICT DO NOTHING", (t["id"], aid))
            db.execute("INSERT INTO anchors VALUES(?,?,?) ON CONFLICT DO NOTHING", (it["id"], aid, "observed"))
            self._bump(db, t["id"])
        return {"asset": f"{kind.strip().lower()}:{key.strip()}"}

    def add_fact(self, lease: str, text: str, asset_refs: list[str] | None = None) -> dict:
        if not text.strip():
            raise ValueError("text is required")
        with self.tx() as db:
            it, t = self._lease(db, lease)
            fid = _id("fact")
            db.execute("INSERT INTO nodes(id,task_id,type,title,status,created,updated) VALUES(?,?,?,?,?,?,?)",
                       (fid, t["id"], "fact", text.strip(), "recorded", _now(), _now()))
            db.execute("INSERT INTO edges VALUES(?,?,?) ON CONFLICT DO NOTHING", (it["id"], fid, "yields"))
            ids, _ = self._asset_ids(db, t["scope"], asset_refs or [], create=True)
            for aid in ids:
                db.execute("INSERT INTO task_assets VALUES(?,?) ON CONFLICT DO NOTHING", (t["id"], aid))
                db.execute("INSERT INTO anchors VALUES(?,?,?) ON CONFLICT DO NOTHING", (fid, aid, "observed"))
            self._bump(db, t["id"])
        return {"fact_id": fid}

    def add_finding(self, lease: str, title: str, severity: str, description: str,
                    evidence: list[str], asset_refs: list[str] | None = None,
                    impact: str = "", poc: str = "", remediation: str = "") -> dict:
        # impact / poc / remediation are optional free text (not grounded): a pentest-report shape.
        # poc is where reproducible commands go -- they are inputs, not tool output, so they could
        # never pass the evidence-grounding check and must not be put in `evidence`.
        impact, poc, remediation = impact.strip(), poc.strip(), remediation.strip()
        severity = severity.strip().lower()
        if severity not in SEVERITIES:
            raise ValueError(f"severity must be one of {SEVERITIES}")
        evidence = [e.strip() for e in (evidence or []) if e and e.strip()]
        if not evidence:
            raise ValueError("a finding needs at least one evidence quote copied verbatim from tool output")
        with self.tx() as db:
            it, t = self._lease(db, lease)
            if json.loads(it["body"]).get("role") == VERIFIER_ROLE:
                raise PermissionError("a verifier rules on its finding with verify_finding; it cannot add findings")
            flags = [self._grounded(db, t["id"], e) for e in evidence]
            # info findings are observations, not claims worth a verifier run
            status = "not_required" if self.verify_findings and severity == "info" else "unverified"
            settled = ""
            if self.evidence_mode == "strict" and not all(flags):
                bad = "; ".join(repr(e[:160]) for e, ok in zip(evidence, flags) if not ok)
                raise ValueError(
                    f"evidence not found verbatim in any tool output recorded for this task: {bad}. Copy quotes "
                    f"exactly from a fetch/scan/recon tool result about the target (called with your lease; web_search "
                    f"results are research, never evidence), at least "
                    f"{MIN_QUOTE_CHARS} characters; join separate parts with '...'.")
            dup = [r for r in db.execute("SELECT * FROM nodes WHERE task_id=? AND type='finding'", (t["id"],))
                   if _norm(json.loads(r["body"]).get("_t", "")) == _norm(title)]
            if dup:  # merge evidence into the existing finding instead of duplicating it
                body = json.loads(dup[0]["body"])
                body["evidence"] = list(dict.fromkeys(body.get("evidence", []) + evidence))
                body["grounded"] = [self._grounded(db, t["id"], e) for e in body["evidence"]]
                for k, v in (("impact", impact), ("poc", poc), ("remediation", remediation)):
                    if v and not body.get(k):  # enrich empty fields from a later re-finding; never clobber
                        body[k] = v
                db.execute("UPDATE nodes SET body=?, updated=? WHERE id=?", (json.dumps(body), _now(), dup[0]["id"]))
                fid, merged = dup[0]["id"], True
                if dup[0]["status"] == "not_required" and status == "unverified":
                    # first seen as info, now claimed as more: adopt the severity and verify it
                    db.execute("UPDATE nodes SET severity=?, status=? WHERE id=?", (severity, status, fid))
                    self._queue_verification(db, t["id"], fid, title)
                elif dup[0]["status"] in ("refuted", "inconclusive"):
                    settled = (f"this finding was already {dup[0]['status']} by an independent verifier: "
                               f"{body.get('verification', {}).get('reason', '')} Do not re-record it unless you have "
                               "new proof that answers that reason; then use a new, more specific title.")
            else:
                fid, merged = _id("finding"), False
                db.execute("INSERT INTO nodes(id,task_id,type,title,body,status,severity,created,updated) "
                           "VALUES(?,?,?,?,?,?,?,?,?)",
                           (fid, t["id"], "finding", title.strip(),
                            json.dumps({"_t": title, "description": description, "impact": impact,
                                        "poc": poc, "remediation": remediation, "evidence": evidence,
                                        "grounded": flags}),
                            status, severity, _now(), _now()))
                if status == "unverified":
                    self._queue_verification(db, t["id"], fid, title)
            db.execute("INSERT INTO edges VALUES(?,?,?) ON CONFLICT DO NOTHING", (it["id"], fid, "proves"))
            ids, _ = self._asset_ids(db, t["scope"], asset_refs or [], create=True)
            for aid in ids:
                db.execute("INSERT INTO task_assets VALUES(?,?) ON CONFLICT DO NOTHING", (t["id"], aid))
                db.execute("INSERT INTO anchors VALUES(?,?,?) ON CONFLICT DO NOTHING", (fid, aid, "observed"))
            self._bump(db, t["id"])
        out = {"finding_id": fid, "merged_into_existing": merged, "evidence_grounded": flags}
        if not all(flags):
            out["note"] = ("some evidence was not found verbatim in recorded tool output; the finding is kept "
                           "but labelled ungrounded. Prefer exact quotes from tool results.")
        if settled:
            out["verification"] = settled
        return out

    def complete_intent(self, lease: str, status: str, summary: str) -> dict:
        with self.tx() as db:  # one transaction: the lease can't lapse between the check and the write
            it, _ = self._lease(db, lease)
            body = json.loads(it["body"])
            if status == "done" and body.get("role") == VERIFIER_ROLE and db.execute(
                    "SELECT 1 FROM nodes WHERE id=? AND status='unverified'", (body["finding_id"],)).fetchone():
                raise ValueError("no verdict yet: call verify_finding (confirmed|refuted|inconclusive) first")
            return self.finish_intent(it["id"], status, summary)

    def search(self, tid: str, query: str, types: tuple[str, ...] = ("fact", "finding", "intent")) -> list[dict]:
        like = f"%{query.strip().lower()}%"
        q = ",".join("?" * len(types))
        with self.conn() as db:
            rows = db.execute(
                f"SELECT id,type,title,status,severity,body FROM nodes WHERE task_id=? AND type IN ({q}) "
                f"AND (lower(title) LIKE ? OR lower(body) LIKE ?) ORDER BY created DESC LIMIT 20",
                (tid, *types, like, like)).fetchall()
        return [{"id": r["id"], "type": r["type"], "text": r["title"], "status": r["status"],
                 **({"severity": r["severity"]} if r["severity"] else {})} for r in rows]

    # ------------------------------------------------------------------ reads
    def _anchored(self, db, node_id: str) -> list[str]:
        return [f"{r['kind']}:{r['key']}" for r in db.execute(
            "SELECT a.kind,a.key FROM anchors n JOIN assets a ON a.id=n.asset_id WHERE n.node_id=?", (node_id,))]

    def _anchored_role(self, db, node_id: str, role: str) -> list[str]:
        return [f"{r['kind']}:{r['key']}" for r in db.execute(
            "SELECT a.kind,a.key FROM anchors n JOIN assets a ON a.id=n.asset_id WHERE n.node_id=? AND n.role=?",
            (node_id, role))]

    def coverage(self, tid: str) -> dict:
        with self.conn() as db:
            rows = db.execute(
                "SELECT a.kind,a.key, EXISTS(SELECT 1 FROM anchors an JOIN nodes n ON n.id=an.node_id "
                "  WHERE an.asset_id=a.id AND an.role='target' AND n.type='intent' AND n.status='done') tested "
                "FROM task_assets ta JOIN assets a ON a.id=ta.asset_id WHERE ta.task_id=?", (tid,)).fetchall()
        untested = [f"{r['kind']}:{r['key']}" for r in rows if not r["tested"]]
        return {"total": len(rows), "tested": len(rows) - len(untested), "untested": untested[:50]}

    def overview(self, tid: str) -> dict:
        with self.conn() as db:
            t = self._task(db, tid)
            intents = [{"id": r["id"], "title": r["title"], "status": r["status"],
                        "summary": json.loads(r["body"]).get("summary", ""),
                        "targets": self._anchored_role(db, r["id"], "target")}
                       for r in db.execute("SELECT * FROM nodes WHERE task_id=? AND type='intent' "
                                           "AND body NOT LIKE ? ORDER BY created DESC LIMIT 40",
                                           (tid, VERIFIER_LIKE))]  # verdicts show on the findings instead
            verifying = self._verifying(db, tid)
            facts = [{"id": r["id"], "text": r["title"], "assets": self._anchored(db, r["id"])}
                     for r in db.execute("SELECT * FROM nodes WHERE task_id=? AND type='fact' "
                                         "ORDER BY created DESC LIMIT 40", (tid,))]
            findings = [{"id": r["id"], "title": r["title"], "severity": r["severity"], "status": r["status"],
                         "evidence_count": len(json.loads(r["body"]).get("evidence", [])),
                         "grounding": _grounding(json.loads(r["body"]).get("grounded", [])),
                         "verification_reason": json.loads(r["body"]).get("verification", {}).get("reason", ""),
                         "assets": self._anchored(db, r["id"])}
                        for r in db.execute("SELECT * FROM nodes WHERE task_id=? AND type='finding' "
                                            "ORDER BY created", (tid,))]
        return {"task": {"id": tid, "goal": t["goal"], "brief": t["brief"], "status": t["status"],
                         "verdict": t["verdict"]},
                "todolist": t["todolist"], "counts": self.state(tid),
                "intents_newest_first": intents, "facts_newest_first": facts,
                "findings": findings, "findings_being_verified": verifying, "coverage": self.coverage(tid)}

    def findings(self, tid: str) -> dict:
        """Structured findings for this task, severity-ordered (critical first), live: it reads the
        current graph, so it reflects whatever has been recorded so far. Carries no raw evidence
        bytes -- only counts and a grounding label -- so callers can print it straight to a terminal
        without tripping curl's binary-output guard (the full report endpoint embeds the quotes)."""
        with self.conn() as db:
            self._task(db, tid)  # 404/raise if the task does not exist
            rows = db.execute(
                "SELECT id,title,severity,status,body FROM nodes WHERE task_id=? AND type='finding' "
                "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 "
                "WHEN 'low' THEN 3 ELSE 4 END, created", (tid,)).fetchall()
            items = []
            for r in rows:
                b = json.loads(r["body"])
                gr = b.get("grounded", [])
                items.append({"id": r["id"], "title": r["title"], "severity": r["severity"],
                              "status": r["status"], "assets": self._anchored(db, r["id"]),
                              "evidence_count": len(b.get("evidence", [])),
                              "grounded_count": sum(1 for g in gr if g),
                              "grounding": _grounding(gr),
                              "verification_reason": b.get("verification", {}).get("reason", "")})
        by_sev: dict[str, int] = {}
        by_status: dict[str, int] = {}
        for it in items:
            by_sev[it["severity"]] = by_sev.get(it["severity"], 0) + 1
            by_status[it["status"]] = by_status.get(it["status"], 0) + 1
        return {"task_id": tid, "count": len(items), "by_severity": by_sev, "by_status": by_status,
                "findings": items}

    def list_intents(self, tid: str, status: str = "") -> list[dict]:
        q, args = "SELECT * FROM nodes WHERE task_id=? AND type='intent'", [tid]
        if status:
            q += " AND status=?"
            args.append(status)
        with self.conn() as db:
            return [{"id": r["id"], "title": r["title"], "status": r["status"],
                     "summary": json.loads(r["body"]).get("summary", "")}
                    for r in db.execute(q + " ORDER BY created", args)]

    def graph(self, tid: str) -> dict:
        with self.conn() as db:
            nodes = [dict(r) for r in db.execute(
                "SELECT id,type,title,status,severity FROM nodes WHERE task_id=?", (tid,))]
            ids = {n["id"] for n in nodes}
            edges = [dict(r) for r in db.execute("SELECT * FROM edges") if r["src"] in ids]
            anchors = [dict(r) for r in db.execute(
                "SELECT n.node_id, a.kind||':'||a.key AS asset, n.role FROM anchors n JOIN assets a ON a.id=n.asset_id")
                if r["node_id"] in ids]
        return {"nodes": nodes, "edges": edges, "anchors": anchors, "coverage": self.coverage(tid)}

    def report(self, tid: str) -> str:
        o = self.overview(tid)
        t, cov = o["task"], o["coverage"]
        L = [f"# Report: {t['goal']}", "",
             f"- status: **{t['status']}** (verdict: {t['verdict'] or 'n/a'})",
             f"- intents: {o['counts']['done']} done, {o['counts']['failed']} failed",
             f"- coverage: {cov['tested']}/{cov['total']} assets tested",
             f"- tokens: {o['counts']['tokens_used']}", ""]
        with self.conn() as db:
            summ = self._task(db, tid)["summary"]
            if summ:
                L += ["## Summary", summ, ""]
            fs = list(db.execute("SELECT * FROM nodes WHERE task_id=? AND type='finding' "
                                      "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
                                      "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END", (tid,)))
            # what a human should act on comes first. Findings the verifier REFUTED are dropped
            # entirely: they do not belong in the deliverable (see also report_json).
            review = ("inconclusive", "unverified") if self.verify_findings else ("inconclusive",)
            sections = [("## Findings", [f for f in fs if f["status"] not in (*review, "refuted")]),
                        ("## Needs manual review", [f for f in fs if f["status"] in review])]
            flat: list[Any] = []
            for i, (head, group) in enumerate(sections):
                if group or i == 0:
                    flat += [head, *(group or ["_none_"])]
            for f in flat:
                if isinstance(f, str):
                    L += ["", f] if f != "_none_" else [f]
                    continue
                b = json.loads(f["body"])
                ev, gr = b.get("evidence", []), b.get("grounded", [])
                L += ["", f"### [{f['severity'].upper()}] {f['title']}  ({f['status']}, evidence {_grounding(gr)})",
                      f"Assets: {', '.join(self._anchored(db, f['id'])) or '-'}", ""]
                if b.get("impact"):
                    L += ["**Impact**", "", b["impact"], ""]
                v = b.get("verification")
                if v:
                    L += [f"**Verification: {f['status']}**", "", v["reason"], ""]
                    L += [f"> {'' if ok else '[UNGROUNDED] '}{e}" for e, ok in zip(v["evidence"], v["grounded"])]
                    L += [""] if v["evidence"] else []
                L += ["**Description**", "", b.get("description", ""), ""]
                if b.get("poc"):
                    # PoC is free text (reproduction steps/commands), fenced so commands stay verbatim.
                    L += ["**PoC**", "", "```", b["poc"], "```", ""]
                if b.get("remediation"):
                    L += ["**Remediation**", "", b["remediation"], ""]
                L += [f"**Evidence** ({sum(gr)}/{len(ev)} grounded in recorded tool output):"]
                L += [f"> {'[UNGROUNDED] ' if gr and not gr[i] else ''}{e}" for i, e in enumerate(ev)]
            L += ["", "## Facts"]
            L += [f"- {r['title']}" for r in db.execute(
                "SELECT title FROM nodes WHERE task_id=? AND type='fact' ORDER BY created", (tid,))] or ["_none_"]
            L += ["", "## Exploration lineage"]
            for r in db.execute("SELECT * FROM nodes WHERE task_id=? AND type='intent' ORDER BY created", (tid,)):
                L.append(f"- [{r['status']}] {r['title']} — {json.loads(r['body']).get('summary', '')}")
        return "\n".join(L) + "\n"

    def report_json(self, tid: str) -> dict:
        """The same content as report(), as structured JSON: task meta, counts, coverage, summary,
        severity-ordered findings (each with its full evidence quotes and per-quote grounded flags),
        facts and the exploration lineage. Unlike the markdown report -- whose embedded evidence can
        contain non-printable bytes and trips curl's binary-output guard -- JSON escapes those, so
        this is safe to print straight to a terminal while still carrying every quote."""
        counts, cov = self.state(tid), self.coverage(tid)
        with self.conn() as db:
            t = self._task(db, tid)
            findings = []
            # refuted findings are left out of the deliverable (as in report()); the live /findings
            # endpoint still shows them for anyone watching a run.
            for f in db.execute("SELECT * FROM nodes WHERE task_id=? AND type='finding' AND status<>'refuted' "
                                     "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
                                     "WHEN 'medium' THEN 2 WHEN 'low' THEN 3 ELSE 4 END, created", (tid,)):
                b = json.loads(f["body"])
                ev, gr = b.get("evidence", []), b.get("grounded", [])
                findings.append({
                    "id": f["id"], "title": f["title"], "severity": f["severity"], "status": f["status"],
                    "grounding": _grounding(gr), "assets": self._anchored(db, f["id"]),
                    "description": b.get("description", ""), "impact": b.get("impact", ""),
                    "poc": b.get("poc", ""), "remediation": b.get("remediation", ""),
                    "verification": b.get("verification"),
                    "evidence": [{"quote": e, "grounded": bool(gr[i]) if i < len(gr) else None}
                                 for i, e in enumerate(ev)],
                    "evidence_count": len(ev), "grounded_count": sum(1 for g in gr if g)})
            facts = [r["title"] for r in db.execute(
                "SELECT title FROM nodes WHERE task_id=? AND type='fact' ORDER BY created", (tid,))]
            lineage = [{"id": r["id"], "status": r["status"], "title": r["title"],
                        "summary": json.loads(r["body"]).get("summary", "")}
                       for r in db.execute(
                           "SELECT * FROM nodes WHERE task_id=? AND type='intent' ORDER BY created", (tid,))]
            summary = t["summary"]
        return {
            "task": {"id": tid, "goal": t["goal"], "status": t["status"], "verdict": t["verdict"] or None},
            "counts": {"intents_done": counts["done"], "intents_failed": counts["failed"],
                       "tokens_used": counts["tokens_used"]},
            "coverage": {"tested": cov["tested"], "total": cov["total"], "untested": cov["untested"]},
            "summary": summary,
            "findings": findings,
            "facts": facts,
            "exploration_lineage": lineage,
        }
