# 世界推演系统 INDEX

> 2026-12-31正规发布适配：本源码候选3.8.99、生产仍3.8.98。可信代理配置参数化/门禁逐新增提交保护与实际远端基线，默认扫描1不关闭；原54项/门禁工件需新独审，前端1.11.55不改。本树不部署，旧候选与阻断现场保留，详见根STATUS及PUSH-DISCIPLINE。

> 2026-12-30 R3.1候选3.8.98：成功发布原子清2个缓存原因，保留取数/质量证据；原R3独审PASS与30文件保留，新代码需TRAE复核。前端1.11.55字节不变，完整回归结果见审计publish-reasons-r31/REPORT.md；生产未变。

> 2026-12-30 R3候选3.8.97：启用activated_at必填；pending_events与代理转换原子写、重启去重/有界恢复；旧缓存真实接受后preserved；news2–4h仍unknown。仅新隔离树/离线验证，生产未变，结果见docs/proxy-health-candidate.md和审计minor-r3。

> 当前R2隔离修订3.8.96：绑定已发布产物的provider_time_present/source_as_of_kind，False/未证时source_as_of为空，旧缓存证据独立于新失败轮。旧3.8.95候选与审稿保留，实际生产未发布。

> 2026-12-28隔离候选补充：源码候选VERSION=3.8.95，未部署。新增feed_health仅本地dry-run；定时任务表的✅表示代码登记，不是生产运行/数据健康。原历史快照保留，实际测试见docs/proxy-health-candidate.md。

> 生成时间：2026-10-10 | 版本：v3.8.69 | **只读索引，修改请更新 CHANGELOG**

---

## 活跃容器

| 容器 | 镜像 | 端口 | 验证命令 | 备注 |
|:---|:---|:---|:---|:---|
| macro-scan-macro-scan-1 | macro-scan:v8 | 8899 (Web UI) / 8900 (Control API) | `docker ps --filter name=macro-scan --format '{{.Image}} {{.Status}}'` | 主容器，代码热挂载（真源 `macro-scan/核心代码/` → `/app`）；:8900 = control_server.py（A3a HTTP REST） |
| macro-sim | macro-sim:latest | 无端口 | `docker ps --filter name=macro-sim --format '{{.Image}} {{.Status}}'` | 天璇（COPY 型：改码须 tag→cp→commit→`compose up -d --force-recreate`）；daemon 常驻等 sim_trigger.json |
| macro-scan-tianji-1 | macro-tianji:latest | 无端口 | `docker ps --filter name=tianji --format '{{.Image}} {{.Status}}'` | 天玑独立容器（v3.8.13 起）：tianji_db/tianji_verifier/weight_matrix 已迁出；触发 = T2 共享触发文件 |
| macro-scan-tianji-cron-1 | macro-tianji:latest | 无端口（healthy） | `docker ps --filter name=tianji-cron --format '{{.Status}}'` | 天玑 cron 侧（同镜像，`command: tianji_verify_cron.py`）；改码须 `compose build` 且与主容器同步 |
| macro-scan-kaiyang-1 | nginx:alpine | 8080 | `docker ps --filter name=kaiyang --format '{{.Status}}'` | 开阳只读面板；构建产物由 `kaiyang/deploy.sh` 同步 |
| worldsim-pg | pgvector/pgvector:pg16 | 5432（内网） | `docker exec worldsim-pg psql -U worldsim_admin -d worldsim -c "SELECT 1"` | DB-first：forecast/news/public/rag/tianji 五 schema |

---

## 定时任务（scheduler.py）

> 来源：`scheduler.py` JOBS 列表（**共 62 条**〔as-of 2026-10-10 · 复核: 容器内 `python3 -c "import scheduler; print(len(scheduler.JOBS))"`〕，weak_signal×4）。所有时间 = 北京时间 (Asia/Shanghai)。
> 档位说明：**I15/I30 = 事件档**（每 15/30 分钟触发，非每日定点）；其余为定点时间（HH:MM）。v3.8.13 起新增 11 job，`tianji_trigger`/`fao`/`china_meso`/`verify`/`kb_update`/`climate`/`verify_auto`/`slow_vars`/`news_prune` 为每月 1 日。

| 任务 | 时间 | 频率 | 命令 | 状态 |
|:---|:---|:---|:---|:---|
| disaster | I15 | 每日 | `fetch_disaster_signals.py` | ✅ |
| fred_fetch | 05:30 | 每日 | `fetch_fred_history.py` | ✅ |
| mof_jgb | 05:38 | 每日 | `fetch_mof_jgb.py` | ✅ |
| gscpi | 05:32 | 每日 | `fetch_gscpi.py` | ✅ |
| compute_fci | 05:35 | 每日 | `compute_fci.py` | ✅ |
| fred_freshness | 05:40 | 每日 | `fred_freshness.py` | ✅ |
| compute_probit | 05:40 | 每日 | `compute_probit.py` | ✅ |
| tianji_trigger | 09:42 | 每日 | `write_tianji_trigger.py` | ✅ |
| tianji_summary | I30 | 每日 | `tianji_summary_export.py` | ✅ |
| tianxuan_grv | I30 | 每日 | `tianxuan_grv_export.py` | ✅ |
| gpr_fetch | 05:40 | 每日 | `fetch_gpr.py` | ✅ |
| china_fetch | 05:45 | 每日 | `fetch_china_data.py` | ✅ |
| world_macro | 05:50 | 每日 | `fetch_world_macro.py` | ✅ |
| fx_fetch | 05:55 | 每日 | `fetch_fx.py` | ✅ |
| crypto | I10 | 每日 | `fetch_crypto.py` | ✅ |
| weak_signal | 00:00 | 每日 | `scan_weak_signals.py` | ✅ |
| weak_signal | 06:00 | 每日 | `scan_weak_signals.py` | ✅ |
| weak_signal | 12:00 | 每日 | `scan_weak_signals.py` | ✅ |
| weak_signal | 18:00 | 每日 | `scan_weak_signals.py` | ✅ |
| sanctions | 06:05 | 每日 | `fetch_sanctions.py` | ✅ |
| earthquake | I5 | 每日 | `fetch_earthquake.py` | ✅ |
| safecast_nuke | I60 | 每日 | `fetch_safecast_nuke.py` | ✅ |
| gdelt_geo | I15 | 每日 | `fetch_gdelt_geo.py` | ✅ |
| energy | I60 | 每日 | `fetch_energy.py` | ✅ |
| crypto_extra | I5 | 每日 | `fetch_crypto_extra.py` | ✅ |
| news | I30 | 每日 | `fetch_news.py` | ✅ |
| hdx | 06:20 | 每日 | `fetch_hdx.py` | ✅ |
| bdi | 06:25 | 每日 | `fetch_bdi.py` | ✅ |
| fao | 09:25 | 每月1日 | `fetch_fao.py` | ✅ |
| commodity_yahoo | I15 | 每日 | `fetch_commodity_yahoo.py` | ✅ |
| airtraffic_opensky | I30 | 每日 | `fetch_airtraffic_opensky.py` | ✅ |
| airroutes | 09:50 | 每日 | `fetch_airroutes.py` | ✅ |
| spacelaunch | 07:05 | 每日 | `fetch_spacelaunch.py` | ✅ |
| health_geo | I60 | 每日 | `fetch_health_geo.py` | ✅ |
| news_titles | I120 | 每日 | `fetch_news_titles.py` | ✅ |
| energy_eia | 06:30 | 每日 | `fetch_energy_eia.py` | ✅ |
| china_meso | 09:30 | 每月1日 | `fetch_china_meso.py` | ✅ |
| grv_update | 06:10 | 每日 | `geo_risk_vector.py` | ✅ |
| morning | 07:30 | 工作日 | `run_macro_analysis.py` | ✅ |
| us_daily | 20:00 | 工作日 | `run_macro_analysis.py` | ✅ |
| china_daily | 20:15 | 工作日 | `run_macro_analysis.py` | ✅ |
| reports_index | 07:35 | 工作日 | `generate_reports_index.py` | ✅ |
| reports_index | 20:35 | 每日 | `generate_reports_index.py` | ✅ |
| kb_update | 09:05 | 每月1日 | `update_kb_numbers.py` | ✅ |
| firms | 09:08 | 每日 | `fetch_firms.py` | ✅ |
| climate | 09:10 | 每日 | `fetch_climate_signals.py` | ✅ |
| kiwisdr | 06:02 | 每日 | `fetch_kiwisdr.py` | ✅ |
| daily_narrative | 07:00 | 每日 | `daily_narrative.py` | ✅ |
| news_export | I15 | 每日 | `news_exporter.py` | ✅ |
| narrative_proc | 07:10 | 每日 | `narrative_processor.py` | ✅ |
| defense_rss | I60 | 每日 | `fetch_defense_rss.py` | ✅ |
| situation_detect | 06:30 | 每日 | `situation_detector.py` | ✅ |
| weekly_synthesis | 20:00 | 周五 | `weekly_synthesis.py` | ✅ |
| health_push | 21:00 | 每日 | `(内联 -c 脚本)` | ✅ |
| llm_usage_check | 21:10 | 每日 | `llm_usage_check.py` | ✅ |
| slow_vars | 09:35 | 每月1日 | `slow_variables.py` | ✅ |
| spacetrack | 06:15 | 每日 | `fetch_spacetrack.py` | ✅ |
| market_quotes | I15 | 每日 | `market_quotes.py` | ✅ |
| news_ttl_cleanup | 03:00 | 每日 | `news_ttl_cleanup.py` | ✅ |
| reports_ttl_cleanup | 03:10 | 每日 | `reports_ttl_cleanup.py` | ✅ |
| news_prune | 09:20 | 每月1日 | `(内联 -c 脚本)` | ✅ |
| silent_probe | I120 | 每日 | `silent_failure_probe.py` | ✅ |
| feed_health | I5 | 每日 | `feed_health.py` | ✅ |

---

## 数据管道

| 管道 | 输入 | 输出 | 验证命令 | 备注 |
|:---|:---|:---|:---|:---|
| FRED | api.stlouisfed.org (48序列 CSV + manifest.json) | `data/fred_history/*.csv` | `docker exec macro-scan-macro-scan-1 ls /workspace/data/fred_history/ \| wc -l` | 走 mihomo 代理；`fred_freshness.py` 0540 新鲜度闸 |
| GPR | matteoiacoviello.com (7系列) | `data/fred_history/gpr_*.csv` | `docker exec macro-scan-macro-scan-1 ls /workspace/data/fred_history/ \| grep gpr \| wc -l` | timeout=300s |
| AkShare（中国） | akshare API | `data/china_history.jsonl` | `docker exec macro-scan-macro-scan-1 wc -l /workspace/data/china_history.jsonl` | 8 指标（含 LPR） |
| GDELT 弱信号 | api.gdeltproject.org | `data/gdelt_scores.json` + `weak_signal_log.json` | `docker exec macro-scan-macro-scan-1 python3 -c "import json; d=json.load(open('/workspace/data/gdelt_scores.json')); print(list(d.keys()))"` | 每 6h 更新 |
| GRV 地缘向量 | GDELT + GPR 聚合 + japan_monetary + sanctions_risk + seismic_risk + energy_grid_risk + social_stress + cultural_friction + 4 GDELT 国别推导 | `data/grv_latest.json` | `docker exec macro-scan-macro-scan-1 python3 -c "import json; d=json.load(open('/workspace/data/grv_latest.json')); print({k:round(v,1) for k,v in d.items() if isinstance(v,(int,float))})"` | 16 风险维度 + 1 汇总（global_composite），每日 06:10 原子写入 |
| 地震风险 | USGS Earthquake API（直连免key） | `data/earthquake_risk.json` | `docker exec macro-scan-macro-scan-1 python3 -c "import json; d=json.load(open('/workspace/data/earthquake_risk.json')); print(d)"` | seismic_risk → GRV 非阻断读取 |
| 能源风险 | UK Carbon Intensity API（直连免key） | `data/energy_risk.json` | `docker exec macro-scan-macro-scan-1 python3 -c "import json; d=json.load(open('/workspace/data/energy_risk.json')); print(d)"` | grid_carbon_risk → GRV 非阻断读取 |
| 加密交叉验证 | Binance / Kraken API（直连免key） | `data/crypto_extra_*.json` | `docker exec macro-scan-macro-scan-1 ls /workspace/data/ \| grep crypto_extra` | 波动率交叉验证，落盘 |
| 新闻情绪 | MarketAux / Currents / Sugra（需key降级） | `data/news_*.json` | `docker exec macro-scan-macro-scan-1 ls /workspace/data/ \| grep news_` | 市场情绪，落盘 |
| 人道风险 | HDX CKAN API（直连限流） | `data/hdx_*.json` | `docker exec macro-scan-macro-scan-1 ls /workspace/data/ \| grep hdx` | humanitarian_risk，落盘 |
| pgvector 向量库 | `知识库/` (594 .md〔运行区实测 as-of 2026-10-10〕) | worldsim-pg.rag.embeddings (4156块) | `docker exec worldsim-pg psql -U worldsim_app -d worldsim -c "SELECT COUNT(*) FROM rag.embeddings WHERE collection_name='macro_kb'"` | BAAI/bge-m3 嵌入（E0-B 退役 chroma） |
| 新闻库 | RSSHub + GDELT/多源（Crucix 已于 2026-08-12 退场）| `data/news.db` + `latest_news.json` | `docker exec macro-scan-macro-scan-1 python3 -c "import sqlite3; c=sqlite3.connect('/workspace/data/news.db'); print(c.execute('SELECT COUNT(*) FROM articles').fetchone()[0])"` | 双源 |
| ntfy 推送 | `run_macro_analysis.py` | ntfy.sh/$NTFY_TOPIC | `curl -s ntfy.sh/$NTFY_TOPIC/json?poll=1` | 强制直连 |

---

## LLM 调用链（v3.8.66 P1 / v3.8.69 P2 重构后）

> **模型名只写配置** —— `data/llm_config.json`（开阳控制台可改）是唯一真源；代码中不再有参与取值的模型字面量。
> 取值链（四层兜底，回落全程留痕）：**主配置 → `.bak` 快照 → git 模板 → env（过渡）→ 报错（单次调用失败，不崩溃）**。
> 天枢走 `核心代码/llm_usage.py`；天璇 `macro-sim/core/llm_cfg.py` 与天玑 `macro-ji/llm_cfg.py` 是**同一文件的两个副本**（巡检 G5 守字节一致）。
> ⚠️ 想知道某时点**实际**跑的哪个模型，直接查账本 `public.llm_token_usage` 的 `model` 列，不要 grep 代码（静态默认值 ≠ 运行时生效值）。

| 使用点 | 平台 | 当前模型〔as-of 2026-10-10〕 |
|:---|:---|:---|
| translate_titles | siliconflow | tencent/Hunyuan-MT-7B |
| general_llm | mimo_plan | mimo-v2.6-pro |
| rag_embedding | siliconflow | BAAI/bge-m3（Ollama 已于 v3.5.25 移除）|
| call_local | siliconflow | deepseek-ai/DeepSeek-V4.1-Flash |
| verify_llm（天玑）| siliconflow | deepseek-ai/DeepSeek-V4.1-Flash |
| chronicle / readable（天璇）| siliconflow | deepseek-ai/DeepSeek-V4.1-Flash |
| sim_mc（天璇）| siliconflow | THUDM/GLM-Z1-9B-0414 |
| sim_narrative（天璇）| siliconflow | deepseek-ai/DeepSeek-V4.1-Flash |

验证：`curl -H "Authorization: Bearer $CONTROL_TOKEN" http://<主机>:8900/api/v1/control/llm-usage`（9 个使用点 + `config_source`）。

**每日巡检**（cron 08:10，`scripts/check_llm_config.py`，九项）：真源 vs 模板 / 模板 vs git（字节级）/ 旧模型名残留 / 密钥安全面 / pre-commit hook / **G1 全仓代码模型字面量对拍（190 个 .py）** / **G2 配置来源 != truth 报警** / **G4 模型可用性哨兵（比对平台 `/models`）** / **G5 跨容器 `llm_cfg.py` 副本字节一致**。

---

## 关键文件路径

| 文件 | 路径 | 用途 |
|:---|:---|:---|
| VERSION | `VERSION` | 语义化版本号 |
| CHANGELOG | `CHANGELOG.md`（v3.8.25 起）／`TuiYan_CHANGELOG.md`（v3.8.24 及更早） | 变更日志（Keep a Changelog） |
| 人类说明文档 | `世界推演系统_人类说明文档.md` | 使用维护手册 |
| 系统 Prompt | `system_prompt.md` | LLM 分析框架 |
| scheduler | `核心代码/scheduler.py` | Python 定时调度 |
| 主入口 | `核心代码/run_macro_analysis.py` | 宏观分析主流水线 |
| LLM 引擎 | `核心代码/hybrid_llm.py` | LLM 调用 + 降级链 |
| 假设引擎 | `核心代码/hypothesis_engine.py` | 假设推演（H0-H12，详见 `docs/假设推演功能设计方案.md`） |
| docker-compose | `docker-compose.yml` | 容器编排 |
| entrypoint | `entrypoint.sh` | 容器启动脚本（改后需重建镜像） |
| observability | `核心代码/observability.py` | 可观测性模块：心跳 + 任务计数（T1-2，v3.6.5） |
| **tianji_db** | `核心代码/tianji_db.py` | **天玑**数据库schema+CRUD（predictions/reasoning_trace/narrative_chunks/weight_update_log）⚠️ **v3.8.13 已迁出 macro-ji 独立容器**（macro-scan-tianji-1），天枢不再运行 |
| **narrative_processor** | `核心代码/narrative_processor.py` | **叙事预处理**：11维叙事桶、staleness衰减、路径B密度监测 (v3.7.0) |
| **slow_variables** | `核心代码/slow_variables.py` | **慢变量**计算：IRP/UCRI/GCI三个慢变量（月频）(v3.7.0) |
| **tianji_verifier** | `核心代码/tianji_verifier.py` | **天玑月度验证**：Brier/BSS/锐度评分+反哺降权建议 ⚠️ **v3.8.13 已迁出 macro-ji 独立容器**（macro-scan-tianji-1），天枢不再运行 |
| **weight_matrix** | `核心代码/weight_matrix.py` | **玉衡权重矩阵**：读写+审批+双层clip约束+月度健康检查 ⚠️ **v3.8.13 已迁出 macro-ji 独立容器**（macro-scan-tianji-1），天枢不再运行 |
| **fetch_defense_rss** | `核心代码/fetch_defense_rss.py` | **防务RSS**：Al Jazeera/Defense One/War on the Rocks (v3.7.0) |
| **fetch_sipri_backdrop** | `核心代码/fetch_sipri_backdrop.py` | **SIPRI军事背景卡片**：年度静态数据，天璇推演时注入 (v3.7.0) |
| **control_server** | `核心代码/control_server.py` | **A3a 控制面板**：HTTP REST :8900（契约/白名单/健康探测），v3.8.13 上线 |
| **compute_fci** | `核心代码/compute_fci.py` | **L1 FCI 双轨**：依赖 fred_fetch 刷新 fred_history，05:35 执行 |
| **fred_freshness** | `核心代码/fred_freshness.py` | **FRED 新鲜度闸**：stale 告警 + FCI data_vintage 探针，05:40 执行（v3.8.13） |
| **write_tianji_trigger** | `核心代码/write_tianji_trigger.py` | **天玑 T2 触发文件**：scheduler 0942（每月1日）写 trigger → macro-ji watchdog 轮询（v3.8.13） |
| **news_geo_feed** | `核心代码/news_geo_feed.py` | **P3-A 新闻坐标**：spaCy NER + gdelt_geo_cache，07:15 执行 |
| **market_quotes** | `核心代码/market_quotes.py` | **市场行情快照整合**：commodity+crypto，I15 事件档 |
| **fetch_spacetrack** | `核心代码/fetch_spacetrack.py` | **Space-Track 卫星统计**：日频 06:15 |
| **fetch_firms** | `核心代码/fetch_firms.py` | **NASA FIRMS 火点**：日频 09:08，crucix 退场前置 |
| **llm_usage** | `核心代码/llm_usage.py` | **模型配置单点入口**（P1）：四层兜底 + 快照轮转 + 模板再生校验 + 写入预检 + 9 使用点 |
| **check_llm_config** | `scripts/check_llm_config.py` | **配置漂移巡检九项**（每日 08:10 cron；`scripts/` 容器内不可见，须 NAS 侧跑）|
| **llm_cfg（天璇/天玑）** | `macro-sim/core/llm_cfg.py` ／ `macro-ji/llm_cfg.py` | **跨容器同一模块的两个副本**（P2），必须字节一致（G5 守）|

---

## 关键约束（维护铁律）

1. 修改前：读 `CHANGELOG.md`（了解最新变更）
2. 修改后：追加 `CHANGELOG.md` → bump `VERSION`（PATCH） → 更新对应文档。改 `核心代码/*.py` 会被 **pre-commit 第 3 关**（`check_doc_sync.py`）拦：缺 CHANGELOG/VERSION 拒绝提交（增删 .py 还须 `docs/FILE_MANIFEST.md`）
3. 每次里程碑：打 zip 存 `备份/`
4. ntfy 推送**强制直连**，不走代理（OUTBOUND_PROXY 仅给 FRED）
5. `entrypoint.sh` 变更需重建镜像，文件必须无 BOM
6. docker-compose.yml 改 env 后需 `up -d --force-recreate`（`restart` 不重新注入）
7. 代码热挂载：改 `S:\macro-scan\核心代码\*.py` → 容器内 `/app/` 即时生效
8. `/workspace/` 本身不挂载，只有子目录挂载

---

## 快速诊断

```bash
# 容器状态
docker ps --filter name=macro-scan

# scheduler 最新日志
docker exec macro-scan-macro-scan-1 tail -20 /var/log/macro-scan/scheduler.log

# 心跳存活检查（v3.6.5）
docker exec macro-scan-macro-scan-1 cat /workspace/data/.scheduler_heartbeat

# 可观测性统计（v3.6.5）
docker exec macro-scan-macro-scan-1 cat /workspace/data/observability_$(date +%Y-%m-%d).json

# 最新 GRV
docker exec macro-scan-macro-scan-1 cat /workspace/data/grv_latest.json

# 最近推送
curl -s "https://ntfy.sh/$NTFY_TOPIC/json?poll=1&since=1h"

# 所有状态一键 (Web UI)
curl -s http://192.168.31.108:8899/api/data | python3 -m json.tool | head -30
```

---

## ntfy 指令速查

向 `$NTFY_CMD_TOPIC` 发消息，格式 `1900 <指令>`：

| 指令 | 效果 |
|:-----|:-----|
| `1900 analysis` | 触发宏观分析报告生成（异步执行，立即返回不阻塞轮询循环） |
| `1900 status` | 推送容器运行时间、最新报告文件名、news.db 文章数、定时任务计划等系统状态摘要 |
| `1900 last` | 以文件附件形式重新推送最新分析报告，args[0] 可指定 china/us/both 过滤 |
| `1900 news` | 触发新闻弱信号扫描（异步执行，立即返回不阻塞轮询循环） |
| `1900 verify` | 触发预测校验（异步执行，立即返回不阻塞轮询循环） |
| `1900 hypothesis` | 触发假设推演 |
| `1900 ask` | 自由提问 |
| `1900 situations` | 列出当前追踪的所有事件状态 |
| `1900 confirm_situation` | 确认追踪自动检测的新情况，去掉 needs_review 标记 |
| `1900 dismiss_situation` | 忽略并归档自动检测的情况（话题再次升温会自动恢复） |
| `1900 narrative` | 立即生成并推送今日世界摘要（不等待07:00定时任务） |
| `1900 weekly` | 立即生成并推送本周综合报告 |
| `1900 help` | 推送所有可用指令列表（含语法示例）到 ntfy |
| `1900 synthesize` | 手动触发指定 synthesis 规则（跳过冷却检查） |
| `1900 silence` | 静默指定 synthesis 规则 N 天（写入虚拟冷却记录） |

---

## 路线图（时间门控）

| 解锁时间 | 任务 |
|:---------|:-----|
| ~~**2026-07-10**（C线上线30天后）~~ ✅ **已执行**（2026-07-10）| C线切Live：`STAGING_MODE=0` 已写入 docker-compose.yml；R07 `enabled: true`（religious_conflict 近14天 58/63条有效）|
| 2026-09-10（GDELT运行3个月）| 校准 religious_conflict/regime_change 的 scale 参数 |
| 2026-11-19（N1上线180天）| N2 反向查询（宏观快照→历史新闻分布） |
| 2027-05-23（N1上线1年）| N3 信号月度校验 |
| 真实地缘事件发生后 | M2-4 校准闭环激活（见 `docs/假设推演功能设计方案.md` §校准闭环命令） |

---

## 宏观体制（regime）判断規則

> 来源：`核心代码/regime_detector.py`。改此文件后必须同步本节。

| 指标 | risk-on | risk-off/stress |
|:-----|:--------|:----------------|
| VIX | <15 → +1 | >25 → -1；>35 → stress直触 |
| T10Y2Y | >0 → +1 | <-50bp → -1 |
| BAA10Y | <1.8% → +1 | >3.5% → -1；>4.5% → stress |
| DFF | <2% → +1 | 月环比>25bp → -1 |

**三档体制**（`regime_detector.py` 返回全小写）：

| 体制 | 触发条件 | 关键系数 |
|:-----|:---------|:---------|
| `normal` | 无压力信号 | rate_gdp_impact=-0.30，credit_multiplier=1.2 |
| `stress` | 连续2季度触发 Z-score 压力阈值 | rate_gdp_impact=-0.80，credit_multiplier=2.5 |
| `crisis` | NBER 衰退期 + VIX/BAA Z-score>1.5 | rate_gdp_impact=-1.50，credit_multiplier=4.0 |

> 压力信号计数（满分8）：VIX_z / BAA_z / T10_z / unrate_3m / PPI>7% / CPI>3.5% / WTI>90 / GSCPI>1.5

 
