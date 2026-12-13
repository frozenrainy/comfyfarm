"""Before a model is deleted: which jobs name it (queued and running ones can fail) — bounded, never the whole history."""
import json
import time
import uuid

import httpx
import pytest

from comfyfarm.api import models as models_api
from comfyfarm.app import create_app
from conftest import fast_settings

H = {"X-ComfyFarm-User": "admin"}


@pytest.fixture
async def farm(dsn):
    app = create_app(fast_settings(dsn))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://farm") as c:
            yield app.state.router, c


async def add_model(r, folder, filename):
    async with r.db.conn() as c:
        return await c.fetchval("INSERT INTO models(folder, filename, repo, path, state, key) VALUES ($1, $2, 'x/y', $2, 'ready', "
                                "'k-' || $2) RETURNING id", folder, filename)


async def add_job(c, status, prompt):
    jid = await c.fetchval("INSERT INTO jobs(prompt_id, status, priority, owner) VALUES ($1, $2, 0, 'alice') RETURNING id",
                           uuid.uuid4(), status)
    await c.execute("INSERT INTO job_payloads(job_id, prompt) VALUES ($1, $2)", jid, prompt)
    return jid


def ckpt(name):
    return {"4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": name}}}


async def test_the_jobs_that_name_a_model_are_counted_queued_apart_from_recent(farm):
    r, c = farm
    mid = await add_model(r, "checkpoints", "sub/모델-1.safetensors")
    async with r.db.conn() as db:
        q = await add_job(db, "pending", ckpt("sub/모델-1.safetensors"))
        w = await add_job(db, "running", ckpt("sub\\모델-1.safetensors"))          # a Windows worker's list
        await add_job(db, "pending", ckpt("sub/모델-1.safetensors.bak"))         # another file: the name is whole
        await add_job(db, "pending", ckpt("other.safetensors"))
        for _ in range(3):
            await add_job(db, "completed", ckpt("sub/모델-1.safetensors"))
    u = (await c.get(f"/api/admin/models/{mid}/usage", headers=H)).json()
    assert u["checked"] and [x["id"] for x in u["active"]] == [q, w] and u["recent"] == 3, u
    assert (await c.get("/api/admin/models/999999/usage", headers=H)).status_code == 404
    assert (await c.get(f"/api/admin/models/{mid}/usage", headers={"X-ComfyFarm-User": "mallory"})).status_code == 403


async def test_a_check_that_takes_too_long_says_it_does_not_know(farm, monkeypatch):
    r, c = farm
    mid = await add_model(r, "checkpoints", "a.safetensors")
    monkeypatch.setattr(models_api, "USAGE_TIMEOUT_MS", 200)
    monkeypatch.setattr(models_api, "USAGE_ACTIVE_SQL", "SELECT 1 AS id, 'x' AS status, pg_sleep(2), $1::text, $2::text, $3::job_status[]")
    t = time.monotonic()
    u = (await c.get(f"/api/admin/models/{mid}/usage", headers=H)).json()
    assert u == {"checked": False, "why": "the check took longer than 0.2 s — not known"} and time.monotonic() - t < 1.5


async def test_the_check_stays_fast_with_a_long_history(farm):
    """20,000 jobs of ~20 KB each (400 MB of workflows): the check reads the queued ones and the last 500, not all."""
    r, c = farm
    mid = await add_model(r, "checkpoints", "needle.safetensors")
    async with r.db.conn() as db:
        await db.execute(
            "INSERT INTO jobs(prompt_id, status, priority, owner) SELECT gen_random_uuid(), 'completed', 0, 'alice' "
            "FROM generate_series(1, 20000)")
        await db.execute(
            "INSERT INTO job_payloads(job_id, prompt) SELECT id, jsonb_build_object('4', jsonb_build_object('class_type', "
            "'CheckpointLoaderSimple', 'inputs', jsonb_build_object('ckpt_name', 'other.safetensors', 'pad', "
            "(SELECT string_agg(md5(id::text || g::text), '') FROM generate_series(1, 600) g)))) FROM jobs")
        q = await add_job(db, "pending", ckpt("needle.safetensors"))
        await db.execute("ANALYZE jobs; ANALYZE job_payloads")
        whole = time.monotonic()
        n = await db.fetchval("SELECT count(*) FROM job_payloads WHERE strpos(prompt::text, '\"needle.safetensors\"') > 0")
        whole = time.monotonic() - whole
        plan = "\n".join(x[0] for x in await db.fetch("EXPLAIN " + models_api.USAGE_RECENT_SQL.replace("$1", "'a'").replace(
            "$2", "'b'").replace("$3::job_status[]", "'{pending}'::job_status[]").replace("$4", "500")))
    t = time.monotonic()
    u = (await c.get(f"/api/admin/models/{mid}/usage", headers=H)).json()
    took = time.monotonic() - t
    assert u["checked"] and [x["id"] for x in u["active"]] == [q] and u["recent"] == 0 and n == 1
    assert "Seq Scan on job_payloads" not in plan, plan                   # each workflow by its key, not all of them
    assert took < max(1.0, whole / 3), (took, whole)                       # well under reading the whole history
    print(f"usage check {took * 1000:.0f} ms (server {u['ms']} ms) vs reading every workflow {whole * 1000:.0f} ms")


async def test_every_queued_job_is_looked_at_not_the_first_thousand(farm):
    """Review #4: only the oldest 1,000 active jobs were read and the answer still said "checked"."""
    r, c = farm
    mid = await add_model(r, "loras", "late.safetensors")
    async with r.db.conn() as db:
        await db.execute("INSERT INTO jobs(prompt_id, status, priority, owner) SELECT gen_random_uuid(), 'pending', 0, 'alice' "
                         "FROM generate_series(1, 1100)")
        await db.execute("INSERT INTO job_payloads(job_id, prompt) SELECT id, '{\"1\": {\"inputs\": {}}}'::jsonb FROM jobs")
        late = await add_job(db, "pending", ckpt("late.safetensors"))
    u = (await c.get(f"/api/admin/models/{mid}/usage", headers=H)).json()
    assert u["checked"] and [x["id"] for x in u["active"]] == [late], u
