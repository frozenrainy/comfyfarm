"""Releases (docs/design/20) against fake hosts: legs in order, a person's turn, restarts, and the lock."""
import asyncio
import json

import httpx
import pytest

from comfyfarm.app import create_app
from comfyfarm.rollout import render as rd
from comfyfarm.testing.fake_host import FakeHost, FakeHostBackend
from conftest import fast_settings, free_port

H = {"X-ComfyFarm-User": "admin"}
FAST = {"observe_timeout": 5, "start_timeout": 6, "verify_timeout": 5}


def publish(art, kind, name):
    d = art / kind / name
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"contract": "comfy-upgrade/1", "kind": kind, "name": name}))
    (d / "READY").write_text("")


@pytest.fixture
async def farm(dsn, tmp_path):
    """g1 = w1, w2 · g2 = w3 · the UI worker u1 — all on p1 / pu1 (core c1); targets p2 / pu2 (core c2)."""
    app = create_app(fast_settings(dsn))
    async with app.router.lifespan_context(app):
        r = app.state.router
        art = tmp_path / "art"
        for kind, name in [("core", "c1"), ("core", "c2"), ("venv", "v1"), ("venv", "v2")]:
            publish(art, kind, name)
        api = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://farm")
        prof = lambda name, core, venv, flags=(): api.post("/api/admin/profiles", headers=H, json={  # noqa: E731
            "name": name, "core": core, "venv": venv, "flags": list(flags)})
        p = {n: (await prof(n, c, v, f)).json()["id"] for n, c, v, f in [
            ("p1", "c1", "v1", ()), ("p2", "c2", "v2", ()), ("pu1", "c1", "v1", ["--cpu"]), ("pu2", "c2", "v2", ["--cpu"])]}
        for g in ("g1", "g2"):
            await api.post("/api/admin/groups", json={"name": g}, headers=H)
        hosts = {}
        for name, group, kind in [("w1", "g1", "gpu"), ("w2", "g1", "gpu"), ("w3", "g2", "gpu"), ("u1", None, "ui")]:
            port = free_port()
            paths = {k: str(tmp_path / name / k) for k in rd.PATH_KEYS} | {"art": str(art)}
            h = FakeHost(port, router=api, instance=name, art=paths["art"], local=paths["local"],
                         prefixes=[paths[k] for k in ("models", "input", "output", "user", "temp")], down_seconds=0.5)
            body = {"name": name, "base_url": h.url, "kind": kind, **({"group": group} if group else {})}
            wid = (await api.post("/api/admin/workers", json=body, headers=H)).json()["id"]
            ok = await api.put(f"/api/admin/instances/{wid}", headers=H, json={
                "instance": name, "hosts": ["127.0.0.1"], "port": port, "paths": paths, "restart_backend": "manual",
                "role": kind})
            assert ok.status_code == 200, ok.text
            first = p["pu1"] if kind == "ui" else p["p1"]
            assert (await api.post(f"/api/admin/instances/{wid}/assign", json={"profile_id": first}, headers=H)).status_code == 200
            h.argv = (await api.get(f"/api/admin/instances/{wid}/render", headers=H)).json()["argv"][1:]
            await h.start()
            h.wid = wid
            hosts[name] = h
        r.rollout.make_backend = lambda _name, _cfg: FakeHostBackend(hosts)
        r.rollout.poll = 0.2
        r.releases.poll = 3600                        # the tests move it themselves: step()
        for _ in range(50):
            if all(w["state"] == "online" for w in (await api.get("/api/admin/workers", headers=H)).json()):
                break
            await asyncio.sleep(0.1)
        groups = {g["name"]: g["id"] for g in (await api.get("/api/admin/groups", headers=H)).json()}
        yield {"r": r, "api": api, "hosts": hosts, "p": p, "groups": groups}
        for h in hosts.values():
            if h.task:
                h.task.cancel()
            await h.stop()
        await api.aclose()


async def release(farm, **kw):
    body = {"gpu_profile_id": farm["p"]["p2"], "ui_profile_id": farm["p"]["pu2"], "options": FAST, **kw}
    res = await farm["api"].post("/api/admin/releases", json=body, headers=H)
    assert res.status_code == 200, res.text
    return res.json()


async def get(farm, rid):
    return (await farm["api"].get(f"/api/admin/releases/{rid}", headers=H)).json()


async def drive(farm, rid, until, timeout=60.0):
    """Move the release (the driver's loop, run here) until `until(release)` or it stops moving."""
    t = asyncio.get_running_loop().time()
    while asyncio.get_running_loop().time() - t < timeout:
        await farm["r"].releases.step(rid)
        rel = await get(farm, rid)
        if until(rel):
            return rel
        await asyncio.sleep(0.2)
    raise AssertionError(f"release still {rel['status']} at leg {rel['position']}: {rel['plan']}")


async def badges(farm):
    return {i["worker"]: (i["profile"], i["badge"]) for i in (await farm["api"].get("/api/admin/instances", headers=H)).json()}


def smoked(h):
    return len(h.worker.post_log) if h.worker else 0


async def test_a_release_runs_its_legs_in_order_and_then_has_nothing_to_do(farm):
    rel = await release(farm)
    assert rel["ui_order"] == "last" and "differs" in rel["ui_order_why"]       # a new core: the screen goes last
    assert [(leg["group"], leg["role"], leg["kind"]) for leg in rel["plan"]] == [
        ("g1", "gpu", "canary"), ("g1", "gpu", "rest"), ("g2", "gpu", "canary"), (None, "ui", "canary")]
    done = await drive(farm, rel["id"], lambda x: x["status"] in ("succeeded", "stopped"))
    assert done["status"] == "succeeded", done
    assert [leg["outcome"] for leg in done["plan"]] == ["done"] * 4
    assert [leg["workers"] for leg in done["plan"]] == [[farm["hosts"]["w1"].wid], [farm["hosts"]["w2"].wid],
                                                         [farm["hosts"]["w3"].wid], [farm["hosts"]["u1"].wid]]
    h = farm["hosts"]
    assert all(x.restarts == 1 for x in h.values())
    base = smoked(h["w2"])                                            # verify's own probe (a broken workflow is refused)
    assert base >= 1 and smoked(h["w1"]) == smoked(h["w3"]) == smoked(h["u1"]) == base + 1   # + the smoke: canaries only
    assert await badges(farm) == {"w1": ("p2", "match"), "w2": ("p2", "match"), "w3": ("p2", "match"), "u1": ("pu2", "match")}
    again = await release(farm)                                       # every worker runs its target: nothing to move
    assert again["ui_order"] == "first"
    done = await drive(farm, again["id"], lambda x: x["status"] == "succeeded")
    assert [leg["outcome"] for leg in done["plan"]] == ["skipped"] * 4 and all(x.restarts == 1 for x in h.values())
    assert all(s["why"] == "already runs the target" for leg in done["plan"] for s in leg["skipped"])


async def test_a_failed_canary_stops_the_release_and_resume_goes_on(farm):
    h = farm["hosts"]
    h["w1"].modes = ["broken"]                                        # its new version does not answer /object_info
    rel = await release(farm)
    st = await drive(farm, rel["id"], lambda x: x["status"] != "running")
    assert st["status"] == "stopped" and "leg 1 (g1, one worker first)" in st["error"] and "w1" in st["error"]
    assert h["w2"].restarts == 0 and h["w3"].restarts == 0             # the rest of the farm untouched
    assert (await badges(farm))["w1"] == ("p1", "match")               # the engine put it back
    res = await farm["api"].post(f"/api/admin/releases/{rel['id']}/resume", headers=H)
    assert res.json()["status"] == "running"
    done = await drive(farm, rel["id"], lambda x: x["status"] in ("succeeded", "stopped"))
    assert done["status"] == "succeeded" and len(done["plan"][0]["tries"]) == 1, done


async def test_going_back_counts_workers_by_what_they_run(farm):
    h, api = farm["hosts"], farm["api"]
    h["w3"].modes = ["broken"]                                        # g1 goes up, g2's canary fails
    rel = await release(farm)
    st = await drive(farm, rel["id"], lambda x: x["status"] != "running")
    assert st["status"] == "stopped" and "g2" in st["error"]
    assert (await badges(farm))["w1"][0] == (await badges(farm))["w2"][0] == "p2"
    res = (await api.post(f"/api/admin/releases/{rel['id']}/go-back", headers=H)).json()
    assert res["status"] == "going_back" and res["not_moved"] == []
    back = await get(farm, rel["id"])
    assert [(leg["group"], leg["kind"], leg["to_name"]) for leg in back["back"]] == [("g1", "canary", "p1"), ("g1", "rest", "p1")]
    done = await drive(farm, rel["id"], lambda x: x["status"] in ("gone_back", "stopped"))
    assert done["status"] == "gone_back"
    assert {k: v[0] for k, v in (await badges(farm)).items()} == {"w1": "p1", "w2": "p1", "w3": "p1", "u1": "pu1"}
    assert h["w3"].restarts == 2 and h["u1"].restarts == 0             # w3: up and back by the engine; never again here
    # resuming a release that went back is refused, and a new one may start
    assert (await api.post(f"/api/admin/releases/{rel['id']}/resume", headers=H)).status_code == 409


async def test_pause_lets_the_leg_finish_and_starts_no_other(farm):
    api = farm["api"]
    rel = await release(farm)
    st = await drive(farm, rel["id"], lambda x: x["plan"][0].get("rollout_id"))
    assert (await api.post(f"/api/admin/releases/{rel['id']}/pause", headers=H)).json()["status"] == "paused"
    for _ in range(100):                                              # the leg's rollout ends on its own
        ro = (await api.get(f"/api/admin/rollouts/{st['plan'][0]['rollout_id']}", headers=H)).json()
        if ro["status"] == "succeeded":
            break
        await asyncio.sleep(0.2)
    for _ in range(5):
        await farm["r"].releases.step(rel["id"])
    st = await get(farm, rel["id"])
    assert st["status"] == "paused" and st["position"] == 0 and st["plan"][1].get("rollout_id") is None
    assert (await api.post(f"/api/admin/releases/{rel['id']}/resume", headers=H)).json()["status"] == "running"
    done = await drive(farm, rel["id"], lambda x: x["status"] in ("succeeded", "stopped"))
    assert done["status"] == "succeeded"


async def test_abandon_pressed_while_a_leg_starts_waits_for_it_and_aborts_it(farm):
    """The lock: the driver holds the release row while it starts a leg; Abandon takes the same row, so it sees that
    leg and aborts it — never a leg left running for an abandoned release."""
    r, api = farm["r"], farm["api"]
    rel = await release(farm)
    gate, inside = asyncio.Event(), asyncio.Event()
    real = r.rollout_ops.create

    async def slow_create(*a, **k):
        inside.set()
        await gate.wait()
        return await real(*a, **k)
    r.rollout_ops.create = slow_create
    stepping = asyncio.create_task(r.releases.step(rel["id"]))
    await inside.wait()
    abandoning = asyncio.create_task(api.post(f"/api/admin/releases/{rel['id']}/abandon", headers=H))
    await asyncio.sleep(0.5)
    try:
        assert not abandoning.done()                                  # waiting for the driver's lock
    finally:
        gate.set()                                                    # never leave the driver hanging, pass or fail
        await stepping
    assert (await abandoning).json()["status"] == "abandoned"
    r.rollout_ops.create = real
    st = await get(farm, rel["id"])
    ro = (await api.get(f"/api/admin/rollouts/{st['plan'][0]['rollout_id']}", headers=H)).json()
    assert st["status"] == "abandoned" and ro["status"] in ("aborting", "aborted"), ro
    await r.releases.step(rel["id"])
    assert (await get(farm, rel["id"]))["plan"][1].get("rollout_id") is None          # nothing more started


async def test_a_restart_between_steps_resumes_on_its_own_a_few_times_mid_step_waits_for_a_person(farm, monkeypatch):
    r, api = farm["r"], farm["api"]

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(r.rollout, "next_step", nothing)               # the engine starts no step: they stay pending
    rel = await release(farm)
    await r.releases.step(rel["id"])
    roid = (await get(farm, rel["id"]))["plan"][0]["rollout_id"]
    for n in (1, 2, 3):
        async with r.db.conn() as c:                                  # what a router restart does (engine, D-38)
            await c.execute("UPDATE rollouts SET status = 'interrupted' WHERE id = $1", roid)
        await r.releases.step(rel["id"])
        st = await get(farm, rel["id"])
        assert st["status"] == "running" and st["auto_resumes"] == n
        assert (await api.get(f"/api/admin/rollouts/{roid}", headers=H)).json()["status"] == "running"
    async with r.db.conn() as c:
        await c.execute("UPDATE rollouts SET status = 'interrupted' WHERE id = $1", roid)
    await r.releases.step(rel["id"])
    st = await get(farm, rel["id"])
    assert st["status"] == "stopped" and "after 3 resumes" in st["error"]
    # a step caught mid-restart: never resumed on its own
    async with r.db.conn() as c:
        await c.execute("UPDATE releases SET status = 'running', auto_resumes = 0 WHERE id = $1", rel["id"])
        await c.execute("UPDATE rollout_steps SET status = 'restarting' WHERE rollout_id = $1", roid)
    await r.releases.step(rel["id"])
    st = await get(farm, rel["id"])
    assert st["status"] == "stopped" and "w1 was restarting" in st["error"] and st["auto_resumes"] == 0
    res = await api.post(f"/api/admin/releases/{rel['id']}/resume", headers=H)
    assert res.status_code == 409 and "resume or abort it first" in res.text


async def test_a_release_interrupted_while_going_back_goes_on_going_back(farm):
    r, api, h = farm["r"], farm["api"], farm["hosts"]
    rel = await release(farm, group_ids=[farm["groups"]["g1"]])
    await drive(farm, rel["id"], lambda x: x["status"] == "succeeded")
    assert (await api.post(f"/api/admin/releases/{rel['id']}/go-back", headers=H)).json()["status"] == "going_back"
    await r.releases.step(rel["id"])                                  # the first leg back starts…
    st = await get(farm, rel["id"])
    roid = st["back"][0]["rollout_id"]
    for _ in range(100):
        if (await api.get(f"/api/admin/rollouts/{roid}", headers=H)).json()["status"] != "running":
            break
        await asyncio.sleep(0.2)
    async with r.db.conn() as c:                                      # …and the router restarted in the middle of it
        await c.execute("UPDATE rollouts SET status = 'interrupted' WHERE id = $1", roid)
        await c.execute("UPDATE rollout_steps SET status = 'restarting' WHERE rollout_id = $1", roid)
        await c.execute("UPDATE releases SET status = 'stopped' WHERE id = $1", rel["id"])
    assert (await api.post(f"/api/admin/rollouts/{roid}/abort", headers=H)).status_code == 200   # a person settles it
    res = await api.post(f"/api/admin/releases/{rel['id']}/resume", headers=H)
    assert res.json()["status"] == "going_back"                         # the direction it was going, not "running"
    done = await drive(farm, rel["id"], lambda x: x["status"] in ("gone_back", "stopped", "succeeded"))
    assert done["status"] == "gone_back", done
    started = [leg["rollout_id"] for leg in done["back"] if leg.get("rollout_id")]
    went = [(await api.get(f"/api/admin/rollouts/{x}", headers=H)).json()["profile"] for x in started]
    assert went and set(went) <= {"p1", "pu1"}, went                     # back to the old ones, never up to p2 again
    assert {k: v[0] for k, v in (await badges(farm)).items()} == {"w1": "p1", "w2": "p1", "w3": "p1", "u1": "pu1"}


async def test_a_rollout_started_by_hand_holds_the_next_leg(farm):
    api, h, p = farm["api"], farm["hosts"], farm["p"]
    rel = await release(farm, group_ids=[farm["groups"]["g2"]])
    manual = (await api.post("/api/admin/rollouts", headers=H, json={"profile_id": p["p1"], "worker_ids": [h["w1"].wid],
                                                                     "options": {**FAST, "restart": True}})).json()["id"]
    planned = []
    real = farm["r"].rollout_ops.running_profile

    async def counting(*a, **k):
        planned.append(1)
        return await real(*a, **k)
    farm["r"].rollout_ops.running_profile = counting
    for _ in range(5):                                                # waiting: nothing is planned again and again
        await farm["r"].releases.step(rel["id"])
    farm["r"].rollout_ops.running_profile = real
    st = await get(farm, rel["id"])
    assert st["waiting"] == f"rollout #{manual} is active — this release waits for it to end" and planned == []
    assert st["plan"][0].get("rollout_id") is None
    for _ in range(150):
        if (await api.get(f"/api/admin/rollouts/{manual}", headers=H)).json()["status"] != "running":
            break
        await asyncio.sleep(0.2)
    done = await drive(farm, rel["id"], lambda x: x["status"] in ("succeeded", "stopped"))
    assert done["status"] == "succeeded" and done["waiting"] is None and h["w3"].restarts == 1


async def test_go_back_leaves_a_worker_it_did_not_move_and_does_not_move_one_already_back(farm):
    api, h, p = farm["api"], farm["hosts"], farm["p"]
    rel = await release(farm, group_ids=[farm["groups"]["g1"]], ui_profile_id=None)
    await drive(farm, rel["id"], lambda x: x["status"] == "succeeded")
    # by hand meanwhile: w2 back to p1; w3 (not in this release) up to p2
    for wid, pid in ((h["w2"].wid, p["p1"]), (h["w3"].wid, p["p2"])):
        rid = (await api.post("/api/admin/rollouts", headers=H, json={"profile_id": pid, "worker_ids": [wid], "options": FAST})).json()["id"]
        for _ in range(150):
            if (await api.get(f"/api/admin/rollouts/{rid}", headers=H)).json()["status"] != "running":
                break
            await asyncio.sleep(0.2)
    res = (await api.post(f"/api/admin/releases/{rel['id']}/go-back", headers=H)).json()
    assert res["status"] == "going_back" and res["not_moved"] == []      # w3 was never in it; w2 runs p1 already
    st = await get(farm, rel["id"])
    assert [leg["pool"] for leg in st["back"]] == [[h["w1"].wid]]
    done = await drive(farm, rel["id"], lambda x: x["status"] in ("gone_back", "stopped"))
    assert done["status"] == "gone_back" and (await badges(farm))["w3"][0] == "p2"     # left as it was


def test_the_command_line_names_its_releases_apart_from_the_hold():
    from comfyfarm import ctl
    p = ctl.parser()
    a = p.parse_args(["releases", "start", "--gpu-profile", "p2", "--ui-profile", "pu2", "--group", "g1", "--yes"])
    assert a.releases_cmd == "start" and a.group == ["g1"]
    assert p.parse_args(["release"]).cmd == "release"                     # the hold's own command is untouched
    line = ctl.release_line({"id": 3, "status": "stopped", "last_action": "advance", "position": 1, "waiting": None,
                             "plan": [{"outcome": "done"}, {"outcome": "failed", "rollout_id": 9}, {}],
                             "error": "leg 2 (g1, the rest): rollout #9 failed"})
    assert line.startswith("release #3 stopped — leg 2/3 [✓ ✗ ·]") and "rollout #9 failed" in line


async def test_with_restart_a_groups_first_worker_is_moved_once_and_goes_back_too(farm):
    """Review #1: the first worker of a group is in its rest leg's pool too; with restart it went again (target →
    target), and going back read that step as where it came from — it stayed on the target."""
    h = farm["hosts"]
    rel = await release(farm, group_ids=[farm["groups"]["g1"]], ui_profile_id=None, options={**FAST, "restart": True})
    done = await drive(farm, rel["id"], lambda x: x["status"] in ("succeeded", "stopped"))
    assert done["status"] == "succeeded" and h["w1"].restarts == 1 and h["w2"].restarts == 1
    assert {s["why"] for s in done["plan"][1]["skipped"]} == {"moved by an earlier leg of this release"}
    await farm["api"].post(f"/api/admin/releases/{rel['id']}/go-back", headers=H)
    back = await drive(farm, rel["id"], lambda x: x["status"] in ("gone_back", "stopped"))
    assert back["status"] == "gone_back"
    b = await badges(farm)
    assert b["w1"][0] == b["w2"][0] == "p1", b


async def test_an_abort_interrupted_by_a_restart_is_never_resumed_on_its_own(farm, monkeypatch):
    """Review #2: an interrupted rollout that was being aborted must not be turned back to running by the release."""
    r = farm["r"]

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(r.rollout, "next_step", nothing)
    rel = await release(farm)
    await r.releases.step(rel["id"])
    roid = (await get(farm, rel["id"]))["plan"][0]["rollout_id"]
    async with r.db.conn() as c:
        await c.execute("UPDATE rollouts SET status = 'aborting' WHERE id = $1", roid)      # a person pressed Abort
    await r.rollout.interrupt_leftovers()                                                  # … and the router restarted
    async with r.db.conn() as c:
        ro = await c.fetchrow("SELECT status, error FROM rollouts WHERE id = $1", roid)
    assert ro["status"] == "interrupted" and ro["error"].endswith("(while aborting)")
    await r.releases.step(rel["id"])
    st = await get(farm, rel["id"])
    assert st["status"] == "stopped" and "someone was aborting it" in st["error"] and st["auto_resumes"] == 0
    async with r.db.conn() as c:
        assert await c.fetchval("SELECT status FROM rollouts WHERE id = $1", roid) == "interrupted"


def test_pause_wait_ends_when_paused():
    """Review #3: `releases pause --wait` waited for a paused release to leave 'paused' — until its timeout."""
    import time as _t
    from comfyfarm import ctl
    calls = []

    class F:
        def call(self, method, path, body=None, query=None):
            calls.append(path)
            if path == "/api/admin/releases":
                return [{"id": 4}]
            return {"id": 4, "status": "paused", "last_action": "advance", "position": 0, "plan": [{}], "waiting": None,
                    "error": None}
    args = ctl.parser().parse_args(["releases", "pause", "--wait", "--wait-timeout", "2", "--json"])   # as typed
    args.poll = 0.01
    real_connect = ctl.connect
    ctl.connect = lambda a: F()
    t0 = _t.monotonic()
    try:
        args.fn(args)
    finally:
        ctl.connect = real_connect
    assert _t.monotonic() - t0 < 1.0 and "/api/admin/releases/4/pause" in calls
