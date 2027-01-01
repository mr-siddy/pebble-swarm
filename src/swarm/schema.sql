-- Swarm core-loop schema. All money is integer micro-dollars (1 USD = 1,000,000).

CREATE TABLE IF NOT EXISTS rate_cards (
    version                      TEXT   NOT NULL,
    supplier                     TEXT   NOT NULL,
    model                        TEXT   NOT NULL,
    input_micros_per_mtok        BIGINT NOT NULL CHECK (input_micros_per_mtok >= 0),
    output_micros_per_mtok       BIGINT NOT NULL CHECK (output_micros_per_mtok >= 0),
    cache_read_micros_per_mtok   BIGINT NOT NULL DEFAULT 0 CHECK (cache_read_micros_per_mtok >= 0),
    cache_write_micros_per_mtok  BIGINT NOT NULL DEFAULT 0 CHECK (cache_write_micros_per_mtok >= 0),
    PRIMARY KEY (version, supplier, model)
);

CREATE TABLE IF NOT EXISTS jobs (
    id                      UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant                  TEXT        NOT NULL,
    task_digest             TEXT        NOT NULL,
    agent                   TEXT        NOT NULL CHECK (agent IN ('claude', 'codex')),
    auth_mode               TEXT        NOT NULL CHECK (auth_mode IN ('api', 'owner_subscription')),
    policy                  TEXT        NOT NULL DEFAULT 'public' CHECK (policy = 'public'),
    strategy                TEXT        NOT NULL DEFAULT 'restarted_solo',
    rate_card_version       TEXT        NOT NULL,
    cap_micros              BIGINT      NOT NULL CHECK (cap_micros > 0),
    grading_reserve_micros  BIGINT      NOT NULL CHECK (grading_reserve_micros > 0),
    deadline                TIMESTAMPTZ NOT NULL,
    state                   TEXT        NOT NULL DEFAULT 'open'
                            CHECK (state IN ('open', 'grading', 'settling', 'closed')),
    outcome                 TEXT        CHECK (outcome IN ('accepted', 'rejected', 'inconclusive',
                                                           'no_candidate', 'baseline_failed', 'cancelled')),
    idempotency_key         TEXT        NOT NULL,
    content_digest          TEXT        NOT NULL,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant, idempotency_key),
    CHECK (grading_reserve_micros < cap_micros),
    CHECK ((state = 'closed') = (outcome IS NOT NULL))
);

CREATE TABLE IF NOT EXISTS tasks (
    id                  UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id              UUID        NOT NULL REFERENCES jobs(id),
    kind                TEXT        NOT NULL CHECK (kind IN ('baseline', 'explore', 'grade')),
    parent_digest       TEXT,
    desired_capability  TEXT        NOT NULL DEFAULT 'any',
    epoch               INTEGER     NOT NULL DEFAULT 0,
    state               TEXT        NOT NULL DEFAULT 'ready'
                        CHECK (state IN ('ready', 'leased', 'interrupted', 'done', 'cancelled')),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (id, job_id)
);
CREATE INDEX IF NOT EXISTS tasks_job_state ON tasks (job_id, state);

CREATE TABLE IF NOT EXISTS attempts (
    id                UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id           UUID        NOT NULL REFERENCES tasks(id),
    job_id            UUID        NOT NULL REFERENCES jobs(id),
    epoch             INTEGER     NOT NULL,
    supplier          TEXT        NOT NULL,
    lease_token_hash  TEXT        NOT NULL UNIQUE,
    lease_expires_at  TIMESTAMPTZ NOT NULL,
    last_progress_at  TIMESTAMPTZ NOT NULL,
    hold_micros       BIGINT      NOT NULL CHECK (hold_micros >= 0),
    output_digest     TEXT,
    state             TEXT        NOT NULL DEFAULT 'running'
                      CHECK (state IN ('running', 'succeeded', 'failed', 'lost')),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (task_id, epoch),
    UNIQUE (id, job_id),
    FOREIGN KEY (task_id, job_id) REFERENCES tasks (id, job_id)  -- an attempt's job is its task's job
);
CREATE INDEX IF NOT EXISTS attempts_running ON attempts (state, lease_expires_at);

CREATE TABLE IF NOT EXISTS usage_events (
    id                   BIGSERIAL   PRIMARY KEY,
    attempt_id           UUID        NOT NULL REFERENCES attempts(id),
    provider_request_id  TEXT        NOT NULL,
    model                TEXT        NOT NULL,
    input_tokens         BIGINT      NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    output_tokens        BIGINT      NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cache_read_tokens    BIGINT      NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
    cache_write_tokens   BIGINT      NOT NULL DEFAULT 0 CHECK (cache_write_tokens >= 0),
    cost_micros          BIGINT      NOT NULL CHECK (cost_micros >= 0),
    shadow               BOOLEAN     NOT NULL DEFAULT false,
    estimated            BOOLEAN     NOT NULL DEFAULT false,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (attempt_id, provider_request_id)
);

CREATE TABLE IF NOT EXISTS artifacts (
    digest               TEXT        PRIMARY KEY,
    job_id               UUID        NOT NULL REFERENCES jobs(id),
    kind                 TEXT        NOT NULL CHECK (kind IN ('patch', 'handoff', 'log', 'report', 'bundle')),
    parent_digests       TEXT[]      NOT NULL DEFAULT '{}',
    producing_attempt_id UUID        REFERENCES attempts(id),
    label                TEXT        NOT NULL DEFAULT 'public',
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS evidence (
    id                 BIGSERIAL   PRIMARY KEY,
    artifact_digest    TEXT        NOT NULL REFERENCES artifacts(digest),
    stage              TEXT        NOT NULL CHECK (stage IN ('screen', 'final')),
    verdict            TEXT        NOT NULL,
    metrics            JSONB       NOT NULL DEFAULT '{}',
    evaluator_version  TEXT        NOT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Append-only. An "account" is (job_id, attempt_id); attempt_id NULL is the job's grading reserve.
-- remaining(account) = holds - charges - releases.  committed(job) = holds - releases.
CREATE TABLE IF NOT EXISTS ledger (
    id             BIGSERIAL   PRIMARY KEY,
    job_id         UUID        NOT NULL REFERENCES jobs(id),
    attempt_id     UUID        REFERENCES attempts(id),
    entry_type     TEXT        NOT NULL CHECK (entry_type IN ('hold', 'release', 'charge', 'platform_absorbed')),
    amount_micros  BIGINT      NOT NULL CHECK (amount_micros >= 0),
    ref            TEXT        NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (job_id, entry_type, ref),
    FOREIGN KEY (attempt_id, job_id) REFERENCES attempts (id, job_id)  -- NULL attempt_id (reserve) skips it
);

CREATE OR REPLACE FUNCTION ledger_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'ledger is append-only: % is not allowed', TG_OP;
END
$$;
DROP TRIGGER IF EXISTS ledger_append_only ON ledger;
CREATE TRIGGER ledger_append_only BEFORE UPDATE OR DELETE ON ledger
    FOR EACH ROW EXECUTE FUNCTION ledger_append_only();

-- One receipt per job. candidate_digest is NULL when there was no candidate
-- (no_candidate, baseline_failed, cancelled before a freeze). verdict holds the job outcome.
CREATE TABLE IF NOT EXISTS receipts (
    job_id            UUID        PRIMARY KEY REFERENCES jobs(id),
    candidate_digest  TEXT,
    verdict           TEXT        NOT NULL,
    payload           JSONB       NOT NULL,
    signature         TEXT        NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Bring a 1c-shaped receipts table (PRIMARY KEY (job_id, candidate_digest)) to the 1d shape.
-- Dev databases are disposable; this fails loudly if a job already has two receipts.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
        WHERE i.indrelid = 'receipts'::regclass AND i.indisprimary AND a.attname = 'candidate_digest'
    ) THEN
        ALTER TABLE receipts DROP CONSTRAINT receipts_pkey;
        ALTER TABLE receipts ALTER COLUMN candidate_digest DROP NOT NULL;
        ALTER TABLE receipts ADD PRIMARY KEY (job_id);
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS outbox (
    id            BIGSERIAL   PRIMARY KEY,
    topic         TEXT        NOT NULL,
    payload       JSONB       NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivered_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (id) WHERE delivered_at IS NULL;
CREATE INDEX IF NOT EXISTS outbox_job ON outbox ((payload->>'job_id'), id);   -- a job's history (swarm.detail)

-- Provider 429s: the scheduler pauses new dispatch to a supplier until max(until) passes.
CREATE TABLE IF NOT EXISTS supplier_throttles (
    id          BIGSERIAL   PRIMARY KEY,
    supplier    TEXT        NOT NULL,
    until       TIMESTAMPTZ NOT NULL,
    attempt_id  UUID        REFERENCES attempts(id),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS supplier_throttles_until ON supplier_throttles (supplier, until);

-- Gateway reservations (spec §7.3a): each forwarded metered request reserves its worst-case
-- cost against the attempt's hold before the upstream call; the metered charge settles it in the
-- same transaction. An unsettled reservation (gateway crash, DB failure) is charged at its worst
-- case by metering.settle_stale_reservations before the attempt's hold is released.
CREATE TABLE IF NOT EXISTS gateway_reservations (
    id                 UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id             UUID        NOT NULL REFERENCES jobs(id),
    attempt_id         UUID        NOT NULL REFERENCES attempts(id),
    model              TEXT        NOT NULL DEFAULT '',
    worst_case_micros  BIGINT      NOT NULL CHECK (worst_case_micros >= 0),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at         TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS gateway_reservations_unsettled
    ON gateway_reservations (attempt_id) WHERE settled_at IS NULL;

-- usage_events.provider_request_id is the gateway-generated idempotency key (the reservation
-- id, one per upstream call); the provider's own request id is kept here for audit only.
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS upstream_request_id TEXT;

-- ---- orchestration ----
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS task_path TEXT;            -- absolute task folder
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS model TEXT;
-- {"max_sessions", "session_timeout_s", "idle_timeout_s", "grade_micros_per_second"}
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS settings JSONB NOT NULL DEFAULT '{}';
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS cancel_requested_at TIMESTAMPTZ;
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS outcome_reason TEXT;
ALTER TABLE attempts ADD COLUMN IF NOT EXISTS result JSONB;          -- session/grade summary
-- Swarm strategies: what an explore task is for (see swarm.strategies).
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'work' CHECK (role IN ('work', 'plan'));
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS lane INTEGER NOT NULL DEFAULT 0 CHECK (lane >= 0);
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS wave INTEGER NOT NULL DEFAULT 0 CHECK (wave >= 0);

-- ---- connected sources (swarm.sources) ----
-- No secrets: key_env is the name of an environment variable of swarmd.
CREATE TABLE IF NOT EXISTS sources (
    name             TEXT        PRIMARY KEY,
    kind             TEXT        NOT NULL CHECK (kind IN ('subscription', 'api', 'endpoint')),
    agent            TEXT        NOT NULL CHECK (agent IN ('claude', 'codex')),
    supplier         TEXT        NOT NULL,
    model            TEXT        NOT NULL,
    max_parallel     INTEGER     NOT NULL CHECK (max_parallel >= 1),
    base_url         TEXT,
    key_env          TEXT,
    context_window   INTEGER,
    input_per_mtok   BIGINT      NOT NULL DEFAULT 0 CHECK (input_per_mtok >= 0),
    output_per_mtok  BIGINT      NOT NULL DEFAULT 0 CHECK (output_per_mtok >= 0),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((kind = 'endpoint') = (base_url IS NOT NULL))
);
-- several logins for one CLI, each with its own supplier (and so its own volume and limits)
DROP INDEX IF EXISTS sources_one_subscription;
CREATE UNIQUE INDEX IF NOT EXISTS sources_login ON sources (supplier) WHERE kind = 'subscription';
-- concurrent sessions must not share one Codex login file
UPDATE sources SET max_parallel = 1 WHERE kind = 'subscription' AND agent = 'codex' AND max_parallel > 1;
-- how many agents work at once is the orchestrator's choice: NULL is no limit. The numbers that were the default go, once
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = 'sources'
               AND column_name = 'max_parallel' AND is_nullable = 'NO') THEN
        ALTER TABLE sources ALTER COLUMN max_parallel DROP NOT NULL;
        UPDATE sources SET max_parallel = NULL WHERE (kind = 'subscription' AND agent = 'claude' AND max_parallel = 2) OR (kind = 'api' AND max_parallel = 4);
    END IF;
END
$$;
ALTER TABLE sources ADD COLUMN IF NOT EXISTS refused JSONB NOT NULL DEFAULT '[]';      -- models this login may not use
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS source TEXT;              -- the source an explore task runs on
-- 'mixed': the job's sources (settings.sources) differ
ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_agent_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_agent_check CHECK (agent IN ('claude', 'codex', 'mixed'));
ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_auth_mode_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_auth_mode_check CHECK (auth_mode IN ('api', 'owner_subscription', 'mixed'));

CREATE TABLE IF NOT EXISTS job_baselines (
    job_id         UUID             PRIMARY KEY REFERENCES jobs(id),
    ok             BOOLEAN          NOT NULL,
    check_seconds  DOUBLE PRECISION NOT NULL,
    visible_tests  INTEGER,
    detail         JSONB            NOT NULL DEFAULT '{}',
    created_at     TIMESTAMPTZ      NOT NULL DEFAULT now()
);

-- ---- fixes after a red-team review ----
-- Evidence belongs to a job: a patch digest is global, so two jobs producing the same patch
-- must never share screen or final verdicts. Backfilled from the artifact's (first) job; dev
-- databases are disposable.
ALTER TABLE evidence ADD COLUMN IF NOT EXISTS job_id UUID REFERENCES jobs(id);
UPDATE evidence e SET job_id = r.job_id FROM artifacts r WHERE e.job_id IS NULL AND r.digest = e.artifact_digest;
ALTER TABLE evidence ALTER COLUMN job_id SET NOT NULL;
CREATE INDEX IF NOT EXISTS evidence_job_digest ON evidence (job_id, artifact_digest, stage);

-- Per-job artifact attribution. Objects (and the `artifacts` row: digest, first producer) stay
-- global and content-addressed; `artifacts` is kept for backward compatibility. Which job and
-- attempt produced a digest is read from here.
CREATE TABLE IF NOT EXISTS job_artifacts (
    job_id                UUID        NOT NULL REFERENCES jobs(id),
    digest                TEXT        NOT NULL REFERENCES artifacts(digest),
    kind                  TEXT        NOT NULL CHECK (kind IN ('patch', 'handoff', 'log', 'report', 'bundle')),
    producing_attempt_id  UUID,
    parent_digests        TEXT[]      NOT NULL DEFAULT '{}',
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, digest, kind),
    FOREIGN KEY (producing_attempt_id, job_id) REFERENCES attempts (id, job_id)
);
INSERT INTO job_artifacts (job_id, digest, kind, producing_attempt_id, parent_digests, created_at)
    SELECT job_id, digest, kind, producing_attempt_id, parent_digests, created_at FROM artifacts
    ON CONFLICT DO NOTHING;
CREATE INDEX IF NOT EXISTS job_artifacts_attempt ON job_artifacts (producing_attempt_id, kind);

-- ---- experiments (swarm.experiments) ----
-- mode is fixed: 'trial' runs on a subscription (costs are estimates), 'api' on metered sources.
CREATE TABLE IF NOT EXISTS experiments (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    name          TEXT        NOT NULL UNIQUE,
    mode          TEXT        NOT NULL CHECK (mode IN ('trial', 'api')),
    source        TEXT        NOT NULL,
    model         TEXT        NOT NULL,
    strategies    TEXT[]      NOT NULL,
    repeats       INTEGER     NOT NULL CHECK (repeats >= 1),
    order_seed    BIGINT      NOT NULL,
    state         TEXT        NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'paused', 'done', 'cancelled')),
    pause_reason  TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at      TIMESTAMPTZ,
    CHECK ((state = 'paused') = (pause_reason IS NOT NULL))
);
-- The schedule, fixed at creation. `spec` is the job each run must be: a run whose task, source,
-- prices or limits no longer give the same job is not started.
CREATE TABLE IF NOT EXISTS experiment_runs (
    id             UUID     PRIMARY KEY DEFAULT gen_random_uuid(),
    experiment_id  UUID     NOT NULL REFERENCES experiments(id),
    position       INTEGER  NOT NULL,
    task_path      TEXT     NOT NULL,
    repeat         INTEGER  NOT NULL,
    strategy       TEXT     NOT NULL,
    request        JSONB    NOT NULL,
    spec           JSONB    NOT NULL,
    UNIQUE (experiment_id, position),
    UNIQUE (experiment_id, task_path, repeat, strategy)
);
-- A run is tried again from scratch when something other than its strategy disturbed it.
CREATE TABLE IF NOT EXISTS experiment_tries (
    run_id      UUID        NOT NULL REFERENCES experiment_runs(id),
    try         INTEGER     NOT NULL,
    job_id      UUID        UNIQUE REFERENCES jobs(id),
    state       TEXT        NOT NULL DEFAULT 'running' CHECK (state IN ('running', 'counted', 'interrupted')),
    reason      TEXT,
    started_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, try)
);
CREATE UNIQUE INDEX IF NOT EXISTS experiment_one_running ON experiment_tries ((true)) WHERE state = 'running';
CREATE UNIQUE INDEX IF NOT EXISTS experiment_one_counted ON experiment_tries (run_id) WHERE state = 'counted';

-- ---- chats (swarm.chats) ----
-- A conversation about one private copy of a project. Each message is one job.
CREATE TABLE IF NOT EXISTS chats (
    id          UUID        PRIMARY KEY,
    tenant      TEXT        NOT NULL,
    title       TEXT        NOT NULL,
    folder      TEXT,                          -- the folder it was copied from; NULL: a new, empty project
    left_out    INTEGER     NOT NULL DEFAULT 0, -- files of that folder not copied because they look like secrets
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE chats ADD COLUMN IF NOT EXISTS too_large INTEGER NOT NULL DEFAULT 0;  -- large files not tracked by git, not copied
CREATE TABLE IF NOT EXISTS chat_messages (
    chat_id      UUID        NOT NULL REFERENCES chats(id),
    position     INTEGER     NOT NULL,
    text         TEXT        NOT NULL,
    base_commit  TEXT        NOT NULL,         -- of the chat's copy: what this message's agents started from
    job_id       UUID        NOT NULL UNIQUE REFERENCES jobs(id),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (chat_id, position)
);

-- ---- what each agent did, step by step (swarm.activity) ----
-- Read from the agent's own output: shown to the user, never used to decide anything.
CREATE TABLE IF NOT EXISTS activity (
    id          BIGSERIAL   PRIMARY KEY,
    attempt_id  UUID        NOT NULL REFERENCES attempts(id),
    key         TEXT        NOT NULL,
    kind        TEXT        NOT NULL,
    text        TEXT        NOT NULL,
    detail      TEXT        NOT NULL DEFAULT '',
    ok          BOOLEAN,                                  -- NULL while it runs
    started_at  TIMESTAMPTZ NOT NULL,
    ended_at    TIMESTAMPTZ,
    UNIQUE (attempt_id, key)
);

-- ---- how each agent is doing: tokens, context, its container (swarm.vitals) ----
CREATE TABLE IF NOT EXISTS vitals (
    attempt_id  UUID        PRIMARY KEY REFERENCES attempts(id),
    facts       JSONB       NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL
);

-- What an agent was asked to do, in a few words, and whose notes it was given: {"brief": …, "notes_from": [attempt ids],
-- "task": what the orchestrator wrote, "joins": [the patches that were put together for it],
-- "handed": [{"agent", "about"}: whose earlier work it takes over], "why": why the orchestrator wanted a new agent}
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS told JSONB;
ALTER TABLE activity ADD COLUMN IF NOT EXISTS output TEXT NOT NULL DEFAULT '';     -- the end of what a command printed

-- ---- one swarm for each project (swarm.chats, swarm.team, swarm.orchestrator) ----
-- A chat is a project's swarm: its folder, its agents and all that was said. A message starts a round (a job), or is
-- told to an agent while it works, or waits.
ALTER TABLE chats ADD COLUMN IF NOT EXISTS fresh_from INTEGER NOT NULL DEFAULT 0;      -- the person started anew after this message
ALTER TABLE chats ADD COLUMN IF NOT EXISTS merged_into UUID REFERENCES chats(id);      -- one of several for one folder, before there was only one
CREATE TABLE IF NOT EXISTS agents (
    id          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    chat_id     UUID        NOT NULL REFERENCES chats(id),
    kind        TEXT        NOT NULL CHECK (kind IN ('orchestrator', 'worker')),
    nth         INTEGER     NOT NULL CHECK (nth >= 0),     -- a worker's name follows from it (swarm.names)
    source      TEXT        NOT NULL DEFAULT '',           -- the login its conversation is with
    cli         TEXT        NOT NULL DEFAULT '',
    session     TEXT        NOT NULL DEFAULT '',           -- the CLI's id of its conversation; '': none that can go on
    spent       JSONB       NOT NULL DEFAULT '{}',         -- tokens of that conversation so far, for each model
    retired_at  TIMESTAMPTZ,                               -- the person started anew: it gets no more tasks
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (chat_id, kind, nth)
);
-- model and effort (swarm.crew): what the person chose, {"orchestrator": {"on", "model", "effort"}, "claude": …}, or for one
-- agent; and what the orchestrator gave an agent
ALTER TABLE chats ADD COLUMN IF NOT EXISTS picks JSONB NOT NULL DEFAULT '{}';
ALTER TABLE agents ADD COLUMN IF NOT EXISTS pick JSONB NOT NULL DEFAULT '{}';
ALTER TABLE agents ADD COLUMN IF NOT EXISTS given JSONB NOT NULL DEFAULT '{}';
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS agent_id UUID REFERENCES agents(id);
CREATE INDEX IF NOT EXISTS tasks_agent ON tasks (agent_id) WHERE agent_id IS NOT NULL;
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_role_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_role_check CHECK (role IN ('work', 'plan', 'route', 'reply', 'proof', 'check', 'merge'));
ALTER TABLE chat_messages ALTER COLUMN base_commit DROP NOT NULL;
ALTER TABLE chat_messages ALTER COLUMN job_id DROP NOT NULL;                           -- the round it started
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS id UUID NOT NULL DEFAULT gen_random_uuid();
CREATE UNIQUE INDEX IF NOT EXISTS chat_messages_id ON chat_messages (id);
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS to_agent UUID REFERENCES agents(id);       -- NULL: the orchestrator
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS attempt_id UUID REFERENCES attempts(id);   -- the turn it is to be told in
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS told_at TIMESTAMPTZ;
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS dropped_at TIMESTAMPTZ;                    -- taken back, or it could not start
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS request JSONB NOT NULL DEFAULT '{}';       -- strategy, sources, limits
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS files JSONB NOT NULL DEFAULT '[]';         -- see swarm.attached
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS facts JSONB NOT NULL DEFAULT '{}';         -- {"changed", "set_aside", "failed"}
CREATE INDEX IF NOT EXISTS chat_messages_open ON chat_messages (chat_id) WHERE job_id IS NULL AND told_at IS NULL AND dropped_at IS NULL;

-- Until there was one swarm for each project, every start of the app made a chat. They become one: the newest,
-- with everybody's messages in the order they were written.
DO $$
DECLARE g RECORD; keep UUID;
BEGIN
    FOR g IN SELECT tenant, folder FROM chats WHERE folder IS NOT NULL AND merged_into IS NULL
             GROUP BY tenant, folder HAVING count(*) > 1 LOOP
        SELECT c.id INTO keep FROM chats c LEFT JOIN chat_messages m ON m.chat_id = c.id
            WHERE c.tenant = g.tenant AND c.folder = g.folder AND c.merged_into IS NULL
            GROUP BY c.id ORDER BY max(m.created_at) DESC NULLS LAST, c.created_at DESC, c.id LIMIT 1;
        -- below zero first: two messages must never have the same number, not even for a moment
        UPDATE chat_messages m SET chat_id = keep, position = -r.n
            FROM (SELECT x.id, row_number() OVER (ORDER BY x.created_at, x.chat_id, x.position) AS n
                  FROM chat_messages x JOIN chats c ON c.id = x.chat_id
                  WHERE c.tenant = g.tenant AND c.folder = g.folder AND c.merged_into IS NULL) r WHERE r.id = m.id;
        UPDATE chat_messages SET position = -position WHERE chat_id = keep AND position < 0;
        UPDATE chats SET merged_into = keep WHERE tenant = g.tenant AND folder = g.folder AND merged_into IS NULL AND id <> keep;
    END LOOP;
END
$$;
CREATE UNIQUE INDEX IF NOT EXISTS chats_one_for_each_folder ON chats (tenant, folder) WHERE folder IS NOT NULL AND merged_into IS NULL;

-- Agents that worked before they were kept: each of them did one task.
WITH old AS (
    SELECT t.id AS task_id, gen_random_uuid() AS agent_id, m.chat_id, COALESCE(t.source, '') AS source, t.created_at,
           row_number() OVER (PARTITION BY m.chat_id ORDER BY t.created_at, t.id)
           + COALESCE((SELECT max(a.nth) FROM agents a WHERE a.chat_id = m.chat_id AND a.kind = 'worker'), -1) AS nth
    FROM tasks t JOIN chat_messages m ON m.job_id = t.job_id WHERE t.kind = 'explore' AND t.agent_id IS NULL
      AND t.role NOT IN ('proof', 'check')      -- they are no members of the team
), made AS (
    INSERT INTO agents (id, chat_id, kind, nth, source, created_at)
        SELECT agent_id, chat_id, 'worker', nth, source, created_at FROM old RETURNING id
)
UPDATE tasks t SET agent_id = old.agent_id FROM old WHERE t.id = old.task_id AND (SELECT count(*) FROM made) > 0;

-- ---- what agents write to each other (swarm.talk) ----
CREATE TABLE IF NOT EXISTS agent_messages (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id        UUID        NOT NULL REFERENCES jobs(id),
    from_attempt  UUID        NOT NULL REFERENCES attempts(id),
    to_agent      UUID        NOT NULL REFERENCES agents(id),
    text          TEXT        NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL,
    told_at       TIMESTAMPTZ,                               -- NULL: it has not got it
    told_attempt  UUID        REFERENCES attempts(id),       -- the turn in which it got it
    answers       UUID        REFERENCES agent_messages(id), -- the message it is an answer to
    failed        TEXT,                                      -- why it never will
    CHECK ((told_at IS NULL) = (told_attempt IS NULL))
);
CREATE INDEX IF NOT EXISTS agent_messages_job ON agent_messages (job_id);

-- ---- version 0.2: results that say what was proven ----
ALTER TABLE tasks DROP CONSTRAINT IF EXISTS tasks_kind_check;
ALTER TABLE tasks ADD CONSTRAINT tasks_kind_check CHECK (kind IN ('baseline', 'explore', 'merge', 'grade'));
ALTER TABLE artifacts DROP CONSTRAINT IF EXISTS artifacts_kind_check;
ALTER TABLE artifacts ADD CONSTRAINT artifacts_kind_check CHECK (kind IN ('patch', 'handoff', 'log', 'report', 'bundle', 'proof', 'shot'));
ALTER TABLE job_artifacts DROP CONSTRAINT IF EXISTS job_artifacts_kind_check;
ALTER TABLE job_artifacts ADD CONSTRAINT job_artifacts_kind_check CHECK (kind IN ('patch', 'handoff', 'log', 'report', 'bundle', 'proof', 'shot'));
-- stage proof: the hidden tests (artifact_digest) on the unchanged project
ALTER TABLE evidence DROP CONSTRAINT IF EXISTS evidence_stage_check;
ALTER TABLE evidence ADD CONSTRAINT evidence_stage_check CHECK (stage IN ('proof', 'screen', 'final'));
ALTER TABLE agents ADD COLUMN IF NOT EXISTS area TEXT[] NOT NULL DEFAULT '{}';      -- file patterns it was given

-- What a project needs beside its own files (swarm.environment): packages in a volume that agents and judge share, read-only
CREATE TABLE IF NOT EXISTS environments (
    key         TEXT        PRIMARY KEY,                    -- of the recipe and the content of the package files
    chat_id     UUID        REFERENCES chats(id),
    recipe      JSONB       NOT NULL,
    volume      TEXT,                                       -- NULL: nothing to install, or it failed
    digest      TEXT,                                       -- of the volume's content
    ok          BOOLEAN     NOT NULL,
    log         TEXT        NOT NULL DEFAULT '',            -- the end of what the installation printed, if it failed
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    used_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- how the project is started, once that has worked in a container: {"command", "url"}
ALTER TABLE chats ADD COLUMN IF NOT EXISTS starts JSONB NOT NULL DEFAULT '{}';

-- Whether the person has this round's result in the folder, as their terminal app says; NULL: it did not say
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS in_folder BOOLEAN;
-- What was known of the rounds before when this one began, so that it stays the same while it runs: {"folder", "open", "crew", "preferences"}
ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS known JSONB;

-- What the orchestrator decided beside the requirements, from when the plan is taken: {"assumed", "interfaces", "start", "url", "owners"}
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS plan JSONB;
-- The agents that the person named (swarm.crew.Mate): [{"name", "about", "instructions", "kind", "model", "tests"}]; NULL: nobody. It counts
-- from the next round on; what a round began with is in chat_messages.known ("crew"). A builder is an agent with that name
ALTER TABLE chats ADD COLUMN IF NOT EXISTS crew JSONB;
ALTER TABLE agents ADD COLUMN IF NOT EXISTS name TEXT;                              -- NULL: it follows from nth
-- How the person wants the orchestrator to work (swarm.preferences): in this project, and in all of theirs. What a round began with
-- is in chat_messages.known ("preferences")
ALTER TABLE chats ADD COLUMN IF NOT EXISTS preferences TEXT NOT NULL DEFAULT '';
CREATE TABLE IF NOT EXISTS preferences (
    tenant  TEXT  PRIMARY KEY,
    text    TEXT  NOT NULL
);
-- What the person asked for in a round, one by one (swarm.requirements)
CREATE TABLE IF NOT EXISTS requirements (
    job_id    UUID     NOT NULL REFERENCES jobs(id),
    number    INTEGER  NOT NULL CHECK (number >= 1),
    words     TEXT     NOT NULL,
    proof     TEXT     NOT NULL CHECK (proof IN ('test', 'keeps', 'look')),
    expect    TEXT     NOT NULL DEFAULT '',
    state     TEXT     NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'proven', 'failed', 'unproven')),
    why       TEXT     NOT NULL DEFAULT '',
    settled_by UUID    REFERENCES jobs(id),                 -- a later round that took it up
    PRIMARY KEY (job_id, number)
);

-- What agents found out (swarm.findings). Never changed, except that code sets `label` to proven and back.
CREATE TABLE IF NOT EXISTS findings (
    id          BIGSERIAL   PRIMARY KEY,
    chat_id     UUID        NOT NULL REFERENCES chats(id),
    job_id      UUID        NOT NULL REFERENCES jobs(id),
    attempt_id  UUID        NOT NULL REFERENCES attempts(id),
    label       TEXT        NOT NULL CHECK (label IN ('unproven', 'failed', 'proven')),
    text        TEXT        NOT NULL,
    files       TEXT[]      NOT NULL DEFAULT '{}',
    ran         TEXT        NOT NULL DEFAULT '',            -- the command that shows it
    result      JSONB       NOT NULL DEFAULT '{}',          -- what code saw when it ran that
    corrects    BIGINT      REFERENCES findings(id),
    builds_on   BIGINT[]    NOT NULL DEFAULT '{}',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS findings_chat ON findings (chat_id, id);

-- Several people on one swarmd (swarm.people): a login is one person's, and so is its name
ALTER TABLE sources ADD COLUMN IF NOT EXISTS tenant TEXT NOT NULL DEFAULT 'local';
DO $$
BEGIN
    IF (SELECT array_length(conkey, 1) FROM pg_constraint WHERE conrelid = 'sources'::regclass AND contype = 'p') = 1 THEN
        ALTER TABLE sources DROP CONSTRAINT sources_pkey;
        ALTER TABLE sources ADD PRIMARY KEY (tenant, name);
    END IF;
END
$$;
