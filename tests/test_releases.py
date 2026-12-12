"""New ComfyUI releases (docs/design/15 "New releases") and the user database across cores (docs/design/07 "Going back")."""
import json
import os
import subprocess
import time

import httpx
import pytest

from comfyfarm import builder, publish, upstream
from comfyfarm.app import create_app
from comfyfarm.rollout import render as rd
from conftest import fast_settings, free_port
from test_recipe import ROOT, git_repo

H = {"X-ComfyFarm-User": "admin"}
A, B, C, D = "a" * 40, "b" * 40, "c" * 40, "d" * 40
LS = (f"{A}\trefs/tags/v0.41.0\n{B}\trefs/tags/v0.47.1\n{C}\trefs/tags/v0.47.1^{{}}\n{D}\trefs/tags/v0.48.0-rc1\n"
      f"{D}\trefs/tags/v0.9.10\n{A}\trefs/heads/master\n")


def ls_remote(out=LS, seen=None):
    def git_net(argv, env=None, tries=None):
        if seen is not None:
            seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, out, "")
    return git_net


# ---- listing --------------------------------------------------------------------------------------------------
def test_only_stable_tags_count_and_an_annotated_tag_is_its_commit():
    tags = upstream.stable_tags(LS)
    assert tags == {"v0.41.0": A, "v0.47.1": C, "v0.9.10": D}           # peeled commit; no -rc; no branches
    assert upstream.newer("v0.41.0", tags) == ["v0.47.1"]              # 0.9.10 is older than 0.41.0, not newer
    assert upstream.newer("v0.47.1", tags) == []
    assert upstream.newer(A, tags) == ["v0.47.1", "v0.41.0", "v0.9.10"]  # a commit says nothing: all, newest first
    assert upstream.version("v0.48.0-rc1") is None and upstream.version("0.47.1") is None


def test_a_check_never_raises_and_says_what_went_wrong():
    def offline(argv, env=None, tries=None):
        raise subprocess.CalledProcessError(128, argv, "", "Could not resolve host: github.com")
    got = upstream.check("https://github.com/comfyanonymous/ComfyUI.git", "v0.41.0", offline)
    assert got["newer"] == [] and "could not list" in got["error"] and got["latest"] is None
    got = upstream.check("https://github.com/comfyanonymous/ComfyUI.git", "v0.41.0", ls_remote(),
                         frontend=lambda repo, commit: "1.30.6", built={"comfyui-0.47.1"})
    assert got["latest"] == "v0.47.1" and got["newer"] == [{"tag": "v0.47.1", "commit": C, "built": True, "frontend": "1.30.6"}]


def test_the_frontend_version_comes_from_one_raw_file_and_github_only():
    asked = []

    class Resp:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return self.body[:n]

    def opener(url, timeout):
        asked.append(url)
        return Resp(b"torch\ncomfyui-frontend-package==1.30.6\ncomfyui-workflow-templates==0.1\n")
    assert upstream.frontend_version("https://github.com/comfyanonymous/ComfyUI.git", C, "https://mirror.example/raw",
                                     opener=opener) == "1.30.6"
    assert asked == [f"https://mirror.example/raw/comfyanonymous/ComfyUI/{C}/requirements.txt"]   # never api.github.com
    assert upstream.frontend_version("https://gitlab.com/x/y", C, opener=opener) is None
    assert upstream.frontend_version("https://github.com/x/y", "main", opener=opener) is None      # a commit only
    assert len(asked) == 1


# ---- the builder ------------------------------------------------------------------------------------------------
@pytest.fixture
def box(tmp_path, monkeypatch):
    for d in ("requests", "status", "art", "share/recipes"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "share/recipes/rocm-x.json").write_text(json.dumps(
        {"recipe": "rocm-x", "comfyui": {"repo": "https://github.com/comfyanonymous/ComfyUI.git", "ref": "v0.41.0"}}))
    (tmp_path / "share/recipes/cuda-x.json").write_text(json.dumps(
        {"recipe": "cuda-x", "comfyui": {"repo": "https://github.com/comfyanonymous/ComfyUI.git", "ref": "v0.41.0"}}))
    seen, calls = [], []
    monkeypatch.setattr(publish, "git_net", ls_remote(seen=seen))
    monkeypatch.setattr(upstream, "frontend_version", lambda repo, commit, *a, **k: "1.30.6")

    def runner(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"template": "rocm-x-2"}).encode(), b"")
    b = builder.Builder(str(tmp_path / "requests"), str(tmp_path / "status"), str(tmp_path / "art"), str(tmp_path / "share"),
                        None, [], runner=runner)
    return b, tmp_path, seen, calls


def ask(tmp, doc):
    rid = f"{int(time.time() * 1000)}-{os.urandom(4).hex()}"
    (tmp / "requests" / f"{rid}.json").write_text(json.dumps(doc))
    return rid


def test_the_builder_lists_each_repository_once_and_the_policy_carries_it(box):
    b, tmp, seen, _ = box
    assert b.policy()["upstream"] is None                                 # never looked yet
    rid = ask(tmp, {"kind": "upstream"})
    assert b.pending("resolve") == [rid]                                  # the quick lane, not behind a build
    st = b.handle(rid)
    assert st["state"] == "done" and st["recipes"] == 2
    assert len(seen) == 1 and seen[0][:3] == ["git", "ls-remote", "--tags"]       # two recipes, one repository
    up = b.policy()["upstream"]["recipes"]
    assert up["rocm-x"]["newer"] == [{"tag": "v0.47.1", "commit": C, "built": False, "frontend": "1.30.6"}]
    b.handle(ask(tmp, {"kind": "upstream"}))
    assert len(seen) == 1                                                 # asked again within a minute: the last answer
    publish_fake(tmp / "art", "core", "comfyui-0.47.1")
    assert b.policy()["upstream"]["recipes"]["rocm-x"]["newer"][0]["built"] is True      # built since: said now


def test_a_build_with_a_newer_release_takes_only_a_release_of_the_recipes_repository(box):
    b, tmp, seen, calls = box
    st = b.handle(ask(tmp, {"kind": "build", "recipe": "rocm-x", "core_ref": "v0.47.1"}))
    assert st["state"] == "done" and st["core_ref"] == "v0.47.1" and st["core_commit"] == C, st
    argv = calls[-1]
    assert argv[argv.index("--core-ref") + 1] == "v0.47.1" and argv[argv.index("--core-commit") + 1] == C
    assert "--end-of-options" in seen[-1] and seen[-1][-1] == "https://github.com/comfyanonymous/ComfyUI.git"
    for bad, why in [("v0.50.0", "not a release of"), ("v0.48.0-rc1", "a release tag like"), ("master", "a release tag like"),
                     ("--upload-pack=sh", "a release tag like"), (A, "a release tag like"), (47, "a release tag like")]:
        st = b.handle(ask(tmp, {"kind": "build", "recipe": "rocm-x", "core_ref": bad}))
        assert st["state"] == "failed" and why in st["error"], (bad, st)
    assert len(calls) == 1                                                # nothing refused reached a build
    b.handle(ask(tmp, {"kind": "build", "recipe": "rocm-x"}))
    assert "--core-ref" not in calls[-1]                                  # the recipe's own release: as before


def publish_fake(art, kind, name, **extra):
    d = art / kind / name
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"contract": "comfy-upgrade/1", "kind": kind, "name": name, **extra}))
    (d / "READY").write_text("")
    return d


# ---- publishing a newer core --------------------------------------------------------------------------------------
@pytest.fixture
def two_releases(tmp_path, monkeypatch):
    comfy = tmp_path / "ComfyUI"
    old = git_repo(comfy, {"main.py": "x\n", "requirements.txt": "torch\n", "comfyui_version.py": '__version__ = "0.41.0"\n',
                           "alembic_db/versions/__init__.py": "", "alembic_db/versions/0001_assets.py": "#\n"}, tag="v0.41.0")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    git = lambda *a: subprocess.run(["git", "-C", str(comfy), *a], check=True, env=env, capture_output=True, text=True).stdout.strip()  # noqa: E731
    (comfy / "comfyui_version.py").write_text('__version__ = "0.42.0"\n')
    (comfy / "alembic_db/versions/0002_more.py").write_text("#\n")
    git("add", "-A")
    git("commit", "-qm", "0.42")
    git("tag", "-a", "v0.42.0", "-m", "release")                          # annotated, as releases often are
    new = git("rev-parse", "HEAD")
    recipe = {"recipe": "t-x", "comfyui": {"repo": str(comfy), "ref": "v0.41.0"}, "python": "3.12",
              "gpu": {"venv": "gv", "accelerator": "rocm", "arch": ["gfx1201"], "index": "https://example.invalid/rocm",
                      "env": {}, "flags": []},
              "ui": {"venv": "uv", "accelerator": "cpu", "index": "https://example.invalid/cpu", "env": {}, "flags": ["--cpu"]},
              "nodes": []}
    rdir = tmp_path / "rc" / "recipes"
    rdir.mkdir(parents=True)
    (rdir / "t-x.json").write_text(json.dumps(recipe))

    def fake_venv(art, name, python, reqs, acc, arch, pip, uv=None, manifest_extra=None, constraints=None, overrides=None):
        d = os.path.join(art, "venv", name)
        os.makedirs(d)
        m = publish.write_manifest(d, "venv", name, accelerator=acc, **(manifest_extra or {}))
        open(os.path.join(d, "READY"), "w").close()
        return m
    monkeypatch.setattr(publish, "publish_venv", fake_venv)
    monkeypatch.setattr(publish, "needed_through_dependencies", lambda *a, **kw: [])
    run = lambda **kw: publish.publish_recipe(str(tmp_path / "art"), "t-x", recipes=str(tmp_path / "rc"), ext=ROOT,  # noqa: E731
                                              log=lambda x: None, **kw)
    return {"run": run, "art": tmp_path / "art", "comfy": comfy, "old": old, "new": new, "git": git}


def test_a_newer_release_is_published_as_its_own_core_with_its_database_migrations(two_releases):
    s = two_releases
    t1 = s["run"]()
    assert t1["gpu"]["core"] == "comfyui-0.41.0" and t1["comfyui"] == "v0.41.0"
    t2 = s["run"](core_ref="v0.42.0", core_commit=s["new"])
    assert t2["gpu"]["core"] == "comfyui-0.42.0" and t2["comfyui"] == "v0.42.0" and t2["template"] != t1["template"]
    m = json.loads((s["art"] / "core" / "comfyui-0.42.0" / "manifest.json").read_text())
    assert m["source"]["commit"] == s["new"]                               # the commit, not the annotated tag object
    assert m["user_db_revisions"] == ["0001_assets.py", "0002_more.py"]
    assert json.loads((s["art"] / "core" / "comfyui-0.41.0" / "manifest.json").read_text())["user_db_revisions"] == ["0001_assets.py"]


def test_a_tag_that_moved_or_names_another_release_is_refused(two_releases):
    s = two_releases
    with pytest.raises(publish.Refused, match="the tag moved"):
        s["run"](core_ref="v0.42.0", core_commit=s["old"])                 # listed as one commit, fetched as another
    (s["comfy"] / "comfyui_version.py").write_text('__version__ = "0.41.0"\n')
    s["git"]("commit", "-qam", "oops")
    s["git"]("tag", "v0.43.0")
    with pytest.raises(publish.Refused, match="says 0.41.0"):
        s["run"](core_ref="v0.43.0")
    assert not (s["art"] / "core" / "comfyui-0.43.0").exists()


# ---- the router: releases, builds with one, and the database across cores ---------------------------------------------
@pytest.fixture
async def farm(dsn, tmp_path):
    builds, art = tmp_path / "builds", tmp_path / "art"
    for d in (builds / "requests", builds / "status", art):
        d.mkdir(parents=True)
    app = create_app(fast_settings(dsn, builds_dir=str(builds), artifacts_dir=str(art)))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://farm") as c:
            yield app.state.router, c, builds, art


async def test_the_router_shows_new_releases_and_asks_for_a_build_with_one(farm):
    r, c, builds, art = farm
    builder.write_json(str(builds / "status" / "policy.json"), {"recipes": ["rocm-x"], "node_sources": [],
                       "upstream": {"at": 1, "recipes": {"rocm-x": {"current": "v0.41.0", "newer": [{"tag": "v0.47.1"}]}}}})
    st = (await c.get("/api/admin/builder", headers=H)).json()
    assert st["releases"]["recipes"]["rocm-x"]["newer"][0]["tag"] == "v0.47.1"
    builder.write_json(str(builds / "status" / "upstream.json"), {"at": 2, "recipes": {"rocm-x": {"newer": [{"tag": "v0.48.0"}]}}})
    st = (await c.get("/api/admin/builder", headers=H)).json()
    assert st["releases"]["recipes"]["rocm-x"]["newer"][0]["tag"] == "v0.48.0"       # a fresh check, not the 30 s old policy
    rid = (await c.post("/api/admin/builder/releases", headers=H)).json()["id"]
    assert json.loads((builds / "requests" / f"{rid}.json").read_text()) == {"kind": "upstream"}
    rid = (await c.post("/api/admin/builds", json={"recipe": "rocm-x", "packs": False, "core_ref": "v0.47.1"}, headers=H)).json()["id"]
    assert json.loads((builds / "requests" / f"{rid}.json").read_text())["core_ref"] == "v0.47.1"
    for bad in ("master", "v0.47", "--x", "v0.47.1; rm -rf /"):
        assert (await c.post("/api/admin/builds", json={"recipe": "rocm-x", "packs": False, "core_ref": bad},
                             headers=H)).status_code == 400, bad
    rid = (await c.post("/api/admin/builds", json={"recipe": "rocm-x", "packs": False}, headers=H)).json()["id"]
    assert "core_ref" not in json.loads((builds / "requests" / f"{rid}.json").read_text())
    assert (await c.post("/api/admin/builder/releases", headers={"X-ComfyFarm-User": "mallory"})).status_code == 403


async def test_a_rollout_says_what_a_new_core_does_to_the_user_database(farm, tmp_path):
    r, c, builds, art = farm
    publish_fake(art, "core", "comfyui-0.41.0", user_db_revisions=["0001_assets.py"])
    publish_fake(art, "core", "comfyui-0.47.1", user_db_revisions=["0001_assets.py", "0009_created_at.py"])
    legacy = publish_fake(art, "core", "comfyui-0.40.0")                    # built before manifests said: counted
    (legacy / "alembic_db" / "versions").mkdir(parents=True)
    (legacy / "alembic_db" / "versions" / "0001_assets.py").write_text("#\n")
    publish_fake(art, "venv", "v1")
    prof = lambda name, core, flags=(): c.post("/api/admin/profiles", headers=H,  # noqa: E731
                                              json={"name": name, "core": core, "venv": "v1", "flags": list(flags)})
    p_old = (await prof("old", "comfyui-0.41.0")).json()["id"]
    p_new = (await prof("new", "comfyui-0.47.1")).json()["id"]
    p_assets = (await prof("assets", "comfyui-0.47.1", ["--enable-assets"])).json()["id"]
    p_legacy = (await prof("legacy", "comfyui-0.40.0")).json()["id"]
    gid = (await c.post("/api/admin/groups", json={"name": "g"}, headers=H)).json()["id"]
    wid = (await c.post("/api/admin/workers", json={"name": "w1", "base_url": f"http://127.0.0.1:{free_port()}", "group": "g"},
                        headers=H)).json()["id"]
    paths = {k: str(tmp_path / k) for k in rd.PATH_KEYS} | {"art": str(art)}
    assert (await c.put(f"/api/admin/instances/{wid}", headers=H, json={"instance": "w1", "port": 8188, "paths": paths})).status_code == 200
    assert (await c.post(f"/api/admin/instances/{wid}/assign", json={"profile_id": p_old}, headers=H)).status_code == 200

    async def preview(pid, **q):
        res = await c.get("/api/admin/rollouts/preview", params={"profile_id": pid, **q}, headers=H)
        assert res.status_code == 200, res.text
        return res.json()["workers"][0]
    d = await preview(p_new, group_id=gid)
    assert d["verdict"] == "adds" and d["added"] == ["0009_created_at.py"] and d["from_core"] == "comfyui-0.41.0"
    assert "check before going back" in d["words"] and "unused here" in d["words"] and d["used"] is False
    d = await preview(p_assets, workers=str(wid))
    assert d["used"] is True and "share the user directory" in d["words"]
    d = await preview(p_legacy, workers=str(wid))
    assert d["verdict"] == "no change" and d["words"] is None                # counted in the store: same migrations
    d = await preview(p_old, workers=str(wid))
    assert d["verdict"] == "same core" and d["words"] is None
    res = await c.post("/api/admin/rollouts", headers=H, json={"profile_id": p_new, "worker_ids": [wid]})
    assert res.status_code == 200 and any("adds 1 user database migration" in w for w in res.json()["warnings"]), res.text
    await c.post(f"/api/admin/rollouts/{res.json()['id']}/abort", headers=H)
    assert (await c.get("/api/admin/rollouts/preview", params={"profile_id": 99999}, headers=H)).status_code == 404
