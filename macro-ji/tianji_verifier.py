"""
tianji_verifier.py — 天玑 V1 月度验证运行器

每月1日由 scheduler.py 调用。
功能：
  1. 取所有 due_at <= 今天 且 status=pending 的预测
  2. 量化预测：自动拉 FRED/GRV 历史数据，计算 Brier Score
  3. 地缘预测：推送 ntfy 请求人工确认
  4. 计算 Brier Skill Score（BSS）和锐度
  5. 触发反哺检查：同类信源+同类目标样本≥30 且 Brier 显著差于其余样本
     → 生成待审批下调建议（2026-10-17 修正方向与显著性门槛）

用法：
  python tianji_verifier.py          # 月度验证
  python tianji_verifier.py --report # 打印当前准确率报告
  python tianji_verifier.py --status # 打印待验证数量
"""

import os
import sys
import json
import math
import hashlib
import argparse
from datetime import datetime, timezone, date, timedelta
from typing import Optional
from prediction_contract import (CONTRACT_VERSION, BUSINESS_TZ, number, outcome as contract_outcome,
                                 brier as contract_brier, utc_timestamp, validate_prediction)

try:
    from optim_config import DATA_DIR, WORKSPACE, FRED_API_KEY
except ImportError:
    WORKSPACE    = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    DATA_DIR     = os.path.join(WORKSPACE, "data")
    FRED_API_KEY = os.environ.get("FRED_API_KEY", "")

from tianji_db import (
    get_connection, get_pending_predictions,
    update_prediction_verified, log_weight_update,
)

NTFY_URL = os.environ.get("NTFY_URL", "")
GRV_HISTORY_PATH = os.path.join(DATA_DIR, "grv_history.jsonl")

# ── 反哺调权参数（集中在此，便于后续调参）─────────────────────────────────
# 2026-10-17 修正三处统计缺陷：
#   ① 方向反了：原判据选中「更准」的组（Brier 低）却降权，reason 却写「差于」；
#   ② 样本量不足：n=8 时正确识别好坏的仅 65.8%（蒙特卡洛 4000 次），约 1/3 判反；
#   ③ 取样随意：briers[:8] 依赖 verified_at 排序，同组数据换个顺序结论相反。
# 现行口径：全量样本 + 显著性检验（z>=1.96）+ 按差距分档调幅。
# 调参：MIN_GROUP_SAMPLE 不建议低于 30；档位乘数须 >=0.80
#       （weight_matrix.MAX_CHANGE_RATE=0.25 会再兜底一次）。
MIN_TRIGGER_N = 30          # 全局最少已核实样本（原 8）
MIN_GROUP_SAMPLE = 30       # 单组最少样本（原复用 MIN_TRIGGER_N 且只取前 8 条）
SIGNIFICANCE_Z = 1.96       # 95% 双侧：仅显著差于其余样本才降权
WEIGHT_DOWN_TIERS = ((1.50, 0.80), (1.20, 0.90), (1.05, 0.98))  # (Brier 比值下限, 乘数)


# ── L2 新闻自动判定（并入 verify_geo_auto.py 孤儿逻辑，2026-08-22）──────────────
# 原 verify_geo_auto.py 位于 macro-scan/核心代码/（天枢树），从未进天玑镜像/被调度，
# L2 geo 预测（awaiting_human）因此永无自动验证。本块并入后由现役 watchdog 驱动。
L2_CONFIRM_CONFIDENCE = 0.6
L2_GRACE_DAYS = 30      # due_at 后缓冲天数（数据滞后容差）

# action_key → 关键词组列表：每组内 AND、组间 OR；标题命中任一组 → 发生确认（1）。
# 设计：L2 只做"发生确认"（新闻命中是强证据）；未命中 → None 保留人工。
L2_KEYWORDS: dict = {
    "A12:ABANDON_YCC":    [["日本央行", "YCC"], ["BOJ", "YCC"], ["yield curve control", "japan"]],
    "A12:EASE_YCC":       [["日本央行", "YCC"], ["BOJ", "YCC"]],
    "A12:EMERGENCY_EASE": [["日本央行", "宽松"], ["BOJ", "ease"]],
    "A8:CUT_RRR":         [["央行", "降准"], ["人民银行", "降准"], ["reserve requirement", "cut", "china"]],
    "A8:CUT_LPR":         [["LPR", "下调"], ["LPR", "降"], ["loan prime rate", "cut"]],
    "A8:FISCAL_STIMULUS_CN": [["财政刺激"], ["fiscal stimulus", "china"]],
    "A8:CNY_INTERVENTION":   [["人民币", "干预"], ["yuan", "intervention"]],
    "A4:CUT_OUTPUT":      [["OPEC", "减产"], ["OPEC", "cut"]],
    "A4:CUT_SUPPLY":      [["OPEC", "减产"], ["OPEC", "cut"]],
    "A4:INCREASE_OUTPUT": [["OPEC", "增产"], ["OPEC", "increase"]],
    "A4:INCREASE_SUPPLY": [["OPEC", "增产"], ["OPEC", "increase"]],
    "A9:DEBT_CEILING_RISK": [["债务上限"], ["debt ceiling"]],
    "A9:FISCAL_STIMULUS":   [["财政刺激"], ["fiscal stimulus"]],
    "A7:CAPITAL_CONTROLS":  [["资本管制"], ["capital control"]],
    "S1_usa:IMPOSE_SANCTIONS": [["美国", "制裁"], ["US", "sanctions"]],
    "S2_china:IMPOSE_SANCTIONS": [["中国", "制裁"], ["China", "sanctions"]],
    "S3_eu:IMPOSE_SANCTIONS":   [["欧盟", "制裁"], ["EU", "sanctions"]],
    "S4_russia:IMPOSE_SANCTIONS": [["俄罗斯", "制裁"], ["Russia", "sanctions"]],
    "S5_saudi:EMBARGO_SIGNAL":  [["沙特", "封锁"], ["Saudi", "embargo"]],
    "S4_russia:NUCLEAR_SIGNAL": [["核威慑"], ["nuclear", "drill"]],
    "S4_russia:ENERGY_CUTOFF":  [["俄罗斯", "断供"], ["Russia", "gas cut"]],
}


def _judge_l2_news(action_key: str, created_at, due_at) -> tuple:
    """L2 新闻关键词判定：命中 → (1.0, conf, note)；未命中/无判定器 → (None, 0, note)。
    与 verify_geo_auto.py 语义一致：L2 只做发生确认，未命中保留人工。"""
    if action_key not in L2_KEYWORDS:
        return None, 0.0, "无 L2 判定器"
    if isinstance(due_at, str):
        due_at = datetime.fromisoformat(due_at.replace("Z", "+00:00"))
    win_start = due_at
    win_end = due_at + timedelta(days=L2_GRACE_DAYS)
    conn = get_connection()
    try:
        cur = conn.execute(
            "SELECT title, source FROM news.articles "
            "WHERE published_at >= %s AND published_at < %s "
            "ORDER BY published_at DESC LIMIT 8000",
            (win_start.isoformat(), win_end.isoformat()),
        )
        arts = cur.fetchall()  # row_factory=dict_row，直接返回 dict 列表
    finally:
        conn.close()
    if not arts:
        return None, 0.0, "新闻数据不足（窗口内无文章）"
    for art in arts:
        text = f"{art.get('title') or ''} {art.get('source') or ''}"
        tl = text.lower()
        for group in L2_KEYWORDS[action_key]:
            if all(kw.lower() in tl for kw in group):
                return 1.0, L2_CONFIRM_CONFIDENCE, f"新闻命中：{art.get('title', '')[:60]}"
    return None, 0.0, "新闻未命中（L2 仅单向确认，未命中保留人工）"





# ── FRED 数据拉取 ─────────────────────────────────────────────────────────────

def _fetch_fred_value(series_id: str, as_of_date: str) -> Optional[float]:
    """
    从本地 FRED CSV 取 as_of_date 时的值（最近可用值）。
    as_of_date: YYYY-MM-DD
    """
    path = os.path.join(DATA_DIR, "fred_history", f"{series_id}.csv")
    if not os.path.exists(path):
        return None
    try:
        rows = []
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("DATE") or line.startswith("#"):
                    continue
                parts = line.split(",")
                if len(parts) >= 2:
                    try:
                        rows.append((parts[0].strip(), float(parts[1].strip())))
                    except ValueError:
                        continue
        # 找 as_of_date 之前最近的值
        candidates = [(dt, v) for dt, v in rows if dt <= as_of_date and not math.isnan(v)]
        if candidates:
            return candidates[-1][1]
    except Exception:
        pass
    return None


def _fetch_grv_value(dimension: str, as_of_date: str) -> Optional[float]:
    """从 grv_history.jsonl 取指定维度在 as_of_date 时的值。"""
    if not os.path.exists(GRV_HISTORY_PATH):
        return None
    try:
        candidates = []
        with open(GRV_HISTORY_PATH, encoding="utf-8") as f:
            for line in f:
                try:
                    entry = json.loads(line)
                    dt = entry.get("date", entry.get("updated", ""))[:10]
                    if dt <= as_of_date:
                        val = entry.get(dimension)
                        if val is not None:
                            candidates.append((dt, float(val)))
                except Exception:
                    continue
        if candidates:
            candidates.sort(key=lambda x: x[0])
            return candidates[-1][1]
    except Exception:
        pass
    return None


# ── Brier Score 计算 ──────────────────────────────────────────────────────────

def _compute_brier_score(predicted_prob: float, outcome: float) -> float:
    """
    Brier Score = (prob - outcome)^2
    outcome: 1.0 = 事件发生，0.0 = 事件未发生
    对于量化预测（连续值），先转换为二值：实际方向是否符合预测。
    """
    return round((predicted_prob - outcome) ** 2, 6)


def _compute_bss(brier_scores: list[float], outcomes: Optional[list[float]] = None) -> Optional[float]:
    """
    Brier Skill Score = 1 - BS / BS_climatology
    BS_climatology = 用**观测 base-rate** 计算的气候学 Brier = p_bar*(1-p_bar)
    （P1-A 修复，2026-08-15 审查 H03）：原实现硬编码 0.25（假设基准率 0.5），
    对低基准率的地缘事件会系统性高估技能。outcomes 为二值结果序列（0/1）时
    用真实基准率；未提供时 fallback 0.25（向后兼容）。
    BSS > 0 表示有增量价值。
    """
    if len(brier_scores) < 5:
        return None
    bs_mean = sum(brier_scores) / len(brier_scores)
    bs_clim = 0.25
    if outcomes:
        p_bar = sum(outcomes) / len(outcomes)
        if not 0 < p_bar < 1:
            return None
        bs_clim = p_bar * (1 - p_bar)
    if bs_clim == 0:
        return None
    return round(1.0 - bs_mean / bs_clim, 4)


def _compute_sharpness(final_probs: list[float]) -> float:
    """
    锐度：预测落在 (30%, 70%) 以外的比例。目标 > 40%。
    """
    if not final_probs:
        return 0.0
    sharp_count = sum(1 for p in final_probs if p < 0.3 or p > 0.7)
    return round(sharp_count / len(final_probs), 4)


# ── 量化预测验证 ──────────────────────────────────────────────────────────────

def verify_quantitative(pred: dict) -> Optional[dict]:
    """
    自动验证量化预测。
    pred 需要有 target_metric, target_direction, target_threshold, final_prob, due_at。
    返回 {outcome_value, brier_score} 或 None（数据不可用）。
    """
    if pred.get('contract_version') != CONTRACT_VERSION:
        print(f"[tianji_verifier] legacy 量化不入新评分池：{pred.get('id', '')}")
        return None
    try:
        stats = validate_prediction(pred)
        as_of_date = utc_timestamp(pred['due_at']).astimezone(BUSINESS_TZ).date().isoformat()
        observed = _fetch_contract_observation(as_of_date)
        if observed is None:
            return None
        actual, evidence = observed
        y = contract_outcome(stats['baseline'], actual, pred['target_direction'])
        score = contract_brier(pred['final_prob'], y)
        return {'outcome_value': float(number(actual)), 'brier_score': score,
                'evaluation_metadata': dict(evidence, contract_version=CONTRACT_VERSION,
                    binary_outcome=y, actual_value=str(actual), event_direction=pred['target_direction'])}
    except (ValueError, TypeError, KeyError) as exc:
        print(f"[tianji_verifier] 无法验证新契约 {pred.get('id', '')}：{exc}")
        return None


def _fetch_contract_observation(as_of_date):
    """Latest finite observation on the exact UTC+8 due date; never use an old value."""
    try:
        with open(GRV_HISTORY_PATH, 'rb') as f:
            payload = f.read()
    except OSError:
        return None
    candidates = []
    for index, line in enumerate(payload.splitlines()):
        try:
            entry = json.loads(line)
            raw_ts = entry.get('date') or entry.get('updated')
            ts = datetime.fromisoformat(raw_ts.replace('Z', '+00:00'))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=BUSINESS_TZ)
            ts = ts.astimezone(BUSINESS_TZ)
            if ts.date().isoformat() == as_of_date:
                value = number(entry['global_composite'])
                candidates.append((ts, index, value))
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    if not candidates:
        return None
    ts, index, value = max(candidates)
    return value, {'observed_at': ts.isoformat(), 'source': 'grv_history.jsonl',
                   'source_sha256': hashlib.sha256(payload).hexdigest(), 'line': index + 1,
                   'observation_rule': 'exact_business_date_latest_finite'}


def _verify_legacy_quantitative(pred):
    """Historical rule retained as reference only; excluded from verification and feedback."""
    metric    = pred.get("target_metric", "")
    direction = pred.get("target_direction", "")
    threshold = pred.get("target_threshold")
    prob      = pred.get("final_prob", 0.5)
    due_at    = pred.get("due_at", "")[:10]

    # 从 FRED 或 GRV 取实际值
    actual_val = None

    # GRV 维度
    grv_dims = [
        "taiwan_strait", "us_china_strategic", "russia_europe",
        "middle_east_energy", "global_composite", "climate_risk",
        "disaster_risk", "sanctions_risk", "seismic_risk",
        "energy_grid_risk", "japan_monetary",
    ]
    if metric in grv_dims:
        actual_val = _fetch_grv_value(metric, due_at)
    elif metric:
        actual_val = _fetch_fred_value(metric, due_at)

    if actual_val is None:
        return None

    # 将实际值转为二值 outcome
    outcome = 0.0
    if direction == "up" and threshold is not None:
        outcome = 1.0 if actual_val > threshold else 0.0
    elif direction == "down" and threshold is not None:
        outcome = 1.0 if actual_val < threshold else 0.0
    elif direction == "above" and threshold is not None:
        outcome = 1.0 if actual_val >= threshold else 0.0
    elif direction == "below" and threshold is not None:
        outcome = 1.0 if actual_val <= threshold else 0.0
    else:
        # P1-A (2026-08-15, 审查 H04): 无方向/无阈值 → 无法判断 → 返回 None 跳过验证，
        # 不再用 outcome=0.5 硬算 Brier（曾污染 BSS/反哺均值，且被永久标记 verified）。
        print(f"[tianji_verifier] 跳过验证：pred {str(pred.get('id', ''))[:8]} 无方向/无阈值，不可测")
        return None

    brier = _compute_brier_score(prob, outcome)
    return {"outcome_value": actual_val, "brier_score": brier}


# ── ntfy 推送地缘预测确认请求 ─────────────────────────────────────────────────

def _push_geopolitical_verify_request(pred: dict):
    """向 ntfy 推送人工确认请求。"""
    try:
        import urllib.request
        msg = (
            f"🔮 天玑验证请求\n"
            f"预测：{pred.get('content', '')[:100]}\n"
            f"概率：{pred.get('final_prob', 0):.0%}\n"
            f"到期：{pred.get('due_at', '')[:10]}\n"
            f"验证ID：{pred.get('id', '')}\n"
            f"请回复 'verify {pred.get('id', '')} 1' (发生) 或 'verify {pred.get('id', '')} 0' (未发生)"
        )
        req = urllib.request.Request(
            NTFY_URL,
            data=msg.encode("utf-8"),
            headers={
                "Title": "天玑人工验证请求",
                "Priority": "default",
                "Tags": "crystal_ball",
            },
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        print(f"[tianji_verifier] ntfy 推送失败: {e}")


# ── 反哺检查 ──────────────────────────────────────────────────────────────────

def check_and_generate_reweight_suggestions():
    """
    检查是否有信源应该触发降权建议。
    触发条件（2026-10-17 修正）：同信源+同预测目标类型样本数 >= MIN_GROUP_SAMPLE，
    且 Brier 均值经 Welch z 检验**显著大于**其余样本（z >= SIGNIFICANCE_Z）——
    即只有「确实更差」才下调，按 Brier 比值分档决定下调幅度。
    """
    # Quantitative feedback is disabled until independent-run attribution is implemented.
    # The three complementary events from one run must never count as three trials.
    # The existing separate propagation-path feedback is outside this function.
    # Bug B 修复：按活跃 GRV 权重版本过滤。该 FK 不是 Agent 参数版本。
    # calibration_versions 表不存在时静默降级为不过滤（graceful degradation）。
    active_version_id = None
    try:
        from tianji_db import get_active_calibration_version_id
        active_version_id = get_active_calibration_version_id()
    except Exception:
        pass

    conn = get_connection()
    try:
        # Step A: 只查 predictions，不 JOIN reasoning_trace
        # P2-5 修复：LEFT JOIN 会因 reasoning_trace 一对多关系产生重复行，
        # 导致同一条预测的 brier_score 被重复计入 group 均值。
        if active_version_id is not None:
            pred_rows = conn.execute("""
                SELECT p.id, p.prediction_target_type, p.brier_score, p.final_prob
                FROM predictions p
                WHERE p.status = 'verified' AND p.brier_score IS NOT NULL
                  AND p.type <> 'quantitative'
                  AND p.calibration_version_id = %s
                ORDER BY p.verified_at DESC
            """, (active_version_id,)).fetchall()
        else:
            pred_rows = conn.execute("""
                SELECT p.id, p.prediction_target_type, p.brier_score, p.final_prob
                FROM predictions p
                WHERE p.status = 'verified' AND p.brier_score IS NOT NULL
                  AND p.type <> 'quantitative'
                ORDER BY p.verified_at DESC
            """).fetchall()
        pred_ids = [r["id"] for r in pred_rows]

        # Step B: 独立查 reasoning_trace，按 prediction_id 聚合
        trace_rows = []
        if pred_ids:
            trace_rows = conn.execute("""
                SELECT prediction_id, agent_id, input_signals
                FROM reasoning_trace
                WHERE prediction_id = ANY(%s)
            """, (pred_ids,)).fetchall()
    finally:
        conn.close()

    if len(pred_rows) < MIN_TRIGGER_N:
        return []

    traces_by_pred = {r["prediction_id"]: r for r in trace_rows}

    # 按 (signal_source, target_type) 分组
    # 内层循环对每个 input_signal 分别追加 brier_score 是有意设计：
    # 分组语义 = "使用了信号 X 的预测，在目标类型 Y 上的准确率"
    from collections import defaultdict
    groups: dict = defaultdict(list)
    for row in pred_rows:
        trace = traces_by_pred.get(row["id"])
        signals = []
        try:
            signals = json.loads((trace["input_signals"] if trace else None) or "[]")
        except Exception:
            pass
        target_type = row["prediction_target_type"] or "unknown"
        for sig in signals:
            src = sig.get("signal_name", sig.get("source", ""))
            if src:
                groups[(src, target_type)].append(row["brier_score"])

    # 全体平均 Brier
    all_briers = [row["brier_score"] for row in pred_rows if row["brier_score"] is not None]
    global_mean = sum(all_briers) / len(all_briers) if all_briers else 0.25

    suggestions = []
    for (src, tgt), briers in groups.items():
        if len(briers) < MIN_GROUP_SAMPLE:
            continue
        rest = [b for (_s, _t), _v in groups.items() if (_s, _t) != (src, tgt) for b in _v]
        stat = _welch_z(briers, rest)
        if stat is None:
            continue
        group_mean, rest_mean, z_score = stat
        # 方向修正：Brier 越大越差，只有「显著更差」才下调
        if z_score < SIGNIFICANCE_Z:
            continue
        ratio = group_mean / rest_mean if rest_mean > 0 else 1.0
        factor = 1.0
        for _floor, _mult in WEIGHT_DOWN_TIERS:
            if ratio >= _floor:
                factor = _mult
                break
        if factor >= 1.0:
            continue
        # 读取当前权重
        current_weight = _read_current_weight(src, tgt)
        suggestions.append({
            "signal_name":    src,
            "target_type":    tgt,
            "sample_count":   len(briers),
            "group_brier":    round(group_mean, 4),
            "rest_brier":     round(rest_mean, 4),
            "global_brier":   round(global_mean, 4),
            "ratio":          round(ratio, 3),
            "z_score":        round(z_score, 2),
            "weight_before":  current_weight,
            "weight_after":   round(max(0.05, current_weight * factor), 4),
            "reason":         (f"{len(briers)}条样本 Brier={group_mean:.3f}，显著差于其余样本"
                               f"({rest_mean:.3f})：z={z_score:.2f}>={SIGNIFICANCE_Z}，"
                               f"按 {ratio:.2f}x 档位下调 {(1 - factor) * 100:.0f}%"),
        })

    if suggestions:
        # 写入待审批文件
        pending_path = os.path.join(DATA_DIR, "pending_weight_adjustments.json")
        existing = []
        if os.path.exists(pending_path):
            try:
                with open(pending_path, encoding="utf-8") as f:
                    existing = json.load(f)
            except Exception:
                pass

        # 去重：同 signal+target 只保留最新
        existing_keys = {(s["signal_name"], s["target_type"]) for s in existing}
        new_entries = [s for s in suggestions
                       if (s["signal_name"], s["target_type"]) not in existing_keys]

        if new_entries:
            existing.extend(new_entries)
            with open(pending_path, "w", encoding="utf-8") as f:
                json.dump(existing, f, ensure_ascii=False, indent=2)
            print(f"[tianji_verifier] 生成 {len(new_entries)} 条待审批降权建议 → {pending_path}")

            # 推送 ntfy
            try:
                import urllib.request
                msg = f"🎯 玉衡：{len(new_entries)} 条权重调整建议待审批\n"
                for s in new_entries[:3]:
                    msg += f"  {s['signal_name']} → {s['target_type']}: {s['weight_before']:.3f}→{s['weight_after']:.3f}\n"
                req = urllib.request.Request(
                    NTFY_URL,
                    data=msg.encode("utf-8"),
                    headers={"Title": "玉衡权重调整建议", "Tags": "scales"},
                    method="POST",
                )
                urllib.request.urlopen(req, timeout=10)
            except Exception:
                pass

    return suggestions


def _welch_z(group: list, rest: list):
    """组均值相对「其余样本」的 Welch z 值（纯标准库正态近似，n>=30 足够）。

    返回 (group_mean, rest_mean, z)；样本不足或标准误为 0 时返回 None。
    z 越大表示该组 Brier 越大（越差）。方向修正于 2026-10-17。
    """
    n1, n2 = len(group), len(rest)
    if n1 < 2 or n2 < 2:
        return None
    m1 = sum(group) / n1
    m2 = sum(rest) / n2
    v1 = sum((x - m1) ** 2 for x in group) / (n1 - 1)
    v2 = sum((x - m2) ** 2 for x in rest) / (n2 - 1)
    se = math.sqrt(v1 / n1 + v2 / n2)
    if se <= 1e-12:
        return None
    return m1, m2, (m1 - m2) / se


def _read_current_weight(signal_name: str, target_type: str) -> float:
    """从 grv_weights.yaml 读取当前权重，不存在时返回默认值。"""
    weights_path = os.path.join(WORKSPACE, "config", "grv_weights.yaml")
    if not os.path.exists(weights_path):
        return 0.20
    try:
        import yaml
        with open(weights_path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        weights = data.get("weights", {})
        source_weights = weights.get(signal_name, {})
        return float(source_weights.get(target_type, 0.20))
    except Exception:
        return 0.20


# ── 准确率报告 ────────────────────────────────────────────────────────────────

def _print_contract_report(rows):
    cohorts = {}
    rejected = 0
    for row in rows:
        if row.get('type') != 'quantitative' or row.get('contract_version') != CONTRACT_VERSION:
            continue
        try:
            validate_prediction(row)
            meta = row['contract_metadata']
            evaluation = row['evaluation_metadata']
            if (not isinstance(evaluation, dict) or evaluation.get('contract_version') != CONTRACT_VERSION or
                    evaluation.get('event_direction') != row['target_direction']):
                raise ValueError('missing binary evaluation provenance')
            y = contract_outcome(meta['baseline'], evaluation['actual_value'], row['target_direction'])
            score = contract_brier(row['final_prob'], y)
            if number(evaluation.get('binary_outcome')) != number(y) or abs(float(row['brier_score']) - score) > 1e-6:
                raise ValueError('stored score mismatch')
            agent = meta['agent_calibration']
            weight = meta.get('grv_weight_version') or {}
            key = (row['target_direction'], agent['signature'], agent['params_hash'], weight.get('version_tag'))
            group = cohorts.setdefault(key, {})
            run_id = meta['run_id']
            if run_id in group:
                raise ValueError('duplicate event within one run')
            group[run_id] = (score, row['final_prob'], y)
        except (ValueError, TypeError, KeyError):
            rejected += 1
    print('新量化契约 v2：按事件/Agent 参数/GRV 权重分池，三事件不合并为独立样本')
    if not cohorts:
        print('  尚无可复算的新契约验证样本')
    for (event, signature, params_hash, weight), runs in cohorts.items():
        scores, probs, outcomes = zip(*runs.values())
        print(f'  {event} / 参数 {params_hash[:12]} / 引擎 {signature[:12]} / 权重 {weight}: '
              f'{len(runs)} 次运行，Brier={sum(scores)/len(scores):.6f}，锐度={_compute_sharpness(probs):.1%}')
        bss = _compute_bss(list(scores), list(outcomes)) if len(runs) >= 20 else None
        if bss is not None:
            print(f'    BSS={bss:+.4f}（描述性统计；重叠预测窗口不代表独立试验）')
    print(f'  不完整/不一致样本排除：{rejected}；新量化自动调权未启用')


def print_accuracy_report():
    conn = get_connection()
    try:
        rows = conn.execute("""
            SELECT status, COUNT(*) as cnt FROM predictions GROUP BY status
        """).fetchall()
        status_counts = {r["status"]: r["cnt"] for r in rows}

        verified = conn.execute("""
            SELECT *
            FROM predictions
            WHERE status='verified' AND brier_score IS NOT NULL
        """).fetchall()
    finally:
        conn.close()

    total = sum(status_counts.values())
    v_count = status_counts.get("verified", 0)

    print("\n" + "="*50)
    print("天玑 — 预测准确率报告")
    print("="*50)
    print(f"总预测数：{total}")
    print(f"  待验证：{status_counts.get('pending', 0)}")
    print(f"  已验证：{v_count}")
    print(f"  人工确认中：{status_counts.get('awaiting_human', 0)}")

    _print_contract_report(verified)
    legacy_quant = [r for r in verified if r.get('type') == 'quantitative'
                    and r.get('contract_version') != CONTRACT_VERSION]
    print(f'历史量化记录：{len(legacy_quant)} 条，原记录保留，未纳入新契约指标/调权')
    verified = [r for r in verified if r.get('type') != 'quantitative']
    v_count = len(verified)
    print(f'地缘验证单独统计：{v_count} 条')
    if v_count < 5:
        print(f"\n已验证样本 < 5，统计指标尚无意义（需 ≥ 20 条才计算 BSS）")
        return

    briers = [r["brier_score"] for r in verified]
    probs  = [r["final_prob"] for r in verified]
    # P1-A (2026-08-15, 审查 H03): 从 outcome_value + target_direction/threshold 重建
    # 二值 outcome，计算观测 base-rate 气候学 Brier（p_bar*(1-p_bar)），替代硬编码 0.25。
    outcomes = []
    for r in verified:
        d, th, av = r["target_direction"], r["target_threshold"], r["outcome_value"]
        if d and th is not None and av is not None:
            if d == "up":      outcomes.append(1.0 if av > th else 0.0)
            elif d == "down":  outcomes.append(1.0 if av < th else 0.0)
            elif d == "above": outcomes.append(1.0 if av >= th else 0.0)
            elif d == "below": outcomes.append(1.0 if av <= th else 0.0)
    bs_mean = sum(briers) / len(briers)
    bss = _compute_bss(briers, outcomes or None)
    sharpness = _compute_sharpness(probs)

    print(f"\nBrier Score 均值：{bs_mean:.4f}（越低越好，随机猜=0.25）")
    if bss is not None and v_count >= 20:
        # P1-A (2026-08-15, 审查 H05): 样本 ≥20 才给结论性趋势；5-19 仅展示数值不判趋势
        bss_str = f"{bss:+.4f}"
        trend = "✅ 有增量价值" if bss > 0 else "❌ 不如随机猜"
        print(f"Brier Skill Score：{bss_str} {trend}")
    elif bss is not None:
        print(f"Brier Skill Score：{bss:+.4f}（样本 {v_count}，<20 仅供参考，不判趋势）")
    else:
        print(f"Brier Skill Score：样本不足或基准率极端（需 ≥ 20 且基准率非 0/1）")
    print(f"锐度（<30%或>70%比例）：{sharpness:.1%}（目标 >40%）")  # L03 修复：标签方向写反
    print("="*50)


# ── 月度验证主流程 ────────────────────────────────────────────────────────────

def run_monthly_verification():
    print(f"\n[tianji_verifier] 月度验证开始 {datetime.now(timezone.utc).isoformat()[:10]}")

    pending = get_pending_predictions()
    print(f"[tianji_verifier] 找到 {len(pending)} 条待验证预测")

    auto_verified = 0
    human_requested = 0
    skipped = 0

    for pred in pending:
        pred_type = pred.get("type", "")

        if pred_type == "quantitative":
            result = verify_quantitative(pred)
            if result:
                update_prediction_verified(
                    prediction_id=pred["id"],
                    outcome_value=result["outcome_value"],
                    brier_score=result["brier_score"],
                    verified_by="auto",
                    evaluation_metadata=result.get('evaluation_metadata'),
                )
                auto_verified += 1
            else:
                skipped += 1

        elif pred_type == "geopolitical":
            # L2 新闻自动判定（并入 verify_geo_auto 孤儿逻辑）：命中→verified；未命中→人工兜底
            action_key = pred.get("action_key") or ""
            l2_out, l2_conf, l2_note = _judge_l2_news(action_key, pred.get("created_at"), pred.get("due_at"))
            if l2_out is not None:
                update_prediction_verified(
                    prediction_id=pred["id"],
                    outcome_value=l2_out,
                    brier_score=round((pred.get("final_prob", 0.5) - l2_out) ** 2, 4),
                    verified_by="auto",
                    human_note=f"【自动-L2】{l2_note}",
                )
                auto_verified += 1
                continue
            # 未命中 → 人工兜底（原逻辑）
            conn = get_connection()
            try:
                conn.execute(
                    "UPDATE predictions SET status='awaiting_human' WHERE id=%s",
                    (pred["id"],)
                )
                conn.commit()
            finally:
                conn.close()
            _push_geopolitical_verify_request(pred)
            human_requested += 1

    # 存量回收（2026-08-22 L2 修复）：awaiting_human 的 L2 geo 预测此前永无自动验证
    # （verify_geo_auto.py 孤儿脚本），并入后对已到期存量做 L2 新闻判定：命中→verified；
    # 未命中→保持人工（L2 仅单向确认，不误判未发生）。
    conn = get_connection()
    try:
        cur = conn.execute(
            "SELECT id, action_key, created_at, due_at, final_prob "
            "FROM predictions WHERE status='awaiting_human' AND action_key IS NOT NULL AND due_at IS NOT NULL")
        stale = cur.fetchall()  # row_factory=dict_row，直接返回 dict 列表
    finally:
        conn.close()
    for pred in stale:
        action_key = pred.get("action_key") or ""
        if action_key not in L2_KEYWORDS:
            continue
        l2_out, l2_conf, l2_note = _judge_l2_news(action_key, pred.get("created_at"), pred.get("due_at"))
        if l2_out is not None:
            update_prediction_verified(
                prediction_id=pred["id"],
                outcome_value=l2_out,
                brier_score=round((pred.get("final_prob", 0.5) - l2_out) ** 2, 4),
                verified_by="auto",
                human_note=f"【自动-L2】{l2_note}",
            )
            auto_verified += 1

    # L3 LLM 判定（08-23）：已到期 + 非 L2 关键词类行为预测 → llm_judge 三值判定
    try:
        from llm_judge import run_expired_judgments
        l3 = run_expired_judgments()
        print(f"[tianji_verifier] L3 LLM 判定: total={l3['total']} auto={l3['auto']} "
              f"suggested={l3['suggested']} skipped={l3['skipped']}")
    except Exception as e:
        print(f"[tianji_verifier] L3 判定失败（不阻断主流程）: {e}")

    print(f"[tianji_verifier] 自动验证={auto_verified}，人工确认请求={human_requested}，跳过={skipped}")

    # 反哺检查
    suggestions = check_and_generate_reweight_suggestions()
    if suggestions:
        print(f"[tianji_verifier] 生成 {len(suggestions)} 条权重调整建议")

    # 打印简要报告
    print_accuracy_report()
    print(f"[tianji_verifier] 月度验证完成")


# ── 人工确认接口 ──────────────────────────────────────────────────────────────

def confirm_geopolitical(prediction_id: str, occurred: bool):
    """
    维护者收到 ntfy 通知后调用，确认地缘事件是否发生。
    occurred: True = 发生了，False = 未发生
    """
    outcome = 1.0 if occurred else 0.0
    conn = get_connection()
    try:
        pred = conn.execute(
            "SELECT final_prob FROM predictions WHERE id=%s", (prediction_id,)
        ).fetchone()
    finally:
        conn.close()

    if not pred:
        print(f"[tianji_verifier] 预测 {prediction_id} 不存在")
        return

    brier = _compute_brier_score(pred["final_prob"], outcome)
    update_prediction_verified(
        prediction_id=prediction_id,
        outcome_value=outcome,
        brier_score=brier,
        verified_by="human",
    )
    print(f"[tianji_verifier] 地缘预测 {prediction_id} 已确认 "
          f"({'发生' if occurred else '未发生'})，Brier={brier:.4f}")


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", action="store_true", help="打印准确率报告")
    parser.add_argument("--status", action="store_true", help="打印待验证数量")
    parser.add_argument("--confirm", nargs=2, metavar=("PRED_ID", "0_or_1"),
                        help="人工确认地缘预测")
    args = parser.parse_args()

    if args.report:
        print_accuracy_report()
    elif args.status:
        pending = get_pending_predictions()
        print(f"待验证预测：{len(pending)} 条")
    elif args.confirm:
        pred_id, result = args.confirm
        confirm_geopolitical(pred_id, result == "1")
    else:
        run_monthly_verification()
        # GDELT 校准器（T2 顺带跑：verifier 触发时刷新校准配置；函数级独立可拆；失败非阻断）
        try:
            from tianji_calibrator import run_calibration
            run_calibration()
        except Exception as _e:
            print(f"[CALIB] 校准器失败（非阻断）: {_e}")
