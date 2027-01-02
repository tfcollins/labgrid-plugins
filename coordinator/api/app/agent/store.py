"""SQLite-backed state of the lab agent: task switches, runs, step log, proposals."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any

import aiosqlite
from croniter import croniter

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_tasks (
    task_id TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    cron_expression TEXT NOT NULL,
    last_run_at REAL,
    next_run_at REAL,
    updated_by TEXT,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS agent_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    status TEXT NOT NULL,          -- pending, running, succeeded, failed, cancelled
    trigger TEXT NOT NULL,         -- scheduled, manual, approval
    triggered_by TEXT,
    proposal_id INTEGER,           -- the approved proposal an 'approval' run belongs to
    created_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    model TEXT,
    steps INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    summary TEXT,
    findings TEXT NOT NULL DEFAULT '[]',
    error_message TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_task ON agent_runs(task_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_agent_runs_status ON agent_runs(status);

CREATE TABLE IF NOT EXISTS agent_run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,            -- model, tool_call, tool_result, finding, proposal, action, error
    content TEXT NOT NULL          -- JSON object
);
CREATE INDEX IF NOT EXISTS idx_agent_run_log_run ON agent_run_log(run_id, id);

CREATE TABLE IF NOT EXISTS agent_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER REFERENCES agent_runs(id) ON DELETE SET NULL,
    task_id TEXT NOT NULL,
    action TEXT NOT NULL,
    args TEXT NOT NULL,            -- JSON object
    fingerprint TEXT NOT NULL,
    title TEXT NOT NULL,
    reason TEXT,
    risk TEXT NOT NULL,            -- safe, approval
    status TEXT NOT NULL,          -- pending, approved, applied, failed, stale, ignored, auto_applied
    created_at REAL NOT NULL,
    decided_by TEXT,
    decided_at REAL,
    result TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_proposals_status ON agent_proposals(status);
CREATE INDEX IF NOT EXISTS idx_agent_proposals_fp ON agent_proposals(fingerprint);
"""

ACTIVE_RUN_STATUSES = ("pending", "running")
# A fix with one of these statuses is already in front of an admin (or was turned
# down by one), so the same fix is not queued again.
OPEN_PROPOSAL_STATUSES = ("pending", "approved", "ignored")

_RUN_COLUMNS = (
    "id, task_id, status, trigger, triggered_by, proposal_id, created_at, started_at, "
    "finished_at, model, steps, prompt_tokens, completion_tokens, summary, findings, error_message"
)
_PROPOSAL_COLUMNS = (
    "id, run_id, task_id, action, args, fingerprint, title, reason, risk, status, created_at, "
    "decided_by, decided_at, result"
)
_TASK_COLUMNS = (
    "task_id, enabled, cron_expression, last_run_at, next_run_at, updated_by, updated_at"
)


@dataclass(frozen=True)
class AgentTaskState:
    task_id: str
    enabled: bool
    cron_expression: str
    last_run_at: float | None
    next_run_at: float | None
    updated_by: str | None
    updated_at: float | None


@dataclass(frozen=True)
class AgentRun:
    id: int
    task_id: str
    status: str
    trigger: str
    triggered_by: str | None
    proposal_id: int | None
    created_at: float
    started_at: float | None
    finished_at: float | None
    model: str | None
    steps: int
    prompt_tokens: int
    completion_tokens: int
    summary: str | None
    findings: list[dict]
    error_message: str | None


@dataclass(frozen=True)
class LogEntry:
    id: int
    run_id: int
    ts: float
    kind: str
    content: dict


@dataclass(frozen=True)
class Proposal:
    id: int
    run_id: int | None
    task_id: str
    action: str
    args: dict
    fingerprint: str
    title: str
    reason: str | None
    risk: str
    status: str
    created_at: float
    decided_by: str | None
    decided_at: float | None
    result: str | None


def fingerprint(action: str, args: dict[str, Any]) -> str:
    """Identity of one concrete fix: the action and its arguments, order-independent."""
    canonical = json.dumps({"action": action, "args": args}, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def next_run(cron_expression: str, base_time: float) -> float:
    """The first time after *base_time* the cron expression fires. Raises ValueError."""
    try:
        return float(croniter(cron_expression, base_time).get_next())
    except Exception as e:
        raise ValueError(f"invalid cron expression {cron_expression!r}: {e}") from e


def _loads(raw: str | None, fallback):
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except ValueError:
        return fallback


def _task(row) -> AgentTaskState:
    return AgentTaskState(
        task_id=row[0],
        enabled=bool(row[1]),
        cron_expression=row[2],
        last_run_at=row[3],
        next_run_at=row[4],
        updated_by=row[5],
        updated_at=row[6],
    )


def _run(row) -> AgentRun:
    return AgentRun(
        id=row[0],
        task_id=row[1],
        status=row[2],
        trigger=row[3],
        triggered_by=row[4],
        proposal_id=row[5],
        created_at=row[6],
        started_at=row[7],
        finished_at=row[8],
        model=row[9],
        steps=row[10],
        prompt_tokens=row[11],
        completion_tokens=row[12],
        summary=row[13],
        findings=_loads(row[14], []),
        error_message=row[15],
    )


def _proposal(row) -> Proposal:
    return Proposal(
        id=row[0],
        run_id=row[1],
        task_id=row[2],
        action=row[3],
        args=_loads(row[4], {}),
        fingerprint=row[5],
        title=row[6],
        reason=row[7],
        risk=row[8],
        status=row[9],
        created_at=row[10],
        decided_by=row[11],
        decided_at=row[12],
        result=row[13],
    )


class AgentStore:
    def __init__(self, db_path: str):
        self.db_path = db_path

    def _connect(self):
        return aiosqlite.connect(self.db_path)

    async def initialize(self) -> None:
        async with self._connect() as conn:
            await conn.executescript(SCHEMA_SQL)
            await conn.commit()

    # --- Tasks ---

    async def ensure_tasks(self, default_crons: dict[str, str]) -> None:
        """Create a disabled row for every task that has none; existing rows are kept."""
        async with self._connect() as conn:
            for task_id, cron in default_crons.items():
                await conn.execute(
                    "INSERT OR IGNORE INTO agent_tasks (task_id, enabled, cron_expression) "
                    "VALUES (?, 0, ?)",
                    (task_id, cron),
                )
            await conn.commit()

    async def list_tasks(self) -> list[AgentTaskState]:
        async with self._connect() as conn:
            cur = await conn.execute(f"SELECT {_TASK_COLUMNS} FROM agent_tasks ORDER BY task_id")
            return [_task(r) for r in await cur.fetchall()]

    async def get_task(self, task_id: str) -> AgentTaskState | None:
        async with self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {_TASK_COLUMNS} FROM agent_tasks WHERE task_id = ?", (task_id,)
            )
            row = await cur.fetchone()
        return _task(row) if row else None

    async def update_task(
        self,
        task_id: str,
        *,
        enabled: bool | None = None,
        cron_expression: str | None = None,
        updated_by: str | None,
    ) -> AgentTaskState | None:
        """Change the switch and/or the schedule. Raises ValueError on a bad cron."""
        existing = await self.get_task(task_id)
        if existing is None:
            return None
        now = time.time()
        cron = existing.cron_expression if cron_expression is None else cron_expression.strip()
        upcoming = next_run(cron, now)  # validates even when the task stays disabled
        is_enabled = existing.enabled if enabled is None else enabled
        async with self._connect() as conn:
            await conn.execute(
                "UPDATE agent_tasks SET enabled = ?, cron_expression = ?, next_run_at = ?, "
                "updated_by = ?, updated_at = ? WHERE task_id = ?",
                (
                    1 if is_enabled else 0,
                    cron,
                    upcoming if is_enabled else None,
                    updated_by,
                    now,
                    task_id,
                ),
            )
            await conn.commit()
        return await self.get_task(task_id)

    async def get_due_tasks(self, now: float) -> list[AgentTaskState]:
        async with self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {_TASK_COLUMNS} FROM agent_tasks "
                "WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ? "
                "ORDER BY next_run_at",
                (now,),
            )
            return [_task(r) for r in await cur.fetchall()]

    async def advance_task(self, task_id: str, now: float) -> None:
        """Record that the task fired at *now* and schedule its next time."""
        task = await self.get_task(task_id)
        if task is None:
            return
        try:
            upcoming = next_run(task.cron_expression, now) if task.enabled else None
        except ValueError:
            upcoming = None
        async with self._connect() as conn:
            await conn.execute(
                "UPDATE agent_tasks SET last_run_at = ?, next_run_at = ? WHERE task_id = ?",
                (now, upcoming, task_id),
            )
            await conn.commit()

    # --- Runs ---

    async def create_run(
        self,
        task_id: str,
        *,
        trigger: str,
        triggered_by: str | None,
        proposal_id: int | None = None,
    ) -> AgentRun:
        async with self._connect() as conn:
            cur = await conn.execute(
                "INSERT INTO agent_runs (task_id, status, trigger, triggered_by, proposal_id, "
                "created_at) VALUES (?, 'pending', ?, ?, ?, ?)",
                (task_id, trigger, triggered_by, proposal_id, time.time()),
            )
            await conn.commit()
            run_id = cur.lastrowid
        run = await self.get_run(run_id)
        assert run is not None
        return run

    async def start_run(self, run_id: int, *, model: str | None) -> bool:
        """Move a pending run to running; False when it is no longer pending."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "UPDATE agent_runs SET status = 'running', started_at = ?, model = ? "
                "WHERE id = ? AND status = 'pending'",
                (time.time(), model, run_id),
            )
            await conn.commit()
            return cur.rowcount == 1

    async def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        summary: str | None = None,
        error_message: str | None = None,
        steps: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        findings: list[dict] | None = None,
    ) -> bool:
        """Close a run that is still open; False when it was already closed."""
        placeholders = ",".join("?" for _ in ACTIVE_RUN_STATUSES)
        async with self._connect() as conn:
            cur = await conn.execute(
                "UPDATE agent_runs SET status = ?, finished_at = ?, summary = ?, "
                "error_message = ?, steps = ?, prompt_tokens = ?, completion_tokens = ?, "
                f"findings = ? WHERE id = ? AND status IN ({placeholders})",
                (
                    status,
                    time.time(),
                    summary,
                    error_message,
                    steps,
                    prompt_tokens,
                    completion_tokens,
                    json.dumps(findings or []),
                    run_id,
                    *ACTIVE_RUN_STATUSES,
                ),
            )
            await conn.commit()
            return cur.rowcount == 1

    async def fail_interrupted_runs(self) -> int:
        """Runs still open when the API stopped can never finish; close them."""
        async with self._connect() as conn:
            cur = await conn.execute(
                "UPDATE agent_runs SET status = 'failed', finished_at = ?, "
                "error_message = 'interrupted by an API restart' "
                "WHERE status IN ('pending', 'running')",
                (time.time(),),
            )
            await conn.commit()
            return cur.rowcount

    async def get_run(self, run_id: int) -> AgentRun | None:
        async with self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {_RUN_COLUMNS} FROM agent_runs WHERE id = ?", (run_id,)
            )
            row = await cur.fetchone()
        return _run(row) if row else None

    async def list_runs(
        self, *, task_id: str | None = None, limit: int = 50, offset: int = 0
    ) -> tuple[list[AgentRun], int]:
        where, params = ("", [])
        if task_id:
            where, params = (" WHERE task_id = ?", [task_id])
        async with self._connect() as conn:
            cur = await conn.execute(f"SELECT COUNT(*) FROM agent_runs{where}", params)
            total = (await cur.fetchone())[0]
            cur = await conn.execute(
                f"SELECT {_RUN_COLUMNS} FROM agent_runs{where} ORDER BY id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            )
            return [_run(r) for r in await cur.fetchall()], total

    async def last_task_run(self, task_id: str) -> AgentRun | None:
        """The task's newest run of its own; the check after an approved fix is not one."""
        async with self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {_RUN_COLUMNS} FROM agent_runs WHERE task_id = ? "
                "AND trigger != 'approval' ORDER BY id DESC LIMIT 1",
                (task_id,),
            )
            row = await cur.fetchone()
            return _run(row) if row else None

    async def has_active_run(self, task_id: str) -> bool:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT 1 FROM agent_runs WHERE task_id = ? AND trigger != 'approval' "
                "AND status IN ('pending', 'running') LIMIT 1",
                (task_id,),
            )
            return await cur.fetchone() is not None

    async def prune_runs(self, *, before: float) -> int:
        """Delete finished runs created before *before*, with their log."""
        async with self._connect() as conn:
            await conn.execute("PRAGMA foreign_keys = ON")
            cur = await conn.execute(
                "DELETE FROM agent_runs WHERE created_at < ? "
                "AND status NOT IN ('pending', 'running')",
                (before,),
            )
            await conn.commit()
            return cur.rowcount

    # --- Step log ---

    async def append_log(self, run_id: int, kind: str, content: dict) -> int:
        async with self._connect() as conn:
            cur = await conn.execute(
                "INSERT INTO agent_run_log (run_id, ts, kind, content) VALUES (?, ?, ?, ?)",
                (run_id, time.time(), kind, json.dumps(content, default=str)),
            )
            await conn.commit()
            return cur.lastrowid

    async def get_log(self, run_id: int, *, after: int = 0) -> list[LogEntry]:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT id, run_id, ts, kind, content FROM agent_run_log "
                "WHERE run_id = ? AND id > ? ORDER BY id",
                (run_id, after),
            )
            rows = await cur.fetchall()
        return [
            LogEntry(id=r[0], run_id=r[1], ts=r[2], kind=r[3], content=_loads(r[4], {}))
            for r in rows
        ]

    # --- Proposals ---

    async def create_proposal(
        self,
        *,
        run_id: int | None,
        task_id: str,
        action: str,
        args: dict,
        title: str,
        reason: str | None,
        risk: str,
        status: str = "pending",
        result: str | None = None,
    ) -> tuple[Proposal, bool]:
        """Record a fix. Returns the existing one (and False) when the same fix is already open."""
        fp = fingerprint(action, args)
        placeholders = ",".join("?" for _ in OPEN_PROPOSAL_STATUSES)
        async with self._connect() as conn:
            await conn.execute("BEGIN IMMEDIATE")
            cur = await conn.execute(
                f"SELECT {_PROPOSAL_COLUMNS} FROM agent_proposals "
                f"WHERE fingerprint = ? AND status IN ({placeholders}) ORDER BY id DESC LIMIT 1",
                (fp, *OPEN_PROPOSAL_STATUSES),
            )
            row = await cur.fetchone()
            if row is not None:
                await conn.rollback()
                return _proposal(row), False
            cur = await conn.execute(
                "INSERT INTO agent_proposals (run_id, task_id, action, args, fingerprint, title, "
                "reason, risk, status, created_at, result) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    task_id,
                    action,
                    json.dumps(args, sort_keys=True, default=str),
                    fp,
                    title,
                    reason,
                    risk,
                    status,
                    time.time(),
                    result,
                ),
            )
            await conn.commit()
            proposal_id = cur.lastrowid
        proposal = await self.get_proposal(proposal_id)
        assert proposal is not None
        return proposal, True

    async def find_open_proposal(self, fp: str) -> Proposal | None:
        """The pending, approved or ignored proposal for this exact fix, if there is one."""
        placeholders = ",".join("?" for _ in OPEN_PROPOSAL_STATUSES)
        async with self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {_PROPOSAL_COLUMNS} FROM agent_proposals "
                f"WHERE fingerprint = ? AND status IN ({placeholders}) ORDER BY id DESC LIMIT 1",
                (fp, *OPEN_PROPOSAL_STATUSES),
            )
            row = await cur.fetchone()
        return _proposal(row) if row else None

    async def get_proposal(self, proposal_id: int) -> Proposal | None:
        async with self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {_PROPOSAL_COLUMNS} FROM agent_proposals WHERE id = ?", (proposal_id,)
            )
            row = await cur.fetchone()
        return _proposal(row) if row else None

    async def list_proposals(
        self, *, status: str | None = None, limit: int = 200
    ) -> list[Proposal]:
        where, params = ("", [])
        if status:
            where, params = (" WHERE status = ?", [status])
        async with self._connect() as conn:
            cur = await conn.execute(
                f"SELECT {_PROPOSAL_COLUMNS} FROM agent_proposals{where} ORDER BY id DESC LIMIT ?",
                [*params, limit],
            )
            return [_proposal(r) for r in await cur.fetchall()]

    async def count_proposals(self, status: str) -> int:
        async with self._connect() as conn:
            cur = await conn.execute(
                "SELECT COUNT(*) FROM agent_proposals WHERE status = ?", (status,)
            )
            return (await cur.fetchone())[0]

    async def fail_interrupted_proposals(self) -> int:
        """Approvals the API was stopped in the middle of: nothing will finish them.

        Whether the fix reached the lab is unknown, so they are closed as
        failed with that said, which also lets the fix be proposed afresh.
        """
        async with self._connect() as conn:
            cur = await conn.execute(
                "UPDATE agent_proposals SET status = 'failed', result = ? "
                "WHERE status = 'approved'",
                (
                    "interrupted by an API restart before the result was recorded; "
                    "it may or may not have been applied, check the lab",
                ),
            )
            await conn.commit()
            return cur.rowcount

    async def set_proposal_status(
        self,
        proposal_id: int,
        status: str,
        *,
        expect: tuple[str, ...],
        decided_by: str | None = None,
        result: str | None = None,
        clear_decision: bool = False,
    ) -> bool:
        """Move a proposal to *status* only from one of *expect*; False when it was elsewhere.

        The check and the change are one statement, so two admins approving the
        same fix at once cannot both win.
        """
        placeholders = ",".join("?" for _ in expect)
        sets = ["status = ?"]
        params: list[Any] = [status]
        if decided_by is not None:
            sets += ["decided_by = ?", "decided_at = ?"]
            params += [decided_by, time.time()]
        if result is not None:
            sets.append("result = ?")
            params.append(result)
        if clear_decision:
            sets += ["decided_by = NULL", "decided_at = NULL", "result = NULL"]
        async with self._connect() as conn:
            cur = await conn.execute(
                f"UPDATE agent_proposals SET {', '.join(sets)} "
                f"WHERE id = ? AND status IN ({placeholders})",
                [*params, proposal_id, *expect],
            )
            await conn.commit()
            return cur.rowcount == 1
