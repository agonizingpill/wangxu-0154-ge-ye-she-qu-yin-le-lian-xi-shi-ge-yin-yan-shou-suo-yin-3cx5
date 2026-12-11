-- 当晚排练单：场次、场馆、曲目与场号粘滞的索引版次。
CREATE TABLE IF NOT EXISTS rehearsal_nights (
    night TEXT PRIMARY KEY,
    total_sessions INTEGER NOT NULL DEFAULT 120 CHECK(total_sessions>0),
    trial_quota INTEGER NOT NULL DEFAULT 60 CHECK(trial_quota>=0),
    stands_per_session INTEGER NOT NULL DEFAULT 4 CHECK(stands_per_session>0),
    live_generation TEXT NOT NULL DEFAULT 'base',
    gray_generation TEXT,
    state TEXT NOT NULL DEFAULT 'open' CHECK(state IN ('open','stopped')),
    revision INTEGER NOT NULL DEFAULT 1,
    stopped_at TEXT
);

CREATE TABLE IF NOT EXISTS rehearsals (
    session TEXT NOT NULL,
    night TEXT NOT NULL REFERENCES rehearsal_nights(night),
    centre TEXT NOT NULL,
    piece TEXT NOT NULL,
    ordinal INTEGER NOT NULL DEFAULT 0 CHECK(ordinal>=0),
    stands INTEGER NOT NULL DEFAULT 4 CHECK(stands>0),
    state TEXT NOT NULL DEFAULT 'scheduled' CHECK(state IN ('scheduled','running','finished')),
    generation TEXT,
    trial INTEGER NOT NULL DEFAULT 0 CHECK(trial IN (0,1)),
    promised INTEGER NOT NULL DEFAULT 0 CHECK(promised IN (0,1)),
    assigned_at TEXT,
    started_at TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(night, session)
);

CREATE INDEX IF NOT EXISTS idx_rehearsals_session ON rehearsals(session);
CREATE INDEX IF NOT EXISTS idx_rehearsals_night_state ON rehearsals(night,state);
CREATE INDEX IF NOT EXISTS idx_rehearsals_trial_coverage ON rehearsals(night,trial,centre,piece);
