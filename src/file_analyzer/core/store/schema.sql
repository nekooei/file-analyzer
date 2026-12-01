-- File Analyzer catalog schema (baseline).
-- Applied as migration 0001. Later migrations add:
--   validation(file_id, validator, version, status, score, details_json, checked_at)
--   action_plan(...)
--   action_op(plan_id, seq, op, src, dst, status, undo_info_json)
-- file.stage: 1 enumerated, 2 partial-hashed, 3 full-hashed, 4 done.

CREATE TABLE scan_root (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    created_ns INTEGER NOT NULL
);

CREATE TABLE scan_session (
    id INTEGER PRIMARY KEY,
    root_id INTEGER NOT NULL REFERENCES scan_root(id),
    status TEXT NOT NULL CHECK (status IN ('running', 'paused', 'completed', 'cancelled')),
    stage TEXT NOT NULL CHECK (stage IN ('start', 'enumerated', 'hashed', 'done')),
    target_stage INTEGER NOT NULL,
    started_ns INTEGER NOT NULL,
    updated_ns INTEGER NOT NULL,
    finished_ns INTEGER,
    options_json TEXT NOT NULL DEFAULT '{}',
    files_seen INTEGER NOT NULL DEFAULT 0,
    bytes_seen INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE file (
    id INTEGER PRIMARY KEY,
    volume_id INTEGER NOT NULL,
    file_ref INTEGER NOT NULL,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    ext TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    attrs INTEGER NOT NULL DEFAULT 0,
    stage INTEGER NOT NULL DEFAULT 0,
    partial_hash BLOB,
    full_hash BLOB,
    read_error TEXT,
    last_seen_session INTEGER REFERENCES scan_session(id)
);

CREATE TABLE dup_group (
    id INTEGER PRIMARY KEY,
    session_id INTEGER REFERENCES scan_session(id),
    kind TEXT NOT NULL CHECK (kind IN ('exact', 'variant', 'similar_image')),
    key TEXT NOT NULL,
    total_size INTEGER NOT NULL,
    reclaimable INTEGER NOT NULL
);

CREATE TABLE dup_member (
    group_id INTEGER NOT NULL REFERENCES dup_group(id) ON DELETE CASCADE,
    file_id INTEGER NOT NULL REFERENCES file(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('keep', 'remove', 'undecided')),
    reason TEXT,
    PRIMARY KEY (group_id, file_id)
);

CREATE UNIQUE INDEX idx_file_path ON file(path);
CREATE INDEX idx_file_size ON file(size);
CREATE INDEX idx_file_full_hash ON file(full_hash);
CREATE INDEX idx_file_name_ext ON file(name_key, ext);
CREATE INDEX idx_file_volume_ref ON file(volume_id, file_ref);
CREATE INDEX idx_file_session ON file(last_seen_session);
CREATE INDEX idx_file_size_partial ON file(size, partial_hash);
