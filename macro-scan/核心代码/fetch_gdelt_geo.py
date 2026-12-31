#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fetch_gdelt_geo.py — 天枢 · GDELT 地理事件点 feed

设计文档：design/fetch_gdelt_geo_design.md
schema_version: news-geo-1.0

职责
----
从 GDELT v2 export（最近 1-2 个 15 分钟槽位）中解析 ActionGeo 坐标，
按关注国家与提及量过滤后落盘 news_geo.jsonl。结构见设计文档 §3。

红线（设计文档 §2.3 / §8）
-------------------------
1. 不 import 既有 gdelt 消费模块（其 import 即执行的副作用不可控）。
2. 落盘路径 DATA_DIR/news_geo.jsonl，不接受任何 NAS/SMB 绝对路径。
3. 不引入新依赖（仅 stdlib + 已有的 requests + 同包 gdelt_country_map）。
4. 不硬编码国码字符串（除 gdelt_country_map.py 的字典字面）。
5. 不 `from optim_config import FRED_PROXY`（红线：会 ImportError → DATA_DIR 落非持久卷）。
6. GDELT URL 必须明文 http（https 会 SSL 失败）。

使用
----
    python fetch_gdelt_geo.py --selftest   # 跑自测
    python fetch_gdelt_geo.py --demo       # 真拉数据 demo
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
import time
import zipfile
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

import requests

from gdelt_country_map import WATCH_FIPS, iso_for_fips

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [fetch_gdelt_geo] %(message)s",
)
log = logging.getLogger("fetch_gdelt_geo")


# ── 模块常量（设计文档 §3.1 + §4.2 + §5.1 + §6.2）─────────────────────────

SCHEMA_VERSION: str = "news-geo-1.0"

GDELT_BASE_URL: str = "http://data.gdeltproject.org"
GDELT_PROXY_URL: str = os.environ.get("GDELT_PROXY", "")
PROXIES: Dict[str, str] = {
    "http": GDELT_PROXY_URL,
    "https": GDELT_PROXY_URL,
}

# GDELT v2 Events export 列下标（0-based；权威值见设计文档 §4.2）。
LAT_COL: int = 56
LONG_COL: int = 57
ACTION_GEO_TYPE_COL: int = 51
ACTION_GEO_FULLNAME_COL: int = 52
ACTION_GEO_CC_COL: int = 53

EXPECTED_COLS: int = 61
COORD_DECIMALS: int = 4
MIN_MENTIONS: int = 5
BAD_WIDTH_THRESHOLD: float = 0.05
SUCCESS_RATE_THRESHOLD: float = 0.01

DATA_DIR: str = os.environ.get("DATA_DIR", "/workspace/data")
OUTPUT_PATH: str = os.path.join(DATA_DIR, "news_geo.jsonl")

FIXTURE_PATH: str = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "tests",
    "fixtures",
    "sample_gdelt_row.txt",
)

# ── news_geo.json 导出配置（路线 A；架构文档 arg-map-arch-2026-08-11 §4.2）──
# 开阳事件图层改由本文件直接派生 news_geo.json（§2.7 契约 NewsGeoEvent[]），
# news_geo_feed.py（NER 空转链）已停止调度。全部阈值走环境变量，默认值见 ADR-map-4。
NEWS_GEO_JSON_PATH: str = os.path.join(DATA_DIR, "news_geo.json")
NEWS_GEO_WINDOW_HOURS: int = int(os.environ.get("NEWS_GEO_WINDOW_HOURS", "24"))
NEWS_GEO_MIN_MENTIONS: int = int(os.environ.get("NEWS_GEO_MIN_MENTIONS", "15"))
NEWS_GEO_MAX_EVENTS: int = int(os.environ.get("NEWS_GEO_MAX_EVENTS", "1800"))
NEWS_GEO_AGGREGATE: bool = os.environ.get("NEWS_GEO_AGGREGATE", "0") in ("1", "true", "True")

# CHG-20261002T000220：保留窗口**观测**（只读）——统计各档保留天数下的存活量与 seen_slot 解析失败占比。
# ⚠️ 观测阶段**不改写入行为**：_merge_jsonl 的写入路径与写入内容逐字不变，仅新增 probe 统计。
# 关闭：NEWS_GEO_RETENTION_PROBE=0
NEWS_GEO_RETENTION_PROBE: bool = os.environ.get("NEWS_GEO_RETENTION_PROBE", "1") in ("1", "true", "True")
NEWS_GEO_RETENTION_PROBE_DAYS: List[int] = [
    int(x) for x in os.environ.get("NEWS_GEO_RETENTION_PROBE_DAYS", "30,14,7,3").split(",") if x.strip()
]

# CHG-20261002T004002：`news_geo.jsonl` 保留窗口（**写入侧过滤**，灰度第一步 30 天 → 终点 14 天）。
# ⚠️ 与派生窗口 NEWS_GEO_WINDOW_HOURS(=24h) **解耦**：保留窗口必须 ≥ 派生窗口的 2 倍，
#    否则 `news_geo.json` 会因源行被裁而丢事件 —— 模块加载即硬失败，不做静默降级。
# 0 / 极大值 = 禁用（只停止继续裁剪，**不恢复已裁数据**）。
NEWS_GEO_RETENTION_DAYS: int = int(os.environ.get("NEWS_GEO_RETENTION_DAYS", "30"))
if 0 < NEWS_GEO_RETENTION_DAYS * 24 < NEWS_GEO_WINDOW_HOURS * 2:
    raise RuntimeError(
        "NEWS_GEO_RETENTION_DAYS=%d 必须 ≥ NEWS_GEO_WINDOW_HOURS(%dh) 的 2 倍，"
        "否则派生文件 news_geo.json 会丢事件" % (NEWS_GEO_RETENTION_DAYS, NEWS_GEO_WINDOW_HOURS)
    )
NEWS_GEO_SCHEMA_VERSION: str = "1.0"


# ── 业务函数实现（T02）─────────────────────────────────────────────────────


def _fetch_gdelt_export(url: str, proxy_url: str, timeout: int = 30) -> Optional[bytes]:
    """下载 GDELT v2 export 原始 zip 流。

    设计文档：§2.3 复用逻辑 + §7 采集窗口方案。

    强制明文 http（架构点 ③）；proxies 同时挂 http/https（防 redirect 跳 https）。

    Args:
        url: GDELT v2 export zip 完整 URL（如 http://data.gdeltproject.org/...zip）
        proxy_url: 代理 URL（如 http://<代理主机>:7890）
        timeout: 请求超时（秒）

    Returns:
        成功返回 bytes（zip 流）；非 200 / 网络异常 / 解码错误 → None + WARNING 日志
    """
    proxies = {"http": proxy_url, "https": proxy_url}
    try:
        resp = requests.get(url, proxies=proxies, timeout=timeout, stream=False)
    except requests.RequestException as exc:
        log.warning("GDELT 请求异常: url=%s exc=%r", url, exc)
        return None
    if resp.status_code != 200:
        log.warning("GDELT 非 200: url=%s status=%d", url, resp.status_code)
        return None
    try:
        return resp.content
    except Exception as exc:
        log.warning("GDELT 取 content 失败: url=%s exc=%r", url, exc)
        return None


def _parse_export(content: bytes) -> List[Dict[str, str]]:
    """解压 GDELT export zip → 行字典列表（设计文档 §4.2 列映射）。

    用 csv 模块（delimiter='\t'）+ quoting=csv.QUOTE_NONE 解析；
    列索引 → 字段名映射：GLOBALEVENTID=0, SQLDATE=1, Actor1Code=5, Actor2Code=15,
    EventCode=26, EventRootCode=28, Goldstein=30, NumMentions=31, NumSources=32,
    ActionGeo_Type=51, ActionGeo_FullName=52, ActionGeo_CountryCode=53,
    Lat=56, Long=57, SOURCEURL=60。

    Returns:
        每行一个 dict（缺失字段为空串）；行数 < 1 → []
    """
    out: List[Dict[str, str]] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
        if not zf.namelist():
            return out
        csv_name = zf.namelist()[0]
        with zf.open(csv_name) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", errors="replace")
            reader = csv.reader(text, delimiter="\t", quoting=csv.QUOTE_NONE)
            for cols in reader:
                if not cols:
                    continue
                out.append({
                    "GLOBALEVENTID": cols[0] if len(cols) > 0 else "",
                    "SQLDATE": cols[1] if len(cols) > 1 else "",
                    "Actor1Code": cols[5] if len(cols) > 5 else "",
                    "Actor2Code": cols[15] if len(cols) > 15 else "",
                    "EventCode": cols[26] if len(cols) > 26 else "",
                    "EventRootCode": cols[28] if len(cols) > 28 else "",
                    "Goldstein": cols[30] if len(cols) > 30 else "",
                    "NumMentions": cols[31] if len(cols) > 31 else "",
                    "NumSources": cols[32] if len(cols) > 32 else "",
                    "ActionGeo_Type": cols[ACTION_GEO_TYPE_COL] if len(cols) > ACTION_GEO_TYPE_COL else "",
                    "ActionGeo_FullName": cols[ACTION_GEO_FULLNAME_COL] if len(cols) > ACTION_GEO_FULLNAME_COL else "",
                    "ActionGeo_CountryCode": cols[ACTION_GEO_CC_COL] if len(cols) > ACTION_GEO_CC_COL else "",
                    "Lat": cols[LAT_COL] if len(cols) > LAT_COL else "",
                    "Long": cols[LONG_COL] if len(cols) > LONG_COL else "",
                    "SOURCEURL": cols[60] if len(cols) > 60 else "",
                })
    except (zipfile.BadZipFile, KeyError, IndexError) as exc:
        log.warning("GDELT 解析失败: exc=%r", exc)
        return out
    return out


def _validate_columns(rows: List[Mapping[str, str]]) -> Tuple[bool, List[str]]:
    """抽样 5 行检查关键字段非空（设计文档 §4.3 A1–A6 软版）。

    关键字段：Lat / Long / ActionGeo_CountryCode / ActionGeo_FullName / ActionGeo_Type。

    Returns:
        (ok, errors): errors 空列表表示通过；非空列表逐条说明失败原因。
    """
    if not rows:
        return False, ["empty rows"]
    sample = rows[:5]
    required = ("Lat", "Long", "ActionGeo_CountryCode", "ActionGeo_FullName", "ActionGeo_Type")
    errors: List[str] = []
    for i, row in enumerate(sample):
        for key in required:
            v = row.get(key, "")
            if v is None or not str(v).strip():
                errors.append(f"row[{i}].{key} empty")
    return (len(errors) == 0), errors


def _is_finite_coord(value: str) -> bool:
    """判断坐标字符串是否为有限实数（设计文档 §4.3 A3）。

    value 形如 "-31.1234" 或 "116.5678"（GDELT 协议浮点字符串）。
    用 math.isfinite(float(value))；解析异常 → False；空串 → False。
    """
    if not value or not str(value).strip():
        return False
    try:
        v = float(value)
    except (ValueError, TypeError):
        return False
    return math.isfinite(v)


def _filter_row(row: Mapping[str, str], watch_fips: Set[str]) -> bool:
    """单行过滤链（设计文档 §5.1 过滤链 2/3/4/5；任务书严禁 fallback 兜底）。

    三项必须全通过：
      1) 坐标有效（_is_finite_coord 双真 + 范围 lat ∈ [-90, 90] / lng ∈ [-180, 180]）
      2) ActionGeo_CountryCode ∈ watch_fips（**未命中直接 False**，不保留）
      3) NumMentions >= MIN_MENTIONS=5
      4) ActionGeo_Type ∈ {0, 1, 2, 3, 4}（其他枚举视为虚拟地点丢弃）
    """
    # 1. 坐标有效 + 范围
    lat_str = row.get("Lat", "")
    lng_str = row.get("Long", "")
    if not (_is_finite_coord(lat_str) and _is_finite_coord(lng_str)):
        return False
    try:
        lat = float(lat_str)
        lng = float(lng_str)
    except (ValueError, TypeError):
        return False
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return False

    # 2. 国家在 watch list（FIPS 两字码）
    cc = str(row.get("ActionGeo_CountryCode", "")).strip()
    if not cc or cc not in watch_fips:
        return False  # 禁止 fallback 兜底

    # 3. 提及量
    raw_mentions = row.get("NumMentions", "")
    try:
        mentions = int(raw_mentions) if str(raw_mentions).strip() else 0
    except (ValueError, TypeError):
        mentions = 0
    if mentions < MIN_MENTIONS:
        return False

    # 4. ActionGeo_Type 合法枚举
    raw_type = row.get("ActionGeo_Type", "")
    try:
        geo_type = int(raw_type) if str(raw_type).strip() else 0
    except (ValueError, TypeError):
        geo_type = 0
    if geo_type not in (0, 1, 2, 3, 4):
        return False

    return True


def _map_event(row: Mapping[str, str]) -> Dict[str, Any]:
    """单事件映射：tab 字段 → NewsGeoEvent dict（设计文档 §3.2 / 任务书 schema）。

    字段：lat / lng / type / country_iso / full_name / intensity / mentions /
          sources / event_id / sql_date / actor1_code / actor2_code /
          source_url / schema_version / fetched_at
    """
    lat = round(float(row["Lat"]), COORD_DECIMALS)
    lng = round(float(row["Long"]), COORD_DECIMALS)
    raw_type = row.get("ActionGeo_Type", "")
    try:
        geo_type = int(raw_type) if str(raw_type).strip() else 0
    except (ValueError, TypeError):
        geo_type = 0
    fips = str(row.get("ActionGeo_CountryCode", "")).strip()
    iso = iso_for_fips(fips) or fips  # 兜底：未映射保留 FIPS 原值（不丢事件）

    raw_g = row.get("Goldstein", "")
    try:
        goldstein = float(raw_g) if str(raw_g).strip() else 0.0
    except (ValueError, TypeError):
        goldstein = 0.0

    raw_m = row.get("NumMentions", "")
    try:
        mentions = int(raw_m) if str(raw_m).strip() else 0
    except (ValueError, TypeError):
        mentions = 0

    raw_s = row.get("NumSources", "")
    try:
        sources = int(raw_s) if str(raw_s).strip() else 0
    except (ValueError, TypeError):
        sources = 0

    # CAMEO 事件码持久化（Route A 前提：news_geo.json 的 event_type / M-3 冲突筛选）
    raw_ec = row.get("EventCode", "")
    event_code = str(raw_ec).strip() if raw_ec else ""
    raw_rc = row.get("EventRootCode", "")
    root_code = str(raw_rc).strip() if raw_rc else ""

    return {
        "lat": lat,
        "lng": lng,
        "type": geo_type,
        "country_iso": iso,
        "full_name": row.get("ActionGeo_FullName", ""),
        "intensity": goldstein,
        "mentions": mentions,
        "sources": sources,
        "event_id": row.get("GLOBALEVENTID", ""),
        "sql_date": row.get("SQLDATE", ""),
        "actor1_code": row.get("Actor1Code", ""),
        "actor2_code": row.get("Actor2Code", ""),
        "event_code": event_code,
        "root_code": root_code,
        "source_url": row.get("SOURCEURL", ""),
        "schema_version": SCHEMA_VERSION,
        "fetched_at": int(time.time()),
    }


# ── 落盘（T02 最小可用版）───────────────────────────────────────────────────


def _write_news_geo(events: List[Mapping[str, Any]]) -> str:
    """落盘 news_geo.jsonl 到 DATA_DIR（最小可用版）。

    容器内路径：`/workspace/data/news_geo.jsonl`（可由 DATA_DIR 环境变量覆盖）。
    目录不存在则自动创建；jsonl 格式（每行一条 json，UTF-8，ensure_ascii=False）。
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    _tmp_339 = OUTPUT_PATH + ".tmp"
    with open(_tmp_339, "w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
    os.replace(_tmp_339, OUTPUT_PATH)
    return OUTPUT_PATH


# ── T03 state 滚动窗口（增量拉取 + 断点续传）─────────────────────────────────

STATE_SCHEMA_VERSION = "news-geo-state-1.0"
STATE_KEY_LAST_SLOT = "last_success_slot_ts"
STATE_KEY_LAST_RUN_AT = "last_success_run_at"
STATE_KEY_TOTAL_SLOTS = "total_slots_pulled"
STATE_KEY_TOTAL_EVENTS = "total_events_persisted"
STATE_KEY_RUN_COUNT = "run_count"
STATE_KEY_SCHEMA = "schema_version"
STATE_KEY_FAIL_SLOTS = "consecutive_fail_slots"
# CHG-20261018 T1/F5：per-slot 连续失败计数（与累计计数 FAIL_SLOTS 分工）
STATE_KEY_SLOT_FAILS = "slot_fail_counts"
# 单个 slot 连续失败达该次数后强制跳过。没有它，「只推进连续成功前缀」会让
# 某个长期不可用的 slot 把增量永久卡死 —— 那比现状更糟。
MAX_SLOT_FAIL = 3

def compute_advance(slot_results, fail_counts, max_fail):
    """计算增量应推进到哪个 slot —— 最大连续成功前缀 + 连续失败上限。

    CHG-20261018 T1/F4+F5：slot_results 为按时间升序的 (slot_key, ok) 序列，
    slot_key 为字符串。

    设计要点（两条缺一不可）：
      · 只推进到「连续成功段」的末尾 ⇒ 失败的 slot 下次仍会被重试，
        而不是像旧代码那样被永久跳过（旧代码推进到最后一个成功/或当前 slot）。
      · 单个 slot 连续失败达 max_fail 次则强制跳过 ⇒ 否则某个长期不可用的
        slot 会把增量永久卡死，那比旧行为更糟。有此上限后，「空洞」才变成
        「可见的已知缺口」而非「无声的停滞」。

    返回 (advance_to, forced_count, fail_counts, forced_keys)；
    advance_to 为 None 表示本次不推进（首段即失败且未达上限）。
    """
    advance_to = None
    forced_keys = []
    for key, ok in slot_results:
        if ok:
            advance_to = key
            fail_counts.pop(key, None)
            continue
        n = fail_counts.get(key, 0) + 1
        if n >= max_fail:
            fail_counts.pop(key, None)
            advance_to = key
            forced_keys.append((key, n))
            continue
        fail_counts[key] = n
        break
    return advance_to, len(forced_keys), fail_counts, forced_keys



def _utcnow_ts() -> int:
    """Unix 时间戳（秒，UTC）。"""
    return int(datetime.now(timezone.utc).timestamp())


def _slot_from_url(url: str) -> str:
    """从 GDELT export URL 抽出 14 位 slot 时间戳（如 '20260801081500'）。"""
    base = url.rstrip("/").split("/")[-1]
    return base.split(".")[0]


def _load_state(path: str) -> Dict[str, Any]:
    """读取 state 文件（json），不存在则返回空 state dict。

    返回的 dict 总包含 schema_version 字段（缺失时填 STATE_SCHEMA_VERSION）。
    文件损坏时返回空 state + WARNING（fail-loud，不静默）。
    """
    if not os.path.exists(path):
        return {STATE_KEY_SCHEMA: STATE_SCHEMA_VERSION}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("state 文件损坏或读取失败（%s: %s），回退空 state", type(exc).__name__, exc)
        return {STATE_KEY_SCHEMA: STATE_SCHEMA_VERSION}
    if not isinstance(data, dict):
        log.warning("state 顶层不是 dict（%s），回退空 state", type(data).__name__)
        return {STATE_KEY_SCHEMA: STATE_SCHEMA_VERSION}
    data.setdefault(STATE_KEY_SCHEMA, STATE_SCHEMA_VERSION)
    return data


def _save_state(path: str, state: Mapping[str, Any]) -> None:
    """原子写 state 文件（tmp + os.replace）。目录不存在则创建。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dict(state), f, ensure_ascii=False)
    os.replace(tmp, path)


def _compute_new_slots(state: Mapping[str, Any], now_slots: List[str]) -> List[str]:
    """从 now_slots 中过滤掉已成功的（小于等于 state.last_success_slot_ts 的）。

    Args:
        state: 现有 state dict（可为空 dict）。
        now_slots: 候选 slot 时间戳列表（倒序：最新在前）。

    Returns:
        仍需拉取的 slot 列表（保持原顺序）。
    """
    last = state.get(STATE_KEY_LAST_SLOT)
    if not last:
        return list(now_slots)
    return [s for s in now_slots if s > last]


# ── CHG-20261002T000220：保留窗口观测产物（只读）────────────────────────────
#
# 为 news_geo.jsonl 保留窗口（灰度终点 14 天）提供真实分布依据：
#   keep/keep_bytes —— 各档保留天数下的存活行数与估算字节；
#   no_ts           —— seen_slot/fetched_at 均无法解析的行数（过滤阶段的最大误删风险）；
#   oldest_age_days —— 最老行年龄。
# ⚠️ 本阶段只统计、不过滤、不删除。


def _write_retention_probe(probe: Mapping[str, Any], rows_window: int) -> None:
    """观测产物 → data/news_geo_window_probe.json（原子写；异常由调用方兜底）。"""
    out: Dict[str, Any] = dict(probe)
    out["rows_window"] = rows_window
    out["generated_at"] = _utcnow_ts()
    out["generated_at_cst"] = datetime.now(timezone.utc).astimezone(
        timezone(timedelta(hours=8))
    ).strftime("%Y-%m-%d %H:%M:%S")
    out["keep_mb"] = {
        k: round(v / 1048576.0, 1) for k, v in (out.get("keep_bytes") or {}).items()
    }
    path = os.path.join(DATA_DIR, "news_geo_window_probe.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    log.info(
        "[retention-probe] scanned old=%s new=%s | no_ts old=%s new=%s | keep14=%s行/%sMB | oldest=%sd",
        out["scanned"]["old"], out["scanned"]["new"],
        out["no_ts"]["old"], out["no_ts"]["new"],
        out["keep"].get("14"), out["keep_mb"].get("14"), out["oldest_age_days"],
    )


def _merge_jsonl(
    path: str,
    new_events: List[Mapping[str, Any]],
    key: str = "event_id",
    window_start: Optional[int] = None,
    force_write: bool = False,
) -> Dict[str, Any]:
    """流式合并 jsonl：边读边写，不再全量驻留 rows（CHG-20261001T143514）。

    旧实现把整个文件读入 rows（list[dict]）后整体写回，内存随文件规模线性增长
    （实测 499 MB / 104 万行时单次进程 RSS 约 2.4 GB）。本实现逐行读取并直接写入
    tmp，只在 rows_window 中保留**派生 news_geo.json 所需的窗口内**行。

    Args:
        path: jsonl 路径
        new_events: 本轮新增事件
        key: 去重键，默认 event_id
        window_start: 派生窗口起点（UTC unix）；None = 不收窄（rows 返回全量，兼容旧行为）
        force_write: 强制重写盘（默认仅在本轮有新增或文件不存在时写）

    Returns:
        {"before": 已存在行数, "added": 新增行数, "after": 写入 tmp 的总行数,
         "deduped": 被去重的新事件数, "rows": 窗口内行,
         "written": 实际写入 tmp 的行数（保留窗口后）, "dropped": 被保留窗口裁掉的行数}

    ⚠️ CHG-20261002T004002 起：`after` **仍 = before + added**（v3.8.63 承诺的语义，勿回改）；
    启用保留窗口后真实落盘行数看 `written`（`after` 会大于 `written`）。

    ⚠️ 语义（与旧实现有意差异，勿回改）：
        - after = before + added —— **总行数**，不是 rows 的长度；
          state 的 TOTAL_EVENTS 与日志 total_after_dedup 依赖它。
        - rows = 窗口内行，供 _build_news_geo_events 派生 news_geo.json；
          该函数内部本就按同一窗口过滤，故传入窗口内行功能等价（幂等）。
    """
    seen: set = set()
    rows_window: List[Mapping[str, Any]] = []
    before = 0
    added = 0
    deduped = 0
    # CHG-20261002T004002：保留窗口写入侧计数
    written = 0
    dropped = 0

    # CHG-20261002T000220：保留窗口观测（只读）——O(1) 计数器，不额外驻留行
    probe: Optional[Dict[str, Any]] = None
    if NEWS_GEO_RETENTION_PROBE:
        probe = {
            "days": list(NEWS_GEO_RETENTION_PROBE_DAYS),
            "keep": {str(d): 0 for d in NEWS_GEO_RETENTION_PROBE_DAYS},
            "keep_bytes": {str(d): 0 for d in NEWS_GEO_RETENTION_PROBE_DAYS},
            "no_ts": {"old": 0, "new": 0},
            "scanned": {"old": 0, "new": 0},
            "oldest_age_days": None,
            "now": _utcnow_ts(),
        }

    def _probe_tally(ev: Mapping[str, Any], nbytes: int, src: str) -> None:
        """累计一行的窗口归属（O(1)）。ts 解析失败只计 no_ts，不参与存活统计。"""
        if probe is None:
            return
        probe["scanned"][src] += 1
        ts = _seen_slot_ts(ev)
        if ts is None:
            probe["no_ts"][src] += 1
            return
        age = probe["now"] - ts
        if probe["oldest_age_days"] is None or age / 86400.0 > probe["oldest_age_days"]:
            probe["oldest_age_days"] = round(age / 86400.0, 2)
        for d in NEWS_GEO_RETENTION_PROBE_DAYS:
            if age <= d * 86400:
                probe["keep"][str(d)] += 1
                probe["keep_bytes"][str(d)] += nbytes

    def _in_window(ev: Mapping[str, Any]) -> bool:
        if window_start is None:
            return True
        ts = _seen_slot_ts(ev)
        return ts is not None and ts >= window_start

    # CHG-20261002T004002：保留窗口（只作用于**写入侧**，不影响 rows_window 派生）
    retention_start: Optional[int] = None
    if NEWS_GEO_RETENTION_DAYS > 0:
        retention_start = _utcnow_ts() - NEWS_GEO_RETENTION_DAYS * 86400

    def _in_retention(ev: Mapping[str, Any]) -> bool:
        """保留窗口判定。ts 解析失败 → **保守保留**（不删无时间戳数据）。"""
        if retention_start is None:
            return True
        ts = _seen_slot_ts(ev)
        return True if ts is None else ts >= retention_start

    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    need_write = force_write or bool(new_events) or not os.path.exists(path)
    fout = open(tmp, "w", encoding="utf-8") if need_write else None
    try:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    k = d.get(key)
                    if k is None or k in seen:
                        continue
                    seen.add(k)
                    before += 1
                    if probe is not None:
                        _probe_tally(d, len(line) + 1, "old")
                    if _in_retention(d):
                        written += 1
                        if fout is not None:
                            fout.write(json.dumps(d, ensure_ascii=False) + "\n")
                    else:
                        dropped += 1
                    if _in_window(d):
                        rows_window.append(d)
        for ev in new_events:
            k = ev.get(key)
            if k is None:
                continue
            if k in seen:
                deduped += 1
                continue
            seen.add(k)
            added += 1
            if probe is not None:
                _probe_tally(ev, len(json.dumps(ev, ensure_ascii=False)) + 1, "new")
            if _in_retention(ev):
                written += 1
                if fout is not None:
                    fout.write(json.dumps(ev, ensure_ascii=False) + "\n")
            else:
                dropped += 1
            if _in_window(ev):
                rows_window.append(ev)
    finally:
        if fout is not None:
            fout.close()
    if need_write:
        os.replace(tmp, path)
    elif os.path.exists(tmp):
        try:
            os.remove(tmp)
        except OSError:
            pass
    return {"before": before, "added": added, "after": before + added,
            "deduped": deduped, "rows": rows_window, "probe": probe,
            "written": written, "dropped": dropped}

# ── news_geo.json 导出（路线 A：开阳事件图层直接消费 jsonl）────────────────────
#
# 架构文档 arg-map-arch-2026-08-11 §4：news_geo_feed.py 的 NER 空转链已停调度，
# 开阳事件图层改为直接消费 GDELT 事件（自带坐标）。本段在 run_incremental 末尾
# 从合并后的全量行生成 news_geo.json（DATA_CONTRACT §2.7 NewsGeoEvent[]）。

# CAMEO EventRootCode → 开阳四类枚举（设计文档 fetch_gdelt_geo_design.md §5.2）。
# 本 feed 结构上不产 disaster（CAMEO 无灾害根码，§5.3）。
_CAMEO_ROOT_PROTEST: str = "14"                      # Protest
_CAMEO_ROOT_CONFLICT: frozenset = frozenset({        # Exhibit Force/Assault/Fight/Unconventional Mass Violence
    "15", "18", "19", "20",
})

_HTML_ESCAPE_TABLE = str.maketrans({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
})


def _html_escape(value: Any) -> str:
    """HTML 实体转义（XSS 防线一：news_geo.json 输出侧转义）。"""
    if value is None:
        return ""
    return str(value).translate(_HTML_ESCAPE_TABLE)


# 地缘冲突过滤（08-14 B 方案）：conflict 类中"国内治安/执法/犯罪"事件从地缘冲突图层排除。
# GDELT CAMEO 18/19 大量是本国 actor 对本国（美国枪击 actor=USA/COP/CRM、印度警民 actor=COP/IND），
# 非地缘冲突，却因 Goldstein=-10 在地图上显示成 90+ 深红点。判断规则：
#   有他国 actor（国家段 ≠ 事件国）→ 国际冲突（保留）
#   无他国但军事/武装 actor（MIL/UAF/REB…）→ 冲突信号（保留，含军演/平叛）
#   其余（纯本国非军事 actor）→ 国内治安（过滤）
_COUNTRY_CODES = set("""USA CHN IND RUS GBR FRA DEU JPN KOR PRK ITA ESP CAN AUS BRA MEX ARG ZAF SAU
IRN IRQ ISR PSE TUR EGY SYR LBY YEM AFG PAK BGD LKA MMR THA VNM IDN MYS SGP PHL KAZ UKR POL
BLR CZE SVK HUN ROU BGR SRB GRC NLD BEL CHE SWE NOR DNK FIN AUT PRT IRL NZL NGA ETH KEN COD
TWN HKG MAC GTM""".split())
_MILITARY_TYPES = {"MIL", "MILMIL", "UAF", "REB", "MST", "IRREG", "PARA", "SEP"}


def _is_domestic_conflict(actor1: Any, actor2: Any, country_iso: Any) -> bool:
    """conflict 类事件是否国内治安（真→过滤，假→地缘冲突保留）。"""
    country = str(country_iso or "").strip()
    if not country:
        return False
    segs: set = set()
    for a in (actor1, actor2):
        if a:
            segs.update(re.findall(r"[A-Z]{3}", str(a)))
    if segs & (_COUNTRY_CODES - {country}):
        return False  # 他国 actor 参与 → 国际冲突
    if segs & _MILITARY_TYPES:
        return False  # 军事/武装 actor → 冲突信号
    return True


def _map_event_type(root_code: Any, goldstein: Any = None) -> str:
    """CAMEO EventRootCode → 开阳四类枚举。

    缺失 root_code（2026-08-11 前落盘的旧行）→ 启发式兜底消除 'unknown' 标题
    （主理人 08-11 反馈）：Goldstein <= -4 归 'conflict'（GDELT 负分语义 = 冲突/敌对），
    其余归 'political'（中性政治/外交）。标注：启发式非 CAMEO 权威，随窗口滑动
    自然被带 root_code 的新行替换。
    """
    rc = str(root_code or "").strip()
    if not rc:
        try:
            g = float(goldstein) if goldstein is not None else 0.0
        except (TypeError, ValueError):
            g = 0.0
        return "conflict" if g <= -4.0 else "political"
    if rc == _CAMEO_ROOT_PROTEST:
        return "protest"
    if rc in _CAMEO_ROOT_CONFLICT:
        return "conflict"
    return "political"


def _norm_intensity(goldstein: Any, mentions: Any, is_conflict: bool = False) -> int:
    """事件显著度 0-100（设计文档 §5.4）：0.6*烈度 + 0.4*传播广度，整数，下限 1。

    g = min(|Goldstein|, 10) / 10；m = min(log1p(mentions) / log1p(50), 1.0)。
    注意：intensity 是显著度不是风险度，方向由 event_type 表达。
    conflict 类（08-14 校准）：武装冲突 Goldstein 典型 -7~-10，绝对值映射使 92% 事件挤在
    75-100 无区分度 → 改用相对烈度 (|g|-7)/3（7→0 基准、10→1.0 极端），political/protest 保持原映射。
    """
    try:
        g = float(goldstein) if goldstein is not None else 0.0
    except (TypeError, ValueError):
        g = 0.0
    try:
        m = float(mentions) if mentions is not None else 0.0
    except (TypeError, ValueError):
        m = 0.0
    if is_conflict:
        g_norm = min(max((abs(g) - 7.0) / 3.0, 0.0), 1.0)
    else:
        g_norm = min(abs(g), 10.0) / 10.0
    m_norm = min(math.log1p(m) / math.log1p(50.0), 1.0)
    raw = 0.6 * g_norm + 0.4 * m_norm
    return max(1, min(100, round(raw * 100)))


def _seen_slot_ts(ev: Mapping[str, Any]) -> Optional[int]:
    """事件抓取时刻（UTC unix）：优先 seen_slot(YYYYMMDDHHmmss)，回退 fetched_at。"""
    slot = str(ev.get("seen_slot") or "").strip()
    if len(slot) == 14 and slot.isdigit():
        try:
            return int(datetime.strptime(slot, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            pass
    fetched = ev.get("fetched_at")
    if isinstance(fetched, (int, float)):
        return int(fetched)
    return None


def _map_to_news_geo_event(ev: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """jsonl 事件行 → NewsGeoEvent（契约 §2.7）；坐标/地理精度不合规返回 None。

    必填字段：id(gdelt-前缀)/lat/lng(4位小数)/event_type/intensity/country；
    可选字段有值即填：mention_count/location_name(HTML 转义)/event_date；
    source_url 为扩展字段（契约未列，前端忽略；HTML 转义后供出处展示/审计）。
    """
    try:
        lat = float(ev["lat"])
        lng = float(ev["lng"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lng)):
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return None

    geo_type = ev.get("type")
    try:
        gt = int(geo_type) if geo_type not in (None, "") else 0
    except (TypeError, ValueError):
        gt = 0
    if gt in (0, 1):
        return None  # 国家质心 / 无效精度 → 丢弃（过滤链第 2 步）

    _etype = _map_event_type(ev.get("root_code"), ev.get("intensity"))
    if _etype == "conflict" and _is_domestic_conflict(
            ev.get("actor1_code"), ev.get("actor2_code"), ev.get("country_iso")):
        return None  # 国内治安/犯罪（美国枪击、印度警民等）→ 不进地缘冲突图层（08-14 B 方案）
    evt: Dict[str, Any] = {
        "id": "gdelt-" + str(ev.get("event_id", "")),
        "lat": round(lat, COORD_DECIMALS),
        "lng": round(lng, COORD_DECIMALS),
        "event_type": _etype,
        "intensity": _norm_intensity(ev.get("intensity"), ev.get("mentions"),
                                     is_conflict=(_etype == "conflict")),
        "country": str(ev.get("country_iso", "")),
    }
    mentions = ev.get("mentions")
    try:
        m = int(mentions) if mentions not in (None, "") else None
    except (TypeError, ValueError):
        m = None
    if m is not None:
        evt["mention_count"] = m
    loc = _html_escape(ev.get("full_name", ""))
    if loc:
        evt["location_name"] = loc
    url = _html_escape(ev.get("source_url", ""))
    if url:
        evt["source_url"] = url
    sql_date = str(ev.get("sql_date", "")).strip()
    if len(sql_date) == 8 and sql_date.isdigit():
        evt["event_date"] = f"{sql_date[0:4]}-{sql_date[4:6]}-{sql_date[6:8]}"
    return evt


def _aggregate_news_geo(events: List[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """同坐标聚合（聚合键 (round(lat,2), round(lng,2), event_type)，约 1km 桶）。

    intensity=max、mention_count=sum、id/location_name/country/source_url 取
    intensity 最大者为代表（并列取 mention_count 更大者，再并列取 id 较小者，
    保证确定性）；event_date 取组内最新。
    """
    buckets: Dict[Tuple[float, float, str], List[Dict[str, Any]]] = {}
    for e in events:
        key = (round(float(e["lat"]), 2), round(float(e["lng"]), 2), str(e["event_type"]))
        buckets.setdefault(key, []).append(e)

    out: List[Dict[str, Any]] = []
    for (lat, lng, etype), bucket in buckets.items():
        # 代表事件：intensity 降序 → mention_count 降序 → id 升序（确定性）
        best = sorted(
            bucket,
            key=lambda e: (-e["intensity"], -e.get("mention_count", 0), e["id"]),
        )[0]
        merged: Dict[str, Any] = {
            "id": best["id"],
            "lat": lat,
            "lng": lng,
            "event_type": etype,
            "intensity": best["intensity"],
            "country": best["country"],
        }
        total = sum(e.get("mention_count", 0) for e in bucket)
        if total:
            merged["mention_count"] = total
        if best.get("location_name"):
            merged["location_name"] = best["location_name"]
        if best.get("source_url"):
            merged["source_url"] = best["source_url"]
        dates = [e["event_date"] for e in bucket if e.get("event_date")]
        if dates:
            merged["event_date"] = max(dates)
        out.append(merged)
    return out


def _build_news_geo_events(rows: List[Mapping[str, Any]], now: datetime) -> List[Dict[str, Any]]:
    """全量 jsonl 行 → news_geo.json events[]（过滤链 §4.2 + 可选聚合 + 容量护栏）。

    过滤顺序：时间窗 → mentions 阈值 → 坐标/精度映射（_map_to_news_geo_event 内）。
    AGGREGATE=on 时先聚合再护栏；超 MAX_EVENTS 按 intensity 降序截断（不静默）。
    """
    window_start = int(now.timestamp()) - NEWS_GEO_WINDOW_HOURS * 3600
    filtered: List[Dict[str, Any]] = []
    for ev in rows:
        seen_ts = _seen_slot_ts(ev)
        if seen_ts is None or seen_ts < window_start:
            continue  # 时间窗（seen_slot 优先 / fetched_at 兜底）
        mentions = ev.get("mentions")
        try:
            m = int(mentions) if mentions not in (None, "") else 0
        except (TypeError, ValueError):
            m = 0
        if m < NEWS_GEO_MIN_MENTIONS:
            continue
        mapped = _map_to_news_geo_event(ev)
        if mapped is not None:
            filtered.append(mapped)

    if NEWS_GEO_AGGREGATE:
        filtered = _aggregate_news_geo(filtered)

    if len(filtered) > NEWS_GEO_MAX_EVENTS:
        log.warning(
            "[news_geo.json] 过滤后 %d 条超过 MAX_EVENTS=%d，按 intensity 降序截断",
            len(filtered), NEWS_GEO_MAX_EVENTS,
        )
        filtered.sort(
            key=lambda e: (e["intensity"], e.get("mention_count", 0), e["id"]),
            reverse=True,
        )
        filtered = filtered[:NEWS_GEO_MAX_EVENTS]
    return filtered


def _write_news_geo_json(events: List[Mapping[str, Any]]) -> bool:
    """原子写 news_geo.json（同目录 tmp + os.replace）。失败或空 events 保留上次好文件。"""
    if not events:
        log.warning("[news_geo.json] 窗口内无满足条件事件，保留上次好文件（不覆写空壳）")
        return False
    output = {
        "schema_version": NEWS_GEO_SCHEMA_VERSION,
        "updated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "events": [dict(e) for e in events],
    }
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = NEWS_GEO_JSON_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(output, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, NEWS_GEO_JSON_PATH)
        log.info("[news_geo.json] 写出 %s（%d 条）", NEWS_GEO_JSON_PATH, len(events))
        return True
    except Exception as exc:
        log.error("[news_geo.json] 写出失败（保留上次好文件）: %s", exc)
        return False


def _run_export_json() -> None:
    """独立导出入口：读 news_geo.jsonl → 过滤/映射 → 落盘 news_geo.json（首启/验证用）。"""
    events: List[Dict[str, Any]] = []
    if os.path.exists(OUTPUT_PATH):
        with open(OUTPUT_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    now = datetime.now(timezone.utc)
    out = _build_news_geo_events(events, now)
    written = _write_news_geo_json(out)
    print("export_json=" + json.dumps({
        "rows_read": len(events),
        "events": len(out),
        "written": written,
        "path": NEWS_GEO_JSON_PATH,
    }, ensure_ascii=False, default=str))


# ── T04 占位（聚合）─────────────────────────────────────────────────────────


def _aggregate(events: List[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """同坐标聚合（设计文档 §6.1）。T04 实现。

    聚合键：(round(lat, 3), round(lng, 3), country_iso)。
    每组输出一个 cluster dict，字段见设计文档 §6.1。

    边界处理：
      - 空输入 [] → 返回 []
      - lat/lng 为 None 的 event 跳过
      - tone（当前无此字段）/ goldstein（intensity 字段）容忍 None（不计入均值分母）
      - event_types 去重保序（当前无此字段，输出 []）
    """
    if not events:
        return []

    # ── 分桶 ──
    buckets: Dict[Tuple[float, float, str], List[Mapping[str, Any]]] = {}
    for ev in events:
        lat = ev.get("lat")
        lng = ev.get("lng")
        if lat is None or lng is None:
            continue
        try:
            lat = float(lat)
            lng = float(lng)
        except (ValueError, TypeError):
            continue
        key = (round(lat, 3), round(lng, 3), str(ev.get("country_iso", "")))
        buckets.setdefault(key, []).append(ev)

    # ── 聚合 ──
    clusters: List[Dict[str, Any]] = []
    for (lat_key, lng_key, cc), bucket in buckets.items():
        # cluster_id
        raw = f"{lat_key:.3f}|{lng_key:.3f}|{cc}"
        cluster_id = hashlib.sha256(raw.encode()).hexdigest()[:16]

        # 找 mention_count 最大的那条事件（用于 lat/lng/source_url）
        best = max(bucket, key=lambda e: e.get("mentions", 0))

        # mention_count = sum
        mention_sum = sum(e.get("mentions", 0) for e in bucket)

        # intensity = max mention_count（不是 Goldstein！）
        intensity_val = best.get("mentions", 0)

        # goldstein_avg：取 intensity 字段（Goldstein 分数），跳过 None
        goldstein_vals = [e.get("intensity") for e in bucket if e.get("intensity") is not None]
        goldstein_avg = sum(goldstein_vals) / len(goldstein_vals) if goldstein_vals else None

        # tone_avg：当前 _map_event 不输出 tone，恒为 None
        tone_avg = None

        # event_ids：去重保序
        event_ids = list(dict.fromkeys(e.get("event_id", "") for e in bucket if e.get("event_id")))

        # event_types：当前无事件类型字段，输出空列表
        event_types: List[str] = []

        # first_seen / last_seen：优先 seen_slot（YYYYMMDDHHmmss），回退 sql_date 补齐 14 位
        def _pad_slot(s: str) -> str:
            """seen_slot 或 sql_date → 统一 YYYYMMDDHHmmss"""
            if not s:
                return ""
            return s if len(s) == 14 else (s + "000000")  # sql_date → YYYYMMDD000000
        slots = [_pad_slot(e.get("seen_slot") or e.get("sql_date", "")) for e in bucket]
        slots = [s for s in slots if s]
        first_seen = min(slots) if slots else ""
        last_seen = max(slots) if slots else ""

        clusters.append({
            "cluster_id": cluster_id,
            "lat": best.get("lat"),
            "lng": best.get("lng"),
            "country_code": cc,
            "intensity": intensity_val,
            "mention_count": mention_sum,
            "event_count": len(bucket),
            "event_types": event_types,
            "tone_avg": tone_avg,
            "goldstein_avg": goldstein_avg,
            "top_source_url": best.get("source_url", ""),
            "first_seen_slot": first_seen,
            "last_seen_slot": last_seen,
            "event_ids": event_ids,
        })

    return clusters


def run_aggregate() -> Dict[str, Any]:
    """读取 news_geo.jsonl → _aggregate → 落盘 news_geo_clusters.json + 打印统计。

    Returns:
        {"clusters": N, "events_in": N, "path": "..."}
    """
    events: List[Dict[str, Any]] = []
    if os.path.exists(OUTPUT_PATH):
        with open(OUTPUT_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    clusters = _aggregate(events)
    cluster_path = os.path.join(DATA_DIR, "news_geo_clusters.json")
    _tmp_876 = cluster_path + ".tmp"
    with open(_tmp_876, "w", encoding="utf-8") as f:
        json.dump(clusters, f, ensure_ascii=False, indent=2)
    os.replace(_tmp_876, cluster_path)
    result = {
        "clusters": len(clusters),
        "events_in": sum(c["event_count"] for c in clusters),
        "path": cluster_path,
    }
    print("aggregate=" + json.dumps(result, ensure_ascii=False, default=str))
    return result


def run_incremental(num_slots: int = 4) -> Dict[str, Any]:
    """T03 增量拉取入口：仅拉 last_success_slot_ts 之后的新槽 → 合并去重 → 更新 state。

    Args:
        num_slots: 候选槽位数（覆盖最近 num_slots × 15 分钟窗口）。

    Returns:
        dict: status/no_new/ok, slots_pulled, slots_failed, new_events,
              total_after_dedup, deduped, state_last_slot, state_path, jsonl_path,
              urls_attempted, urls_ok, fetched_kb
    """
    state_path = os.path.join(DATA_DIR, "news_geo_state.json")
    from feed_health import Recorder
    health = Recorder("gdelt_geo")
    health.begin()
    jsonl_path = OUTPUT_PATH
    state = _load_state(state_path)
    now = datetime.now(timezone.utc)
    urls = _gdelt_urls_last_slots(now, num_slots=num_slots)
    now_slots = [_slot_from_url(u) for u in urls]
    new_slots = _compute_new_slots(state, now_slots)

    if not new_slots:
        result = {
            "status": "no_new",
            "state_last_slot": state.get(STATE_KEY_LAST_SLOT),
            "state_path": state_path,
            "jsonl_path": jsonl_path,
        }
        log.info("run_incremental: no new slots (state.last=%s)", result["state_last_slot"])
        health.finish(result)
        return result

    log.info("run_incremental: will pull %d new slots (last state=%s)",
             len(new_slots), state.get(STATE_KEY_LAST_SLOT))

    all_events: List[Dict[str, Any]] = []
    slots_ok: List[str] = []
    slots_failed: List[str] = []
    total_bytes = 0
    urls_ok = 0
    slot_results = []  # CHG-20261018 T1/F5：按时间序记录成败，供连续前缀推进使用
    for url, slot_s in zip(urls, now_slots):
        if slot_s not in new_slots:
            continue
        log.info("fetching: %s", url)
        content = _fetch_gdelt_export(url, GDELT_PROXY_URL, timeout=30)
        if content is None:
            slots_failed.append(slot_s)
            slot_results.append((slot_s, False))
            continue
        urls_ok += 1
        total_bytes += len(content)
        rows = _parse_export(content)
        log.info("parsed %d rows from %s", len(rows), url)
        ok, _ = _validate_columns(rows)
        if not ok:
            log.warning("validate_columns 失败，跳过该槽 %s", slot_s)
            slots_failed.append(slot_s)
            slot_results.append((slot_s, False))
            continue
        for r in rows:
            if _filter_row(r, WATCH_FIPS):
                ev = _map_event(r)
                if ev is not None:
                    ev["seen_slot"] = slot_s  # YYYYMMDDHHmmss ISO-like
                    all_events.append(ev)
        slots_ok.append(slot_s)
        slot_results.append((slot_s, True))

    # CHG-20261001T143514：流式合并，只把派生所需窗口内的行留在内存
    window_start = int(now.timestamp()) - NEWS_GEO_WINDOW_HOURS * 3600
    merge = _merge_jsonl(jsonl_path, all_events, window_start=window_start)

    # CHG-20261002T000220：保留窗口观测落盘（只读；失败不阻断增量主流程）
    if merge.get("probe"):
        try:
            _write_retention_probe(merge["probe"], len(merge.get("rows", [])))
        except Exception as exc:
            log.warning("[retention-probe] 落盘失败（不阻断主流程）: %s", exc)

    # CHG-20261018 T1/F5：推进到「最大连续成功前缀」的最后一个 slot。
    # 原为 slots_ok[-1]（最后一个成功的），导致中间失败的 slot 被永久跳过且无从察觉。
    # 连续失败达 MAX_SLOT_FAIL 次则强制跳过，避免增量停滞；否则保留在下次重试范围内。
    slot_fail_counts = dict(state.get(STATE_KEY_SLOT_FAILS) or {})
    advance_to, forced, slot_fail_counts, forced_keys = compute_advance(
        slot_results, slot_fail_counts, MAX_SLOT_FAIL)
    for key, n in forced_keys:
        log.error(
            "[gdelt_geo] slot %s 连续失败 %d 次（达上限），强制跳过 —— 该时段为已知数据缺口",
            key, n)
    state[STATE_KEY_LAST_SLOT] = advance_to or state.get(STATE_KEY_LAST_SLOT)
    state[STATE_KEY_SLOT_FAILS] = slot_fail_counts
    state[STATE_KEY_LAST_RUN_AT] = _utcnow_ts()
    state[STATE_KEY_TOTAL_SLOTS] = state.get(STATE_KEY_TOTAL_SLOTS, 0) + len(slots_ok)
    # CHG-20261002T004002：启用保留窗口后真实存量 = written（after 仍 = before+added）
    state[STATE_KEY_TOTAL_EVENTS] = merge.get("written", merge["after"])

    if NEWS_GEO_RETENTION_DAYS > 0:
        log.info(
            "[retention] 保留窗口 %d 天：写入 %s 行（裁剪 %s 行）",
            NEWS_GEO_RETENTION_DAYS, merge.get("written"), merge.get("dropped"),
        )
    state[STATE_KEY_RUN_COUNT] = state.get(STATE_KEY_RUN_COUNT, 0) + 1
    state[STATE_KEY_FAIL_SLOTS] = 0 if slots_ok else state.get(STATE_KEY_FAIL_SLOTS, 0) + len(slots_failed)
    state[STATE_KEY_SCHEMA] = STATE_SCHEMA_VERSION
    _save_state(state_path, state)

    # Route A：从合并后的窗口内行生成 news_geo.json（架构文档 arg-map-arch-2026-08-11 §4）。
    # CHG-20261001T143514：改为流式合并后 rows 仅含窗口内行（默认 24h）；
    # _build_news_geo_events 内部仍按同一窗口过滤（幂等）；异常不阻断增量主流程。
    try:
        export_events = _build_news_geo_events(merge.get("rows", []), now)
        export_written = _write_news_geo_json(export_events)
    except Exception as exc:
        log.error("[news_geo.json] 生成异常（不阻断增量主流程）: %s", exc)
        export_events, export_written = [], False

    # CHG-20261018 T1/F5：部分失败也须可见（原只有 ok / all_failed 两态）
    _run_status = ("all_failed" if not slots_ok
                   else ("partial" if (forced or slots_failed) else "ok"))
    result = {
        "status": _run_status,
        "slots_pulled": slots_ok,
        "slots_failed": slots_failed,
        "new_events": len(all_events),
        "total_after_dedup": merge["after"],
        "deduped": merge["deduped"],
        "before_count": merge["before"],
        "added_count": merge["added"],
        "state_last_slot": state[STATE_KEY_LAST_SLOT],
        "state_path": state_path,
        "jsonl_path": jsonl_path,
        "urls_attempted": len(new_slots),
        "urls_ok": urls_ok,
        "fetched_kb": total_bytes // 1024,
        "news_geo_json_path": NEWS_GEO_JSON_PATH,
        "news_geo_json_events": len(export_events),
        "news_geo_json_written": export_written,
    }
    print("incremental=" + json.dumps(result, ensure_ascii=False, default=str))
    health.finish(result)
    if export_written:
        try:
            with open(NEWS_GEO_JSON_PATH, encoding="utf-8") as stream:
                health.publish(NEWS_GEO_JSON_PATH, json.load(stream))
        except (OSError, ValueError):
            health.publish_failed()
    return result


# ── run_demo（真拉数据 demo）────────────────────────────────────────────────


def _gdelt_urls_last_slots(now: datetime, num_slots: int = 2) -> List[str]:
    """生成最近 num_slots 个 15 分钟槽位的 GDELT v2 export URL（设计文档 §7）。"""
    minute = (now.minute // 15) * 15
    base = now.replace(minute=minute, second=0, microsecond=0)
    urls: List[str] = []
    for offset_min in range(15, 15 * (num_slots + 1), 15):
        ts = (base - timedelta(minutes=offset_min)).strftime("%Y%m%d%H%M%S")
        urls.append(f"{GDELT_BASE_URL}/gdeltv2/{ts}.export.CSV.zip")
    return urls


def run_demo() -> Dict[str, Any]:
    """T02 demo：拉最近 2 个槽位 → 全链路 → 落盘 + 打印统计。

    Returns:
        dict with keys: fetched_kb, rows_parsed, rows_filtered, rows_mapped,
        rows_written, sample, path, urls_attempted, urls_ok
    """
    now = datetime.now(timezone.utc)
    urls = _gdelt_urls_last_slots(now, num_slots=2)
    log.info("run_demo: will fetch %d slots, first=%s", len(urls), urls[0])

    all_rows: List[Dict[str, str]] = []
    total_bytes = 0
    urls_ok = 0
    for url in urls:
        log.info("fetching: %s", url)
        content = _fetch_gdelt_export(url, GDELT_PROXY_URL, timeout=30)
        if content is None:
            continue
        urls_ok += 1
        total_bytes += len(content)
        rows = _parse_export(content)
        log.info("parsed %d rows from %s", len(rows), url)
        all_rows.extend(rows)

    ok, errs = _validate_columns(all_rows)
    if not ok and all_rows:
        log.warning("validate_columns: %d errors in first sample (continuing)", len(errs))
    elif not all_rows:
        log.warning("validate_columns: empty rows (no upstream data)")

    filtered = [r for r in all_rows if _filter_row(r, WATCH_FIPS)]
    mapped = []
    demo_slot = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    for r in filtered:
        ev = _map_event(r)
        if ev is not None:
            ev["seen_slot"] = demo_slot
            mapped.append(ev)
    path = _write_news_geo(mapped)

    sample = mapped[0] if mapped else None
    result = {
        "fetched_kb": total_bytes // 1024,
        "rows_parsed": len(all_rows),
        "rows_filtered": len(filtered),
        "rows_mapped": len(mapped),
        "rows_written": len(mapped),
        "urls_attempted": len(urls),
        "urls_ok": urls_ok,
        "sample": sample,
        "path": path,
        "validate_ok": ok,
        "validate_errors": len(errs),
    }
    print("demo=" + json.dumps(result, ensure_ascii=False, default=str))
    return result


# ── run_selftest（含 fixture 行解析断言）────────────────────────────────────


def _load_fixture_row() -> Optional[Dict[str, str]]:
    """读取 sample_gdelt_row.txt 首行 tab 分隔 61 列 → dict。"""
    if not os.path.isfile(FIXTURE_PATH):
        return None
    with open(FIXTURE_PATH, encoding="utf-8") as f:
        line = f.read().strip()
    if not line or line.startswith("#"):
        return None
    cols = next(csv.reader([line], delimiter="\t", quoting=csv.QUOTE_NONE))
    if len(cols) != EXPECTED_COLS:
        return None
    return {
        "GLOBALEVENTID": cols[0],
        "SQLDATE": cols[1],
        "Actor1Code": cols[5],
        "Actor2Code": cols[15],
        "EventCode": cols[26],
        "EventRootCode": cols[28] if len(cols) > 28 else "",
        "Goldstein": cols[30],
        "NumMentions": cols[31],
        "NumSources": cols[32],
        "ActionGeo_Type": cols[ACTION_GEO_TYPE_COL],
        "ActionGeo_FullName": cols[ACTION_GEO_FULLNAME_COL],
        "ActionGeo_CountryCode": cols[ACTION_GEO_CC_COL],
        "Lat": cols[LAT_COL],
        "Long": cols[LONG_COL],
        "SOURCEURL": cols[60],
    }


def run_selftest() -> int:
    """T02 selftest：模块常量 + 签名 + fixture 行解析断言（5/5 解析 + 坐标 + 过滤）。

    新增（vs T01）：fixture 行必须 _validate_columns 5/5 + _is_finite_coord True +
    _filter_row True（确保 fixture 是合法可解析样本）。
    """
    # 1. 模块常量
    assert SCHEMA_VERSION == "news-geo-1.0"
    assert GDELT_BASE_URL.startswith("http")
    assert EXPECTED_COLS == 61
    assert COORD_DECIMALS == 4
    assert MIN_MENTIONS == 5
    assert 0.0 < BAD_WIDTH_THRESHOLD < 1.0
    assert 0.0 < SUCCESS_RATE_THRESHOLD < 1.0
    assert 0 <= LAT_COL < EXPECTED_COLS
    assert 0 <= LONG_COL < EXPECTED_COLS
    assert 0 <= ACTION_GEO_TYPE_COL < EXPECTED_COLS
    assert 0 <= ACTION_GEO_FULLNAME_COL < EXPECTED_COLS
    assert 0 <= ACTION_GEO_CC_COL < EXPECTED_COLS

    # 2. 签名齐全
    required_signatures = [
        "_fetch_gdelt_export",
        "_parse_export",
        "_validate_columns",
        "_is_finite_coord",
        "_filter_row",
        "_map_event",
        "_aggregate",
        "run_aggregate",
        "_write_news_geo",
        "_load_state",
        "_save_state",
        "_compute_new_slots",
        "_merge_jsonl",
        "_utcnow_ts",
        "_slot_from_url",
        "_map_event_type",
        "_norm_intensity",
        "_html_escape",
        "_seen_slot_ts",
        "_map_to_news_geo_event",
        "_aggregate_news_geo",
        "_build_news_geo_events",
        "_write_news_geo_json",
        "main",
        "run_selftest",
        "run_demo",
        "run_incremental",
    ]
    for name in required_signatures:
        assert hasattr(sys.modules[__name__], name), f"缺少符号: {name}"

    # 3. T04 _aggregate 单元测试（AC-1 ~ AC-5）
    # AC-1: _aggregate([]) 返回 []
    assert _aggregate([]) == []

    # AC-2: 同坐标 3 条 events 聚合为 1 cluster
    events = [
        {"lat": 33.3167, "lng": 75.7667, "country_iso": "IND", "mentions": 5, "event_id": "e1", "source_url": "http://a", "intensity": -7.0, "sql_date": "20260801", "type": 3},
        {"lat": 33.3167, "lng": 75.7667, "country_iso": "IND", "mentions": 3, "event_id": "e2", "source_url": "http://b", "intensity": -3.0, "sql_date": "20260801", "type": 3},
        {"lat": 33.3167, "lng": 75.7667, "country_iso": "IND", "mentions": 2, "event_id": "e3", "source_url": "http://c", "intensity": -5.0, "sql_date": "20260801", "type": 4},
    ]
    clusters = _aggregate(events)
    assert len(clusters) == 1
    c = clusters[0]
    assert c["event_count"] == 3
    assert c["mention_count"] == 10  # 5+3+2
    assert c["intensity"] == 5.0     # max mention_count
    assert c["goldstein_avg"] == (-7.0 - 3.0 - 5.0) / 3  # mean of intensity field
    assert len(c["event_ids"]) == 3

    # AC-3: cluster_id 确定性（同输入两次调用相同）
    clusters2 = _aggregate(events)
    assert clusters[0]["cluster_id"] == clusters2[0]["cluster_id"]

    # AC-4: goldstein_avg 跳过 None / tone_avg 为 None
    events_none = [
        {"lat": 33.316, "lng": 75.766, "country_iso": "IND", "mentions": 5, "event_id": "e1", "source_url": "http://a", "intensity": -7.0, "sql_date": "20260801", "type": 3},
        {"lat": 33.316, "lng": 75.766, "country_iso": "IND", "mentions": 3, "event_id": "e2", "source_url": "http://b", "intensity": None, "sql_date": "20260801", "type": 3},
        {"lat": 33.316, "lng": 75.766, "country_iso": "IND", "mentions": 2, "event_id": "e3", "source_url": "http://c", "intensity": -5.0, "sql_date": "20260801", "type": 3},
    ]
    c2 = _aggregate(events_none)[0]
    assert c2["goldstein_avg"] == (-7.0 - 5.0) / 2  # None 跳过
    assert c2["tone_avg"] is None  # 无 tone 字段

    # AC-5: lat/lng None 的 event 被跳过
    events_bad = [
        {"lat": None, "lng": 75.766, "country_iso": "IND", "mentions": 5, "event_id": "e1", "source_url": "http://a", "intensity": -7.0, "sql_date": "20260801", "type": 3},
        {"lat": 33.316, "lng": 75.766, "country_iso": "IND", "mentions": 3, "event_id": "e2", "source_url": "http://b", "intensity": -3.0, "sql_date": "20260801", "type": 3},
    ]
    c3 = _aggregate(events_bad)
    assert len(c3) == 1  # 只有 e2
    assert c3[0]["event_count"] == 1

    # 4. fixture 行解析断言（任务书 C.3）
    fixture_row = _load_fixture_row()
    assert fixture_row is not None, f"fixture 行不存在或列数 != {EXPECTED_COLS}: {FIXTURE_PATH}"
    ok, errs = _validate_columns([fixture_row])
    assert ok, f"fixture 行 _validate_columns 失败: {errs}"
    assert _is_finite_coord(fixture_row["Lat"]), f"fixture 行 Lat 不可解析: {fixture_row['Lat']!r}"
    assert _is_finite_coord(fixture_row["Long"]), f"fixture 行 Long 不可解析: {fixture_row['Long']!r}"
    if WATCH_FIPS:
        assert _filter_row(fixture_row, WATCH_FIPS), (
            f"fixture 行 _filter_row 失败: cc={fixture_row.get('ActionGeo_CountryCode')!r} "
            f"mentions={fixture_row.get('NumMentions')!r} type={fixture_row.get('ActionGeo_Type')!r} "
            f"(WATCH_FIPS size={len(WATCH_FIPS)})"
        )
        # 5. _map_event 单元：fixture 行 → 输出 dict 类型断言（需要 WATCH_FIPS 非空才能过 filter）
        mapped = _map_event(fixture_row)
        assert isinstance(mapped["lat"], float)
        assert isinstance(mapped["lng"], float)
        assert isinstance(mapped["type"], int)
        assert mapped["schema_version"] == SCHEMA_VERSION
    else:
        print("  [SKIP] fixture filter/map 断言（WATCH_FIPS 为空，alert_config 不可导入）")

    # 6. Route A 映射/强度/转义单元测试（架构文档 arg-map-arch-2026-08-11 §4）
    # 6.1 CAMEO root → 四类枚举
    assert _map_event_type("14") == "protest"
    assert _map_event_type("19") == "conflict"
    assert _map_event_type("15") == "conflict"
    assert _map_event_type("18") == "conflict"
    assert _map_event_type("20") == "conflict"
    assert _map_event_type("01") == "political"
    assert _map_event_type("16") == "political"
    assert _map_event_type("") == "unknown"
    assert _map_event_type(None) == "unknown"
    # 6.2 intensity 公式（§5.4）：烈度满 + 传播满 → 100；双零 → 下限 1
    assert _norm_intensity(-10, 50) == 100
    assert _norm_intensity(10, 50) == 100
    assert _norm_intensity(0, 0) == 1
    assert _norm_intensity(-5, 0) == 30   # 0.6*0.5 + 0 = 0.3 → 30
    assert 1 <= _norm_intensity("bad", "bad") <= 100
    # 6.3 HTML 转义（XSS 防线一）
    assert _html_escape('<a href="x">&') == "&lt;a href=&quot;x&quot;&gt;&amp;"
    assert _html_escape("") == ""
    # 6.4 _map_to_news_geo_event：必填字段 + 可选字段 + 精度过滤
    e_ok = _map_to_news_geo_event({
        "lat": 31.4167, "lng": 73.0833, "type": 4, "country_iso": "PAK",
        "full_name": "Faisalabad, Punjab, Pakistan", "intensity": -10.0, "mentions": 6,
        "event_id": "1317639648", "sql_date": "20260810",
        "root_code": "19", "source_url": "https://example.com/a?x=<&",
    })
    assert e_ok is not None
    assert e_ok["id"] == "gdelt-1317639648"
    assert e_ok["event_type"] == "conflict"
    assert e_ok["country"] == "PAK"
    assert e_ok["event_date"] == "2026-08-10"
    assert "&lt;" in e_ok["location_name"] or "<" not in e_ok["location_name"]
    assert "&amp;" in e_ok["source_url"]  # 转义生效
    assert _map_to_news_geo_event({"lat": 0.0, "lng": 0.0, "type": 1, "country_iso": "USA", "full_name": "X"}) is None  # type=1 国家质心丢弃
    assert _map_to_news_geo_event({"lat": 91.0, "lng": 0.0, "type": 4}) is None  # 越界丢弃

    print("=== fetch_gdelt_geo.py selftest: PASS ===")
    print(f"  [FIXTURE] {FIXTURE_PATH}")
    print(f"  [WATCH_FIPS size] {len(WATCH_FIPS)}")
    if WATCH_FIPS:
        print(f"  [mapped sample lat/lng] {mapped['lat']}/{mapped['lng']}")
    return 0


# ── CLI ────────────────────────────────────────────────────────────────────


def main(argv: Optional[List[str]] = None) -> int:
    """CLI 入口（--selftest / --demo）。"""
    ap = argparse.ArgumentParser(description="天枢 · GDELT 地理事件点 feed")
    ap.add_argument("--selftest", action="store_true", help="跑 selftest")
    ap.add_argument("--demo", action="store_true", help="真拉数据 demo（覆盖式）")
    ap.add_argument("--incremental", action="store_true", help="增量拉取（state 滚动窗口）")
    ap.add_argument("--aggregate", action="store_true", help="从 news_geo.jsonl 聚合并落盘 news_geo_clusters.json")
    ap.add_argument("--export-json", action="store_true",
                    help="从 news_geo.jsonl 生成 news_geo.json（只读 jsonl，不触发抓取；验证/首启用）")
    args = ap.parse_args(argv)
    if args.selftest:
        return run_selftest()
    if args.demo:
        run_demo()
        return 0
    if args.incremental:
        run_incremental()
        return 0
    if args.aggregate:
        run_aggregate()
        return 0
    if args.export_json:
        _run_export_json()
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))


__all__ = [
    "SCHEMA_VERSION",
    "GDELT_BASE_URL",
    "GDELT_PROXY_URL",
    "PROXIES",
    "LAT_COL",
    "LONG_COL",
    "ACTION_GEO_TYPE_COL",
    "ACTION_GEO_FULLNAME_COL",
    "ACTION_GEO_CC_COL",
    "EXPECTED_COLS",
    "COORD_DECIMALS",
    "MIN_MENTIONS",
    "BAD_WIDTH_THRESHOLD",
    "SUCCESS_RATE_THRESHOLD",
    "DATA_DIR",
    "OUTPUT_PATH",
    "FIXTURE_PATH",
    "NEWS_GEO_JSON_PATH",
    "NEWS_GEO_WINDOW_HOURS",
    "NEWS_GEO_MIN_MENTIONS",
    "NEWS_GEO_MAX_EVENTS",
    "NEWS_GEO_AGGREGATE",
    "_fetch_gdelt_export",
    "_parse_export",
    "_validate_columns",
    "_is_finite_coord",
    "_filter_row",
    "_map_event",
    "_aggregate",
    "run_aggregate",
    "_write_news_geo",
    "_map_event_type",
    "_norm_intensity",
    "_html_escape",
    "_seen_slot_ts",
    "_map_to_news_geo_event",
    "_aggregate_news_geo",
    "_build_news_geo_events",
    "_write_news_geo_json",
    "run_selftest",
    "run_demo",
    "run_incremental",
]
