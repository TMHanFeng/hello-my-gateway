# -*- coding: utf-8 -*-
"""config.json 读写（带 mtime 缓存）：原 pool.py 的 load_config/save_config 原样迁出。

迁出原因：配置读写是横切能力（admin/headroom/scheduler/keyauth 都要用），
不应寄生在"模型池"这个业务模块里；抽出后 pool.py 反向从这里 import 再 re-export，
旧代码 `from app.gateway.pool import load_config` 也仍然成立。
"""
import json
import logging
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path

from app.core.paths import CONFIG_PATH, CONFIG_BAK_PATH, CONFIG_HISTORY_DIR

logger = logging.getLogger(__name__)

_cache_lock = threading.Lock()
_cache: dict = {"mtime": None, "config": {}}

# v2.17.0 配置版本链（自 model-gateway v2.14.2 移植）：save_config 每次落盘前，先把磁盘上
# 的旧版快照到 config_history/。保留口径：每小时粒度 × 30 天 = 上限 720 份，超期/超量自动
# 删除——误删提供商/模型/池后可从 config_history/ 挑一份复制回 config.json 随手回滚。
CONFIG_HISTORY_MAX_AGE = 30 * 86400
CONFIG_HISTORY_KEEP = 30 * 24


def load_config() -> dict:
    """读 config.json（全项目唯一入口）。mtime 未变时直接命中缓存，热路径零 IO；
    外部改动（含手工编辑）会因 mtime 变化自动失效。"""
    p = Path(CONFIG_PATH)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return _cache.get("config") or {}
    if _cache["mtime"] == mtime and _cache["config"]:
        return _cache["config"]
    with _cache_lock:
        if _cache["mtime"] == mtime and _cache["config"]:
            return _cache["config"]
        try:
            cfg = json.loads(p.read_text(encoding="utf-8"))
        except Exception as e:
            logger.error(f"[config] config.json 解析失败，沿用上次缓存: {e}")
            return _cache.get("config") or {}
        _cache["config"] = cfg
        _cache["mtime"] = mtime
        return cfg


def _snapshot_config_history():
    """config.json 每次被覆盖前，先把磁盘上的旧版快照到 config_history/config_<时间戳>.json。
    时间戳精确到微秒（同一秒内连续保存也互不覆盖）；清理规则：删除 30 天前的快照，
    总数超出 720 份时丢弃最老的。任何异常静默降级——快照绝不阻塞/破坏正常保存。"""
    try:
        p = Path(CONFIG_PATH)
        if not p.exists():
            return
        CONFIG_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        shutil.copy2(p, CONFIG_HISTORY_DIR / f"config_{stamp}.json")
        files = sorted(CONFIG_HISTORY_DIR.glob("config_*.json"))
        cutoff = time.time() - CONFIG_HISTORY_MAX_AGE
        for f in [x for x in files if x.stat().st_mtime < cutoff]:
            f.unlink(missing_ok=True)
        if len(files) > CONFIG_HISTORY_KEEP:
            for f in files[:len(files) - CONFIG_HISTORY_KEEP]:
                f.unlink(missing_ok=True)
    except Exception:
        pass


def save_config(config: dict):
    """原子写回 config.json 并立即刷新缓存（调用方自行保证已改在深拷贝上）。
    v2.17.0：落盘前先把磁盘旧版快照进 config_history/（配置版本链）。"""
    _snapshot_config_history()
    tmp = Path(str(CONFIG_PATH) + ".tmp")
    tmp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)
    with _cache_lock:
        _cache["config"] = config
        try:
            _cache["mtime"] = Path(CONFIG_PATH).stat().st_mtime
        except OSError:
            _cache["mtime"] = None
