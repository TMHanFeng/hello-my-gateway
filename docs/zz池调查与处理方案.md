# zz 开头测试池调查与处理方案

> 调查日期：2026-10-08　|　状态：**已实施（v2.20.0）**——第 1 步隔离/第 0 步提交/第 2 步残留清理随 v2.20.0 落地；验证清单见该版本提交记录
> 已确认的两项决定：① 根治方案 = 测试配置隔离（MODEL_GATEWAY_HOME）；② 提交策略 = 工作区存量 v2.18/2.19 改动先单独提交，隔离改动另起版本。

---

## 一、结论速览

- **zz 池不是废数据，也不是谁手工建的**——它们是 `tests/test_billing_regression.py`（计费回归套件）的自动化测试夹具，每次跑回归自动注入、跑完自动删除。
- 每轮回归注入 **35 个 zz 池 + 38 个 `zzbt/*` 假模型 + 5 个 zz 供应商**，全部指向测试自己临时起停的本机 mock 上游 `127.0.0.1:8125`。
- **当前 config.json 中 zz 存量为 0**（2026-10-08 16:50 最后一轮已自清）。在面板上看到它们的时刻 = 回归测试正在运行的窗口期。
- 但"测试与生产共享同一份 config.json / gateway.db"的设计存在**真实污染通道**，v2.11.19 已出过一次 `zzdef` 池残留进生产配置的事故，因此确认根治。

---

## 二、来源与作用

### 注入机制

测试脚本（`tests/test_billing_regression.py`，单文件独立脚本，非 pytest）在 `main()` 里**直接 json.dump 改写共享的 `config.json`**（`app/core/paths.py:18` 的 `CONFIG_PATH` 是全局单例——8650 生产实例、8651 回归实例、测试脚本三方共用同一份文件），然后以 `MODEL_GATEWAY_PORT=8651` 启动隔离实例跑用例。

| 类别 | 数量 | 写入位置 | 清理方式 |
|---|---|---|---|
| zz 供应商 | 5 | main() 522-533 行 | deep_clean 387 行按 id 名单删 |
| zzbt/* 模型 | 36 静态 + 2 动态 | TEST_MODELS 常量 285-374 行，534 行 extend | 388-389 行按 `zzbt/` 前缀通配删 |
| zz 池 | 35 | main() 535-580 行 | 390-396 行按名单 pop |
| zz Key | 11（zzkey~zzkey10、zzkeyadm） | 经 POST /admin/keys 创建，入共享 gateway.db | 451 行按名 DELETE |
| zz 桩账号 | 6（zzacct/zzuser） | 仅 data/t25_stub_users.json（MG_ACCOUNTDB_STUB 桩），不进配置/库 | 无（无害残留） |

5 个 zz 供应商全部指向本机 mock：

| id | 协议 | base_url |
|---|---|---|
| zzmock | openai | `http://127.0.0.1:8125/v1` |
| zzark（zz-普通供应商） | openai | `http://127.0.0.1:8125/v1` |
| zzmockr（zz-responses） | openai_responses | `http://127.0.0.1:8125` |
| zzqf（zz-千帆搜索） | qianfan_search | `http://127.0.0.1:8125` |
| zzqf2（zz-千帆网页搜索） | qianfan_web_search | `http://127.0.0.1:8125` |

api_key 全是占位符 `"x"`。**模型"不存在"是正常的**——它们只由测试运行期间的 mock 上游（8125 端口）应答，平时调用必然失败。

### 池 → 回归场景对照

| 池组 | 场景 |
|---|---|
| zzreq / zzonce / zzsmart / zznso / zzgift / zzrpm / zzvalve / zzvnl / zzhr / zzhrctl / zzcost / zzsump / zzlocal | 单场景计费回归：按次计费、一次性令牌、智能估算、无 stream_options、礼品金返还、RPM 限速、安全阀、无上限对照、headroom 勾选/对照、缓存计费、搜索总结、本地令牌 |
| zzqfp / zzqfp2 / zzqfws2 | 千帆搜索/网页搜索协议 mock |
| zzbad | 上游 400 确定性缺陷（不切换不冷却） |
| zzswitch / zzsw / zzsw2 / zzswsubl / zzswsubn / zzswnest / zzswnestn / zzaffsw | Switch 切换（含子池穿透、嵌套池、同侧 RPM 耗尽） |
| zzpaid / zzpaid2 / zzpaid3 | 付费令牌时段（all_day / idle_only） |
| zzresp / zztool / zzrespp | Responses API（普通/工具调用/openai_responses 上游协议） |
| zzgen | 思考映射文档生成（v2.18.0） |
| zzaff / zzaffemb | 缓存亲和路由（load_balance / 模态预筛） |
| zzall | 上述模型全集汇总池 |

---

## 三、现状核实（2026-10-08）

| 位置 | 现状 |
|---|---|
| `config.json` | **0 处 zz** ✓（16:50 最后一次保存后彻底无 zz） |
| 生产 `data/gateway.db` | 残留统计行：decision_log 128 条、model_daily_stats 16 条、token_usage 6 条、call_metrics 4 条含 zz；api_keys 表 0 条 zz |
| `backup/config_history/`（252 份） | **241 份含 zz**（最后一次 16:50:35，35 池 + 38 模型 + 5 供应商） |
| `data/t25_stub_users.json` | 桩文件永久残留（无害） |
| 首次出现 | decision_log 最早 zz 记录 2026-09-14；套件机制自 v2.10.6（2026-09-07）引入 |
| 当天运行窗口 | 12:07、14:35、15:39、16:44、16:48 各注入一轮，16:50 清完——面板上"看到很多 zz 池"即这些窗口 |

---

## 四、污染通道分析（为什么需要根治）

清理机制 = `deep_clean()` 按硬编码名单事后剔除（跑前预清 + finally 清 + 顶层兜底三道防线），**没有整体备份-还原**。薄弱点：

1. **生产实例内存回吸（最危险，已有事故前科）**：测试运行期间 8650 生产实例经 mtime 缓存（`app/core/config.py:30-50`）把含 zz 的配置吸进内存；此后生产上**任何一次 save_config**（管理端任何改动、重启时的兜底池迁移/修复 `app/gateway/pool.py:351/376`、single_override 持久化）都会把 zz **固化回磁盘**——deep_clean 对此完全无防护。`deep_clean` 391 行注释记载的 `zzdef` 池"残留至生产配置"事故（v2.11.19）正是这条链。
2. **deep_clean 被 `except: pass` 静默包裹**（2495-2497 行）：清理中途抛异常（config 解析失败、DB 锁）→ 静默跳过、无日志。
3. **进程硬杀**（kill -9 / 断电 / IDE 强停）：finally 不执行 → 残留到下一次成功跑完套件的预清理。
4. **名单缺口**：动态创建的 `zzmock/paid-new`（1711 行）、`zzmock/auto-emb`（2440 行）不在 deep_clean 名单，用例中断在创建与 DELETE 之间即泄漏。
5. **备份快照污染**：save_config 版本链（`backup/config_history/`，720 份/30 天）与 scheduler 整点备份（`backup/config/`，9-20 点）都可能存档含 zz 的配置——误恢复会整体带回 zz。
6. **共享库统计残留**：decision_log / token_usage / model_daily_stats / call_metrics 的 zz 行写进生产同款库，靠按名 DELETE，失败即残留，且会污染面板统计。
7. **硬编码还原**：`search_summary.max_fetch_urls` 固定还原为 8（407-408 行）而非记录进入时原值，若生产该值 ≠8 会被永久改掉。

---

## 五、处理方案（已确认，待执行）

### 第 0 步：存量版本先提交

跑全量回归确认工作区现有 v2.18/2.19 改动是绿的（278 断言），然后按工作区现状**单独提交为独立版本**（提交信息依据 README 版本历史最新条目撰写，版本号以 README 实际内容为准）。之后隔离改动叠在干净工作区上，另起版本。

### 第 1 步：测试配置隔离（核心改动）

**`app/core/paths.py`（网关侧；生产不设环境变量时逐常量等价，零影响）：**
- 新增 `RUNTIME_HOME`：环境变量 `MODEL_GATEWAY_HOME` 存在时取其值，否则 = `PROJECT_ROOT`
- `CONFIG_PATH` / `DATA_DIR` / `DB_PATH` / `LOG_DIR` / `LOG_FILE` / `BACKUP_DIR` 及子目录（config、config_history、db、static、snapshots）/ `REASONING_PROBE_CACHE` / `DEV_PID_PATH` / `DOCS_DIR` 全部改从 `RUNTIME_HOME` 派生
- `STATIC_DIR` / `PLUGINS_DIR` 保持代码侧派生（`__file__` 锚定）——静态资源与插件是代码资产，测试实例照常加载
- grep 审计 `app/` 确认无绕过 paths 常量直写 config.json / data 的残留路径（含新文件 `app/tools/reasoning_gen.py`）

**`tests/test_billing_regression.py`（套件侧）：**
- 新增 `TEST_HOME = REPO/data/test_home`（data/ 已在 .gitignore，实施时确认）；跑前 `rmtree` 重建，跑完整体删除
- `main()`：复制生产 config.json → `TEST_HOME/config.json`，zz 夹具注入**副本**；桩文件、回归日志（regression_8651.log）、DB 连接全部改 TEST_HOME 路径；子进程 env 加 `MODEL_GATEWAY_HOME`
- 模块级 `cfg / ADMIN / DB / CK0 / STUB_PATH` 初始化（265-275 行）挪进 main()（TEST_HOME 建立后初始化）
- `deep_clean` 重写：**删整个 TEST_HOME 即可**；删除全部按名清理名单与 CK0 / max_fetch_urls 还原逻辑（不再碰共享文件）；保留"生产 config.json 含 zz 则打印醒目警告"的历史残留检测（只告警不自动改生产）
- 回归库改为每轮全新空库（网关首启自动建表）；若有用例依赖跨轮累计口径则改为当轮口径
- 8651 端口预清理（taskkill 占口进程）等既有行为保持不变

**隔离后的效果**：生产配置 / 生产库 / backup/ 从此与 zz 完全隔绝；硬杀、异常、并发运行都不再可能污染生产；面板永远不会再现 zz 池。

### 第 2 步：一次性残留清理（删前先各自备份）

- 生产 `gateway.db`：备份后 DELETE zz 行（decision_log / token_usage / model_daily_stats / call_metrics / gift_state，按 `zzbt/%`、`zzmock/%`、zz key 名口径）
- `backup/config_history/` 删除 241 份含 zz 的脏快照（防误恢复带回 zz）；`backup/config/` 整点备份同口径检查
- 删 `data/t25_stub_users.json`（新位置在 TEST_HOME）
- `scripts/_diag_gift.py` 不受影响（诊断的是真实 HuoSan-Ark 模型账本）

### 第 3 步：文档与版本对齐

- README：版本历史加隔离版本条目、回归测试章节补充隔离说明、断言数核对
- `start_gateway.cmd` 版本号对齐
- `docs/问题待修复.md` 记录污染通道闭环

### 验证清单

1. 回归套件全绿（278 断言）×2
2. **核心验收**：套件运行期间及跑完后，`config.json` 全程 0 处 "zz"（另开进程轮询确认）；生产库无新增 zz 行；`backup/` 无新增 zz 快照
3. 8650 重启切版 + 自启验证，面板池/模型/供应商/插件页核对无 zz 且功能正常
4. git 提交隔离版本（只 add 本次相关文件）

---

## 附：zz 名字全量清单（供核对/清理口径）

- **池（35）**：zzall zzreq zzonce zzsmart zznso zzgift zzrpm zzvalve zzvnl zzqfp zzqfp2 zzqfws2 zzsump zzbad zzlocal zzswitch zzsw zzsw2 zzswsubl zzswsubn zzswnest zzswnestn zzhr zzhrctl zzcost zzpaid zzpaid2 zzpaid3 zzresp zztool zzrespp zzgen zzaff zzaffsw zzaffemb（历史残留：zzdef，现行套件已不创建，deep_clean 391 行仍点名）
- **供应商（5）**：zzmock zzark zzmockr zzqf zzqf2
- **模型（38）**：`zzbt/` 前缀 36 个（echo-token/echo-req/echo-once/echo-5h/echo-smart/echo-nso/echo-hr/echo-gift/echo-rpm/echo-valve/echo-nolimit/echo-qf/echo-qfws/echo-qfws2/echo-sum/bad400-a/bad400-b/echo-local/switch-a/switch-b/sw-local/sw-local2/sw-net/echo-cost/echo-emb/echo-rer/echo-emb2/paid-allday/paid-idle-block/paid-idle-open/echo-tool/echo-resp/gen-target/gen-verify-bad/auto-probe/auto-probe-bad）+ 动态创建 2 个不在清理名单（zzmock/paid-new、zzmock/auto-emb；另有 zzmock/probe-noauto 已被 deep_clean 单独点名）
- **Key（11）**：zzkey zzkey2 zzkey3 zzkey4（T24/T31 同名建两次）zzkey5 zzkey6 zzkey7 zzkey8 zzkey9 zzkey10 zzkeyadm
- **桩账号（6，仅桩文件）**：zzacct1/2/3@example.com、zzuser1/2/3
