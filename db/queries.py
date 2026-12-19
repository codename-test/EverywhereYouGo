#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""
数据库 CRUD 查询函数。
按实体组织：Parsers / Sources / Channels / Templates / Bindings / Messages / Config / Logs / Stats / Queue。
"""

import json
import re
import sqlite3
import log
from .connection import _conn


# ═══════════════════════════════════════════════
#  Parsers
# ═══════════════════════════════════════════════

def get_parsers():
    return [dict(r) for r in _conn().execute("SELECT * FROM parsers ORDER BY id").fetchall()]


def get_parser(parser_id):
    r = _conn().execute("SELECT * FROM parsers WHERE id=?", (parser_id,)).fetchone()
    return dict(r) if r else None


def create_parser(name, filename, description=""):
    try:
        c = _conn().execute(
            "INSERT INTO parsers (name, filename, description) VALUES (?,?,?)",
            (name, filename, description)
        )
        _conn().commit()
        return c.lastrowid
    except sqlite3.IntegrityError:
        return None


def update_parser(parser_id, **kwargs):
    if not kwargs:
        return
    allowed = {"name", "filename", "description"}
    sets = [f"{k}=?" for k in kwargs if k in allowed]
    vals = [kwargs[k] for k in kwargs if k in allowed]
    if not sets:
        return
    vals.append(parser_id)
    _conn().execute(f"UPDATE parsers SET {', '.join(sets)} WHERE id=?", vals)
    _conn().commit()


def delete_parser(parser_id):
    _conn().execute("DELETE FROM parsers WHERE id=?", (parser_id,))
    _conn().commit()


def upsert_parser(pid, name, filename, description=""):
    _conn().execute(
        "INSERT OR REPLACE INTO parsers (id, name, filename, description) VALUES (?,?,?,?)",
        (pid, name, filename, description)
    )
    _conn().commit()


# ═══════════════════════════════════════════════
#  Sources
# ═══════════════════════════════════════════════

def get_sources():
    return [dict(r) for r in _conn().execute("SELECT * FROM sources ORDER BY id").fetchall()]


def get_source_groups():
    """获取顶层 Source（端口模式 + 路径模式组），不含子路由。"""
    return [dict(r) for r in _conn().execute(
        "SELECT * FROM sources WHERE parent_id IS NULL ORDER BY id"
    ).fetchall()]


def get_sub_routes(parent_id):
    """获取某个 Source 组下的所有子路由。"""
    return [dict(r) for r in _conn().execute(
        "SELECT * FROM sources WHERE parent_id=? ORDER BY id", (parent_id,)
    ).fetchall()]


def get_source(source_id):
    r = _conn().execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
    return dict(r) if r else None


def get_source_by_port(port):
    r = _conn().execute("SELECT * FROM sources WHERE port=?", (port,)).fetchone()
    return dict(r) if r else None


def get_source_by_slug(slug):
    """通过 slug 查找 Source 组。"""
    r = _conn().execute("SELECT * FROM sources WHERE slug=?", (slug,)).fetchone()
    return dict(r) if r else None


def get_sub_route_by_path(parent_id, path):
    """在指定 Source 组下查找匹配 path 的子路由。"""
    r = _conn().execute(
        "SELECT * FROM sources WHERE parent_id=? AND path=?", (parent_id, path)
    ).fetchone()
    return dict(r) if r else None


def create_source(name, port=None, parser_id=None, enabled=1,
                  slug=None, parent_id=None, path=""):
    try:
        c = _conn().execute(
            """INSERT INTO sources (name, port, parser_id, enabled, slug, parent_id, path)
               VALUES (?,?,?,?,?,?,?)""",
            (name, port, parser_id, enabled, slug, parent_id, path)
        )
        _conn().commit()
        return c.lastrowid
    except sqlite3.IntegrityError:
        return None


def update_source(source_id, **kwargs):
    if not kwargs:
        return
    allowed = {"name", "port", "parser_id", "enabled", "slug", "parent_id", "path"}
    sets = [f"{k}=?" for k in kwargs if k in allowed]
    vals = [kwargs[k] for k in kwargs if k in allowed]
    if not sets:
        return
    vals.append(source_id)
    _conn().execute(f"UPDATE sources SET {', '.join(sets)} WHERE id=?", vals)
    _conn().commit()


def delete_source(source_id):
    """删除数据源，并级联清理其子路由与通道绑定。

    schema 里 sources.parent_id / source_channels.source_id 虽声明了
    ON DELETE CASCADE，但连接未开启 PRAGMA foreign_keys（SQLite 默认关闭），
    级联不会生效，故在此显式删除，避免留下 parent_id 悬空的孤儿记录。
    """
    conn = _conn()
    sub_ids = [r["id"] for r in conn.execute(
        "SELECT id FROM sources WHERE parent_id=?", (source_id,)).fetchall()]
    all_ids = [source_id] + sub_ids
    ph = ",".join("?" * len(all_ids))
    conn.execute(f"DELETE FROM source_channels WHERE source_id IN ({ph})", all_ids)
    conn.execute(f"DELETE FROM sources WHERE id IN ({ph})", all_ids)
    conn.commit()


# ═══════════════════════════════════════════════
#  Channels
# ═══════════════════════════════════════════════

def get_channels():
    return [dict(r) for r in _conn().execute("SELECT * FROM channels ORDER BY id").fetchall()]


def get_channels_brief():
    """通道目录（不含 config）：供 /api/config 等对外快照使用。

    channels.config 含 token / webhook 等鉴权信息，绝不出现在对外响应里，
    因此在 SQL 层就不 SELECT 它——密钥根本不进内存。
    """
    return [dict(r) for r in _conn().execute(
        "SELECT id, name, type, enabled, created_at FROM channels ORDER BY id"
    ).fetchall()]


def get_channel(channel_id):
    r = _conn().execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
    return dict(r) if r else None


def create_channel(name, channel_type, config="{}", enabled=1):
    if isinstance(config, dict):
        config = json.dumps(config)
    c = _conn().execute(
        "INSERT INTO channels (name, type, config, enabled) VALUES (?,?,?,?)",
        (name, channel_type, config, enabled)
    )
    _conn().commit()
    return c.lastrowid


def update_channel(channel_id, **kwargs):
    if not kwargs:
        return
    allowed = {"name", "type", "config", "enabled"}
    sets = []
    vals = []
    for k in allowed:
        if k in kwargs:
            sets.append(f"{k}=?")
            v = kwargs[k]
            vals.append(json.dumps(v) if k == "config" and isinstance(v, dict) else v)
    if not sets:
        return
    vals.append(channel_id)
    _conn().execute(f"UPDATE channels SET {', '.join(sets)} WHERE id=?", vals)
    _conn().commit()


def _read_parser_meta(path):
    """从解析器源码里读 PARSER_NAME / PARSER_DESC（不执行代码，纯正则）。

    解析器文件是我们自己随镜像发布的，用正则即可；避免启动时执行任意文件。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
    except Exception:
        return None

    def grab(key):
        m = re.search(r'^%s\s*=\s*["\'](.+?)["\']' % key, src, re.M)
        return m.group(1) if m else None

    name = grab("PARSER_NAME")
    if not name:
        return None
    return name, (grab("PARSER_DESC") or ""), (grab("PARSER_VERSION") or "")


def sync_builtin_parsers():
    """把**内置**解析器登记进 parsers 表（幂等）。

    内置解析器随镜像新增，但 parsers 表只认数据库记录 —— 不登记的话，
    新版本带来的内置解析器在 WebUI 里根本选不到。
    名字取文件里的 PARSER_NAME，没写就用文件名。
    """
    import plugin_paths

    added = []
    for item in plugin_paths.list_plugins("parser"):
        if item.get("source") != "builtin":
            continue
        fn = item["filename"]
        exists = _conn().execute(
            "SELECT 1 FROM parsers WHERE filename=?", (fn,)).fetchone()
        if exists:
            continue
        meta = _read_parser_meta(item["path"]) or (fn[:-3] if fn.endswith(".py") else fn,
                                                   "内置解析器", "")
        if create_parser(meta[0], fn, meta[1]):
            added.append(fn)
    return added


def delete_channel(channel_id):
    """删除通道，并级联清理引用它的记录。

    schema 里 source_channels.channel_id 声明了 ON DELETE CASCADE，但连接未开启
    PRAGMA foreign_keys（SQLite 默认关闭），级联不会生效——不显式清理就会留下
    指向已删通道的孤儿绑定，导致路由持续匹配到一个不存在的通道而反复失败。

    待发队列里属于该通道的任务已无法投递，移入死信队列保留（而不是静默丢弃），
    以便在 WebUI 里可见、可查。
    """
    conn = _conn()
    n = conn.execute(
        "SELECT COUNT(*) FROM message_queue WHERE channel_id=?", (channel_id,)
    ).fetchone()[0]
    if n:
        log.logger.warning(
            f"Deleting channel #{channel_id}: moving {n} queued item(s) to DLQ")
        # 注意：这里必须整批搬一次，不能放进循环——循环里执行会让 SELECT 每次
        # 都取回全部行，造成 N 倍重复插入
        conn.execute(
            """INSERT INTO dead_letter_queue
               (trace_id, source_id, msg_json, channel_id, template_id,
                dedup_key, error, retry_count)
               SELECT trace_id, source_id, msg_json, channel_id, template_id,
                      dedup_key, 'channel deleted', retry_count
               FROM message_queue WHERE channel_id=?""",
            (channel_id,)
        )
    conn.execute("DELETE FROM message_queue WHERE channel_id=?", (channel_id,))
    conn.execute("DELETE FROM source_channels WHERE channel_id=?", (channel_id,))
    conn.execute("DELETE FROM dedup_keys WHERE channel_id=?", (channel_id,))
    conn.execute("DELETE FROM channel_breaker WHERE channel_id=?", (channel_id,))
    conn.execute("DELETE FROM channel_rate_limit WHERE channel_id=?", (channel_id,))
    conn.execute("DELETE FROM channels WHERE id=?", (channel_id,))
    conn.commit()


def upsert_channel(cid, name, channel_type, config="{}", enabled=1):
    if isinstance(config, dict):
        config = json.dumps(config)
    _conn().execute(
        "INSERT OR REPLACE INTO channels (id, name, type, config, enabled) VALUES (?,?,?,?,?)",
        (cid, name, channel_type, config, enabled)
    )
    _conn().commit()


# ═══════════════════════════════════════════════
#  Templates
# ═══════════════════════════════════════════════

def get_templates():
    return [dict(r) for r in _conn().execute("SELECT * FROM templates ORDER BY id").fetchall()]


def get_template(template_id):
    r = _conn().execute("SELECT * FROM templates WHERE id=?", (template_id,)).fetchone()
    return dict(r) if r else None


def create_template(name, engine="jinja2", title_tpl="", content_tpl=""):
    c = _conn().execute(
        "INSERT INTO templates (name, engine, title_tpl, content_tpl) VALUES (?,?,?,?)",
        (name, engine, title_tpl, content_tpl)
    )
    _conn().commit()
    return c.lastrowid


def update_template(template_id, **kwargs):
    if not kwargs:
        return
    allowed = {"name", "engine", "title_tpl", "content_tpl"}
    sets = [f"{k}=?" for k in kwargs if k in allowed]
    vals = [kwargs[k] for k in kwargs if k in allowed]
    if not sets:
        return
    vals.append(template_id)
    _conn().execute(f"UPDATE templates SET {', '.join(sets)} WHERE id=?", vals)
    _conn().commit()


def delete_template(template_id):
    _conn().execute("DELETE FROM templates WHERE id=?", (template_id,))
    _conn().commit()


def upsert_template(tid, name, engine="jinja2", title_tpl="", content_tpl=""):
    _conn().execute(
        "INSERT OR REPLACE INTO templates (id, name, engine, title_tpl, content_tpl) VALUES (?,?,?,?,?)",
        (tid, name, engine, title_tpl, content_tpl)
    )
    _conn().commit()


# ═══════════════════════════════════════════════
#  Source-Channels bindings
# ═══════════════════════════════════════════════

def get_source_channels(source_id):
    return [dict(r) for r in _conn().execute(
        "SELECT * FROM source_channels WHERE source_id=? ORDER BY priority",
        (source_id,)
    ).fetchall()]


def get_all_source_channels():
    return [dict(r) for r in _conn().execute(
        "SELECT * FROM source_channels ORDER BY source_id, priority"
    ).fetchall()]


def create_source_channel(source_id, channel_id, template_id, condition_expr="", priority=0, enabled=1, urgent=0, dedup_key_expr="", dedup_window=3600):
    c = _conn().execute(
        """INSERT INTO source_channels
           (source_id, channel_id, template_id, condition_expr, priority, enabled, urgent, dedup_key_expr, dedup_window)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (source_id, channel_id, template_id, condition_expr, priority, enabled, urgent, dedup_key_expr, dedup_window)
    )
    _conn().commit()
    return c.lastrowid


def update_source_channel(sc_id, **kwargs):
    if not kwargs:
        return
    allowed = {"channel_id", "template_id", "condition_expr", "dedup_key_expr", "dedup_window", "priority", "enabled", "urgent"}
    sets = [f"{k}=?" for k in kwargs if k in allowed]
    vals = [kwargs[k] for k in kwargs if k in allowed]
    if not sets:
        return
    vals.append(sc_id)
    _conn().execute(f"UPDATE source_channels SET {', '.join(sets)} WHERE id=?", vals)
    _conn().commit()


def delete_source_channel(sc_id):
    _conn().execute("DELETE FROM source_channels WHERE id=?", (sc_id,))
    _conn().commit()


def upsert_source_channel(sc_id, source_id, channel_id, template_id,
                          condition_expr="", priority=0, enabled=1, urgent=0,
                          dedup_key_expr="", dedup_window=3600):
    _conn().execute(
        """INSERT OR REPLACE INTO source_channels
           (id, source_id, channel_id, template_id, condition_expr,
            dedup_key_expr, dedup_window, priority, enabled, urgent)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (sc_id, source_id, channel_id, template_id, condition_expr,
         dedup_key_expr, dedup_window, priority, enabled, urgent)
    )
    _conn().commit()


# ═══════════════════════════════════════════════
#  Messages
# ═══════════════════════════════════════════════

def create_message_log(trace_id, source_id, source_name="", raw_body="", status="RECEIVED"):
    c = _conn().execute(
        "INSERT INTO message_log (trace_id, source_id, source_name, raw_body, status) VALUES (?,?,?,?,?)",
        (trace_id, source_id, source_name, raw_body, status)
    )
    _conn().commit()
    return c.lastrowid


def update_message(trace_id, **kwargs):
    if not kwargs:
        return
    allowed = {"status", "msg_json", "error", "channel_results", "raw_body", "sent_at", "dedup_key", "parser_hash"}
    sets = [f"{k}=?" for k in kwargs if k in allowed]
    if not sets:
        return
    vals = [kwargs[k] for k in kwargs if k in allowed]
    vals.append(trace_id)
    _conn().execute(f"UPDATE message_log SET {', '.join(sets)}, updated_at=CURRENT_TIMESTAMP WHERE trace_id=?", vals)
    _conn().commit()


def update_message_by_id(msg_id, **kwargs):
    if not kwargs:
        return
    allowed = {"status", "msg_json", "error", "channel_results", "raw_body", "sent_at", "dedup_key", "parser_hash"}
    sets = [f"{k}=?" for k in kwargs if k in allowed]
    if not sets:
        return
    vals = [kwargs[k] for k in kwargs if k in allowed]
    vals.append(msg_id)
    _conn().execute(f"UPDATE message_log SET {', '.join(sets)}, updated_at=CURRENT_TIMESTAMP WHERE id=?", vals)
    _conn().commit()


def get_message(trace_id):
    r = _conn().execute("SELECT * FROM message_log WHERE trace_id=?", (trace_id,)).fetchone()
    return dict(r) if r else None


def get_message_by_id(msg_id):
    r = _conn().execute("SELECT * FROM message_log WHERE id=?", (msg_id,)).fetchone()
    return dict(r) if r else None


def get_pending_messages(source_id=None):
    if source_id:
        rows = _conn().execute(
            "SELECT * FROM message_log WHERE source_id=? AND status='PENDING' ORDER BY created_at",
            (source_id,),
        ).fetchall()
    else:
        rows = _conn().execute(
            "SELECT * FROM message_log WHERE status='PENDING' ORDER BY created_at"
        ).fetchall()
    return [dict(r) for r in rows]


def get_messages(source_id=None, status=None, channel_type=None, limit=100, offset=0):
    sql = "SELECT * FROM message_log WHERE 1=1"
    params = []
    if source_id:
        sql += " AND source_id=?"
        params.append(source_id)
    if status:
        sql += " AND status=?"
        params.append(status)
    if channel_type:
        sql += " AND channel_results LIKE ?"
        params.append(f'%"{channel_type}"%')
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    return [dict(r) for r in _conn().execute(sql, params).fetchall()]


def get_message_count(status=None, source_id=None, today_only=False):
    sql = "SELECT COUNT(*) FROM message_log WHERE 1=1"
    params = []
    if status:
        sql += " AND status=?"
        params.append(status)
    if source_id:
        sql += " AND source_id=?"
        params.append(source_id)
    if today_only:
        sql += " AND date(created_at)=date('now')"
    return _conn().execute(sql, params).fetchone()[0]


def delete_message(msg_id):
    _conn().execute("DELETE FROM message_log WHERE id=?", (msg_id,))
    _conn().commit()


# 所有消息状态类型及其说明
MESSAGE_STATUSES = {
    "RECEIVED":  "已接收，尚未被解析器处理",
    "PARSED":    "解析成功，等待路由匹配通道",
    "NO_MATCH":  "解析成功，但没有匹配的路由规则",
    "PENDING":   "处于免打扰时段，排队等待发送",
    "SENDING":   "正在发送中",
    "SUCCESS":   "所有通道推送成功",
    "FAILED":    "解析或推送失败",
    "DISCARDED": "去重命中，主动丢弃",
    "IGNORED":   "手动标记为已处理",
}


def get_cleanup_config():
    return {s: int(get_config(f"cleanup_{s}", "0")) for s in MESSAGE_STATUSES}


def cleanup_old_messages(overrides=None):
    cfg = get_cleanup_config()
    if overrides:
        cfg.update(overrides)
    conn = _conn()
    total = 0
    for status, hours in cfg.items():
        if hours <= 0:
            continue
        cursor = conn.execute(
            "DELETE FROM message_log WHERE status=? AND created_at < datetime('now',?||' hours')",
            (status, f"-{hours}")
        )
        total += cursor.rowcount
    conn.commit()
    return total


def mark_ignored(msg_id):
    _conn().execute("UPDATE message_log SET status='IGNORED' WHERE id=?", (msg_id,))
    _conn().commit()


def dedup_hit(channel_id, dedup_key, window_seconds):
    """该通道在窗口内是否已成功发过同一个去重键。

    去重粒度是 **message × channel**：不同通道各用各的键、各算各的窗口，
    互不影响。旧实现是"整条消息一个键"，任一通道命中就把整条消息丢掉，
    且只取第一个配了去重表达式的绑定的键（其余绑定被忽略）。
    """
    r = _conn().execute(
        "SELECT COUNT(*) FROM dedup_keys WHERE channel_id=? AND dedup_key=? "
        "AND sent_at > datetime('now','-'||?||' seconds')",
        (channel_id, dedup_key, str(int(window_seconds)))
    ).fetchone()
    return r[0] > 0


def dedup_record(channel_id, dedup_key):
    """记录一次成功发送的去重键（供后续窗口判定）。"""
    _conn().execute(
        "INSERT INTO dedup_keys (channel_id, dedup_key) VALUES (?,?)",
        (channel_id, dedup_key)
    )
    _conn().commit()


def dedup_purge(keep_seconds=7 * 86400):
    """清理过老的去重键（窗口远小于保留期，保留 7 天足够）。"""
    cur = _conn().execute(
        "DELETE FROM dedup_keys WHERE sent_at < datetime('now','-'||?||' seconds')",
        (str(int(keep_seconds)),)
    )
    _conn().commit()
    return cur.rowcount


def get_queue_stats():
    total   = _conn().execute("SELECT COUNT(*) FROM message_log WHERE status IN ('PENDING','FAILED','SUCCESS')").fetchone()[0]
    pending = _conn().execute("SELECT COUNT(*) FROM message_log WHERE status='PENDING'").fetchone()[0]
    sent    = _conn().execute("SELECT COUNT(*) FROM message_log WHERE status='SUCCESS'").fetchone()[0]
    failed  = _conn().execute("SELECT COUNT(*) FROM message_log WHERE status='FAILED'").fetchone()[0]
    return {"total": total, "pending": pending, "sent": sent, "failed": failed}


# ═══════════════════════════════════════════════
#  System Config
# ═══════════════════════════════════════════════

def get_config(key, default=None):
    r = _conn().execute("SELECT value FROM system_config WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_config(key, value):
    _conn().execute(
        "INSERT OR REPLACE INTO system_config (key, value) VALUES (?,?)",
        (key, str(value))
    )
    _conn().commit()


def get_dnd():
    return {
        "enabled":    get_config("dnd_enabled", "0") == "1",
        "start_time": get_config("dnd_start", "23:00"),
        "end_time":   get_config("dnd_end", "07:00"),
    }


def get_log_level():
    return get_config("log_level", "WARNING")


# ═══════════════════════════════════════════════
#  Logs
# ═══════════════════════════════════════════════

def add_log(level, message, module="", trace_id=""):
    _conn().execute(
        "INSERT INTO logs (timestamp, level, message, module, trace_id) VALUES (datetime('now','localtime'),?,?,?,?)",
        (level, message, module, trace_id)
    )
    _conn().commit()
    _conn().execute(
        "DELETE FROM logs WHERE id NOT IN (SELECT id FROM logs ORDER BY id DESC LIMIT 10000)"
    )
    _conn().commit()


def get_logs(level=None, limit=200):
    level_order = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3, "CRITICAL": 4}
    sql = "SELECT * FROM logs WHERE 1=1"
    params = []
    if level and isinstance(level, str):
        min_level = level_order.get(level.upper(), 1)
        levels_to_show = [l for l, v in level_order.items() if v >= min_level]
        placeholders = ",".join(["?"] * len(levels_to_show))
        sql += f" AND level IN ({placeholders})"
        params.extend(levels_to_show)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in _conn().execute(sql, params).fetchall()]


def clear_logs():
    _conn().execute("DELETE FROM logs")
    _conn().commit()


def set_log_level(level):
    _conn().execute(
        "INSERT OR REPLACE INTO system_config (key, value) VALUES (?,?)",
        ("log_level", level)
    )
    _conn().commit()
    import logging
    import log
    log.logger.setLevel(getattr(logging, level, logging.INFO))
    for h in log.logger.handlers:
        h.setLevel(getattr(logging, level, logging.INFO))


# ═══════════════════════════════════════════════
#  Stats
# ═══════════════════════════════════════════════

def get_channel_stats(hours=24):
    """按渠道聚合最近的发送结果（供 /api/metrics）。

    从 message_log.channel_results（JSON 数组）里数每个渠道的尝试次数与成功次数。
    窗口内条数有限（自管理场景），在 Python 侧解析即可，不必上 JSON 扩展查询。
    """
    rows = _conn().execute(
        "SELECT channel_results FROM message_log "
        "WHERE channel_results IS NOT NULL AND channel_results NOT IN ('','[]') "
        "AND created_at > datetime('now','-'||?||' hours')",
        (str(int(hours)),)
    ).fetchall()

    stats = {}
    for r in rows:
        try:
            items = json.loads(r["channel_results"] or "[]")
        except Exception:
            continue
        for item in items:
            cid = item.get("channel_id")
            key = cid if cid is not None else (item.get("ch_name") or "?")
            s = stats.setdefault(str(key), {
                "channel_id": cid, "name": item.get("ch_name", "?"),
                "type": item.get("ch_type", ""), "attempts": 0, "ok": 0,
            })
            s["attempts"] += 1
            if item.get("ok"):
                s["ok"] += 1

    out = list(stats.values())
    for s in out:
        s["success_rate"] = round(s["ok"] / s["attempts"], 4) if s["attempts"] else None
    out.sort(key=lambda x: str(x["channel_id"]))
    return out


def get_latency_stats(hours=24):
    """端到端延迟（created_at → sent_at，单位秒）。两者都是 UTC。"""
    row = _conn().execute(
        "SELECT AVG((julianday(sent_at)-julianday(created_at))*86400.0) avg_s, "
        "       MAX((julianday(sent_at)-julianday(created_at))*86400.0) max_s, "
        "       COUNT(*) n "
        "FROM message_log WHERE sent_at IS NOT NULL "
        "AND created_at > datetime('now','-'||?||' hours')",
        (str(int(hours)),)
    ).fetchone()
    if not row or not row["n"]:
        return {"samples": 0, "avg_seconds": None, "max_seconds": None}
    return {
        "samples": row["n"],
        "avg_seconds": round(row["avg_s"], 3) if row["avg_s"] is not None else None,
        "max_seconds": round(row["max_s"], 3) if row["max_s"] is not None else None,
    }


def get_stats():
    qs = get_queue_stats()
    return {
        "sources":  _conn().execute("SELECT COUNT(*) FROM sources").fetchone()[0],
        "channels": _conn().execute("SELECT COUNT(*) FROM channels").fetchone()[0],
        "templates": _conn().execute("SELECT COUNT(*) FROM templates").fetchone()[0],
        "messages_today": get_message_count(today_only=True),
        "queue_total":   qs["total"],
        "queue_pending": qs["pending"],
        "queue_sent":    qs["sent"],
        "queue_failed":  qs["failed"],
        "messages_failed":  get_message_count(status="FAILED"),
        "messages_success": get_message_count(status="SUCCESS"),
    }


# ═══════════════════════════════════════════════
#  Queue & DLQ（供 API 和 Dashboard 使用）
# ═══════════════════════════════════════════════

def get_mq_stats():
    """消息队列统计（含死信队列）。"""
    conn = _conn()
    pending = conn.execute(
        "SELECT COUNT(*) FROM message_queue WHERE status='pending'"
    ).fetchone()[0]
    processing = conn.execute(
        "SELECT COUNT(*) FROM message_queue WHERE status='processing'"
    ).fetchone()[0]
    dlq = conn.execute(
        "SELECT COUNT(*) FROM dead_letter_queue"
    ).fetchone()[0]
    return {"mq_pending": pending, "mq_processing": processing, "dlq_count": dlq}


def get_dlq_items(limit=50):
    """获取死信队列列表。"""
    rows = _conn().execute(
        "SELECT * FROM dead_letter_queue ORDER BY moved_at DESC LIMIT ?",
        (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def get_mq_items(limit=50):
    """获取当前队列中的待处理任务。"""
    rows = _conn().execute(
        "SELECT * FROM message_queue ORDER BY created_at DESC LIMIT ?",
        (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


# ══════════════════════════════════════════════════════════════
# 外部集成密钥（api_keys）+ 签名防重放（api_nonces）
# ══════════════════════════════════════════════════════════════

def create_api_key(key_id, name, secret, scopes, expires_at=None):
    """写入一把密钥，返回自增 id。"""
    conn = _conn()
    cur = conn.execute(
        "INSERT INTO api_keys (key_id, name, secret, scopes, enabled, expires_at) "
        "VALUES (?,?,?,?,1,?)",
        (key_id, name, secret, scopes or "", expires_at),
    )
    conn.commit()
    return cur.lastrowid


def get_api_keys():
    """密钥列表——**脱敏**：SQL 层就不选 secret。"""
    conn = _conn()
    rows = conn.execute(
        "SELECT id, key_id, name, scopes, enabled, created_at, last_used_at, expires_at "
        "FROM api_keys ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def get_api_key_by_key_id(key_id):
    """按 key_id 取全量（含 secret）——只给验签用，绝不进任何接口响应。"""
    row = _conn().execute(
        "SELECT * FROM api_keys WHERE key_id=?", (key_id,)).fetchone()
    return dict(row) if row else None


def get_api_key(key_id):
    """按主键取（脱敏）。"""
    row = _conn().execute(
        "SELECT id, key_id, name, scopes, enabled, created_at, last_used_at, expires_at "
        "FROM api_keys WHERE id=?", (key_id,)).fetchone()
    return dict(row) if row else None


def update_api_key(key_id, **patch):
    allowed = {"name", "scopes", "enabled", "expires_at"}
    fields = {k: v for k, v in patch.items() if k in allowed}
    if not fields:
        return
    conn = _conn()
    sets = ", ".join(f"{k}=?" for k in fields)
    conn.execute(f"UPDATE api_keys SET {sets} WHERE id=?",
                 tuple(fields.values()) + (key_id,))
    conn.commit()


def delete_api_key(key_id):
    conn = _conn()
    conn.execute("DELETE FROM api_keys WHERE id=?", (key_id,))
    conn.execute("DELETE FROM api_nonces WHERE key_id IN "
                 "(SELECT key_id FROM api_keys WHERE id=?)", (key_id,))
    conn.commit()


def touch_api_key(key_id):
    """记录最后一次成功使用时间。"""
    conn = _conn()
    conn.execute("UPDATE api_keys SET last_used_at=CURRENT_TIMESTAMP WHERE key_id=?",
                 (key_id,))
    conn.commit()


def claim_api_nonce(key_id, nonce):
    """占位 nonce：首次 True，重复 False（即重放）。"""
    conn = _conn()
    cur = conn.execute(
        "INSERT OR IGNORE INTO api_nonces (key_id, nonce) VALUES (?,?)",
        (key_id, nonce),
    )
    conn.commit()
    return cur.rowcount > 0


def prune_api_nonces(seconds=300):
    """清理超过窗口的 nonce（挂在 cleanup_loop 上）。返回删除行数。"""
    conn = _conn()
    cur = conn.execute(
        "DELETE FROM api_nonces WHERE seen_at < datetime('now', ?)",
        ("-%d seconds" % int(seconds),),
    )
    conn.commit()
    return cur.rowcount


def get_message_delivery(trace_id):
    """按 trace_id 取投递状态——**脱敏**：不含 raw_body / msg_json / 通道配置。

    三块：message_log 的终态与逐通道结果、message_queue 里还在排的任务、
    dead_letter_queue 里的死信。逐通道结果只保留白名单字段。
    """
    conn = _conn()
    row = conn.execute(
        "SELECT trace_id, source_id, source_name, status, channel_results, error, "
        "       created_at, sent_at "
        "FROM message_log WHERE trace_id=? ORDER BY id DESC LIMIT 1",
        (trace_id,),
    ).fetchone()
    if not row:
        return None

    # sqlite3.Row 没有 .get()，先转 dict 再取值（否则异常会被下面 except 吞掉）
    rec = dict(row)
    out = rec
    keep = ("ch_name", "ch_type", "channel_id", "ok", "error", "deferred", "defer_seconds")
    results = []
    try:
        for item in json.loads(rec.get("channel_results") or "[]"):
            if isinstance(item, dict):
                results.append({k: item[k] for k in keep if k in item})
    except Exception as e:
        log.logger.warning("channel_results 解析失败 trace_id=%s: %s", trace_id, e)
        results = []
    out["channel_results"] = results

    out["queue"] = [dict(r) for r in conn.execute(
        "SELECT channel_id, template_id, status, retry_count, max_retries, "
        "       next_retry_at, last_error FROM message_queue WHERE trace_id=? "
        "ORDER BY id", (trace_id,)).fetchall()]
    out["dead_letters"] = [dict(r) for r in conn.execute(
        "SELECT channel_id, template_id, error, retry_count, moved_at "
        "FROM dead_letter_queue WHERE trace_id=? ORDER BY id", (trace_id,)).fetchall()]
    return out


def get_api_key_by_id_with_secret(row_id):
    """按主键取全量（含 secret）——只给轮换用，不进列表响应。"""
    row = _conn().execute("SELECT * FROM api_keys WHERE id=?", (row_id,)).fetchone()
    return dict(row) if row else None


def set_api_key_secret(row_id, secret):
    conn = _conn()
    conn.execute("UPDATE api_keys SET secret=? WHERE id=?", (secret, row_id))
    conn.commit()


def delete_api_nonces_for_key_id(key_id):
    """轮换密钥后清掉旧 nonce（旧 secret 的 nonce 不再有意义）。"""
    conn = _conn()
    conn.execute("DELETE FROM api_nonces WHERE key_id=?", (key_id,))
    conn.commit()
