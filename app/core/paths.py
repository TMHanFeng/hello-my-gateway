# -*- coding: utf-8 -*-
"""项目路径常量中心：所有模块的文件系统定位统一从这里取值。

工程重组（v2.14.0）后代码不再平铺在仓库根目录，任何模块里都不允许再写
`Path(__file__).parent / "config.json"` 这类"文件在哪我就在哪"的相对定位——
一律 import 本模块的常量，避免目录调整时相互调用地址失配。

布局约定：代码在 app/，配置 config.json 在根，运行时产物在 data/（库/缓存/pid），
日志在 logs/，备份归档在 backup/，插件一律在 app/plugins/installed/<插件目录>/。

v2.20.0 测试配置隔离：环境变量 MODEL_GATEWAY_HOME 把**运行时产物**（config/data/logs/
backup/docs）整体重定向到另一目录——回归套件用它在 TEST_HOME 里跑，与生产配置/库/
备份彻底隔绝（硬杀/异常/并发都不可能再污染生产）。生产不设该变量时 RUNTIME_HOME =
PROJECT_ROOT，以下常量逐项等价、零影响。STATIC_DIR/PLUGINS_DIR 是代码资产，保持
代码侧锚定，不随 RUNTIME_HOME 重定向。
"""
import os
from pathlib import Path

# app/core/paths.py → parents: [0]=core, [1]=app, [2]=仓库根
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 运行时根（v2.20.0：MODEL_GATEWAY_HOME 可重定向，回归隔离用；生产缺省=仓库根）
RUNTIME_HOME = Path(os.environ.get("MODEL_GATEWAY_HOME") or PROJECT_ROOT)

# 运行时数据（RUNTIME_HOME/data/）：数据库/缓存/pid 等进程产物与代码隔离
DATA_DIR = RUNTIME_HOME / "data"
CONFIG_PATH = RUNTIME_HOME / "config.json"
DB_PATH = DATA_DIR / "gateway.db"
LOG_DIR = RUNTIME_HOME / "logs"
LOG_FILE = LOG_DIR / "gateway.log"
STATIC_DIR = PROJECT_ROOT / "static"             # 代码资产：保持代码侧锚定
DOCS_DIR = RUNTIME_HOME / "docs"
FRONTEND_PATH = STATIC_DIR / "index.html"        # /admin 面板（FRONTEND_ADMIN 的历史别名）
FRONTEND_ADMIN = FRONTEND_PATH
FRONTEND_HFADMIN = STATIC_DIR / "hfadmin.html"   # /hfadmin 面板
REASONING_PROBE_CACHE = DATA_DIR / "reasoning_probe_cache.json"
QUOTA_RESULT_PATH = RUNTIME_HOME / "cheackresult.json"  # 余量监控工位：每次刷新覆盖写入的最新结果（供外部服务读取）
DEV_PID_PATH = DATA_DIR / "dev8651.pid"          # 8651 开发实例 pid（scripts/start|stop_dev_8651.ps1）

# 备份统一归档（RUNTIME_HOME/backup/）：按类型分目录，代码写入备份一律经这里的常量
BACKUP_DIR = RUNTIME_HOME / "backup"
CONFIG_BAK_PATH = BACKUP_DIR / "config" / "config.json.bak"                 # scheduler 9-20 点每小时备份 + 最新版指针
CONFIG_BAK_DIR = BACKUP_DIR / "config"                                      # 工具类带后缀备份（.bak_xxx）
CONFIG_HISTORY_DIR = BACKUP_DIR / "config_history"                          # v2.17.0 配置版本链（save_config 每次落盘前快照，720 份/30 天）
DB_BAK_DIR = BACKUP_DIR / "db"                                              # 数据库快照备份
STATIC_BAK_DIR = BACKUP_DIR / "static"                                      # 前端历史版本备份
SNAPSHOTS_DIR = BACKUP_DIR / "snapshots"                                    # 整库改造前快照

# 插件中心：app/plugins/installed/ 下每个子目录 = 一个插件（manifest.json + plugin.py）
PLUGINS_DIR = Path(__file__).resolve().parents[1] / "plugins" / "installed"


def ensure_runtime_dirs() -> None:
    """确保运行时目录存在（data/、backup/ 及其子目录、logs/）。

    全新克隆的仓库这些目录均不在版本库中（.gitignore 排除），不预建则
    SQLite 建库 / 日志落盘 / 配置备份一律失败。启动时调用一次；数据库
    首连等入口也会防御性调用，保证任何入口先到都不会踩空目录。"""
    for d in (DATA_DIR, LOG_DIR, BACKUP_DIR, CONFIG_BAK_DIR, DB_BAK_DIR):
        d.mkdir(parents=True, exist_ok=True)
