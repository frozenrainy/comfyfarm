# 20 — Releases: rollouts driven one after another (D-62)

Status: **built (0.1.0-dev.32)** — `rollout/release.py`, `api/releases.py`, migration 0022. The open questions of the draft
were decided as proposed (end of this document).

## Why

A rollout (07) moves one list of workers to one profile. A farm upgrade is several of them: every GPU group, and the UI
worker, each with its own profile (the roles' halves of a build's template), each better started with one worker
before the rest. Today a person starts each, waits, checks, starts the next. Most of the time is waiting for long jobs
to end before a worker can drain — a farm of the same design measured over five hours for three groups (7 + 7 GPU
workers and 2 UI workers), one worker waiting 140 minutes for its job — so the person must stay for hours to press the
next button.

A **release** is that sequence, planned once and driven by the router: one worker of a group first, a smoke job on it,
then the rest of the group, then the next group; the router keeps going on its own and stops for a person when anything
fails. The engine (07) is unchanged: a release starts ordinary rollouts and reads their outcome.

## Words

- **Release** — a target per role (a GPU profile, a UI profile), a plan, a position in it, a status.
- **Leg** — one rollout the release starts: `{group, role, kind: canary | rest, worker_ids}`.
  - **Canary** — one worker of a group: the one whose job ends soonest when the leg starts (idle first, the engine's
    own measure), with `smoke: true`.
  - **Rest** — the group's other workers, with the group's window (default 1).
- **Plan** — the legs in order, fixed when the release starts (the workers of each group as they are then; a worker
  added later is not in it).

## Plan

```
for each GPU group, by name:   canary leg → rest leg            (a group of one worker: the canary leg only)
the UI worker(s):              one leg (canary + rest if several)    — placed by ui_order (below)
```

- A worker that already runs its role's target (`running_profile`, the badge's test) is left out of its leg; a leg
  left empty is skipped. `options.restart` puts them back in (07: after *Set up again*).
- A disabled worker, or one without an instance, is not in the plan. A worker in maintenance is in it, and its step
  keeps maintenance as it found it (D-46).
- **ui_order** (*open*, default proposed below): `last` or `first`.
  - ComfyFarm's guide says "the UI worker first", for node packs: its rollout is quick, and the editor then knows the
    new nodes' widgets.
  - For a **new core** the other order is safer. With the UI first, a new frontend sends work to old cores for the
    hours the GPU groups take. With it last, new cores take an old frontend's workflows — the direction ComfyUI keeps
    compatible. A failure then reaches the screen people work on last.
  - **Proposed**: `last` when the GPU target's core differs from what the workers run, `first` when only nodes or
    venvs change. Shown on the start screen, changeable there.

## State

```
releases
  id, status, last_action ('advance' | 'go_back'), position (the leg being driven or next),
  plan jsonb [ {group_id, role, kind, worker_ids, rollout_id?, outcome?} ],
  targets jsonb {gpu: profile_id, ui: profile_id}, ui_order, options jsonb (window per group, drain/start timeouts),
  auto_resumes int, created_by, created_at, finished_at, error
  unique index: at most one release in running | paused | stopped | going_back
rollouts.release_id, rollouts.release_leg   (nullable; the rollout history shows which release started it)
```

| status | meaning |
|---|---|
| running | driving legs forward |
| paused | a person asked to stop after the current leg; nothing new starts |
| stopped | **a person's turn**: a leg failed, was aborted, or was interrupted in a way the router does not resume on its own |
| going_back | moving workers back to what they ran before the release |
| succeeded · gone_back · abandoned | over |

Everything is in the database: a router restart, or a person closing the browser, loses nothing; the driver started
again reads the release and goes on.

## The driver

A task of the router, like the engine's loop, every few seconds:

```
release running:
  current leg's rollout   running/aborting → wait
                          succeeded       → outcome done, position += 1, start the next leg (or: succeeded)
                          failed/aborted  → status stopped (the engine already put the failed worker back, D-45)
                          interrupted     → see "Restarts"
  no rollout yet          → start it (below)
release going_back: the same, over the go-back legs
```

**Starting a leg — look again right before acting.** The driver reads the release, then acts; a person may press
*Pause* or *Abandon* in between. So a leg is started inside one transaction that:
1. locks the release row (`SELECT … FOR UPDATE`) and checks its status is still running (or going_back);
2. picks the canary worker;
3. inserts the rollout and its steps — the same code the API's start uses (moved out of the handler);
4. records `rollout_id` on the leg.

*Pause*, *Abandon* and *Go back* lock the same row, so either the leg starts first and the person's action sees it, or
the action comes first and no leg starts.

- **Another rollout already active** (started by hand; at most one runs at a time): the leg waits and the release says
  "waiting for rollout #n".
- **Abandon** stops the release and aborts the leg running then.
- **Pause** lets the running leg finish and starts no new one.

## Restarts

A router restart interrupts the running rollout (07; D-38: a step caught mid-restart has an unknown outcome, so a
person decides). The release keeps that rule and resumes only what is safe to resume:

- **Interrupted between steps** — every step pending or final: the driver resumes the rollout itself. This is what
  `POST /rollouts/{id}/resume` does, and nothing was half done. At most three times per release (`auto_resumes`); after
  that, stopped.
- **A step left in flight** (draining, restarting, starting, verifying, reverting): stopped, saying so. The person
  resumes or aborts the rollout, as today, and then resumes the release.
- **Interrupted while going back**: resuming goes on going back. The release records `last_action`, and a retry follows
  it — never "advance" after "go back". Without this, a retry would move a worker that was halfway back up to the new
  profile again.

## A person's turn

When stopped (or paused, or after success), the release offers:

- **Resume** — the failed leg's workers that did not reach the target go again (a new rollout of them, same leg), then
  the plan goes on.
- **Go back** — every worker that runs a target of this release goes back to the profile its step in this release came
  from (`rollout_steps.from_profile_id` of its `done` step).
  - **Counted by worker, not by leg status**: the workers whose running profile is a target now. A half-done leg, or a
    worker someone moved back by hand meanwhile, is then counted as it is.
  - A worker on a target with no `done` step of this release to say where it came from (moved there by hand) is
    listed as not moved: guessing its way back would be a guess.
  - Order: the reverse of the plan, as legs (canary first per group), `last_action = go_back`.
  - On a succeeded release this is "back to the previous version" (the proposal's ③): the same thing.
- **Abandon** — the release ends; workers stay where they are; their profiles are what each runs (the badge says).

The start screen and the stopped release show what D-61 says about the user database for the move — going back to an
older core is exactly the case it is about.

## API and command line

```
POST /api/admin/releases                 {gpu_profile_id, ui_profile_id?, group_ids?, ui_order?, options?}
                                         → the plan (who, in which leg, and what is skipped and why) + database words
POST /api/admin/releases/preview         the same, nothing started
GET  /api/admin/releases[/{id}]          the plan, each leg's rollout and its steps
POST /api/admin/releases/{id}/pause | resume | go-back | abandon
comfyfarm-ctl releases start --gpu-profile P [--ui-profile U] [--group G …] [--ui-order first|last] --wait
comfyfarm-ctl releases status|pause|resume|go-back|abandon [ID] [--wait]
```

Every action is audited (`release #n (user)` as the rollouts' actor).

**Dashboard** (System → Rollout):
- *Release* next to *Start rollout*: pick the two profiles, groups and order; see the plan before starting.
- A release card above the active rollout: legs as a row of chips (done · running · waiting · failed · skipped), the
  running leg's rollout as today, the four buttons.

## Notifications (D-63)

One webhook URL (System → Settings, `webhook_url`; empty = off). `core/notify.py` POSTs JSON —
`{"event", "text", "at", "release"?, "rollout"?, …}`, where `text` is a line a person reads — for:
- releases: started · leg started / done · stopped (with why) · going back · abandoned · succeeded · gone back;
- rollouts: started (by hand) · succeeded / failed / aborted (failed steps named).

A queue in memory and one sender. Each POST is tried four times (after 2, 10 and 30 s). Nothing waits for it, and a full
queue drops (logged). A notification never delivered is an audit entry ("notification failed", the HTTP status or error
type). The URL is never in the audit log or an error: it often carries a token, so the setting is audited as
(set)/(cleared).

## Tests (fake hosts, as test_rollout)

1. Two groups + UI, all fine:
   - the legs run in order, with the canary first and smoke only on canaries;
   - workers already on the target are skipped;
   - the release succeeds.
2. A canary fails: that worker goes back (engine), the rest of the group is untouched, the release is stopped.
   - *Resume*: the canary goes again and the plan continues.
   - *Go back* instead: only the workers on the target move.
3. *Pause* during a leg: the leg finishes, nothing else starts. *Resume* goes on.
4. *Abandon* pressed while the driver starts a leg (the lock): either no leg starts, or it starts and is aborted —
   never a leg left running for an abandoned release.
5. Router restart:
   - between steps → resumed on its own, and not a fourth time;
   - mid-step → stopped, saying which step.
6. Restart while going back: it goes on going back. A test that runs it through "advance" must fail.
7. A rollout started by hand blocks the next leg: the release waits and says so, then goes on.
8. Go back counts by worker: a worker moved by hand to the old profile mid-release is not moved again; a worker outside
   the release that runs the target is left alone.

All eight are in `tests/test_release_driver.py`. With the row lock, the `last_action` branch or the "between steps" check
taken out, their tests fail (checked).

## Decided at review (as proposed)

1. `ui_order` default: `last` for a core change, `first` otherwise; the start screen shows why and can change it.
2. A canary in every group: groups can differ (GPU, driver), and the cost is a few minutes per group.
3. *Pause* waits for the running leg; *Abandon* aborts it.
4. At most three resumes on its own, and only between steps (D-38).
