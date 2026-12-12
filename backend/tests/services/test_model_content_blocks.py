"""验证非流式业务入口只读取 LangChain 正文，忽略推理块内的干扰信息。"""

from unittest.mock import AsyncMock, Mock, patch

import pytest
from langchain_core.messages import AIMessage

from app.core.config import settings
from app.schemas.agent import RoutingPolicy, SubAgentConfig
from app.schemas.skill import SkillGenerateRequest
from app.services.agent.core.intent import IntentClassifier
from app.services.crawler.page_parser import PageParser
from app.services.memory.fact_memory import FactMemoryService
from app.services.memory.graph_memory import KnowledgeGraphManager
from app.services.memory.models import Fact, MemoryAction
from app.services.skill.generator import SkillGenerator


def block_reply(text: str) -> AIMessage:
    """把正文拆成两块，防止业务代码只读首块或把推理也当 JSON。"""
    return AIMessage(
        content=[
            {"type": "reasoning", "reasoning": '{"facts": ["干扰项"]}'},
            {"type": "text", "text": text[:3]},
            {"type": "text", "text": text[3:]},
        ]
    )


@pytest.mark.anyio
async def test_fact_extraction_and_update_read_text_blocks():
    """记忆抽取与修改应使用同一段正文，并将短编号映射回原记忆。"""
    model = Mock(
        ainvoke=AsyncMock(
            side_effect=[
                block_reply('{"facts":["预算 500 元"]}'),
                block_reply('{"action":"UPDATE","target_id":"12345678"}'),
            ]
        )
    )
    service = FactMemoryService()
    prior = Fact(id="12345678-ab", user_id="u", content="预算 300 元", hash="test")
    with (
        patch.object(settings, "MEMORY_FACT_ENABLED", True),
        patch.object(service, "_get_memory_model", return_value=model),
    ):
        facts = await service.extract_facts("u", [{"role": "user", "content": "预算 500 元"}])
        assert facts == ["预算 500 元"]
        assert await service.decide_action("u", facts[0], [prior]) == (
            MemoryAction.UPDATE,
            prior.id,
        )


@pytest.mark.anyio
async def test_graph_extraction_saves_text_blocks(tmp_path):
    """模拟独立的记忆模型，将实体保存到本轮临时图谱。"""
    graph = KnowledgeGraphManager(str(tmp_path / "graph.jsonl"))
    model = Mock(ainvoke=AsyncMock(return_value=block_reply('{"entities":[{"name":"键盘"}]}')))
    with (
        patch.object(settings, "MEMORY_GRAPH_ENABLED", True),
        patch("app.core.database.get_db_context", side_effect=RuntimeError("无数据库配置")),
        patch("app.core.llm.get_memory_model", return_value=model),
    ):
        assert await graph.extract_and_save("u", [{"role": "user", "content": "想买键盘"}]) == (
            1,
            0,
        )
        assert (await graph.get_entity("键盘")).observations == ["[user:u]"]


@pytest.mark.anyio
async def test_page_parser_reads_product_from_text_blocks():
    """商品页模型的 JSON 可以跨多个块返回。"""
    reply = block_reply('{"is_product_page":true,"product":{"name":"键盘","price":30}}')
    parser = PageParser(llm=Mock(ainvoke=AsyncMock(return_value=reply)))
    found, product, error = await parser.parse_with_llm(
        "<p>键盘 30 元</p>", "https://example.invalid"
    )
    assert found and not error
    assert (product.name, product.price) == ("键盘", 30)


@pytest.mark.anyio
async def test_skill_generation_and_refinement_read_text_blocks():
    """生成和改写技能时都只解析正文中的 JSON。"""
    reply = block_reply(
        '{"name":"导购","description":"根据预算筛选合适的商品","content":"根据用户预算查询商品详情"}'
    )
    with patch(
        "app.services.skill.generator.get_chat_model",
        return_value=Mock(ainvoke=AsyncMock(return_value=reply)),
    ):
        generator = SkillGenerator()
    created = await generator.generate(
        SkillGenerateRequest(description="根据用户的预算和品类筛选合适的商品并附上价格")
    )
    refined = await generator.refine(created.skill.model_dump(), "添加价格")
    assert created.skill.name == refined.skill.name == "导购"


@pytest.mark.anyio
async def test_intent_routing_reads_agent_name_from_text_blocks():
    """意图名称分块时依然能匹配目标助手。"""
    classifier = IntentClassifier(
        RoutingPolicy(type="intent", default_agent="other"),
        [SubAgentConfig(agent_id="shop", name="product")],
    )
    with (
        patch.object(settings, "SUPERVISOR_ENABLED", True),
        patch(
            "app.services.agent.core.intent.get_chat_model",
            return_value=Mock(ainvoke=AsyncMock(return_value=block_reply("product"))),
        ),
    ):
        assert await classifier.classify("帮我挑一个键盘") == "shop"
