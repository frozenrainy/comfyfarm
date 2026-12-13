"""Releases (docs/design/20): the router starts rollouts one after another — per GPU group one worker first with a smoke
job, then the rest, then the next group, and the UI worker(s) — and stops for a person when anything fails.

The engine (07) is not changed: a leg is an ordinary rollout started with the API's own code (router.rollout_ops),
inside a transaction that holds the release row, so a person's Pause/Abandon/Go back (which take the same row) is never
missed between "read" and "act". Everything is in the database; the loop started again reads it and goes on."""
from __future__ import annotations

import asyncio
import logging

from fastapi import HTTPException

from .engine import audit

log = logging.getLogger("comfyfarm.release")

DRIVEN = ("running", "going_back")
ACTIVE = ("running", "paused", "stopped", "going_back")
IN_FLIGHT = ("fetching", "draining", "restarting", "starting", "verifying", "reverting")
MAX_AUTO_RESUMES = 3


def legs_of(rel) -> tuple[str, list[dict]]:
    key = "plan" if rel["last_action"] == "advance" else "back"
    return key, [dict(x) for x in (rel[key] or [])]


def leg_name(leg: dict, pos: int) -> str:
    where = leg.get("group") or ("UI worker" if leg.get("role") == "ui" else "?")
    return f"leg {pos + 1} ({where}, {'one worker first' if leg.get('kind') == 'canary' else 'the rest'})"


class Releases:
    def __init__(self, router):
        self.r = router
        self.db = router.db
        self.poll = 3.0

    @property
    def ops(self):
        return self.r.rollout_ops        # set by api/rollout.py

    async def notify(self, event: str, rid: int, **detail):
        n = getattr(self.r, "notifier", None)
        if n is not None:
            words = {"started": "started", "leg started": f"leg {detail.get('leg')} started (rollout #{detail.get('rollout')})",
                     "leg done": f"leg {detail.get('leg')} done", "stopped": f"stopped — {detail.get('error', '')}",
                     "going back": "going back", "abandoned": "abandoned", "succeeded": "succeeded", "gone_back": "gone back"}
            n.emit("release." + event.replace(" ", "_"), f"release #{rid} {words.get(event, event)}", release=rid, **detail)

    # ---- loop ---------------------------------------------------------------------------------------------------
    async def run(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("release driver failed (it tries again)")
            await asyncio.sleep(self.poll)

    async def tick(self):
        if getattr(self.r, "rollout_ops", None) is None:
            return
        async with self.db.conn() as c:
            rid = await c.fetchval("SELECT id FROM releases WHERE status = ANY($1::text[]) ORDER BY id LIMIT 1", list(DRIVEN))
        if rid is not None:
            await self.step(rid)

    async def step(self, rid: int):
        """One move of one release, under its row lock — read, decide and act in one transaction."""
        events = []
        async with self.db.conn() as c:
            async with c.transaction():
                rel = await c.fetchrow("SELECT * FROM releases WHERE id = $1 FOR UPDATE", rid)
                if rel is None or rel["status"] not in DRIVEN:
                    return                                  # a person acted since the loop looked
                key, legs = legs_of(rel)
                pos = rel["position"]
                actor = f"release #{rid} ({rel['created_by']})"
                if pos >= len(legs):
                    status = "succeeded" if key == "plan" else "gone_back"
                    await c.execute("UPDATE releases SET status = $2, finished_at = now(), waiting = NULL WHERE id = $1",
                                    rid, status)
                    await audit(c, actor, f"release {status}", f"release #{rid}")
                    events.append((status, {}))
                elif legs[pos].get("rollout_id") is None:
                    events += await self.start_leg(c, rel, key, legs, pos, actor)
                else:
                    events += await self.follow_leg(c, rel, key, legs, pos, actor)
        for ev, detail in events:
            await self.notify(ev, rid, **detail)

    async def save(self, c, rid: int, key: str, legs: list[dict], **fields):
        sets, args = [f"{key} = $2"], [rid, legs]
        for k, v in fields.items():
            args.append(v)
            sets.append(f"{k} = ${len(args)}")
        await c.execute(f"UPDATE releases SET {', '.join(sets)} WHERE id = $1", *args)

    async def stop(self, c, rel, key, legs, why: str, actor: str) -> list:
        await self.save(c, rel["id"], key, legs, status="stopped", error=why[:1000], waiting=None)
        await audit(c, actor, "release stopped", f"release #{rel['id']}", error=why[:300])
        return [("stopped", {"error": why})]

    # ---- one leg ------------------------------------------------------------------------------------------------
    async def leg_workers(self, c, rel, key: str, leg: dict) -> tuple[list[dict], list[dict]]:
        """Who this leg moves now, and who it leaves out and why: forward, a worker already on the target is left
        out (unless options.restart); back, only a worker that still runs a target of this release goes."""
        targets = {v for v in (rel["targets"] or {}).values() if v}
        restart = bool((rel["options"] or {}).get("restart"))
        # moved to this leg's target by this release already (an earlier leg — a group's first worker is in its rest
        # leg's pool too — or an earlier try): never again, even with restart: a second step target → target would be
        # what going back reads as where it came from
        moved = {r["worker_id"] for r in await c.fetch(
            "SELECT s.worker_id FROM rollout_steps s JOIN rollouts ro ON ro.id = s.rollout_id WHERE ro.release_id = $1 "
            "AND s.status = 'done' AND s.to_profile_id = $2", rel["id"], leg["to"])} if key == "plan" else set()
        go, left = [], []
        for wid in leg.get("pool") or []:
            w = await c.fetchrow("SELECT id, name, enabled, deleted_at, current_job_id FROM workers WHERE id = $1", wid)
            if w is None or w["deleted_at"] is not None or not w["enabled"]:
                left.append({"worker_id": wid, "worker": w["name"] if w else str(wid), "why": "removed or disabled"})
                continue
            inst = await self.ops.inst_row(c, wid)
            if inst is None:
                left.append({"worker_id": wid, "worker": w["name"], "why": "no instance configuration"})
                continue
            running = await self.ops.running_profile(c, wid, inst)
            if wid in moved:
                left.append({"worker_id": wid, "worker": w["name"], "why": "moved by an earlier leg of this release"})
            elif key == "plan" and running == leg["to"] and not restart:
                left.append({"worker_id": wid, "worker": w["name"], "why": "already runs the target"})
            elif key == "back" and running not in targets:
                left.append({"worker_id": wid, "worker": w["name"], "why": "no longer runs a target of this release"})
            else:
                go.append(dict(w))
        return go, left

    async def wait_for(self, c, rel, key: str, legs: list[dict], why: str, actor: str) -> list:
        """Waiting: said once (audited when it starts), not written again every few seconds."""
        if rel["waiting"] != why:
            if rel["waiting"] is None:
                await audit(c, actor, "release waiting", f"release #{rel['id']}", why=why)
            await self.save(c, rel["id"], key, legs, waiting=why)
        return []

    async def start_leg(self, c, rel, key: str, legs: list[dict], pos: int, actor: str) -> list:
        rid, leg = rel["id"], legs[pos]
        # another rollout (at most one runs at a time): wait — before planning anything, which reads every worker's
        # profile and the store
        busy = await c.fetchval("SELECT id FROM rollouts WHERE status IN ('running', 'aborting', 'interrupted') LIMIT 1")
        if busy is not None:
            return await self.wait_for(c, rel, key, legs, f"rollout #{busy} is active — this release waits for it to end", actor)
        go, left = await self.leg_workers(c, rel, key, leg)
        if leg.get("kind") == "canary" and go:
            go = sorted(go, key=lambda w: (w["current_job_id"] is not None, w["name"]))[:1]     # idle first
        leg["skipped"] = left
        if not go:
            leg["outcome"] = "skipped"
            await self.save(c, rid, key, legs, position=pos + 1, waiting=None)
            await audit(c, actor, "release leg skipped", f"release #{rid}", leg=pos + 1, why="nobody to move")
            return []
        opts = rel["options"] or {}
        options = {k: v for k, v in opts.items() if k.endswith("_timeout")}
        options["smoke"] = leg.get("kind") == "canary" or bool(opts.get("smoke_all"))
        if opts.get("restart"):
            options["restart"] = True
        window = 1 if leg.get("kind") == "canary" else int(opts.get("window") or 1)
        try:
            async with c.transaction():                     # a refused start undoes only itself, not the lock
                rollout_id, warnings = await self.ops.create(
                    c, f"release #{rid} ({rel['created_by']})", leg["to"], [w["id"] for w in go], None, window, options,
                    release=(rid, pos), actor=actor)
        except HTTPException as e:
            if e.status_code == 409:                        # one started between the look and the start: wait for it
                return await self.wait_for(c, rel, key, legs, "another rollout is active — this release waits for it to end",
                                           actor)
            leg["outcome"], leg["error"] = "refused", str(e.detail)
            return await self.stop(c, rel, key, legs, f"{leg_name(leg, pos)} could not start: {e.detail}", actor)
        leg.update(rollout_id=rollout_id, workers=[w["id"] for w in go], warnings=warnings)
        await self.save(c, rid, key, legs, waiting=None)
        await audit(c, actor, "release leg started", f"release #{rid}", leg=pos + 1, rollout=rollout_id,
                    workers=[w["name"] for w in go])
        return [("leg started", {"leg": pos + 1, "rollout": rollout_id})]

    async def follow_leg(self, c, rel, key: str, legs: list[dict], pos: int, actor: str) -> list:
        rid, leg = rel["id"], legs[pos]
        ro = await c.fetchrow("SELECT status, error FROM rollouts WHERE id = $1", leg["rollout_id"])
        st = ro["status"] if ro else "failed"
        aborting = bool(ro and (ro["error"] or "").endswith(" (while aborting)"))
        if st in ("running", "aborting"):
            return []
        if st == "succeeded":
            leg["outcome"] = "done"
            await self.save(c, rid, key, legs, position=pos + 1)
            await audit(c, actor, "release leg done", f"release #{rid}", leg=pos + 1, rollout=leg["rollout_id"])
            return [("leg done", {"leg": pos + 1})]
        if st in ("failed", "aborted"):
            leg["outcome"] = st
            errs = [f"{r['name']}: {r['error'] or r['status']}" for r in await c.fetch(
                "SELECT w.name, s.status, s.error FROM rollout_steps s JOIN workers w ON w.id = s.worker_id "
                "WHERE s.rollout_id = $1 AND s.status IN ('failed', 'reverted', 'revert_failed') ORDER BY s.id", leg["rollout_id"])]
            why = f"{leg_name(leg, pos)}: rollout #{leg['rollout_id']} {st}" + (f" — {'; '.join(errs)[:600]}" if errs else "")
            return await self.stop(c, rel, key, legs, why, actor)
        if st == "interrupted":
            # D-38: only an interruption between steps is resumed on its own (nothing was half done), a few times
            flight = await c.fetch("SELECT w.name, s.status FROM rollout_steps s JOIN workers w ON w.id = s.worker_id "
                                   "WHERE s.rollout_id = $1 AND s.status = ANY($2::text[])", leg["rollout_id"], list(IN_FLIGHT))
            if not flight and not aborting and rel["auto_resumes"] < MAX_AUTO_RESUMES:
                await c.execute("UPDATE rollouts SET status = 'running', error = NULL WHERE id = $1 AND status = 'interrupted'",
                                leg["rollout_id"])
                await c.execute("UPDATE releases SET auto_resumes = auto_resumes + 1 WHERE id = $1", rid)
                await audit(c, actor, "rollout resumed", f"rollout #{leg['rollout_id']}", release=rid,
                            why="interrupted between steps (a router restart)", times=rel["auto_resumes"] + 1)
                return []
            why = (f"{leg_name(leg, pos)}: rollout #{leg['rollout_id']} was interrupted while "
                   + (", ".join(f"{r['name']} was {r['status']}" for r in flight) if flight
                      else "someone was aborting it" if aborting
                      else f"between steps, after {MAX_AUTO_RESUMES} resumes already")
                   + " — resume or abort that rollout, then resume the release")
            return await self.stop(c, rel, key, legs, why, actor)
        return []
