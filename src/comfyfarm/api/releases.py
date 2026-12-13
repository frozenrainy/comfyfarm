"""Releases (docs/design/20): plan, start, watch, and a person's turn — pause, resume, go back, abandon. The driving is
rollout/release.py; every action here takes the release row's lock, the same the driver acts under."""
from __future__ import annotations

import asyncpg
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from ..rollout.engine import audit, profile_doc
from ..rollout.release import ACTIVE, DRIVEN, legs_of
from .context import Ctx
from .rollout import OPTION_KEYS as ROLLOUT_OPTIONS


class ReleaseIn(BaseModel):
    gpu_profile_id: int
    ui_profile_id: int | None = None
    group_ids: list[int] | None = None          # default: every group with a configured GPU worker
    ui_order: str | None = None                 # first | last; default: last when the GPU target's core changes
    options: dict = {}                          # window, drain_timeout, start_timeout, verify_timeout, smoke_all, restart


# the rollouts' own timeouts (one list: a release passes them to every leg), and the release's
OPTION_KEYS = {**{k: v for k, v in ROLLOUT_OPTIONS.items() if k.endswith("_timeout")},
               "window": int, "smoke_all": bool, "restart": bool}


def iso(t):
    return t.isoformat() if t else None


def make_router(ctx: Ctx) -> APIRouter:
    api = APIRouter()
    router, db = ctx.router, ctx.router.db

    def ops():
        if getattr(router, "rollout_ops", None) is None:
            raise HTTPException(503, "rollouts are not set up yet")
        return router.rollout_ops

    async def plan_for(c, body: ReleaseIn) -> dict:
        for k, v in body.options.items():
            if k not in OPTION_KEYS or not isinstance(v, OPTION_KEYS[k]) or (v is not True and v is not False and v < 0):
                raise HTTPException(400, f"bad option {k!r}")
        if not 1 <= int(body.options.get("window", 1)) <= 16:
            raise HTTPException(400, "window must be 1..16")
        gpu = await profile_doc(c, body.gpu_profile_id)
        if gpu is None or await c.fetchval("SELECT deleted_at IS NOT NULL FROM profiles WHERE id = $1", body.gpu_profile_id):
            raise HTTPException(404, f"no profile {body.gpu_profile_id}")
        if "--cpu" in (gpu.get("flags") or []):
            raise HTTPException(400, f"{gpu['name']} is a UI worker's profile (--cpu): give it as ui_profile_id")
        ui = None
        if body.ui_profile_id is not None:
            ui = await profile_doc(c, body.ui_profile_id)
            if ui is None or await c.fetchval("SELECT deleted_at IS NOT NULL FROM profiles WHERE id = $1", body.ui_profile_id):
                raise HTTPException(404, f"no profile {body.ui_profile_id}")
            if "--cpu" not in (ui.get("flags") or []):
                raise HTTPException(400, f"{ui['name']} is not a UI worker's profile (no --cpu)")
        if body.ui_order not in (None, "first", "last"):
            raise HTTPException(400, "ui_order: first or last")
        groups = await c.fetch("SELECT g.id, g.name FROM worker_groups g WHERE EXISTS (SELECT 1 FROM workers w JOIN instances i "
                               "ON i.worker_id = w.id WHERE w.group_id = g.id AND w.kind = 'gpu' AND w.enabled AND "
                               "w.deleted_at IS NULL) ORDER BY g.name")
        if body.group_ids is not None:
            unknown = set(body.group_ids) - {g["id"] for g in groups}
            if unknown:
                raise HTTPException(400, f"no configured GPU workers in group(s) {sorted(unknown)}")
            groups = [g for g in groups if g["id"] in body.group_ids]

        async def pool(sql: str, *args) -> list[int]:
            return [r["id"] for r in await c.fetch("SELECT w.id FROM workers w JOIN instances i ON i.worker_id = w.id WHERE "
                                                   + sql + " AND w.enabled AND w.deleted_at IS NULL ORDER BY w.name", *args)]

        def legs(role: str, group, ids: list[int], to: int) -> list[dict]:
            base = {"role": role, "group_id": group["id"] if group else None, "group": group["name"] if group else None,
                    "pool": ids, "to": to, "rollout_id": None, "outcome": None}
            return [{**base, "kind": "canary"}] + ([{**base, "kind": "rest"}] if len(ids) > 1 else [])

        gpu_legs = []
        for g in groups:
            gpu_legs += legs("gpu", g, await pool("w.group_id = $1 AND w.kind = 'gpu'", g["id"]), body.gpu_profile_id)
        ui_legs = legs("ui", None, ids, body.ui_profile_id) if ui and (ids := await pool("w.kind = 'ui'")) else []
        if not gpu_legs and not ui_legs:
            raise HTTPException(400, "no configured, enabled workers to release to")
        # per worker: what it runs now, what the move does to the user database (D-61)
        workers, core_changes = {}, False
        o = ops()
        for leg in gpu_legs + ui_legs:
            target = gpu if leg["role"] == "gpu" else ui
            for wid in leg["pool"]:
                if wid in workers:
                    continue
                name = await c.fetchval("SELECT name FROM workers WHERE id = $1", wid)
                inst = await o.inst_row(c, wid)
                now_id = await o.running_profile(c, wid, inst)
                now = await profile_doc(c, now_id) if now_id else None
                d = o.db_change(now, target)
                core_changes |= leg["role"] == "gpu" and (now or {}).get("core") != target.get("core")
                workers[wid] = {"worker_id": wid, "worker": name, "now": (now or {}).get("name"), "core_now": (now or {}).get("core"),
                                "core_to": target.get("core"), "already": now_id == leg["to"], "db": d,
                                "words": o.db_words(name, d)}
        ui_order = body.ui_order or ("last" if core_changes else "first")
        plan = ui_legs + gpu_legs if ui_order == "first" else gpu_legs + ui_legs
        return {"plan": plan, "ui_order": ui_order, "ui_order_why": None if body.ui_order else (
                    "the GPU target's core differs from what workers run: new cores take an old screen's workflows, not "
                    "the other way round — the UI worker goes last" if core_changes else
                    "the cores stay: only nodes or venvs change — the UI worker goes first, so the screen knows new nodes"),
                "targets": {"gpu": body.gpu_profile_id, "ui": body.ui_profile_id},
                "workers": list(workers.values()), "gpu_profile": gpu["name"], "ui_profile": ui["name"] if ui else None}

    async def release_doc(c, r) -> dict:
        _key, _ = legs_of(r)
        out = {k: r[k] for k in ("id", "status", "last_action", "position", "targets", "ui_order", "options", "auto_resumes",
                                 "waiting", "created_by", "error")}
        out.update(created_at=iso(r["created_at"]), finished_at=iso(r["finished_at"]))
        names = {}
        for side in ("plan", "back"):
            legs = []
            for leg in r[side] or []:
                leg = dict(leg)
                if leg.get("rollout_id"):
                    ro = await c.fetchrow("SELECT status FROM rollouts WHERE id = $1", leg["rollout_id"])
                    leg["rollout_status"] = ro["status"] if ro else None
                for wid in leg.get("pool") or []:
                    if wid not in names:
                        names[wid] = await c.fetchval("SELECT name FROM workers WHERE id = $1", wid)
                leg["pool_names"] = [names[w] for w in leg.get("pool") or []]
                if leg.get("to"):
                    leg["to_name"] = await c.fetchval("SELECT name FROM profiles WHERE id = $1", leg["to"])
                legs.append(leg)
            out[side] = legs
        return out

    async def locked(c, rid: int):
        r = await c.fetchrow("SELECT * FROM releases WHERE id = $1 FOR UPDATE", rid)
        if r is None:
            raise HTTPException(404, "no such release")
        return r

    async def current_rollout(c, r) -> tuple[int | None, str | None]:
        _key, legs = legs_of(r)
        if r["position"] < len(legs) and legs[r["position"]].get("rollout_id"):
            rid = legs[r["position"]]["rollout_id"]
            return rid, await c.fetchval("SELECT status FROM rollouts WHERE id = $1", rid)
        return None, None

    @api.post("/api/admin/releases/preview")
    async def preview(body: ReleaseIn, x_comfyfarm_user: str | None = Header(default=None)):
        ctx.admin(x_comfyfarm_user)
        async with db.conn() as c:
            return await plan_for(c, body)

    @api.post("/api/admin/releases")
    async def start(body: ReleaseIn, x_comfyfarm_user: str | None = Header(default=None)):
        who = ctx.admin(x_comfyfarm_user)
        async with db.conn() as c:
            async with c.transaction():
                p = await plan_for(c, body)
                opts = dict(body.options)
                try:
                    async with c.transaction():
                        rid = await c.fetchval("INSERT INTO releases(plan, targets, ui_order, options, created_by) "
                                               "VALUES ($1, $2, $3, $4, $5) RETURNING id", p["plan"], p["targets"],
                                               p["ui_order"], opts, who)
                except asyncpg.UniqueViolationError:
                    raise HTTPException(409, "another release is under way — finish, go back or abandon it first")
                await audit(c, who, "release started", f"release #{rid}", gpu=p["gpu_profile"], ui=p["ui_profile"],
                            legs=len(p["plan"]), ui_order=p["ui_order"])
        await router.releases.notify("started", rid)
        return {"id": rid, **p}

    @api.get("/api/admin/releases")
    async def list_releases(x_comfyfarm_user: str | None = Header(default=None), limit: int = 10):
        ctx.admin(x_comfyfarm_user)
        async with db.conn() as c:
            rows = await c.fetch("SELECT * FROM releases ORDER BY id DESC LIMIT $1", min(max(limit, 1), 100))
            return [await release_doc(c, r) for r in rows]

    @api.get("/api/admin/releases/{rid}")
    async def get_release(rid: int, x_comfyfarm_user: str | None = Header(default=None)):
        ctx.admin(x_comfyfarm_user)
        async with db.conn() as c:
            r = await c.fetchrow("SELECT * FROM releases WHERE id = $1", rid)
            if r is None:
                raise HTTPException(404, "no such release")
            return await release_doc(c, r)

    @api.post("/api/admin/releases/{rid}/pause")
    async def pause(rid: int, x_comfyfarm_user: str | None = Header(default=None)):
        """The running leg finishes; no new one starts until Resume."""
        who = ctx.admin(x_comfyfarm_user)
        async with db.conn() as c:
            async with c.transaction():
                r = await locked(c, rid)
                if r["status"] not in DRIVEN:
                    raise HTTPException(409, f"the release is {r['status']}")
                await c.execute("UPDATE releases SET status = 'paused' WHERE id = $1", rid)
                await audit(c, who, "release paused", f"release #{rid}")
        return {"status": "paused"}

    @api.post("/api/admin/releases/{rid}/resume")
    async def resume(rid: int, x_comfyfarm_user: str | None = Header(default=None)):
        """Paused: go on. Stopped: the leg that stopped goes again (its workers that did not reach where it goes), then
        the rest — in the direction it was going (last_action), never the other."""
        who = ctx.admin(x_comfyfarm_user)
        async with db.conn() as c:
            async with c.transaction():
                r = await locked(c, rid)
                back = "going_back" if r["last_action"] == "go_back" else "running"
                if r["status"] == "paused":
                    await c.execute("UPDATE releases SET status = $2 WHERE id = $1", rid, back)
                elif r["status"] == "stopped":
                    key, legs = legs_of(r)
                    roid, st = await current_rollout(c, r)
                    if st in ("running", "aborting", "interrupted"):
                        raise HTTPException(409, f"rollout #{roid} is {st} — "
                                                 + ("resume or abort it first" if st == "interrupted" else "wait for it"))
                    if r["position"] < len(legs):
                        leg = legs[r["position"]]
                        leg.setdefault("tries", []).extend([leg["rollout_id"]] if leg.get("rollout_id") else [])
                        leg.update(rollout_id=None, outcome=None, error=None)
                    await c.execute(f"UPDATE releases SET status = $2, error = NULL, {key} = $3 WHERE id = $1", rid, back, legs)
                else:
                    raise HTTPException(409, f"the release is {r['status']}")
                await audit(c, who, "release resumed", f"release #{rid}", direction=r["last_action"])
        return {"status": back}

    @api.post("/api/admin/releases/{rid}/abandon")
    async def abandon(rid: int, x_comfyfarm_user: str | None = Header(default=None)):
        """The release ends where it is; a leg running now is aborted (the engine's abort: restarts under way finish)."""
        who = ctx.admin(x_comfyfarm_user)
        async with db.conn() as c:
            async with c.transaction():
                r = await locked(c, rid)
                if r["status"] not in ACTIVE:
                    raise HTTPException(409, f"the release is {r['status']}")
                roid, st = await current_rollout(c, r)
                if st in ("running", "interrupted"):
                    await ops().abort(c, roid, f"release #{rid} ({who})")
                await c.execute("UPDATE releases SET status = 'abandoned', finished_at = now(), waiting = NULL WHERE id = $1", rid)
                await audit(c, who, "release abandoned", f"release #{rid}", rollout=roid)
        await router.releases.notify("abandoned", rid)
        router.dispatcher.wake.set()
        return {"status": "abandoned"}

    @api.post("/api/admin/releases/{rid}/go-back")
    async def go_back(rid: int, x_comfyfarm_user: str | None = Header(default=None)):
        """Every worker that runs a target of this release now goes back to the profile its step in this release came
        from — counted by worker, not by leg status (design 20). A worker on a target with no step of this release to
        say where it came from (moved by hand) is listed, not moved."""
        who = ctx.admin(x_comfyfarm_user)
        o = ops()
        async with db.conn() as c:
            async with c.transaction():
                r = await locked(c, rid)
                if r["status"] not in ("stopped", "paused", "succeeded"):
                    raise HTTPException(409, f"the release is {r['status']} — pause it first" if r["status"] in DRIVEN
                                        else f"the release is {r['status']}")
                roid, st = await current_rollout(c, r)
                if st in ("running", "aborting", "interrupted"):
                    raise HTTPException(409, f"rollout #{roid} is {st} — wait for it (or abort it) first")
                if r["status"] == "succeeded" and await c.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM releases WHERE status = ANY($1::text[]))", list(ACTIVE)):
                    raise HTTPException(409, "another release is under way")
                targets = {v for v in (r["targets"] or {}).values() if v}
                came = {}                                    # worker → (from, to) of its latest done step in this release
                for s in await c.fetch("SELECT s.worker_id, s.from_profile_id, s.to_profile_id FROM rollout_steps s "
                                       "JOIN rollouts ro ON ro.id = s.rollout_id WHERE ro.release_id = $1 AND s.status = 'done' "
                                       "AND s.from_profile_id IS DISTINCT FROM s.to_profile_id ORDER BY s.id", rid):
                    came[s["worker_id"]] = (s["from_profile_id"], s["to_profile_id"])     # a move, not a restart in place
                order, seen, unknown = [], set(), []
                for leg in reversed(r["plan"] or []):        # back in the reverse order: what went last comes back first
                    for wid in leg.get("pool") or []:
                        if wid in seen:
                            continue
                        seen.add(wid)
                        inst = await o.inst_row(c, wid)
                        running = await o.running_profile(c, wid, inst) if inst else None
                        if running not in targets:
                            continue
                        frm, to = came.get(wid, (None, None))
                        name = await c.fetchval("SELECT name FROM workers WHERE id = $1", wid)
                        if frm is None or to != running:
                            unknown.append(name)
                            continue
                        order.append((leg["role"], leg.get("group_id"), leg.get("group"), frm, wid))
                back, groups = [], {}
                for role, gid, gname, frm, wid in order:
                    groups.setdefault((role, gid, gname, frm), []).append(wid)
                for (role, gid, gname, frm), ids in groups.items():
                    base = {"role": role, "group_id": gid, "group": gname, "pool": ids, "to": frm, "rollout_id": None, "outcome": None}
                    back += [{**base, "kind": "canary"}] + ([{**base, "kind": "rest"}] if len(ids) > 1 else [])
                status = "going_back" if back else "gone_back"
                await c.execute("UPDATE releases SET back = $2, position = 0, last_action = 'go_back', status = $3, error = NULL, "
                                "waiting = NULL, finished_at = CASE WHEN $3 = 'gone_back' THEN now() ELSE NULL END WHERE id = $1",
                                rid, back, status)
                await audit(c, who, "release going back", f"release #{rid}", workers=sum(len(g) for g in groups.values()),
                            not_moved=unknown)
        await router.releases.notify("going back", rid)
        return {"status": status, "legs": len(back), "not_moved": unknown}

    return api
