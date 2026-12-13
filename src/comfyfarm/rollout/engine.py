"""Rollout engine (docs/design/07 'Rollout algorithm', contract §7).

Per worker: maintenance on → drained (ledger and worker queue empty, twice, and once more right before the restart)
→ assignment change → restart via the instance's backend → seen **down** (else the restart did nothing) → up with the
new argv (`match`) → verify → maintenance restored. On failure after the assignment changed: revert that worker only
(old profile, restart, `match`); it stays in maintenance. The first failure stops new steps (canary stop); steps
already running finish; the rest are skipped.

State lives in the ledger (`rollouts`, `rollout_steps`), so the dashboard shows it and a router restart cannot lose
it: a rollout found running at start is marked `interrupted` (its workers stay in maintenance) until an admin resumes
or aborts it — and so is a rollout whose driver fails (database busy or gone): it is never picked up again on its own.
Resuming re-runs unfinished steps from the top; a worker already running the target is not restarted; a step caught
while reverting finishes its revert (never forward), and a failure already recorded keeps new steps from starting.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import re
import time

import httpx

from ..adapter.comfy import QUERY_TIMEOUT, classify_exception
from ..core import jobs as jobsvc
from ..db import Busy, BusyLog
from . import backends as be
from . import render as rd

log = logging.getLogger(__name__)

DEFAULTS = {"drain_timeout": 0, "observe_timeout": None, "start_timeout": 900, "verify_timeout": 120, "smoke": False}
FINAL = ("done", "failed", "reverted", "revert_failed", "skipped")
REFILL_DELAY = 4.0             # after a worker returns, before the next leaves: capacity never dips below the window
STATUS_EVERY = 5.0             # backend.status (an ssh call) at most this often per instance
CRASH_RESTARTS = 3             # automatic restarts while waiting for the worker = it dies as it starts: stop waiting
HEARTBEAT = 240.0              # log line while a drain waits (log-based suppression windows must not expire)
QUICK_DRAIN = 10.0             # the re-check under the startup lock gives up this soon (and lets the lock go)
BAD = ("failed", "reverted", "revert_failed")
BROKEN_WORKFLOW = {"1": {"class_type": "ComfyFarmVerifyNoSuchNode", "inputs": {}}}
SMOKE_WORKFLOW = {"1": {"class_type": "EmptyImage", "inputs": {"width": 64, "height": 64, "batch_size": 1, "color": 0}},
                  "2": {"class_type": "PreviewImage", "inputs": {"images": ["1", 0]}}}


FETCH_TIMEOUT = 3 * 3600.0          # copies of a target's artifacts (a large venv over a slow link)


def copy_detail(st: dict) -> str:
    """'copying 2 of 3 · 4.1/9.8 GB' — the rollout step's detail while the host copies."""
    left = {k: v for k, v in (st or {}).items() if v.get("state") != "present"}
    got = sum(v.get("bytes") or 0 for v in left.values())
    total = sum(v.get("total") or 0 for v in left.values())
    return (f"copying {len(left)} of {len(st or {})} artifact(s)" + (f" · {got / 2**30:.1f}/{total / 2**30:.1f} GB"
                                                                      if total else "") + " — the worker keeps working")


class StepFailed(Exception):
    pass


class Aborted(Exception):
    pass


audit_log = logging.getLogger("comfyfarm.audit")


async def audit(c, actor: str, action: str, target: str | None, **detail):
    """One audit entry. A request that came with an API token records which one (docs/design/19, D-59)."""
    from ..identity import current_token
    if (tok := current_token.get()) is not None:
        detail.setdefault("token", tok)
    await c.execute("INSERT INTO audit_log(actor, action, target, detail) VALUES ($1, $2, $3, $4)", actor, action, target, detail)
    # the router's log tells what happened too (QA: it held a setup code and request lines, no events); who, what, on
    # what — the detail stays in the ledger
    audit_log.info("%s: %s%s", actor, action, f" {target}" if target else "")


async def profile_doc(c, profile_id: int) -> dict | None:
    r = await c.fetchrow("SELECT * FROM profiles WHERE id = $1", profile_id)
    return None if r is None else {k: r[k] for k in ("name", "core", "venv", "nodes", "frontend", "flags", "env")} | {"id": r["id"]}


class Engine:
    def __init__(self, router):
        self.r = router
        self.db, self.s = router.db, router.s
        self.busy = BusyLog(log, "rollout")
        self.make_backend = functools.partial(be.make, keys_dir=self.s.keys_dir)     # tests replace it
        self.poll = 1.0                                  # probe interval while watching a restart
        self.fetch_poll = 5.0                            # asking a host how its copies come along (docs/design/16)
        self.start_lock = asyncio.Lock()                 # startups are serialised (shared storage, D: docs/design/07)
        self.current: int | None = None
        self._status_at: dict[str, float] = {}
        self._status: dict[str, dict | None] = {}
        self.resets: dict[int, dict] = {}                # worker id → its force reset (D-53), shown for an hour after
        self.reset_tasks: dict[int, asyncio.Task] = {}
        self.http = httpx.AsyncClient(timeout=QUERY_TIMEOUT)

    # ---- loop ---------------------------------------------------------------------------------------------------
    # an abort under way when it was interrupted says so: "interrupted" alone would lose it, and whoever resumes on its own
    # (a release, design 20) must not undo a person's abort
    WHILE_ABORTING = " (while aborting)"
    INTERRUPT_SQL = ("UPDATE rollouts SET status = 'interrupted', error = $2 || CASE WHEN status = 'aborting' THEN "
                     "' (while aborting)' ELSE '' END WHERE status IN ('running', 'aborting') AND ($1::bigint IS NULL OR id = $1) "
                     "RETURNING id, error")

    def notify_interrupted(self, rows):
        n = getattr(self.r, "notifier", None)
        for r in rows if n is not None else ():
            n.emit("rollout.interrupted", f"rollout #{r['id']} interrupted — {r['error']}; its workers stay in maintenance "
                   "until it is resumed or aborted", rollout=r["id"])

    async def interrupt_leftovers(self):
        """At start: a rollout that was running belongs to no task any more."""
        async with self.db.conn() as c:
            rows = await c.fetch(self.INTERRUPT_SQL, None, "router restarted during the rollout")
        if rows:
            log.warning("rollout interrupted by a router restart; its workers stay in maintenance until resumed or aborted")
        self.notify_interrupted(rows)

    async def interrupt(self, rid: int, why: str):
        async with self.db.conn() as c:
            async with c.transaction():
                rows = await c.fetch(self.INTERRUPT_SQL, rid, why)
                if rows:
                    await audit(c, "rollout engine", "rollout interrupted", f"rollout #{rid}", error=rows[0]["error"])
        self.notify_interrupted(rows)

    async def run(self):
        await self.interrupt_leftovers()
        halted: dict[int, str] = {}     # drives that failed, not yet marked interrupted (the ledger may be what failed)
        while True:
            try:
                for rid, why in list(halted.items()):
                    await self.interrupt(rid, why)
                    del halted[rid]
                async with self.db.conn() as c:
                    rid = await c.fetchval("SELECT id FROM rollouts WHERE status IN ('running', 'aborting') ORDER BY id LIMIT 1")
                if rid is not None:
                    self.current = rid
                    try:
                        await self.drive(rid)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        # like a router restart (D-38): the step tasks went with the driver; never drive it again on
                        # our own — a step caught mid-restart has an unknown outcome and a person decides
                        log.exception("rollout #%s: the engine failed; interrupted until resumed or aborted", rid)
                        halted[rid] = f"engine error during the rollout: {type(e).__name__}: {e}"[:500]
                    finally:
                        self.current = None
            except asyncio.CancelledError:
                raise
            except Busy as e:
                self.busy(e)
            except Exception:
                log.exception("rollout loop failed")
            await asyncio.sleep(1.0)

    async def stop(self):
        for t in list(self.reset_tasks.values()):
            t.cancel()
        await self.http.aclose()

    # ---- force reset (D-53) ----------------------------------------------------------------------------------------
    # A worker too busy to answer (a workflow that swaps the host to a crawl) can neither cancel its job nor drain for
    # a rollout's restart: its jobs end in the ledger at once, and its ComfyUI is restarted through the host's agent,
    # which does not need ComfyUI to answer. The restart ends whatever ComfyUI held — the job, its queue, RAM, VRAM.
    RESET_DOWN = 300.0      # seconds to see it go down (a unit's stop may wait TimeoutStopSec before it kills)
    RESET_UP = 900.0        # and to come back (a first start loads node packs)

    async def reset_preview(self, worker_id: int) -> dict:
        async with self.db.conn() as c:
            w = await c.fetchrow("SELECT w.id, w.name, w.base_url, w.maintenance, i.instance, i.restart_backend, i.restart_config "
                                 "FROM workers w LEFT JOIN instances i ON i.worker_id = w.id "
                                 "WHERE w.id = $1 AND w.deleted_at IS NULL", worker_id)
            if w is None:
                raise LookupError(f"no worker {worker_id}")
            jobs = [dict(r) for r in await c.fetch(
                "SELECT prompt_id::text, owner, status, title FROM jobs WHERE worker_id = $1 "
                "AND status IN ('dispatching', 'running', 'cancelling') ORDER BY id", worker_id)]
            rollout = await c.fetchval("SELECT s.rollout_id FROM rollout_steps s JOIN rollouts r ON r.id = s.rollout_id "
                                       "WHERE s.worker_id = $1 AND r.status IN ('running', 'aborting', 'interrupted') AND s.status NOT IN "
                                       "('done', 'failed', 'reverted', 'revert_failed', 'skipped') LIMIT 1", worker_id)
        w = dict(w)
        manual = (w["restart_backend"] or "manual") == "manual"
        return {"worker": w["name"], "instance": w["instance"], "backend": w["restart_backend"], "jobs": jobs,
                "rollout": rollout, "running": self.resets.get(worker_id, {}).get("state") in ("restarting", "down", "starting"),
                "command": (f"systemctl restart comfyfarm@{w['instance']}  (on its host, or however it is run there)"
                            if manual and w["instance"] else None), "_row": w}

    async def force_reset(self, worker_id: int, actor: str) -> dict:
        p = await self.reset_preview(worker_id)
        w = p.pop("_row")
        if w["instance"] is None:
            raise ValueError("this worker has no instance (Rollout → Instances): there is nothing to restart it through")
        if p["running"]:
            raise ValueError("a reset of this worker is under way")
        lift = False
        async with self.db.conn() as c:
            async with c.transaction():
                for j in p["jobs"]:
                    jid = await c.fetchval("SELECT id FROM jobs WHERE prompt_id = $1::uuid", j["prompt_id"])
                    await jobsvc.transition(c, jid, "cancelled", ("dispatching", "running", "cancelling"),
                                            f"force reset of {w['name']} by {actor}",
                                            error=jobsvc.error_doc("force_reset", f"cancelled: {actor} reset the worker"))
                # no new job while it restarts; lifted again when it answers — unless it was in maintenance already, or
                # a rollout on this worker owns the flag (it restores it as it found it, D-46)
                if not w["maintenance"] and p["rollout"] is None:
                    await c.execute("UPDATE workers SET maintenance = true WHERE id = $1", worker_id)
                    lift = True
                await audit(c, actor, "worker reset", w["name"], cancelled=[j["prompt_id"] for j in p["jobs"]],
                            backend=w["restart_backend"], maintenance_lifted_after=lift)
        self.resets[worker_id] = {"state": "restarting", "at": time.time(), "detail": f"via {w['restart_backend']}",
                                  "command": p["command"], "cancelled": len(p["jobs"])}
        self.reset_tasks[worker_id] = asyncio.create_task(self._reset(worker_id, w, lift, actor))
        return {**p, "cancelled": p["jobs"], "maintenance": "on until it answers" if lift else "as it was"}

    async def _reset(self, worker_id: int, w: dict, lift: bool, actor: str):
        st = self.resets[worker_id]
        def say(state, detail):
            st.update(state=state, detail=detail, at=time.time())
            log.info("reset of %s: %s — %s", w["name"], state, detail)
        try:
            backend = self.make_backend(w["restart_backend"] or "manual", w["restart_config"] or {})
            ok, detail = await backend.restart(w["instance"])
            if not ok:
                return say("failed", f"the restart was refused: {detail}")
            say("down", f"waiting for it to stop ({detail})")
            t0, dead = time.monotonic(), 0
            limit = max(self.RESET_DOWN, getattr(backend, "observe_timeout", 0) or 0)
            while dead < 2:
                if time.monotonic() - t0 > limit:
                    return say("failed", f"not seen going down within {limit:.0f} s — the restart did nothing visible; "
                                         f"look at the host (logs/{w['instance']}.log in the service account's home)")
                dead = dead + 1 if await self.alive(w["base_url"]) == "dead" else 0
                await asyncio.sleep(self.poll)
            say("starting", "stopped; waiting for it to come back")
            t0 = time.monotonic()
            while await self.alive(w["base_url"]) != "up":
                if time.monotonic() - t0 > self.RESET_UP:
                    return say("failed", f"did not come back within {self.RESET_UP:.0f} s — "
                                         f"logs/{w['instance']}.log in the service account's home")
                await asyncio.sleep(self.poll)
            async with self.db.conn() as c:
                if lift:
                    await c.execute("UPDATE workers SET maintenance = false WHERE id = $1", worker_id)
                    await audit(c, actor, "maintenance off", w["name"], after="reset")
            say("done", "restarted" + ("; back in service" if lift else ""))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("reset of %s failed", w["name"])
            say("failed", f"{type(e).__name__}: {e}")
        finally:
            self.reset_tasks.pop(worker_id, None)

    def reset_view(self, worker_id: int) -> dict | None:
        r = self.resets.get(worker_id)
        if r is None or (r["state"] in ("done", "failed") and time.time() - r["at"] > 3600):
            return None
        return {k: r[k] for k in ("state", "detail", "at", "command", "cancelled") if k in r}

    # ---- one rollout ------------------------------------------------------------------------------------------
    async def drive(self, rid: int):
        async with self.db.conn() as c:
            ro = await c.fetchrow("SELECT * FROM rollouts WHERE id = $1", rid)
        opts = {**DEFAULTS, **(ro["options"] or {})}
        actor = f"rollout #{rid} ({ro['created_by']})"
        active: dict[asyncio.Task, int] = {}
        try:
            await self._drive(rid, ro, opts, actor, active)
        finally:
            # cancelled (router shutting down): the step tasks go with it, as in a crash — never left running
            # unattended; their steps stay where they were and the rollout becomes 'interrupted' at the next start
            for t in active:
                t.cancel()
            await asyncio.gather(*active, return_exceptions=True)

    async def _drive(self, rid: int, ro, opts: dict, actor: str, active: dict):
        async with self.db.conn() as c:         # a failure recorded before an interruption still stops new steps
            failed = bool(await c.fetchval("SELECT count(*) FROM rollout_steps WHERE rollout_id = $1 AND status = ANY($2::text[])",
                                           rid, list(BAD)))
        last_return = 0.0
        while True:
            status = await self.status_of(rid)
            stopping = failed or status == "aborting"
            if status != "aborting" and len(active) < ro["window_size"] and \
                    (failed or time.monotonic() - last_return >= REFILL_DELAY):
                # after a failure only steps an interruption left unfinished are driven to an end (canary stop)
                step = await self.next_step(rid, set(active.values()), resumed_only=failed)
                if step is not None:
                    t = asyncio.create_task(self.run_step(step, opts, actor, lambda: self.aborting(rid)))
                    active[t] = step["id"]
                    continue
            if not active:
                async with self.db.conn() as c:
                    left = await c.fetchval("SELECT count(*) FROM rollout_steps WHERE rollout_id = $1 AND status = 'pending'", rid)
                if stopping or not left:
                    break
                await asyncio.sleep(1.0)              # nothing running, the next step waits for REFILL_DELAY
                continue
            done, _ = await asyncio.wait(active, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                active.pop(t)
                ok = t.result() if not t.cancelled() and t.exception() is None else False
                if not t.cancelled() and t.exception() is not None:
                    log.error("rollout step crashed: %r", t.exception())
                failed |= ok is False
                last_return = time.monotonic()
        await self.finish(rid, actor)

    async def status_of(self, rid: int) -> str | None:
        async with self.db.conn() as c:
            return await c.fetchval("SELECT status FROM rollouts WHERE id = $1", rid)

    async def aborting(self, rid: int) -> bool:
        return await self.status_of(rid) == "aborting"

    async def next_step(self, rid: int, running_ids: set[int], resumed_only: bool = False):
        """Among pending steps: the worker whose running job finishes soonest (`elapsed × (100 − p) / p`), idle first."""
        async with self.db.conn() as c:
            rows = await c.fetch(
                "SELECT s.*, j.started_at AS job_started, j.progress AS job_progress, w.current_job_id "
                "FROM rollout_steps s JOIN workers w ON w.id = s.worker_id LEFT JOIN jobs j ON j.id = w.current_job_id "
                "WHERE s.rollout_id = $1 AND s.status IN ('pending', 'fetching', 'draining', 'restarting', 'starting', 'verifying', 'reverting') "
                "ORDER BY s.position", rid)
        now = time.time()

        def remaining(r):
            if r["current_job_id"] is None:
                return 0.0
            st = (r["job_progress"] or {}).get("state") or {}
            p = (st.get("value") or 0) / st["max"] if isinstance(st, dict) and st.get("max") else 0
            if p <= 0 or r["job_started"] is None:
                return 1e9
            elapsed = now - r["job_started"].timestamp()
            return elapsed * (1 - p) / p
        # unfinished steps of an interrupted run come first (their worker is already in maintenance)
        cands = [r for r in rows if r["id"] not in running_ids]
        resumed = [r for r in cands if r["status"] != "pending"]
        if resumed:
            return dict(resumed[0])
        if resumed_only:
            return None
        cands = sorted(cands, key=lambda r: (remaining(r), r["position"]))
        return dict(cands[0]) if cands else None

    async def finish(self, rid: int, actor: str):
        async with self.db.conn() as c:
            async with c.transaction():
                aborting = await c.fetchval("SELECT status FROM rollouts WHERE id = $1", rid) == "aborting"
                await c.execute("UPDATE rollout_steps SET status = 'skipped', finished_at = now(), "
                                "detail = coalesce(detail, $2) WHERE rollout_id = $1 AND status = 'pending'",
                                rid, "aborted" if aborting else "not started: an earlier step failed")
                bad = await c.fetchval("SELECT count(*) FROM rollout_steps WHERE rollout_id = $1 AND status = ANY($2::text[])",
                                       rid, list(BAD))
                status = "aborted" if aborting else "failed" if bad else "succeeded"
                await c.execute("UPDATE rollouts SET status = $2, finished_at = now() WHERE id = $1", rid, status)
                await audit(c, actor, f"rollout {status}", f"rollout #{rid}")
                bad_steps = await c.fetch("SELECT w.name, s.status, s.error FROM rollout_steps s JOIN workers w ON "
                                          "w.id = s.worker_id WHERE s.rollout_id = $1 AND s.status = ANY($2::text[]) "
                                          "ORDER BY s.id", rid, list(BAD))
                release = await c.fetchval("SELECT release_id FROM rollouts WHERE id = $1", rid)
                done = await c.fetch("SELECT w.id, w.group_id, w.kind FROM rollout_steps s JOIN workers w ON w.id = s.worker_id "
                                     "WHERE s.rollout_id = $1 AND s.status = 'done' ORDER BY s.id", rid)
                groups = list(dict.fromkeys(r["group_id"] for r in done if r["group_id"] is not None))
                # the UI worker's node definitions stand in for groups without GPU workers: they changed with it
                if any(r["kind"] == "ui" for r in done):
                    groups += [r["group_id"] for r in await c.fetch(
                        "SELECT group_id FROM object_info_snapshots WHERE source LIKE 'ui:%'") if r["group_id"] not in groups]
        refresh = getattr(self.r, "refresh_snapshot", None)       # set by the API module
        # node definitions may have changed: read once, after the rollout (D-20), from the workers it just saw start —
        # the health monitor may not have seen them back yet
        verified = [r["id"] for r in done]
        for gid in groups if refresh else []:
            try:
                if await refresh(gid, prefer=verified) is None:
                    log.warning("rollout #%s: the node definitions of group %s could not be read (no worker of it "
                                "answered) — they are read again when the editor next asks and one does", rid, gid)
            except Exception as e:
                log.warning("object_info refresh after rollout failed: %s", type(e).__name__)
        log.info("rollout #%s %s", rid, status)
        n = getattr(self.r, "notifier", None)
        if n is not None:
            why = "; ".join(f"{b['name']} {b['status']}: {b['error'] or ''}".strip() for b in bad_steps)[:500]
            n.emit("rollout." + status, f"rollout #{rid} {status}" + (f" — {why}" if why else ""), rollout=rid,
                   **({"release": release} if release else {}))

    # ---- one worker ---------------------------------------------------------------------------------------------
    async def set_step(self, sid: int, status: str, detail: str | None = None, error: str | None = None):
        async with self.db.conn() as c:
            await c.execute("UPDATE rollout_steps SET status = $2, detail = $3, error = coalesce($4, error), "
                            "started_at = coalesce(started_at, now()), "
                            "finished_at = CASE WHEN $2 = ANY($5::text[]) THEN now() ELSE finished_at END WHERE id = $1",
                            sid, status, detail, error, list(FINAL))

    async def load(self, step: dict):
        async with self.db.conn() as c:
            w = await c.fetchrow("SELECT * FROM workers WHERE id = $1", step["worker_id"])
            inst = await c.fetchrow("SELECT * FROM instances WHERE worker_id = $1", step["worker_id"])
            to = await profile_doc(c, step["to_profile_id"])
            frm = await profile_doc(c, step["from_profile_id"]) if step["from_profile_id"] else None
        if inst is None:
            raise StepFailed("the worker has no instance configuration")
        return dict(w), dict(inst), to, frm

    async def run_step(self, step: dict, opts: dict, actor: str, aborting) -> bool:
        """True if the worker ended on the target profile."""
        sid = step["id"]
        try:
            w, inst, to, frm = await self.load(step)
        except StepFailed as e:
            await self.set_step(sid, "failed", error=str(e))
            return False
        backend = self.make_backend(inst["restart_backend"], inst["restart_config"])
        if step["status"] == "reverting":          # interrupted mid-revert: finish the revert, never go forward (D-38)
            await self.revert(sid, backend, inst, w, frm, opts, actor, step.get("error") or "interrupted while reverting")
            return False
        # interrupted after the drain: the assignment may have changed and a restart was under way — a failure reverts,
        # and an abort lets it finish (as for any restart under way)
        changed = step["status"] in ("restarting", "starting", "verifying")
        if not changed and step["status"] in ("pending", "fetching"):
            # the target's artifacts copied to a host that keeps copies, before it is drained: it keeps taking jobs
            # while they come, and is out of service for the restart only. Nothing about the worker changed yet.
            try:
                await self.prefetch(sid, backend, inst, rd.build(to, inst), opts, aborting)
            except Aborted:
                await self.set_step(sid, "skipped", "aborted while copying the artifacts")
                return True
            except (StepFailed, be.BackendError) as e:
                log.warning("rollout step on %s: copies failed: %s", w["name"], e)
                await self.set_step(sid, "failed", error=f"copies of the artifacts: {e}")
                return False
        if changed:
            async def aborting():
                return False
        try:
            async with self.db.conn() as c:
                async with c.transaction():
                    was = await c.fetchval("UPDATE rollout_steps SET was_maintenance = coalesce(was_maintenance, $2) "
                                           "WHERE id = $1 RETURNING was_maintenance", sid, w["maintenance"])
                    if not w["maintenance"]:
                        await c.execute("UPDATE workers SET maintenance = true WHERE id = $1", w["id"])
                        await audit(c, actor, "maintenance on", w["name"])
            if not changed:                # a resumed step keeps its status: an abort must not treat it as draining
                await self.set_step(sid, "draining", "waiting for the running job")
            await asyncio.sleep(self.s.dispatch_period + 1.0)          # a claim in flight must land before we look
            while True:
                await self.drain(w, opts, aborting)
                async with self.start_lock:                            # startups one at a time
                    # once more, right before the restart (an abort while queued on the lock counts too); a job that
                    # slipped in sends the step back to draining without holding the lock
                    if not await self.drain(w, opts, aborting, quick=True):
                        await self.set_step(sid, step["status"] if changed else "draining",
                                            "a job arrived right before the restart; waiting again")
                        continue
                    target = rd.build(to, inst)
                    if (await self.argv(w["base_url"]) == target["argv"][1:] and inst["profile_id"] == to["id"]
                            and not opts.get("restart")):
                        await self.set_step(sid, "starting", "already running the target")
                    else:
                        await self.set_step(sid, "restarting", f"via {inst['restart_backend']}")
                        await self.assign(inst, to, actor)
                        changed = True
                        await self.restart(backend, inst, w, opts)
                        await self.set_step(sid, "starting", "waiting for the new version")
                        await self.wait_match(backend, inst, w, target, opts)
                break
            await self.set_step(sid, "verifying")
            await self.verify(w, opts)
            async with self.db.conn() as c:
                async with c.transaction():
                    await c.execute("UPDATE workers SET maintenance = $2 WHERE id = $1", w["id"], was)
                    if not was:
                        await audit(c, actor, "maintenance off", w["name"])
            # D-46: maintenance is restored as it was — one left by an earlier failed rollout too. Say so: a worker that
            # passed its rollout but takes no jobs looks finished (field, dev.24: three hours without jobs)
            await self.set_step(sid, "done", f"running {to['name']}" + ("; still in maintenance as before the rollout: it "
                                "takes no jobs until maintenance is turned off" if was else ""))
            self.r.dispatcher.wake.set()
            return True
        except Aborted:
            await self.undrain(w, sid, actor)
            await self.set_step(sid, "skipped", "aborted before the restart")
            return True                                                 # not a failure
        except (StepFailed, be.BackendError, Exception) as e:     # unexpected errors too: never leave a step half-done
            if not isinstance(e, (StepFailed, be.BackendError)):
                log.exception("rollout step on %s crashed", w["name"])
                e = StepFailed(f"internal error: {type(e).__name__}: {e}")
            log.warning("rollout step on %s failed: %s", w["name"], e)
            if not changed:
                await self.undrain(w, sid, actor)                       # nothing changed: back to work
                await self.set_step(sid, "failed", error=str(e))
                return False
            if frm is not None and frm["id"] == to["id"]:
                # it ran this very profile before the rollout: there is no earlier one, and restarting into it again
                # changes nothing — say so instead of "reverted"
                await self.set_step(sid, "revert_failed", f"no earlier profile to go back to: stays on {to['name']}; "
                                    "left in maintenance", error=str(e))
                return False
            await self.set_step(sid, "reverting", f"back to {frm['name'] if frm else '?'}", error=str(e))
            await self.revert(sid, backend, inst, w, frm, opts, actor, str(e))
            return False

    async def revert(self, sid: int, backend, inst: dict, w: dict, frm: dict | None, opts: dict, actor: str, why: str):
        try:
            if frm is None:
                raise StepFailed("no previous profile to return to")
            await self.assign(inst, frm, actor)
            await self.restart(backend, inst, w, opts)
            await self.wait_match(backend, inst, w, rd.build(frm, inst), opts)
            await self.set_step(sid, "reverted", f"back on {frm['name']}; left in maintenance")
        except Exception as e2:
            await self.set_step(sid, "revert_failed", "left in maintenance", error=f"{why} · revert: {type(e2).__name__}: {e2}")

    async def prefetch(self, sid: int, backend, inst: dict, render: dict, opts: dict, aborting) -> None:
        """Ask the host's agent for copies of what the render needs (docs/design/16) and follow them. An agent without
        copies — a mounted store, the UI worker container, a manual backend, older worker tools — says nothing: then
        the launcher fetches at start, if anything."""
        art = (inst.get("paths") or {}).get("art") or ""
        names = [f"{m.group(1)}/{m.group(2)}" for r in render.get("require", [])
                 if (m := re.fullmatch(re.escape(art) + r"/(core|venv|nodes|frontend)/([^/]+)/READY", r))]
        if not art or not names:
            return
        st = await backend.fetch(names, state=True)
        if st is None or all(v.get("state") == "present" for v in st.values()):
            return
        await backend.fetch(names)
        deadline = time.monotonic() + opts.get("fetch_timeout", FETCH_TIMEOUT)
        while True:
            await self.set_step(sid, "fetching", copy_detail(st))
            if await aborting():
                raise Aborted()
            await asyncio.sleep(self.fetch_poll)
            st = await backend.fetch(names, state=True) or {}
            if all(v.get("state") == "present" for v in st.values()):
                return
            if failed := [(k, v) for k, v in st.items() if v.get("state") == "failed"]:
                raise StepFailed(f"copying {failed[0][0]} failed: {failed[0][1].get('error') or '?'}")
            if any(v.get("state") == "missing" for v in st.values()):
                await backend.fetch(names)                    # its request went without a copy (removed by hand): again
            if time.monotonic() > deadline:
                raise StepFailed(f"the copies did not arrive in {opts.get('fetch_timeout', FETCH_TIMEOUT) / 60:.0f} min")

    async def undrain(self, w: dict, sid: int, actor: str):
        async with self.db.conn() as c:
            was = await c.fetchval("SELECT was_maintenance FROM rollout_steps WHERE id = $1", sid)
            if not was:
                await c.execute("UPDATE workers SET maintenance = false WHERE id = $1", w["id"])
                await audit(c, actor, "maintenance off", w["name"])

    async def assign(self, inst: dict, profile: dict, actor: str):
        async with self.db.conn() as c:
            async with c.transaction():
                old = await c.fetchval("SELECT profile_id FROM instances WHERE worker_id = $1 FOR UPDATE", inst["worker_id"])
                await c.execute("UPDATE instances SET profile_id = $2, updated_at = now() WHERE worker_id = $1",
                                inst["worker_id"], profile["id"])
                await audit(c, actor, "assign", inst["instance"], **{"from": old, "to": profile["id"], "profile": profile["name"]})
        inst["profile_id"] = profile["id"]

    # ---- observations -----------------------------------------------------------------------------------------
    async def drain(self, w: dict, opts: dict, aborting, quick: bool = False) -> bool:
        """Ledger has no job on the worker AND the worker's own queue is empty — twice in a row (two signals with
        different lag; a job arriving late must be seen). `quick` (under the startup lock): once, and False if that
        is not seen within QUICK_DRAIN seconds — the lock is never held for a drain."""
        need, ok_streak, t0, beat = (1 if quick else 2), 0, time.monotonic(), time.monotonic()
        while True:
            if await aborting():
                raise Aborted()
            async with self.db.conn() as c:
                busy = await c.fetchval("SELECT count(*) FROM jobs WHERE worker_id = $1 AND status IN "
                                        "('dispatching', 'running', 'cancelling')", w["id"])
            empty = await self.worker_queue_empty(w["base_url"])
            ok_streak = ok_streak + 1 if (not busy and empty is not False) else 0
            if ok_streak >= need:
                return True
            if quick and time.monotonic() - t0 > QUICK_DRAIN:
                return False
            if opts["drain_timeout"] and time.monotonic() - t0 > opts["drain_timeout"]:
                raise StepFailed(f"not drained after {opts['drain_timeout']} s")
            if time.monotonic() - beat > HEARTBEAT:
                beat = time.monotonic()
                log.info("rollout: still draining %s (%d s)", w["name"], time.monotonic() - t0)
            await asyncio.sleep(2.0 if not quick else 0.5)

    async def worker_queue_empty(self, base_url: str) -> bool | None:
        """None if the worker does not answer (a dead worker has nothing running)."""
        try:
            r = await self.http.get(f"{base_url}/queue")
            q = r.json()
            return not q.get("queue_running") and not q.get("queue_pending")
        except Exception:
            return None

    async def alive(self, base_url: str) -> str:
        try:
            await self.http.get(f"{base_url}/queue")
            return "up"
        except Exception as e:
            return classify_exception(e)          # 'dead' = nothing listens, 'busy' = process there, loop blocked

    async def argv(self, base_url: str):
        try:
            return (await self.http.get(f"{base_url}/system_stats")).json()["system"]["argv"]
        except Exception:
            return None

    async def refused(self, backend, inst) -> bool:
        """ExecMainStatus "2" = the launcher refused the render. Asked at most every STATUS_EVERY seconds."""
        key = inst["instance"]
        if time.monotonic() - self._status_at.get(key, 0) < STATUS_EVERY:
            return False
        self._status_at[key] = time.monotonic()
        st = await backend.status(key)
        self._status[key] = st
        return bool(st) and str(st.get("ExecMainStatus")) == "2"

    def restarts(self, inst) -> int | None:
        """The service manager's count of automatic restarts, as last read by refused()."""
        try:
            return int((self._status.get(inst["instance"]) or {})["NRestarts"])
        except (KeyError, TypeError, ValueError):
            return None

    async def restart(self, backend, inst: dict, w: dict, opts: dict):
        ok, detail = await backend.restart(inst["instance"])
        if not ok:
            raise StepFailed(f"restart failed: {detail}")
        # the worker must be seen DOWN: a restart call that did nothing must not count (ComfyUI keeps its PID on its
        # own restart, so PIDs and uptimes prove nothing)
        limit = opts["observe_timeout"] or backend.observe_timeout
        t0, dead = time.monotonic(), 0
        while time.monotonic() - t0 < limit:
            dead = dead + 1 if await self.alive(w["base_url"]) == "dead" else 0
            if dead >= 2:
                return
            if await self.refused(backend, inst):
                raise StepFailed("the launcher refused the render (exit 2)")
            await asyncio.sleep(self.poll)
        raise StepFailed(f"the worker was not seen down within {limit:.0f} s: the restart did nothing")

    async def wait_match(self, backend, inst: dict, w: dict, render: dict, opts: dict):
        t0, last, first = time.monotonic(), None, None
        self._status.pop(inst["instance"], None)          # count from this start, not from an older reading
        while time.monotonic() - t0 < opts["start_timeout"]:
            if await self.refused(backend, inst):
                raise StepFailed("the launcher refused the render (exit 2)")
            # ComfyUI that dies as it starts is restarted by the service manager every few seconds and never answers;
            # waiting the whole start_timeout (900 s) for it only keeps the worker down longer (10-28: two copies of
            # one node pack, 48 restarts before the rollout gave up)
            n = self.restarts(inst)
            if n is not None:
                first = n if first is None or n < first else first
                if n - first >= CRASH_RESTARTS:
                    raise StepFailed(f"ComfyUI exits as it starts: restarted {n - first} times in "
                                     f"{time.monotonic() - t0:.0f} s without answering — the error is at the end of "
                                     f"logs/{inst['instance']}.log in the worker service account's home (a node pack "
                                     "that fails to load, or two copies of one pack)")
            last = await self.argv(w["base_url"])
            if last == render["argv"][1:]:
                # badge, version and jobs API current right away (a restart shorter than the health probe interval
                # leaves no failure streak behind that would make the monitor re-read them)
                caps = await self.r.adapter.capabilities(w["base_url"])
                if caps is not None:
                    caps["jobs_api"] = await self.r.adapter.supports_jobs_api(w["base_url"])
                    caps["extension"] = await self.r.adapter.worker_info(w["base_url"])
                async with self.db.conn() as c:
                    await c.execute("UPDATE workers SET capabilities = coalesce($3, capabilities) || jsonb_build_object('argv', $2::jsonb) "
                                    "WHERE id = $1", w["id"], last, caps)
                return
            await asyncio.sleep(self.poll)
        why = "never came back" if last is None else "came back with a different argv (badge: differs)"
        raise StepFailed(f"the worker {why} within {opts['start_timeout']} s")

    async def verify(self, w: dict, opts: dict):
        base, t = w["base_url"], opts["verify_timeout"]
        try:
            r = await self.http.get(f"{base}/object_info", timeout=t)
            if r.status_code != 200 or not isinstance(r.json(), dict) or not r.json():
                raise StepFailed(f"object_info answered {r.status_code}")
            # validation must work: a deliberately broken workflow is refused with 400 (P5), never queued
            r = await self.http.post(f"{base}/prompt", json={"prompt": BROKEN_WORKFLOW}, timeout=t)
            if r.status_code != 400:
                raise StepFailed(f"a broken workflow was answered {r.status_code}, not 400")
            # a custom node that fails to import does not stop ComfyUI: the worker runs, its node list is just shorter.
            # The worker extension (0.3+) names them; without it (404) or without the field there is nothing to read.
            r = await self.http.get(f"{base}/comfyfarm/info", timeout=t)
            try:
                info = r.json() if r.status_code == 200 else {}
            except ValueError:
                raise StepFailed("the worker extension's info is not JSON")
            nodes = (info if isinstance(info, dict) else {}).get("custom_nodes") or {}
            if failed := nodes.get("failed"):
                from ..hostcheck import explain
                why = nodes.get("errors") or {}
                raise StepFailed("custom nodes failed to import: " + "; ".join(
                    f"{n} ({explain(why[n])})" if why.get(n) else n for n in failed))
        except httpx.HTTPError as e:
            raise StepFailed(f"verify: {type(e).__name__}")
        if opts["smoke"]:
            import uuid
            pid = str(uuid.uuid4())
            r = await self.http.post(f"{base}/prompt", json={"prompt": SMOKE_WORKFLOW, "prompt_id": pid}, timeout=t)
            if r.status_code != 200:
                raise StepFailed(f"smoke workflow refused ({r.status_code})")
            t0 = time.monotonic()
            while time.monotonic() - t0 < t:
                h = (await self.http.get(f"{base}/history/{pid}")).json()
                if pid in h:
                    if h[pid].get("status", {}).get("status_str") == "success":
                        return
                    raise StepFailed("smoke workflow failed")
                await asyncio.sleep(1.0)
            raise StepFailed("smoke workflow did not finish")
