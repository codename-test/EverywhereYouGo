#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""
EverywhereYouGo (EGo) — 通用信息转发平台
主入口：初始化数据库、启动数据源监听、启动 WebUI。

v1.1: 事件总线重构 + 异步队列发送。
  source_listener/ → parser_engine/ → router_engine/ → sender_engine/ → worker
"""

import os
import sys
import signal
import threading
import time
import logging
import subprocess

import log
import db
import api_keys

# ── 导入引擎模块以注册事件处理器（顺序重要） ──
import parser_engine    # 注册 message.received 处理器
import router_engine    # 注册 message.parsed 处理器
import sender_engine    # 注册 message.routed 处理器
import source_listener  # HTTP 监听管理器
from source_listener import ListenerManager

import source_manager   # 编排层（保留向后兼容接口）
import version_checker  # 版本检查
import worker           # 异步发送 worker
from web_ui import run_web_ui, has_ssl, ssl_enabled_by_env, app as web_app

VERSION = "1.3.3"
AUTHOR = "codename-test"
DESCRIPTION = "EverywhereYouGo (EGo) — 通用信息转发平台"

WELCOME = r"""
 ╔═══════════════════════════════════════════╗
 ║   EverywhereYouGo (EGo) 通用信息转发平台  ║
 ║           数据 → 解析 → 路由 → 推送       ║
 ║              v1.1 EventBus                ║
 ╚═══════════════════════════════════════════╝
"""


def dnd_queue_checker():
    """后台线程：每 30s 检查勿扰状态，结束时自动刷新全部待发送队列。"""
    was_in_dnd = False
    while True:
        try:
            dnd = db.get_dnd()
            if dnd["enabled"]:
                in_dnd = router_engine._is_in_dnd(dnd["start_time"], dnd["end_time"])
                if was_in_dnd and not in_dnd:
                    log.logger.info("DND period ended. Flushing all pending queues...")
                    for s in db.get_sources():
                        if s["enabled"]:
                            try:
                                count = source_manager.flush_queue_for_source(s["id"])
                                if count > 0:
                                    log.logger.info(f"[Source {s['name']}] Flushed {count} queued messages.")
                            except Exception as e:
                                log.logger.error(f"[Source {s['name']}] Failed to flush queue: {e}")
                was_in_dnd = in_dnd
            else:
                if was_in_dnd:
                    log.logger.info("DND disabled manually. Flushing all pending queues...")
                    for s in db.get_sources():
                        if s["enabled"]:
                            try:
                                count = source_manager.flush_queue_for_source(s["id"])
                                if count > 0:
                                    log.logger.info(f"[Source {s['name']}] Flushed {count} queued messages.")
                            except Exception as e:
                                log.logger.error(f"[Source {s['name']}] Failed to flush queue: {e}")
                was_in_dnd = False
        except Exception as e:
            log.logger.error(f"DND checker error: {e}")
        time.sleep(30)


def init_ego():
    """初始化 EGo 核心（数据库、ListenerManager、后台线程），返回 mgr。"""
    # 0. 生成 SSL 证书（如果不存在）；EGO_SSL_ENABLED=0 时跳过
    if ssl_enabled_by_env():
        cert_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gen_cert.py")
        if os.path.isfile(cert_script):
            subprocess.run([sys.executable, cert_script], capture_output=True)
    # 1. 初始化数据库
    log.logger.info("Initializing database...")
    db.init_db()

    # 1.05 确保用户插件目录存在
    # （parsers/ 与 channels/ 是用户目录，裸机运行时不在版本库里；
    #  内置插件在 parsers_builtin/ 与 channels_builtin/，随镜像发布）
    import plugin_paths
    plugin_paths.ensure_user_dirs()

    # 1.1 挂载数据库日志处理器（处理器由 db/ 提供，log 模块不反向依赖 db）
    from db.log_handler import make_log_handler
    log.setup_db_logging(make_log_handler())

    # 1.5 加载配置（JSON → SQLite）
    import config_manager
    config_manager.load_all()

    # 1.55 把内置解析器登记进 parsers 表（幂等）
    # 内置解析器随镜像新增，但 parsers 表只认数据库记录 —— 不登记就选不到
    try:
        added = db.sync_builtin_parsers()
        if added:
            log.logger.info(f"Registered built-in parser(s): {added}")
    except Exception as e:
        log.logger.error(f"sync_builtin_parsers failed: {e}")

    # 1.6 注册路径路由（需要在 DB 初始化后读取前缀配置）
    import path_router
    path_router.register_routes(web_app)

    # 2. 应用日志等级
    log_level = db.get_config("log_level", "WARNING")
    if log_level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        log.logger.setLevel(getattr(logging, log_level))
        for h in log.logger.handlers:
            h.setLevel(getattr(logging, log_level))
    log.logger.info(f"Log level: {log_level}")

    # 3. 启动异步发送 worker（恢复崩溃遗留任务 + 开始消费队列）
    #    先恢复熔断状态与限流配置，再放 worker 出笼
    import circuit_breaker
    import rate_limiter
    circuit_breaker.get_breaker().load()
    rate_limiter.get_limiter().load()
    worker.start_workers()

    # 4. 启动所有数据源监听
    mgr = ListenerManager()
    mgr.start_all()

    # 注入 source_mgr 到 web_ui（供 API 调用）
    import web_ui
    web_ui.source_mgr = mgr
    # API 侧读的是 `current_app.source_mgr`（Flask app 的属性），
    # 而 web_ui.py 里 `app = create_app(source_mgr=None)` 已把 app.source_mgr
    # 定成 None —— 只设模块级 `web_ui.source_mgr` 是**取不到的**。
    # 结果：/api/sources 的增删改启停监听、restore 的监听重启长期是空操作
    # （静默失效，只在"新建带端口数据源后必须重启才生效"这类现象里露头）。
    web_ui.app.source_mgr = mgr

    # 5. 启动 DND 队列检查线程
    dnd_thread = threading.Thread(
        target=dnd_queue_checker, daemon=True, name="dnd-checker"
    )
    dnd_thread.start()
    log.logger.info("DND queue checker started.")

    # 6. 启动消息清理线程（间隔可配，默认 10 分钟）
    cleanup_interval = int(os.getenv("EGO_CLEANUP_INTERVAL", "600"))

    def cleanup_loop():
        while True:
            time.sleep(cleanup_interval)
            try:
                db.cleanup_old_messages()
                # 顺带清理过老的去重键（窗口远小于保留期）
                db.dedup_purge()
                # 签名防重放的 nonce 只需活过时间窗
                n = db.prune_api_nonces(api_keys.NONCE_TTL)
                if n:
                    log.logger.debug("Pruned %d expired API nonces", n)
            except Exception as e:
                log.logger.error(f"Cleanup error: {e}")

    cleanup_thread = threading.Thread(target=cleanup_loop, daemon=True, name="cleanup")
    cleanup_thread.start()
    log.logger.info("Message cleanup thread started.")

    # 7. 启动版本检查线程（启动后 5 秒检查一次，之后每 24 小时）
    version_checker.start_checker_thread()

    # 8. 启动时检查：如果有 pending 队列消息且不在 DND 时段，立即刷新
    try:
        dnd = db.get_dnd()
        in_dnd = dnd["enabled"] and router_engine._is_in_dnd(dnd["start_time"], dnd["end_time"])
        if not in_dnd:
            for s in db.get_sources():
                if s["enabled"]:
                    try:
                        count = source_manager.flush_queue_for_source(s["id"])
                        if count > 0:
                            log.logger.info(f"[Source {s['name']}] Startup flush: {count} queued messages sent.")
                    except Exception as e:
                        log.logger.error(f"[Source {s['name']}] Startup flush error: {e}")
    except Exception as e:
        log.logger.error(f"Startup queue flush error: {e}")

    return mgr


def shutdown(mgr):
    """优雅停机：**先停接收**（不再进新消息），**再停 worker**（等在途完成）。

    顺序很重要：先停 worker 的话，接收端还会继续塞新消息进来，
    这些消息会卡在队列里没人处理。

    提到模块级是为了可测试——tests/test_p2_hardening.py 会断言调用顺序。
    """
    log.logger.info("Shutting down...")
    try:
        mgr.stop_all()            # 1) 停接收
    except Exception as e:
        log.logger.error(f"stop_all failed: {e}")
    try:
        worker.stop_workers()     # 2) 停 worker：等在途完成，超时刷死信
    except Exception as e:
        log.logger.error(f"stop_workers failed: {e}")


def main():
    """启动入口：Flask 开发服务器。"""
    print(WELCOME)
    print(f"  Version: {VERSION}")
    print()

    mgr = init_ego()
    web_port = int(os.getenv("WEB_PORT", "5000"))
    ssl_port = int(os.getenv("WEB_SSL_PORT", "5001"))

    if has_ssl():
        log.logger.info(f"Admin UI (HTTPS) → https://0.0.0.0:{ssl_port}")
        log.logger.info(f"Webhook/Health (HTTP) → http://0.0.0.0:{web_port}")
        print(f"\n  \033[1;36m->  Admin UI (HTTPS):       https://localhost:{ssl_port}\033[0m")
        print(f"  \033[1;36m->  Webhook/Health (HTTP):  http://localhost:{web_port}\033[0m")
    else:
        log.logger.info(f"Web UI (HTTP) → http://0.0.0.0:{web_port}")
        print(f"\n  \033[1;36m->  WebUI (HTTP):  http://localhost:{web_port}\033[0m")
    print()

    # 信号处理
    def signal_handler(sig, frame):
        shutdown(mgr)
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    try:
        run_web_ui(web_port, ssl_port)
    except KeyboardInterrupt:
        shutdown(mgr)


if __name__ == "__main__":
    main()
