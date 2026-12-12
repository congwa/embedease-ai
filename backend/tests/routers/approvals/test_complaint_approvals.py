"""走 HTTP 验证逐项中断、跨坐席复核、消息隐私、并发请求和业务回执。"""

import asyncio
import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.agent import Agent
from app.models.complaint_approval import ComplaintApproval
from app.models.complaint_ticket import ComplaintTicket
from app.models.conversation import Conversation
from app.models.message import Message
from app.schemas.websocket import WSAction, WSRole
from app.services.websocket.manager import ws_manager

pytestmark = pytest.mark.anyio
PATH = "/api/v1/support/tickets/ticket/approvals"
CAPABILITIES = "/api/v1/support/approvals/capabilities"


def proposal(topic="logistics_check"):
    """模拟一次独立的外发申请，重试时使用同一请求编号。"""
    return {"topic": topic, "ticket_version": 1, "request_id": str(uuid4()), "tone": "concise"}


def decision(item, choice="approve", **fields):
    """客户端只能回传服务器分配的动作定位信息及复核选项。"""
    return {
        "ticket_version": item["ticket_version"],
        "thread_id": item["thread_id"],
        "interrupt_id": item["interrupt_id"],
        "decision": choice,
        **fields,
    }


async def test_independent_reviews_and_private_delivery(approval_client):
    """两份草稿可以逆序批准和编辑，普通用户与工作台只收到对应的最终客服消息。"""
    client, sessions, headers = approval_client
    alice, bob = headers["alice"], headers["bob"]
    initial = await client.get(PATH, headers=alice)
    assert initial.headers["cache-control"] == "no-store"
    assert initial.json()["operator"] == "alice"
    templates = {opt["topic"]: opt["previews"] for opt in initial.json()["options"]}
    assert set(templates) == {"logistics_check", "compensation_review"}
    drafts = {}
    for topic, previews in templates.items():
        response = await client.post(PATH, headers=alice, json=proposal(topic))
        assert response.status_code == 200
        draft = drafts[topic] = response.json()
        assert draft["created_by"] == "alice" and draft["status"] == "pending"
        assert draft["draft"] == previews["concise"]
        assert not draft["allowed_decisions"] and not draft["response_schema"]
    assert len({item["thread_id"] for item in drafts.values()}) == 2
    assert len({item["interrupt_id"] for item in drafts.values()}) == 2
    assert all(item["thread_id"] != "chat" for item in drafts.values())
    page = (await client.get(PATH, headers=bob)).json()
    assert page["options"] == []
    assert {row["id"] for row in page["items"]} == {item["id"] for item in drafts.values()}
    for row in page["items"]:
        assert row["allowed_decisions"] == ["approve", "edit", "reject"]
        assert set(row["response_schema"]["discriminator"]["mapping"]) == set(
            row["allowed_decisions"]
        )
    ws_manager.send_to_role.assert_not_awaited()
    ws_manager.send_to_role.return_value = True
    expected = {}
    for topic, choice, fields in [
        ("compensation_review", "edit", {"tone": "empathetic"}),
        ("logistics_check", "approve", {}),
    ]:
        item = drafts[topic]
        url = f"{PATH}/{item['id']}/decision"
        reply = await client.post(url, headers=bob, json=decision(item, choice, **fields))
        assert reply.status_code == 200
        result = reply.json()
        assert result["status"] == "sent" and result["decided_by"] == "bob"
        assert result["decision"] == choice and not result["allowed_decisions"]
        text = templates[topic][fields.get("tone", "concise")]
        assert result["final_text"] == text
        expected[result["message_id"]] = text

    async with sessions() as db:
        stored = (await db.scalars(select(Message))).all()
        assert len(stored) == 2
        assert {msg.id: msg.content for msg in stored} == expected
        for msg in stored:
            assert msg.conversation_id == "chat" and msg.role == "human_agent"
            assert msg.is_delivered and not msg.extra_metadata
    assert ws_manager.send_to_role.await_count == 4
    recipients = set()
    for call in ws_manager.send_to_role.await_args_list:
        conversation, role, event = call.args
        assert conversation == event["conversation_id"] == "chat"
        assert event["action"] == WSAction.SERVER_MESSAGE.value
        payload = event["payload"]
        assert set(payload) <= {"message_id", "content", "role", "created_at", "is_delivered"}
        assert payload["content"] == expected[payload["message_id"]]
        assert payload["role"] == "human_agent"
        recipients.add((role, payload["message_id"]))
    assert recipients == {(role, key) for role in (WSRole.USER, WSRole.AGENT) for key in expected}


async def test_reject_stays_internal_and_allows_new_request(approval_client):
    """驳回原因只存于审批记录，不写聊天、工单时间线或 WebSocket。再次提请生成新中断。"""
    client, sessions, headers = approval_client
    item = (await client.post(PATH, headers=headers["alice"], json=proposal())).json()
    url = f"{PATH}/{item['id']}/decision"
    reason = "内部复核，需再次核对订单"
    body = decision(item, "reject", reason=reason)
    rejection = await client.post(url, headers=headers["bob"], json=body)
    assert rejection.status_code == 200
    result = rejection.json()
    assert result["status"] == "rejected" and result["reason"] == reason
    assert result["message_id"] is None and result["final_text"] is None
    replay = await client.post(url, headers=headers["bob"], json=body)
    assert replay.json() == result
    changed = await client.post(url, headers=headers["bob"], json={**body, "reason": "改写原因"})
    assert changed.status_code == 409
    async with sessions() as db:
        assert await db.scalar(select(Message)) is None
        assert (await db.get(ComplaintApproval, item["id"])).reason == reason
        assert reason not in str((await db.get(ComplaintTicket, "ticket")).timeline)
    another = (await client.post(PATH, headers=headers["alice"], json=proposal())).json()
    assert another["id"] != item["id"] and another["interrupt_id"] != item["interrupt_id"]
    ws_manager.send_to_role.assert_not_awaited()


async def test_operator_scope_and_two_person_rule(approval_client, monkeypatch):
    """身份仅由令牌确定。跨 Agent 不暴露工单，提请人或权限不足的同事无法复核。"""
    client, _, headers = approval_client
    assert (await client.get(CAPABILITIES)).json() == {"enabled": True}
    for auth in [{}, {"Authorization": "Bearer " + "x" * 40}]:
        response = await client.get(PATH, headers=auth)
        assert response.status_code == 401 and response.headers["www-authenticate"] == "Bearer"
    alice, bob, other = headers["alice"], headers["bob"], headers["other"]
    item = (await client.post(PATH, headers=alice, json=proposal())).json()
    url = f"{PATH}/{item['id']}/decision"
    body = decision(item)
    assert (await client.get(PATH, headers=other)).status_code == 404
    assert (await client.post(PATH, headers=other, json=proposal())).status_code == 404
    assert (await client.post(url, headers=other, json=body)).status_code == 404
    assert (await client.post(url, headers=alice, json=body)).status_code == 403
    operators = json.loads(settings.COMPLAINT_APPROVAL_OPERATORS)
    operators[0]["permissions"] = ["decide"]
    operators[1]["permissions"] = ["propose"]
    monkeypatch.setattr(settings, "COMPLAINT_APPROVAL_OPERATORS", json.dumps(operators))
    assert (await client.post(PATH, headers=alice, json=proposal())).status_code == 403
    assert (await client.post(url, headers=bob, json=body)).status_code == 403
    page = (await client.get(PATH, headers=bob)).json()
    assert not page["can_decide"] and page["items"][0]["status"] == "pending"
    assert not page["items"][0]["allowed_decisions"] and not page["items"][0]["response_schema"]
    ws_manager.send_to_role.assert_not_awaited()


async def test_invalid_operator_configuration_disables_approvals(approval_client, monkeypatch):
    """空配置、无效配置、重复身份和重复令牌都不能启用审批接口。"""
    client, _, headers = approval_client
    first, second, _ = json.loads(settings.COMPLAINT_APPROVAL_OPERATORS)
    for raw in [
        "",
        "invalid",
        json.dumps([first, {**second, "name": first["name"]}]),
        json.dumps([first, {**second, "sha256": first["sha256"]}]),
    ]:
        monkeypatch.setattr(settings, "COMPLAINT_APPROVAL_OPERATORS", raw)
        assert (await client.get(CAPABILITIES)).json() == {"enabled": False}
        assert (await client.get(PATH, headers=headers["alice"])).status_code == 404


async def test_reused_request_id_after_reassignment(approval_client):
    """转交其他店铺后，旧请求编号不能暴露历史审批或触发数据库唯一键冲突。"""
    client, sessions, headers = approval_client
    request = proposal()
    initial = (await client.post(PATH, headers=headers["alice"], json=request)).json()
    async with sessions.begin() as db:
        db.add(
            Agent(
                id="elsewhere",
                name="其他店铺",
                status="enabled",
                business_domain="complaint",
                system_prompt="另一店铺客诉",
            )
        )
        chat = await db.get(Conversation, "chat")
        chat.agent_id = "elsewhere"
    other = headers["other"]
    assert (await client.get(PATH, headers=headers["alice"])).status_code == 404
    assert (await client.get(PATH, headers=other)).json()["items"] == []
    collision = await client.post(PATH, headers=other, json=request)
    assert collision.status_code == 409
    assert initial["id"] not in collision.text and initial["interrupt_id"] not in collision.text
    fresh = await client.post(PATH, headers=other, json=proposal())
    assert fresh.status_code == 200 and fresh.json()["id"] != initial["id"]
    ws_manager.send_to_role.assert_not_awaited()


async def test_untrusted_fields_and_stale_interrupts(approval_client):
    """客户端不能指定操作者、自由文本、付款、任意工具或旧动作。错误请求不消耗中断。"""
    client, _, headers = approval_client
    alice, bob = headers["alice"], headers["bob"]
    for extra in [
        {"topic": "refund"},
        {"ticket_version": True},
        {"operator": "bob"},
        {"content": "承诺赔付"},
        {"amount": 100},
        {"request_id": "invalid"},
    ]:
        response = await client.post(PATH, headers=alice, json={**proposal(), **extra})
        assert response.status_code == 422
    item = (await client.post(PATH, headers=alice, json=proposal())).json()
    url = f"{PATH}/{item['id']}/decision"
    for extra in [
        {"decision": "respond"},
        {"decision": "reject"},
        {"decision": "reject", "reason": " "},
        {"decision": "reject", "reason": "字" * 501},
        {"decision": "edit"},
        {"decision": "edit", "tone": "concise"},
        {"decision": "edit", "tone": "unknown"},
        {"tone": "empathetic"},
        {"reason": "额外指示"},
        {"operator": "alice"},
        {"edited_action": {"name": "refund"}},
        {"text": "承诺赔付"},
    ]:
        response = await client.post(url, headers=bob, json={**decision(item), **extra})
        assert response.status_code == 422
    for extra in [{"thread_id": "chat"}, {"interrupt_id": "old"}, {"ticket_version": 2}]:
        response = await client.post(url, headers=bob, json={**decision(item), **extra})
        assert response.status_code == 409
    page = (await client.get(PATH, headers=bob)).json()
    assert len(page["items"]) == 1
    assert page["items"][0]["status"] == "pending"
    assert page["items"][0]["interrupt_id"] == item["interrupt_id"]
    ws_manager.send_to_role.assert_not_awaited()


async def test_idempotent_submission_and_competing_decisions(approval_client):
    """并发决定只有一个胜出。重放成功请求仅查看回执，不重复发消息或再次执行图。"""
    client, sessions, headers = approval_client
    alice, bob = headers["alice"], headers["bob"]
    request = proposal()
    item = (await client.post(PATH, headers=alice, json=request)).json()
    assert (await client.post(PATH, headers=alice, json=request)).json() == item
    for operator, body in [
        (bob, request),
        (alice, {**request, "tone": "empathetic"}),
        (alice, proposal()),
    ]:
        assert (await client.post(PATH, headers=operator, json=body)).status_code == 409
    url = f"{PATH}/{item['id']}/decision"
    choices = [decision(item), decision(item, "edit", tone="empathetic")]
    replies = await asyncio.gather(*(client.post(url, headers=bob, json=body) for body in choices))
    statuses = [reply.status_code for reply in replies]
    assert sorted(statuses) == [200, 409]
    winner = statuses.index(200)
    result = replies[winner].json()
    assert result["decision"] == choices[winner]["decision"] and result["status"] == "sent"
    assert (await client.post(url, headers=bob, json=choices[winner])).json() == result
    assert (await client.post(url, headers=bob, json=choices[1 - winner])).status_code == 409
    retry = await client.post(f"{PATH}/{item['id']}/retry", headers=bob)
    assert retry.status_code == 409
    async with sessions() as db:
        assert (await db.scalars(select(ComplaintApproval.id))).all() == [item["id"]]
        assert (await db.scalars(select(Message.id))).all() == [result["message_id"]]
    assert ws_manager.send_to_role.await_count == 2
