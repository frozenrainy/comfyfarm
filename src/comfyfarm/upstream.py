"""Newer ComfyUI releases (docs/design/15 "New releases"): the builder lists the stable tags of the repository a recipe
names and says which are newer than the recipe's own. A build of one of them names the tag; the builder checks it again
(its own listing, pinned to the commit the tag names) — the router never names a repository or a commit.

No api.github.com: behind a proxy it did not answer at all (a field report from a farm of the same design). The listing is
`git ls-remote` — the transport a build fetches with — and the frontend version is one raw file, from a base address the
operator can point at a mirror (COMFYFARM_BUILD_RAW_BASE)."""
from __future__ import annotations

import datetime as dt
import os
import re
import urllib.request

STABLE = re.compile(r"^v(\d{1,4})\.(\d{1,4})\.(\d{1,4})$")          # v0.47.1 — no -rc, no other names
SHA = re.compile(r"^[0-9a-f]{40}$")
GITHUB = re.compile(r"^https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?$")
FRONTEND = re.compile(r"^\s*comfyui-frontend-package\s*==\s*([0-9][0-9A-Za-z.+-]{0,40})\s*$", re.M)
RAW_BASE = "https://raw.githubusercontent.com"
MAX_NEWER = 10
MAX_RAW = 64 * 1024


def version(tag) -> tuple[int, int, int] | None:
    m = STABLE.match(tag) if isinstance(tag, str) else None
    return tuple(int(x) for x in m.groups()) if m else None


def stable_tags(ls_remote: str) -> dict[str, str]:
    """`git ls-remote --tags` output → {tag: commit} for the stable tags only. An annotated tag's commit is its peeled
    line (`refs/tags/v1^{}`); a lightweight tag's is its own line."""
    own, peeled = {}, {}
    for line in ls_remote.splitlines():
        sha, _, ref = line.partition("\t")
        sha, ref = sha.strip(), ref.strip()
        if not SHA.match(sha) or not ref.startswith("refs/tags/"):
            continue
        name = ref[len("refs/tags/"):]
        if name.endswith("^{}"):
            peeled[name[:-3]] = sha
        else:
            own[name] = sha
    return {t: peeled.get(t, own[t]) for t in own if version(t)}


def newer(current: str | None, tags: dict[str, str]) -> list[str]:
    """Tags newer than `current`, newest first (all of them when `current` is not a stable tag: a commit says nothing
    about which release it is)."""
    cv = version(current)
    out = sorted((t for t in tags if cv is None or version(t) > cv), key=version, reverse=True)
    return out


def list_tags(repo: str, git_net) -> dict[str, str]:
    p = git_net(["git", "ls-remote", "--tags", "--end-of-options", repo])
    return stable_tags(p.stdout)


def frontend_version(repo: str, commit: str, raw_base: str | None = None, timeout: float = 10.0,
                     opener=urllib.request.urlopen) -> str | None:
    """The comfyui-frontend-package a core release pins (its requirements.txt) — shown next to the release. GitHub
    repositories only; anything that goes wrong is None (the release is shown without it)."""
    m = GITHUB.match(repo or "")
    if not m or not SHA.match(commit or ""):
        return None
    base = (raw_base or os.environ.get("COMFYFARM_BUILD_RAW_BASE") or RAW_BASE).rstrip("/")
    try:
        with opener(f"{base}/{m.group(1)}/{m.group(2)}/{commit}/requirements.txt", timeout=timeout) as r:
            text = r.read(MAX_RAW).decode("utf-8", "replace")
    except Exception:
        return None
    f = FRONTEND.search(text)
    return f.group(1) if f else None


def check(repo: str, current: str | None, git_net, frontend=None, built: set[str] | None = None) -> dict:
    """What one recipe's repository has beyond the recipe's own release. Never raises: an error is in the answer."""
    out = {"repo": repo, "current": current, "checked": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    try:
        tags = list_tags(repo, git_net)
    except Exception as e:                       # offline, proxy, a repository that is gone: say so, keep the rest
        return {**out, "error": f"could not list the releases: {str(e)[:200]}", "newer": [], "latest": None}
    if not tags:
        return {**out, "error": "no stable release tags (vX.Y.Z) in the repository", "newer": [], "latest": None}
    later = newer(current, tags)[:MAX_NEWER]
    latest = max(tags, key=version)
    rows = [{"tag": t, "commit": tags[t], "built": f"comfyui-{t[1:]}" in (built or set())} for t in later]
    if rows:
        rows[0]["frontend"] = (frontend or frontend_version)(repo, rows[0]["commit"])    # looked up now: replaceable
    return {**out, "latest": latest, "newer": rows}
