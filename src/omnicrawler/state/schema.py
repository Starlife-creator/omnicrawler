"""SQLite 数据库模式定义。"""

from .notification_queue import DELIVERY_SCHEMA

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    project_name TEXT NOT NULL,
    config_path TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    summary_json TEXT
);

CREATE TABLE IF NOT EXISTS run_state_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL,
    reason TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stage_checkpoints (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    stage TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(run_id, stage, idempotency_key)
);

CREATE TABLE IF NOT EXISTS export_commits (
    idempotency_key TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    exporter TEXT NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS frontier (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    method TEXT NOT NULL,
    headers_json TEXT NOT NULL,
    body BLOB,
    kind TEXT NOT NULL,
    render INTEGER NOT NULL DEFAULT 0,
    priority REAL NOT NULL DEFAULT 0,
    depth INTEGER NOT NULL DEFAULT 0,
    parent_url TEXT,
    meta_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    -- A-P3-10：认领只记录在途元数据；attempts 仅 mark_failed 时递增，崩溃重放不扣额度。
    claimed_at TEXT,
    worker TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS responses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    request_fingerprint TEXT NOT NULL,
    url TEXT NOT NULL,
    final_url TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    content_type TEXT,
    charset TEXT,
    size_bytes INTEGER NOT NULL,
    content_sha256 TEXT NOT NULL,
    raw_path TEXT,
    etag TEXT,
    last_modified TEXT,
    changed INTEGER NOT NULL,
    elapsed_seconds REAL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS content_versions (
    url TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    seen_count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(url, content_sha256)
);

CREATE TABLE IF NOT EXISTS records (
    record_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    request_fingerprint TEXT NOT NULL,
    source_url TEXT NOT NULL,
    record_type TEXT NOT NULL,
    data_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_identities (
    run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
    task_key TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entity_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    task_key TEXT NOT NULL,
    comparison_scope TEXT NOT NULL,
    source_url TEXT NOT NULL,
    record_type TEXT NOT NULL,
    identity TEXT NOT NULL,
    data_json TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    UNIQUE(run_id, source_url, record_type, identity)
);
CREATE INDEX IF NOT EXISTS idx_entity_observations_lookup
    ON entity_observations(task_key, comparison_scope, record_type, identity, id);

CREATE TABLE IF NOT EXISTS record_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    source_url TEXT NOT NULL,
    record_type TEXT NOT NULL,
    identity TEXT NOT NULL,
    semantic_sha256 TEXT NOT NULL,
    data_json TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    seen_count INTEGER NOT NULL DEFAULT 1,
    UNIQUE(source_url, record_type, identity, semantic_sha256)
);

CREATE TABLE IF NOT EXISTS semantic_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    source_url TEXT NOT NULL,
    record_type TEXT NOT NULL,
    identity TEXT NOT NULL,
    change_type TEXT NOT NULL,
    similarity REAL NOT NULL,
    baseline INTEGER NOT NULL DEFAULT 0,
    added_json TEXT NOT NULL,
    removed_json TEXT NOT NULL,
    modified_json TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS record_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- S2.5.42：ON DELETE CASCADE——records REPLACE 删除旧行时编辑历史级联清理
    record_id TEXT NOT NULL REFERENCES records(record_id) ON DELETE CASCADE,
    field_name TEXT NOT NULL,
    old_value_json TEXT,
    new_value_json TEXT,
    actor TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quality_stats (
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    field_name TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    present INTEGER NOT NULL DEFAULT 0,
    valid INTEGER NOT NULL DEFAULT 0,
    anomalies INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(run_id, field_name)
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    -- A-P2-2：审计哈希链列（单调序号 / 前一条哈希 / 本条哈希），旧库由迁移补齐。
    chain_seq INTEGER,
    prev_hash TEXT,
    record_hash TEXT
);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    request_fingerprint TEXT NOT NULL,
    source_url TEXT NOT NULL,
    local_path TEXT NOT NULL,
    content_type TEXT,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(source_url, sha256)
);

CREATE TABLE IF NOT EXISTS errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    request_fingerprint TEXT,
    url TEXT,
    stage TEXT NOT NULL,
    error_type TEXT NOT NULL,
    message TEXT NOT NULL,
    retryable INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS plugin_state (
    project_scope TEXT NOT NULL,
    plugin_id TEXT NOT NULL,
    author_fingerprint TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    state_key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(project_scope, plugin_id, author_fingerprint, schema_version, state_key)
);

CREATE INDEX IF NOT EXISTS idx_frontier_status ON frontier(status, priority, depth);
CREATE INDEX IF NOT EXISTS idx_responses_run ON responses(run_id);
CREATE INDEX IF NOT EXISTS idx_responses_run_fingerprint ON responses(run_id, request_fingerprint);
-- ★ 2026-11-25：`save_response` 每次插入前都要问「这个 URL 上一次的内容哈希是什么」，
-- 查询是 `WHERE final_url=? OR url=? ORDER BY id DESC LIMIT 1`。**原先没有任何
-- 针对这两列的索引**，于是每次都全表扫 —— 实测（本机）:
--
--     表中  10000 行:  1.2 ms/条
--     表中  20000 行:  5.2 ms/条
--     表中  30000 行:  8.4 ms/条
--     表中  50000 行: 13.2 ms/条     <- 完全线性，就是个全表扫
--
-- 抓 5 万页时，光这一步就要多花 10 分钟以上，且随页数持续变差。
-- 加上这两个索引后 0.32 ms/条 且**不随表增长**（快 41 倍）。
--
-- 两个索引而不是一个：查询是 `final_url OR url`，SQLite 用 MULTI-INDEX OR
-- 各走一个索引再合并。只建一个的话另一条边仍然是扫描。
CREATE INDEX IF NOT EXISTS idx_responses_final_url ON responses(final_url, id);
CREATE INDEX IF NOT EXISTS idx_responses_url ON responses(url, id);
CREATE INDEX IF NOT EXISTS idx_records_run ON records(run_id);
CREATE INDEX IF NOT EXISTS idx_records_run_fingerprint ON records(run_id, request_fingerprint);
CREATE INDEX IF NOT EXISTS idx_record_versions_lookup
    ON record_versions(source_url, record_type, identity, id);
CREATE INDEX IF NOT EXISTS idx_semantic_changes_run ON semantic_changes(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_record_edits_record ON record_edits(record_id, created_at);
CREATE INDEX IF NOT EXISTS idx_quality_stats_run ON quality_stats(run_id);
CREATE INDEX IF NOT EXISTS idx_audit_events_run ON audit_events(run_id, created_at);
-- ★ 2026-11-25：复核决策的「该记录已有几版」查询是
--
--     SELECT COUNT(*) FROM audit_events
--     WHERE action='review_decision' AND json_extract(details_json, '$.record_id')=?
--
-- `json_extract` 在普通索引里无法命中，`action` 上也没有索引 ⇒ 全表扫。
-- 实测（每 100 行含 1 条 review_decision）:
--
--     audit_events  10000 行: 0.32 ms
--     audit_events  20000 行: 0.69 ms
--     audit_events  25000 行: 2.02 ms     <- 超线性，因为 json_extract 要逐行跑
--
-- **部分表达式索引**（只索引 review_decision 那一小撮）⇒ 0.006 ms（快 300+ 倍）。
-- 用部分索引而不是全表表达式索引：audit_events 绝大多数是别的 action，
-- 全表建表达式索引会让写入变慢且体积膨胀，而查询只关心这一类。
CREATE INDEX IF NOT EXISTS idx_audit_review_record
    ON audit_events(json_extract(details_json, '$.record_id'))
    WHERE action='review_decision';
CREATE INDEX IF NOT EXISTS idx_errors_run ON errors(run_id);
CREATE INDEX IF NOT EXISTS idx_run_state_events_run ON run_state_events(run_id, id);
CREATE INDEX IF NOT EXISTS idx_stage_checkpoints_run ON stage_checkpoints(run_id, stage);
-- ★ 2026-11-25：`reuse_record_observation`（增量抓取时**每个未变页面**都走）
-- 的查询按 `stage` + `idempotency_key` 过滤，**不带 run_id**：
--
--     SELECT ... FROM stage_checkpoints c ...
--     WHERE c.stage='record_observation' AND c.idempotency_key=? ...
--     ORDER BY c.updated_at DESC, c.rowid DESC LIMIT 1
--
-- 而 `stage_checkpoints` 只有 `(run_id, stage)` 索引，过滤条件里没有 run_id
-- ⇒ 走 sqlite_autoindex 全扫。实测（每行一条 record_observation）：
--
--     表中 10000 行: 1.12 ms
--     表中 30000 行: 4.98 ms
--     表中 60000 行: 9.10 ms     <- 线性
--
-- 增量抓取时这是**每页一次**，5 万页就是 7 分钟以上。
-- 加索引后 0.02 ms（快 300+ 倍），且 ORDER BY 也不再需要临时 B 树。
CREATE INDEX IF NOT EXISTS idx_stage_checkpoints_lookup
    ON stage_checkpoints(stage, idempotency_key, updated_at);
CREATE INDEX IF NOT EXISTS idx_plugin_state_namespace
    ON plugin_state(project_scope, plugin_id, author_fingerprint, schema_version);
"""

# Keep the run-only index above: insertion-order consumers sort by rowid, not created_at.
# The additive v2 path uses the same DDL as new databases.
RECORDS_DELIVERY_INDEX = """
CREATE INDEX IF NOT EXISTS idx_records_delivery_order ON records(run_id, created_at, record_id);
"""
# Per-source previews and column backfills address one run/fingerprint at a time.
# These two covering lookups keep archive replay independent of total row count.
SOURCE_LOOKUP_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_records_run_fingerprint ON records(run_id, request_fingerprint);",
    "CREATE INDEX IF NOT EXISTS idx_responses_run_fingerprint ON responses(run_id, request_fingerprint);",
)
# Keep the original global content inventory; only a genuine repeated capture
# of the same URL and bytes by another run/request needs a supplemental row.
ARTIFACT_RECEIPT_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_artifacts_run ON artifacts(run_id);",
    """CREATE TABLE IF NOT EXISTS artifact_run_receipts (
        id INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        request_fingerprint TEXT NOT NULL,
        source_url TEXT NOT NULL,
        local_path TEXT NOT NULL,
        content_type TEXT,
        size_bytes INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        created_at TEXT NOT NULL,
        UNIQUE(run_id, request_fingerprint, source_url, sha256)
    );""",
    """CREATE VIEW IF NOT EXISTS run_artifacts AS
        SELECT id, run_id, request_fingerprint, source_url, local_path, content_type, size_bytes, sha256, created_at
        FROM artifacts
        UNION ALL
        SELECT id, run_id, request_fingerprint, source_url, local_path, content_type, size_bytes, sha256, created_at
        FROM artifact_run_receipts;""",
)
# One immutable successor of an archived base cell. Do not cascade an expiring
# record into deletion of the decision or retain any copies of its old/new values.
COLUMN_REVISION_DDL = (
    """CREATE TABLE IF NOT EXISTS column_revisions (
        revision_id TEXT PRIMARY KEY NOT NULL,
        run_id TEXT NOT NULL REFERENCES runs(run_id),
        record_id TEXT NOT NULL,
        field_name TEXT NOT NULL,
        json_path TEXT NOT NULL,
        base_sha256 TEXT NOT NULL,
        cell_sha256 TEXT NOT NULL,
        token TEXT NOT NULL UNIQUE,
        reason_sha256 TEXT NOT NULL,
        accepted_at TEXT NOT NULL,
        UNIQUE(run_id, record_id, field_name)
    );""",
    """CREATE TRIGGER IF NOT EXISTS column_revision_no_update BEFORE UPDATE ON column_revisions
        BEGIN SELECT RAISE(ABORT, 'immutable column revision'); END;""",
    """CREATE TRIGGER IF NOT EXISTS column_revision_no_delete BEFORE DELETE ON column_revisions
        BEGIN SELECT RAISE(ABORT, 'immutable column revision'); END;""",
    # REPLACE can bypass delete triggers on connections without recursive_triggers.
    """CREATE TRIGGER IF NOT EXISTS column_revision_no_replace BEFORE INSERT ON column_revisions
        WHEN EXISTS (SELECT 1 FROM column_revisions WHERE revision_id=NEW.revision_id OR token=NEW.token
                     OR (run_id=NEW.run_id AND record_id=NEW.record_id AND field_name=NEW.field_name))
        BEGIN SELECT RAISE(ABORT, 'column revision already exists'); END;""",
)
# The working view captures invalidations, never evidence or delivery payloads.
# A run enrolled at creation has a known empty starting point; old runs do not.
WORKING_RECORD_DDL = (
    """CREATE TABLE IF NOT EXISTS working_record_streams (
        run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
        stream_id TEXT NOT NULL UNIQUE
    );""",
    """CREATE TABLE IF NOT EXISTS working_record_changes (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES working_record_streams(run_id) ON DELETE CASCADE,
        record_id TEXT NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('upsert', 'remove'))
    );""",
    """CREATE INDEX IF NOT EXISTS idx_working_record_cursor ON working_record_changes(run_id, seq);""",
    """CREATE TRIGGER IF NOT EXISTS working_record_update AFTER UPDATE ON records
        WHEN OLD.run_id IS NOT NEW.run_id OR OLD.record_id IS NOT NEW.record_id
          OR OLD.data_json IS NOT NEW.data_json OR OLD.evidence_json IS NOT NEW.evidence_json
          OR OLD.source_url IS NOT NEW.source_url OR OLD.record_type IS NOT NEW.record_type
          OR OLD.request_fingerprint IS NOT NEW.request_fingerprint
        BEGIN
            INSERT INTO working_record_changes(run_id,record_id,action)
            SELECT OLD.run_id,OLD.record_id,'remove'
            WHERE (OLD.run_id IS NOT NEW.run_id OR OLD.record_id IS NOT NEW.record_id)
                AND EXISTS (SELECT 1 FROM working_record_streams WHERE run_id=OLD.run_id);
            INSERT INTO working_record_changes(run_id,record_id,action)
            SELECT NEW.run_id,NEW.record_id,'upsert'
            WHERE EXISTS (SELECT 1 FROM working_record_streams WHERE run_id=NEW.run_id);
        END;""",
    """CREATE TRIGGER IF NOT EXISTS working_record_delete AFTER DELETE ON records
        WHEN EXISTS (SELECT 1 FROM working_record_streams WHERE run_id=OLD.run_id)
        BEGIN
            INSERT INTO working_record_changes(run_id,record_id,action) VALUES(OLD.run_id,OLD.record_id,'remove');
        END;""",
)
SCHEMA += RECORDS_DELIVERY_INDEX + DELIVERY_SCHEMA + "\n" + "\n".join(
    (*ARTIFACT_RECEIPT_DDL, *COLUMN_REVISION_DDL, *WORKING_RECORD_DDL),
) + "\n"
