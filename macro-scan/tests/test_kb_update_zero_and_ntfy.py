"""update_kb_numbers 零值判定与 ntfy 发布契约测试。

覆盖 2026-12-04 实测暴露的两处缺陷：
1. 真实观测 0.0 被 `if fred.get(...)` 判假 -> 规则不加入、正文不更新。
2. send_ntfy 用 PUT /topic + json 且丢弃状态码 -> 用户收到原始 JSON、4xx 仍报成功。
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "核心代码"))
import update_kb_numbers as kb


# ── 零值判定 ──────────────────────────────────────────────
def _capture_rules(monkeypatch):
    captured = {}

    def fake_apply(file_path, rules, name):
        captured["rules"] = rules
        captured["name"] = name
        return {"name": name, "missing_file": False, "hits": 0,
                "data_hits": 0, "missed": [], "required_missed": []}

    monkeypatch.setattr(kb, "_apply_rules", fake_apply)
    return captured


def test_zero_observations_still_generate_rules(monkeypatch):
    """DFF/UNRATE/CPI/SAHM 全为真实 0.0 时，四条数值规则都必须被加入。"""
    cap = _capture_rules(monkeypatch)
    kb.update_macro_baseline({"DFF": 0.0, "UNRATE": 0.0,
                              "CPIAUCSL_YOY": 0.0, "SAHMREALTIME": 0.0}, {}, "unknown")
    descs = [r[2] for r in cap["rules"]]
    assert any(d.startswith("FFR") for d in descs)
    assert any(d.startswith("UNRATE") for d in descs)
    assert any(d.startswith("CPI YoY") for d in descs), "CPI=0.0 必须生成规则（曾因真值判断被跳过）"
    assert any(d.startswith("萨姆规则") for d in descs), "SAHM=0.0 必须生成规则（本次缺陷根因）"


def test_none_observations_are_treated_as_missing(monkeypatch):
    """None 表示缺测：不得生成数值规则，也不得把 None 补造成 0。"""
    cap = _capture_rules(monkeypatch)
    kb.update_macro_baseline({"DFF": None, "UNRATE": None,
                              "CPIAUCSL_YOY": None, "SAHMREALTIME": None}, {}, "unknown")
    descs = [r[2] for r in cap["rules"]]
    assert not any(d.startswith(("FFR", "UNRATE", "CPI YoY", "萨姆规则")) for d in descs)


def test_zero_value_rewrites_document_and_keeps_crlf(monkeypatch, tmp_path):
    """端到端：真实 0.0 写入正文（萨姆 0.2 -> 0.0），且 CRLF 行尾保真。"""
    report_dir = tmp_path / "21_专题报告"
    report_dir.mkdir(parents=True)
    doc = report_dir / "2026全球宏观基准情景.md"
    body = ("| UNRATE | 4.1% | **4.2%**（2026-04） |\r\n"
            "| CPI YoY | ~2.8% | **4.02%**（2026-04） |\r\n"
            "| 联邦基金利率 | 4.25–4.50% | **3.88%**（2026-05） |\r\n"
            "| 萨姆规则 | ~0.1 | **0.2**（2026-05） |\r\n"
            "*最后更新：2026-12-01 | 适用系统：世界推演系统 v2*\r\n")
    doc.write_bytes(body.encode("utf-8"))
    monkeypatch.setattr(kb, "KB_DIR", tmp_path)

    result = kb.update_macro_baseline(
        {"DFF": 0.0, "UNRATE": 0.0, "CPIAUCSL_YOY": 0.0, "SAHMREALTIME": 0.0}, {}, "unknown")

    raw = doc.read_bytes().decode("utf-8")
    assert "**0.0**（2026-05）" in raw, "萨姆规则应为真实 0.0"
    assert "**0.0%**（2026-04）" in raw, "UNRATE/CPI 零值应写入"
    assert "**0.00%**（2026-05）" in raw, "FFR 零值应按 %.2f 写入"
    assert "\r\n" in raw and raw.count("\n") == raw.count("\r\n"), "CRLF 不得被改写为 LF"
    assert result["missing_file"] is False


def test_none_does_not_fabricate_zero(monkeypatch, tmp_path):
    """None 输入不得把正文改成 0（缺测 ≠ 零值）。"""
    report_dir = tmp_path / "21_专题报告"
    report_dir.mkdir(parents=True)
    doc = report_dir / "2026全球宏观基准情景.md"
    doc.write_bytes(("| 萨姆规则 | ~0.1 | **0.2**（2026-05） |\r\n"
                     "*最后更新：2026-12-01 | 适用系统：世界推演系统 v2*\r\n").encode("utf-8"))
    monkeypatch.setattr(kb, "KB_DIR", tmp_path)

    kb.update_macro_baseline({"DFF": None, "UNRATE": None,
                              "CPIAUCSL_YOY": None, "SAHMREALTIME": None}, {}, "unknown")

    raw = doc.read_bytes().decode("utf-8")
    assert "**0.0**" not in raw and "**0.2**（2026-05）" in raw, "缺测不得伪造零值"


# ── ntfy 发布契约 ─────────────────────────────────────────
class _FakeResponse:
    def __init__(self, status_code, payload=None, json_error=None):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise self._json_error
        return self._payload


def _patch_requests(monkeypatch, response=None, exc=None):
    """注入 fake requests 模块（生产镜像不一定装 requests；send_ntfy 内是函数级 import）。"""
    import types
    calls = {}

    def fake_post(url, json=None, timeout=None, proxies=None):
        calls["url"] = url
        calls["json"] = json
        if exc:
            raise exc
        return response

    fake = types.ModuleType("requests")
    fake.post = fake_post
    monkeypatch.setitem(sys.modules, "requests", fake)
    return calls


def test_ntfy_posts_to_root_with_topic_and_validates_echo(monkeypatch):
    """成功路径：POST 根路径 + body 带 topic；回显一致才返回 True。"""
    monkeypatch.setattr(kb, "NTFY_TOPIC", "test-topic")
    payload = {"topic": "test-topic", "title": "知识库已更新", "message": "第一行\n第二行"}
    calls = _patch_requests(monkeypatch, _FakeResponse(200, payload))

    assert kb.send_ntfy("知识库已更新", "第一行\n第二行") is True
    assert calls["url"] == "https://ntfy.sh/"
    assert calls["json"]["topic"] == "test-topic"
    assert calls["json"]["title"] == "知识库已更新"
    assert calls["json"]["message"] == "第一行\n第二行"


@pytest.mark.parametrize("code", [400, 403, 500, 503])
def test_ntfy_fails_loud_on_error_status(monkeypatch, code):
    """4xx/5xx：旧实现返回 True 造成误报成功；现须 fail-loud。"""
    monkeypatch.setattr(kb, "NTFY_TOPIC", "test-topic")
    _patch_requests(monkeypatch, _FakeResponse(code, {"error": "x"}))
    assert kb.send_ntfy("t", "m") is False


def test_ntfy_fails_on_timeout(monkeypatch):
    monkeypatch.setattr(kb, "NTFY_TOPIC", "test-topic")
    _patch_requests(monkeypatch, exc=TimeoutError("timed out"))
    assert kb.send_ntfy("t", "m") is False


def test_ntfy_fails_when_response_not_json(monkeypatch):
    monkeypatch.setattr(kb, "NTFY_TOPIC", "test-topic")
    _patch_requests(monkeypatch, _FakeResponse(200, json_error=ValueError("no json")))
    assert kb.send_ntfy("t", "m") is False


def test_ntfy_fails_when_echo_mismatch(monkeypatch):
    """服务端回显 message 与请求不同 = 正文可能被改写，不能报成功。"""
    monkeypatch.setattr(kb, "NTFY_TOPIC", "test-topic")
    payload = {"topic": "test-topic", "title": "t", "message": "被改写了"}
    _patch_requests(monkeypatch, _FakeResponse(200, payload))
    assert kb.send_ntfy("t", "原文") is False


def test_ntfy_fails_without_topic(monkeypatch):
    monkeypatch.setattr(kb, "NTFY_TOPIC", "")
    assert kb.send_ntfy("t", "m") is False

# ── 萨姆规则负号替换能力（v3.8.94）─────────────────────────
def _sahm_doc(tmp_path, row):
    """写只含一行萨姆表格的最小文档，返回路径。"""
    report_dir = tmp_path / "21_专题报告"
    report_dir.mkdir(parents=True, exist_ok=True)
    doc = report_dir / "2026全球宏观基准情景.md"
    body = row + "\r\n*最后更新：2026-12-01 | 适用系统：世界推演系统 v2*\r\n"
    doc.write_bytes(body.encode("utf-8"))
    return doc


def _run_sahm(monkeypatch, tmp_path, row, sahm):
    import update_kb_numbers as kb
    doc = _sahm_doc(tmp_path, row)
    monkeypatch.setattr(kb, "KB_DIR", tmp_path)
    kb.update_macro_baseline({"SAHMREALTIME": sahm}, {}, "unknown")
    return doc.read_bytes().decode("utf-8")


def test_sahm_negative_current_value_can_be_replaced(monkeypatch, tmp_path):
    """现值 -0.0（旧正则失配）必须能被新值替换——这是本次缺陷的正面用例。"""
    raw = _run_sahm(monkeypatch, tmp_path, "| 萨姆规则 | ~0.1 | **-0.0**（2026-05） | ↑ |", 0.1)
    assert "**0.1**（2026-05）" in raw, raw
    assert "**-0.0**" not in raw.split("\n")[0]


def test_sahm_consecutive_positive_negative_positive(monkeypatch, tmp_path):
    """连续写入：0.2 -> -0.03 -> 0.1 两跳都必须成功（此前第二跳会静默失败）。"""
    import update_kb_numbers as kb
    doc = _sahm_doc(tmp_path, "| 萨姆规则 | ~0.1 | **0.2**（2026-05） | ↑ |")
    monkeypatch.setattr(kb, "KB_DIR", tmp_path)

    kb.update_macro_baseline({"SAHMREALTIME": -0.03}, {}, "unknown")
    assert "**-0.0**（2026-05）" in doc.read_bytes().decode("utf-8")  # -0.03 -> -0.0（一位小数）

    kb.update_macro_baseline({"SAHMREALTIME": 0.1}, {}, "unknown")
    assert "**0.1**（2026-05）" in doc.read_bytes().decode("utf-8"), "负值之后的第二次替换失败"


def test_sahm_zero_value_written(monkeypatch, tmp_path):
    """真实零值 0.0 必须写入（与旧真值判断缺陷呼应）。"""
    raw = _run_sahm(monkeypatch, tmp_path, "| 萨姆规则 | ~0.1 | **0.2**（2026-05） | ↑ |", 0.0)
    assert "**0.0**（2026-05）" in raw


def test_sahm_none_does_not_touch(monkeypatch, tmp_path):
    raw = _run_sahm(monkeypatch, tmp_path, "| 萨姆规则 | ~0.1 | **-0.0**（2026-05） | ↑ |", None)
    assert "**-0.0**（2026-05）" in raw


def test_sahm_does_not_touch_history_column(monkeypatch, tmp_path):
    """合成边界：历史列也加粗时，只改第三列。"""
    row = "| 萨姆规则 | **0.2** | **-0.0**（2026-05） | ↑ |"
    raw = _run_sahm(monkeypatch, tmp_path, row, 0.1)
    assert "| **0.2** |" in raw, "历史列不得被改写"
    assert "**0.1**（2026-05）" in raw


def test_sahm_does_not_touch_bold_narrative(monkeypatch, tmp_path):
    """合成边界：非表格行的加粗叙事不得被改写。"""
    tmp = tmp_path / "21_专题报告"
    tmp.mkdir(parents=True, exist_ok=True)
    doc = tmp / "2026全球宏观基准情景.md"
    doc.write_bytes(("萨姆规则历史值 **0.2**（2026-03）\r\n"
                     "| 萨姆规则 | ~0.1 | **-0.0**（2026-05） | ↑ |\r\n").encode("utf-8"))
    import update_kb_numbers as kb
    monkeypatch.setattr(kb, "KB_DIR", tmp_path)
    kb.update_macro_baseline({"SAHMREALTIME": 0.1}, {}, "unknown")
    raw = doc.read_bytes().decode("utf-8")
    assert "萨姆规则历史值 **0.2**（2026-03）" in raw, "叙事被误改"
    assert "**0.1**（2026-05）" in raw


def test_sahm_preserves_crlf_after_negative_replacement(monkeypatch, tmp_path):
    raw = _run_sahm(monkeypatch, tmp_path, "| 萨姆规则 | ~0.1 | **-0.0**（2026-05） | ↑ |", 0.1)
    assert raw.count("\n") == raw.count("\r\n"), "CRLF 被改写"

