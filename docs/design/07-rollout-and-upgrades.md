# 07 — Rolling restarts and upgrades

ComfyUI upgrades break things: custom nodes, the venv, the frontend. The farm has to change versions one worker at a
time, verify, and stop at the first failure.

## Shared contract: `comfy-upgrade/1`

ComfyFarm implements the **router side** of `comfy-upgrade/1`, a contract shared with another farm router so both can
use the same builder, launcher and artifact store. The full contract text (v1.1) is in
[`docs/contracts/comfy-upgrade-1.md`](../contracts/comfy-upgrade-1.md); this repository's copy is the canonical one.
Changes require agreement of both implementations and follow the contract's versioning rules. What the router must
provide:

1. **Render** — `GET /api/worker_profile?instance=` returns the exact `argv`/`env`/`sync`/`files`/`require` for that
   instance with a content hash `rev`; 403 for a caller that is not the assigned host, 404 for no assignment.
2. **Badge** — compare a worker's `/system_stats` `system.argv` with the render's `argv[1:]` → `match | differs`.
   `rev` is embedded in the extra-model-paths yaml file name so a venv-only change is visible (P15: `sys.argv` has no
   interpreter path).
3. **Restart backend** — `restart(instance)` / `status(instance)`; `ExecMainStatus == "2"` means the launcher refused.
4. **Rollout semantics** — one instance at a time, drain → reassign → restart → wait for `match` → undrain; on failure
   revert that instance only and skip the rest; audit every change.

The launcher is the security boundary: it validates the render against allow-lists, so a compromised router cannot run
arbitrary commands on workers.

## Rollout algorithm (router side)

| Step | Detail | Why |
|---|---|---|
| maintenance on | then wait one dispatcher cycle + margin | a claim in flight must not land on a draining worker (the old snapshot race; with `SKIP LOCKED` + re-check under lock the wait is a safety margin, not a correctness requirement) |
| drained | ledger has no job on it **and** worker `/queue` is empty, twice in a row, and once more right before restart | two signals with different lag; a job arriving late must be seen |
| restart | via the configured backend | — |
| observe the restart | the worker must be seen **down** (2 failed probes) within 60 s, else the step fails | a restart call that did nothing must not count as done; PID/uptime are useless (ComfyUI's own restart `execv`s, PID unchanged) |
| wait for up + `match` | time limit | — |
| verify | `/object_info` loads; optional smoke workflow; validation endpoint rejects a deliberately broken workflow with 400 + `node_errors` | `validate_prompt` is internal API; the smoke test catches signature changes |
| undrain | — | — |

- Startup is **serialised** across workers (lock, max wait 15 min): two workers importing the same venv/nodes from shared
  storage at once produced import failures. Draining may overlap.
- Window: up to K workers draining at once; refill a slot with the worker whose running job has the **shortest remaining
  time** (`elapsed × (100 − p) / p`), not by list order; wait 4 s after a worker returns before taking the next one so
  capacity never dips below the window.
- **Canary stop:** the first failed worker stops new steps; steps already running finish; the failed worker stays in
  maintenance (safe default).
- No silent fallback: if the configured restart backend fails, the step fails. (An in-app soft restart re-executes the
  same argv/venv and **cannot change versions** — falling back to it once reported success for an upgrade that never
  happened.)
- After the rollout, refresh the group's `/object_info` snapshot once (D-20). Never invalidate in the middle.
- A rollout whose ledger becomes read-only (HA failover) pauses; if it stays read-only for 60 s the step fails.

## Restart backends (plugins)

| Backend | Use |
|---|---|
| `ssh-forced-command` | per-host SSH key restricted to `restart <instance>` / `status <instance>` |
| `http-agent` | small per-host agent with token + allow-list (Windows-friendly) |
| `systemd-local` | router and worker on the same host |
| `manual` | the dashboard asks an operator to restart and waits for the badge |

## Contract v1.1 additive fields (adopted, §9)

Our proposal for mixed CUDA/ROCm farms with a Windows worker was adopted by the contract's co-owner as additive fields
within `comfy-upgrade/1` (export edition v1.1, §9):

- `venv` manifest `accelerator` (`cuda|rocm|cpu`) + `arch[]` (device code actually present: `sm_*`/PTX, `gfx*`); class C
  reports become "accelerator arch reports".
- `platform` (`posix|windows`, absent = posix) in the render and the `venv` manifest. Launchers **must refuse** (exit 2) a
  platform they do not implement — that rule is what makes the change safe for old launchers. Windows launchers use
  `Scripts\python.exe`, case-insensitive prefix checks, and run ComfyUI as a child process (no PID-preserving `execve`).

**Router obligations (ComfyFarm enforces both when assigning profiles):**
1. Never assign a venv whose manifest `platform` differs from the worker's (`capabilities.os`, P15).
2. Treat a venv manifest without `accelerator` as *unknown* and never auto-assign it; an admin may assign it explicitly.
   With `accelerator`, auto-assignment also requires the worker's backend (and, when `arch` is present, the GPU's arch)
   to match.

## Implementation notes (M4b)

- Code: `rollout/render.py` (render + badge), `rollout/engine.py`, `rollout/backends.py`, `api/rollout.py`; worker
  side `launcher.py`, `agent.py`, `publish.py` (standard library only, no router imports). Setup: [guide](../guide/rollouts.md).
- One rollout at a time (unique index); its state lives in `rollouts` / `rollout_steps`, every change in `audit_log`.
- Drained = no job of the worker in the ledger **and** its `/queue` empty, twice 2 s apart, once more under the
  startup lock right before the restart. A worker that does not answer counts as empty (a dead worker runs nothing).
- Seen down = two consecutive *connection refused* probes (a blocked loop is busy, not down). The backend's `status`
  is read at most every 5 s; `ExecMainStatus == "2"` fails the step at once ("launcher refused").
- Startup serialisation is an in-process lock: one router drives a rollout. Multi-router HA (later) needs it in the ledger.
- Verify: `/object_info` parses and is non-empty; `POST /prompt` with an unknown node class answers 400; optional smoke
  workflow (EmptyImage → PreviewImage) must succeed.
- Failure after the assignment changed → revert that worker (old profile, restart, `match`), left in maintenance;
  failure before (drain timeout) → nothing changed, back to service. Either stops new steps (canary stop).
- The old profile is what the worker **runs** when the rollout starts, not its assignment (D-45): the profile whose
  render its argv matches — its assignment, the targets of its successful rollouts, then any profile. A worker that
  already ran the target (a restart rollout) has no way back: its failed step says so ("no earlier profile to go back
  to: stays on …") instead of "reverted".
- Interrupted rollouts are resumed or aborted by a person (D-38). An engine error (database busy or gone) interrupts
  the rollout the same way — it is never picked up again on its own. On resume a step caught while reverting finishes
  its revert (never forward), and a failure recorded before the interruption still stops new steps.
- The re-check under the startup lock honours Abort and gives up after a few seconds (the step drains again without
  the lock): the lock is never held for a drain.
- Contract interpretations this implementation makes where the text is silent: `tree_sha256` lines are
  `f <path> <size>` / `l <path> <target>`, sorted, newline-joined, excluding the top-level `manifest.json` and `READY`
  (only our publisher and launcher compare it); `rev` hashes the render as JSON with sorted keys and no whitespace;
  the extra-model-paths yaml carries only `custom_nodes`; a venv's base interpreter lies outside the venv and must
  exist at the same path on every worker using it.

## Going back: the user database (0.1.0-dev.32, D-61)

ComfyUI keeps a user database (`comfyui.db` in the user directory) and upgrades it with the migrations its core carries
(`alembic_db/versions`). A rollout to a core with migrations the running one lacks upgrades it on the first start; going
back afterwards (a failed step's revert, or a later rollout of the old profile) may leave the old core unable to read
it. Publishing records a core's migrations in its manifest (`user_db_revisions`; for cores published before, the router
counts them in the store). `GET /api/admin/rollouts/preview?profile_id=&group_id=&workers=` gives, per worker, the core
it runs now (as the revert target is chosen), the target core and a verdict — same core · no change · adds N · removes
N · unknown (the router cannot see the store) — and the start returns the same words as warnings; the dashboard asks
before it starts. In ComfyUI 0.41 the database is used only with the assets system on (`--enable-assets`), off by
default; the words say when a profile leaves it off. With it on, the workers share the user directory: during a
rollout, upgraded workers and those not yet upgraded open the same database.
