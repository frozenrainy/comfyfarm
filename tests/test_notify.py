"""The webhook (System → Settings): checked, never shown in the audit log, retried, and fed by rollouts and releases."""
import asyncio
import json

import httpx
import pytest
from aiohttp import web

from comfyfarm.app import create_app
from conftest import fast_settings, free_port
from test_release_driver import FAST, farm as release_farm, get, drive, release  # noqa: F401 (the fixture)

H = {"X-ComfyFarm-User": "admin"}


@pytest.fixture
async def farm(dsn):
    app = create_app(fast_settings(dsn))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://farm") as c:
            yield app.state.router, c


@pytest.fixture
async def hook():
    """A webhook receiver: answers the codes queued in `fail` (then 200) and keeps what it got."""
    got, fail = [], []

    async def take(request):
        got.append(await request.json())
        return web.Response(status=fail.pop(0) if fail else 200)
    app = web.Application()
    app.router.add_post("/hook/{token}", take)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    yield {"url": f"http://127.0.0.1:{port}/hook/SECRET-TOKEN-1", "got": got, "fail": fail}
    await runner.cleanup()


async def audit_text(c):
    return json.dumps((await c.get("/api/admin/audit", headers=H)).json())


async def test_the_webhook_setting_is_checked_and_never_in_the_audit_log(farm, hook):
    r, c = farm
    for bad in ("ftp://x/y", "https://user:pw@hooks.example/x", "not a url", "https://x/" + "a" * 2100):
        assert (await c.put("/api/admin/settings", json={"webhook_url": bad}, headers=H)).status_code == 400, bad
    assert (await c.put("/api/admin/settings", json={"webhook_url": hook["url"]}, headers=H)).status_code == 200
    assert (await c.get("/api/admin/settings", headers=H)).json()["webhook_url"]["value"] == hook["url"]   # admins see it
    assert (await c.put("/api/admin/settings", json={"webhook_url": ""}, headers=H)).status_code == 200
    log = await audit_text(c)
    assert "SECRET-TOKEN-1" not in log and "(set)" in log and "(cleared)" in log


async def test_a_notification_is_retried_and_one_that_never_arrives_is_audited_without_its_url(farm, hook):
    r, c = farm
    await c.put("/api/admin/settings", json={"webhook_url": hook["url"]}, headers=H)
    r.notifier.delays = (0.05, 0.05, 0.05)
    hook["fail"][:] = [500, 502]
    r.notifier.emit("release.stopped", "release #7 stopped — leg 1 failed", release=7)
    for _ in range(100):
        if hook["got"] and len(hook["got"]) == 3:
            break
        await asyncio.sleep(0.05)
    assert len(hook["got"]) == 3 and hook["got"][-1]["event"] == "release.stopped" and hook["got"][-1]["release"] == 7
    assert hook["got"][-1]["text"] == "release #7 stopped — leg 1 failed" and hook["got"][-1]["at"]
    hook["fail"][:] = [500] * 4
    r.notifier.emit("rollout.failed", "rollout #3 failed", rollout=3)
    for _ in range(100):
        if "notification failed" in await audit_text(c):
            break
        await asyncio.sleep(0.05)
    log = await audit_text(c)
    assert "notification failed" in log and "HTTP 500" in log and "SECRET-TOKEN-1" not in log
    # without a URL nothing is sent
    await c.put("/api/admin/settings", json={"webhook_url": ""}, headers=H)
    n = len(hook["got"])
    r.notifier.emit("rollout.succeeded", "x")
    await asyncio.sleep(0.3)
    assert len(hook["got"]) == n


async def test_a_release_that_stops_says_so_and_why(release_farm, monkeypatch):
    sent = []
    monkeypatch.setattr(release_farm["r"].notifier, "emit", lambda event, text, **d: sent.append((event, text)))
    release_farm["hosts"]["w1"].modes = ["broken"]
    rel = await release(release_farm)
    await drive(release_farm, rel["id"], lambda x: x["status"] != "running")
    assert [e for e, _ in sent] == ["release.started", "release.leg_started", "rollout.failed", "release.stopped"], sent
    stop = dict(sent)["release.stopped"]
    assert stop.startswith(f"release #{rel['id']} stopped — leg 1 (g1, one worker first)") and "w1" in stop
    assert "w1 reverted" in dict(sent)["rollout.failed"]


async def test_a_query_without_a_path_is_a_webhook(farm):
    """Review #6: the error said "put a token in the path or query" and refused https://host?token=…"""
    r, c = farm
    assert (await c.put("/api/admin/settings", json={"webhook_url": "https://hooks.example.com?token=abc"}, headers=H)).status_code == 200


async def test_a_dead_webhook_never_holds_the_others_back(farm):
    """Review #8: one sender, each undelivered notification holding it for its retries — the rest waited minutes."""
    r, c = farm
    got = []

    async def take(request):
        body = await request.json()
        got.append(body["event"])
        return web.Response(status=500 if body["event"] == "dead" else 200)
    app = web.Application()
    app.router.add_post("/h", take)
    runner = web.AppRunner(app)
    await runner.setup()
    port = free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    try:
        await c.put("/api/admin/settings", json={"webhook_url": f"http://127.0.0.1:{port}/h"}, headers=H)
        r.notifier.delays = (1.0, 1.0, 1.0)
        r.notifier.emit("dead", "x")
        r.notifier.emit("alive", "y")
        await asyncio.sleep(0.5)
        assert "alive" in got and got.count("dead") == 1              # not behind the dead one's retries
        for _ in range(60):
            if r.notifier.down:
                break
            await asyncio.sleep(0.1)
        n = got.count("dead")
        r.notifier.emit("dead", "x")                                    # down: one try, no backoff
        await asyncio.sleep(0.4)
        assert got.count("dead") == n + 1
        r.notifier.emit("alive", "y")
        await asyncio.sleep(0.4)
        assert not r.notifier.down                                       # back up after one that arrived
    finally:
        await runner.cleanup()


async def test_an_interrupted_rollout_is_said(farm, monkeypatch):
    """Review #5: a rollout that stops for a person after an engine error or a restart sent nothing."""
    r, c = farm
    sent = []
    monkeypatch.setattr(r.notifier, "emit", lambda event, text, **d: sent.append((event, text)))
    async with r.db.conn() as db:
        pid = await db.fetchval("INSERT INTO profiles(name, core, venv) VALUES ('p', 'c', 'v') RETURNING id")
        a = await db.fetchval("INSERT INTO rollouts(target_profile_id, created_by) VALUES ($1, 'x') RETURNING id", pid)
    await r.rollout.interrupt(a, "engine error during the rollout: Boom")
    assert sent == [("rollout.interrupted", f"rollout #{a} interrupted — engine error during the rollout: Boom; its workers "
                                            "stay in maintenance until it is resumed or aborted")]
