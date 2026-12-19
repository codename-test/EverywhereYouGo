#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""
数据库 Schema 定义与迁移。
"""

import sqlite3
from .connection import _conn


def init_db():
    conn = _conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS parsers (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT    NOT NULL,
            filename    TEXT    NOT NULL UNIQUE,
            description TEXT    DEFAULT '',
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS sources (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT    NOT NULL,
            slug        TEXT,
            port        INTEGER,
            path        TEXT    DEFAULT '',
            parent_id   INTEGER,
            parser_id   INTEGER,
            enabled     INTEGER DEFAULT 1,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (parser_id) REFERENCES parsers(id),
            FOREIGN KEY (parent_id) REFERENCES sources(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS channels (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT    NOT NULL,
            type        TEXT    NOT NULL,
            config      TEXT    NOT NULL DEFAULT '{}',
            enabled     INTEGER DEFAULT 1,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS templates (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT    NOT NULL,
            engine      TEXT    DEFAULT 'jinja2',
            title_tpl   TEXT    DEFAULT '',
            content_tpl TEXT    DEFAULT '',
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS source_channels (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id       INTEGER NOT NULL,
            channel_id      INTEGER NOT NULL,
            template_id     INTEGER NOT NULL,
            condition_expr  TEXT    DEFAULT '',
            dedup_key_expr  TEXT    DEFAULT '',
            dedup_window    INTEGER DEFAULT 3600,
            priority        INTEGER DEFAULT 0,
            enabled         INTEGER DEFAULT 1,
            urgent          INTEGER DEFAULT 0,
            FOREIGN KEY (source_id)   REFERENCES sources(id)   ON DELETE CASCADE,
            FOREIGN KEY (channel_id)  REFERENCES channels(id)  ON DELETE CASCADE,
            FOREIGN KEY (template_id) REFERENCES templates(id)
        );

        CREATE TABLE IF NOT EXISTS message_log (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            trace_id        TEXT    NOT NULL,
            source_id       INTEGER,
            source_name     TEXT,
            raw_body        TEXT,
            msg_json        TEXT,
            dedup_key       TEXT,
            parser_hash     TEXT    DEFAULT '',
            status          TEXT    DEFAULT 'RECEIVED',
            channel_results TEXT,
            error           TEXT,
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            sent_at         TIMESTAMP,
            updated_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS system_config (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS channel_breaker (
            channel_id   INTEGER PRIMARY KEY,
            state        TEXT    NOT NULL DEFAULT 'closed',
            opened_at    REAL    DEFAULT 0,
            open_count   INTEGER DEFAULT 0,
            half_open_ok INTEGER DEFAULT 0,
            updated_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS channel_rate_limit (
            channel_id INTEGER PRIMARY KEY,
            per_minute INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS dedup_keys (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL,
            dedup_key  TEXT    NOT NULL,
            sent_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_dedup_lookup
            ON dedup_keys(channel_id, dedup_key, sent_at);

        CREATE TABLE IF NOT EXISTS logs (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            level     TEXT    NOT NULL DEFAULT 'INFO',
            module    TEXT    DEFAULT '',
            message   TEXT    NOT NULL,
            trace_id  TEXT    DEFAULT ''
        );

        -- ── 消息队列（异步发送） ──
        CREATE TABLE IF NOT EXISTS message_queue (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            trace_id        TEXT    NOT NULL,
            source_id       INTEGER,
            msg_json        TEXT    NOT NULL,
            channel_id      INTEGER,
            template_id     INTEGER,
            dedup_key       TEXT    DEFAULT '',
            retry_count     INTEGER DEFAULT 0,
            max_retries     INTEGER DEFAULT 3,
            next_retry_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status          TEXT    DEFAULT 'pending',
            last_error      TEXT    DEFAULT '',
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_mq_dequeue
            ON message_queue(status, next_retry_at)
            WHERE status = 'pending';

        -- ── 死信队列 ──
        CREATE TABLE IF NOT EXISTS dead_letter_queue (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            trace_id        TEXT    NOT NULL,
            source_id       INTEGER,
            msg_json        TEXT    NOT NULL,
            channel_id      INTEGER,
            template_id     INTEGER,
            dedup_key       TEXT    DEFAULT '',
            error           TEXT,
            retry_count     INTEGER DEFAULT 0,
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            moved_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        -- ── 外部集成密钥（K1：key_id + secret 一对，HMAC 请求签名）──
        -- ⚠ secret 必须是可还原明文：HMAC 是对称的，服务端要能重算签名才能验签。
        --   任何读接口都不回显 secret（列表只给掩码），与 channels.config 明文入库的现状一致。
        CREATE TABLE IF NOT EXISTS api_keys (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            key_id        TEXT    NOT NULL UNIQUE,
            name          TEXT    NOT NULL,
            secret        TEXT    NOT NULL,
            scopes        TEXT    NOT NULL DEFAULT '',   -- 逗号分隔的细粒度 scope
            enabled       INTEGER DEFAULT 1,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_used_at  TIMESTAMP,
            expires_at    TIMESTAMP                      -- NULL = 永不过期（UTC）
        );

        -- ── WebUI 账号（多用户 + 角色）──
        -- pw_hash 为空串 = 该账号还没设密码（用于「首次自助设置」判定）
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT    NOT NULL UNIQUE,
            pw_hash       TEXT    NOT NULL DEFAULT '',
            role          TEXT    NOT NULL DEFAULT 'viewer',  -- admin | operator | viewer
            enabled       INTEGER DEFAULT 1,
            session_version INTEGER NOT NULL DEFAULT 1,  -- 改口令/改角色/停用即 +1
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_login_at TIMESTAMP
        );

        -- 签名防重放：nonce 在窗口期内只能用一次（多进程共用，故落库不落内存）
        CREATE TABLE IF NOT EXISTS api_nonces (
            key_id   TEXT    NOT NULL,
            nonce    TEXT    NOT NULL,
            seen_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (key_id, nonce)
        );
        CREATE INDEX IF NOT EXISTS idx_api_nonces_seen ON api_nonces(seen_at);

        -- 内置 Emby 解析器
        INSERT OR IGNORE INTO parsers (id, name, filename, description)
        VALUES (1, 'Emby Webhook', 'emby.py', '解析 Emby/Jellyfin Webhook 数据');

        -- 默认模板
        INSERT OR IGNORE INTO templates (id, name, engine, title_tpl, content_tpl)
        VALUES (1, '默认模板', 'jinja2',
            '{{ msg.title }}',
            '');

        -- 迁移：旧版默认 content_tpl '{{ msg.content }}' → 空字符串（启用自动KV列表）
        UPDATE templates SET content_tpl = ''
            WHERE id = 1 AND content_tpl = '{{ msg.content }}';

        -- DND / 日志等级默认值
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('dnd_enabled', '0');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('dnd_start', '23:00');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('dnd_end', '07:00');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('log_level', 'WARNING');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('cleanup_SUCCESS', '168');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('cleanup_FAILED', '720');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('cleanup_RECEIVED', '24');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('cleanup_PARSED', '24');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('cleanup_NO_MATCH', '168');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('cleanup_DISCARDED', '168');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('cleanup_IGNORED', '168');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('cleanup_PENDING', '0');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('cleanup_SENDING', '0');
        INSERT OR IGNORE INTO system_config (key, value) VALUES ('path_prefix', 'in');
    """)

    # migrate old source_channels that lack dedup columns
    try:
        conn.execute("ALTER TABLE source_channels ADD COLUMN dedup_key_expr TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE source_channels ADD COLUMN dedup_window INTEGER DEFAULT 3600")
    except sqlite3.OperationalError:
        pass
    try:
        conn.execute("ALTER TABLE source_channels ADD COLUMN urgent INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    # users: 会话撤销版本号（v1.3.3 安全加固）——老库补列，默认 1
    try:
        conn.execute("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 1")
    except sqlite3.OperationalError:
        pass

    # message_queue: 延迟重排计数（熔断/限流期间放回队列，不消耗重试次数）
    try:
        conn.execute("ALTER TABLE message_queue ADD COLUMN defer_count INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    # migrate old message_log that lack new columns
    for col in ['source_name', 'msg_json', 'dedup_key', 'parser_hash', 'channel_results', 'sent_at', 'updated_at']:
        try:
            if col == 'updated_at':
                conn.execute(f"ALTER TABLE message_log ADD COLUMN {col} TIMESTAMP DEFAULT CURRENT_TIMESTAMP")
            else:
                conn.execute(f"ALTER TABLE message_log ADD COLUMN {col} TEXT")
        except sqlite3.OperationalError:
            pass

    # migrate sources table: add slug/parent_id/path, make port nullable
    # check if migration needed by looking for 'slug' column
    cols = [r[1] for r in conn.execute("PRAGMA table_info(sources)").fetchall()]
    if 'slug' not in cols:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS sources_new (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT    NOT NULL,
                slug        TEXT,
                port        INTEGER,
                path        TEXT    DEFAULT '',
                parent_id   INTEGER,
                parser_id   INTEGER,
                enabled     INTEGER DEFAULT 1,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (parser_id) REFERENCES parsers(id),
                FOREIGN KEY (parent_id) REFERENCES sources_new(id) ON DELETE CASCADE
            );

            INSERT INTO sources_new (id, name, port, parser_id, enabled, created_at)
                SELECT id, name, port, parser_id, enabled, created_at FROM sources;

            DROP TABLE sources;
            ALTER TABLE sources_new RENAME TO sources;
        """)

    # ensure indexes exist (fresh install or post-migration)
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_slug
                    ON sources(slug) WHERE slug IS NOT NULL""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_port
                    ON sources(port) WHERE port IS NOT NULL""")

    # 子路由 nginx 路径去重：同一父级下 path 不能重复（/<prefix>/<slug>/<path>）。
    # 先检测既有库遗留的重复；有重复则报告并暂缓建索引（代码层查重仍能拦新增），
    # 待用户清理冲突记录后下次启动自动补建。
    import log
    dups = conn.execute(
        """SELECT parent_id, path, GROUP_CONCAT(id) AS ids, COUNT(*) AS n
           FROM sources
           WHERE parent_id IS NOT NULL AND path <> ''
           GROUP BY parent_id, path
           HAVING COUNT(*) > 1
           ORDER BY parent_id, path"""
    ).fetchall()
    if dups:
        log.logger.warning(
            "[migrate] 原库存在重复的子路由 path（同父级下），唯一索引 idx_sources_subpath "
            "暂缓创建；请清理下列冲突记录后重启（代码层查重已阻止新增重复）：")
        for d in dups:
            log.logger.warning("  parent_id=%s path=%r 冲突 id=%s（%s 条）",
                               d["parent_id"], d["path"], d["ids"], d["n"])
    else:
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_subpath
                        ON sources(parent_id, path)
                        WHERE parent_id IS NOT NULL AND path <> ''""")

    conn.commit()
