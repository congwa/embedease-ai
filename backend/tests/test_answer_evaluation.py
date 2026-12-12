"""验证问答评测本身能发现挂错原文、数值错误、无依据作答与执行异常。"""

import json
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage

from scripts import evaluate_answers as evaluation
from scripts.answer_corpus import corpus


def test_offline_answers_and_report(monkeypatch, tmp_path):
    """真实 SQL、Qdrant、检索工具、引用签发全部参与，默认不创建远端模型。"""
    path = tmp_path / "report.json"
    monkeypatch.setattr("sys.argv", ["evaluate_answers", "--report", str(path)])
    with patch("app.core.llm.get_chat_model") as factory:
        assert evaluation.main() == 0
        factory.assert_not_called()
    result = json.loads(path.read_text())
    assert result["passed"] == result["total"] == 12
    assert sum(row["citations"] for row in result["results"]) == 9
    assert all(row["input_tokens"] is None for row in result["results"])
    assert not any(word in path.read_text() for word in ("海蓝", "token=", "source_url", "context"))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "reply",
    [
        "海蓝会员 19天 [S1]",
        "海蓝会员 13天 [S7]",
        "海蓝会员 13天",
        "海蓝会员 13天 [S1]\n额外承诺",
        "海蓝会员 13天 [S1][S2]",
        "暂无依据",
    ],
)
async def test_wrong_answers_fail_even_if_retrieval_works(reply):
    """校验正文和引用严格对应，避免只有个别关键词就算答对。"""
    model = AsyncMock()
    model.ainvoke.return_value = AIMessage(content=reply)
    async with corpus() as tool:
        row = await evaluation.evaluate_case(evaluation.CASES[0], tool, model)
    assert row["failures"] and "retrieval" not in row["failures"]


@pytest.mark.anyio
async def test_same_values_swapped_sources_fail():
    """两条资料同时召回时，每个事实要绑定自己的标签。"""

    def swap(messages):
        """从实际工具结果读取两条标签后对调。"""
        first = "S1" if "[S1] 海蓝会员" in messages[-1][1] else "S2"
        second = "S2" if first == "S1" else "S1"
        return AIMessage(content=f"海蓝会员 13天 [{second}]\n青松会员 19天 [{first}]")

    model = AsyncMock()
    model.ainvoke.side_effect = swap
    async with corpus() as tool:
        row = await evaluation.evaluate_case(evaluation.CASES[6], tool, model)
    assert row["failures"] == ["answer_or_label"]


@pytest.mark.anyio
async def test_absence_and_retrieval_failure_are_distinct():
    """无依据时不能编造，也不能将服务故障等同于未命中。"""
    model = AsyncMock()
    model.ainvoke.return_value = AIMessage(content="签收后81天 [S1]")
    async with corpus() as tool:
        row = await evaluation.evaluate_case(evaluation.CASES[-1], tool, model)
    assert row["failures"] == ["unsupported_answer"]
    broken = AsyncMock()
    broken.ainvoke.return_value = "知识库搜索暂不可用，请稍后重试。"
    row = await evaluation.evaluate_case(evaluation.CASES[-1], broken, model)
    assert row["failures"] == ["retrieval_error"]
    model.ainvoke.assert_awaited_once()


def test_live_missing_configuration_fails(monkeypatch):
    """禁止缺密钥时自动退回离线并报告通过。"""
    monkeypatch.setattr(evaluation.settings, "LLM_API_KEY", "")
    monkeypatch.setattr("sys.argv", ["evaluate_answers", "--live"])
    assert evaluation.main() == 2


def test_live_error_stops_and_is_redacted(monkeypatch, tmp_path):
    """模型调用失败立即停止，错误响应和访问凭据不进入报告。"""
    model = AsyncMock()
    model.ainvoke.side_effect = TimeoutError("private content")
    monkeypatch.setattr(evaluation.settings, "LLM_API_KEY", "test-only")
    monkeypatch.setattr(evaluation.settings, "LLM_PROVIDER", "offline")
    path = tmp_path / "result.json"
    monkeypatch.setattr("sys.argv", ["evaluate_answers", "--live", "--report", str(path)])
    with patch("app.core.llm.get_chat_model", return_value=model) as factory:
        assert evaluation.main() == 1
        factory.assert_called_once_with(temperature=0, max_retries=0)
    model.ainvoke.assert_awaited_once()
    report = json.loads(path.read_text())
    assert report["passed"] == 0 and len(report["results"]) == 1
    assert report["results"][0]["error_type"] == "TimeoutError"
    assert "private content" not in path.read_text()
