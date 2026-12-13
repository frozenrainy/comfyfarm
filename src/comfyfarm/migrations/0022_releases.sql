-- 0022: releases (docs/design/20) — rollouts the router starts one after another: per GPU group one worker first, then
-- the rest, then the next group, and the UI worker(s); stopped for a person when anything fails.
CREATE TABLE releases (
  id            bigserial PRIMARY KEY,
  status        text NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'paused', 'stopped', 'going_back', 'succeeded', 'gone_back', 'abandoned')),
  last_action   text NOT NULL DEFAULT 'advance' CHECK (last_action IN ('advance', 'go_back')),
  position      int NOT NULL DEFAULT 0,          -- the leg being driven, or the next one
  plan          jsonb NOT NULL DEFAULT '[]',     -- the legs forward: {role, group_id, group, kind, pool, to, rollout_id, outcome}
  back          jsonb NOT NULL DEFAULT '[]',     -- the legs back, made when a person goes back (counted by worker)
  targets       jsonb NOT NULL,                  -- {"gpu": profile_id, "ui": profile_id}
  ui_order      text NOT NULL DEFAULT 'last' CHECK (ui_order IN ('first', 'last')),
  options       jsonb NOT NULL DEFAULT '{}',
  auto_resumes  int NOT NULL DEFAULT 0,          -- rollouts resumed on its own after a restart between steps (at most 3)
  waiting       text,                            -- why nothing moves now (another rollout is active)
  created_by    text NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  finished_at   timestamptz,
  error         text
);
-- one release at a time: two would start rollouts over each other's workers
CREATE UNIQUE INDEX releases_one_active ON releases ((true)) WHERE status IN ('running', 'paused', 'stopped', 'going_back');

ALTER TABLE rollouts ADD COLUMN release_id bigint REFERENCES releases(id);
ALTER TABLE rollouts ADD COLUMN release_leg int;
