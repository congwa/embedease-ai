"""验证图存储和业务库分开提交时，重试、接管、超时均不会导致重复或过期外发。"""

from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.complaint_approval import ComplaintApproval
from app.models.complaint_task import ComplaintTask
from app.models.complaint_ticket import ComplaintTicket
from app.models.message import Message
from app.repositories.message import MessageRepository
from app.scheduler.tasks.complaint_patrol import ComplaintPatrolTask
from app.services.complaint import approval_graph
from app.services.complaint.approval_scope import now_utc
from app.services.support.handoff import HandoffService
from app.services.websocket.manager import ws_manager

pytestmark = pytest.mark.anyio
PATH = "/api/v1/support/tickets/ticket/approvals"


async def _propose(fixture, expected=200):
    """按第一版问题单申请物流跟进，图中断不依赖真实模型。"""
    client, _, headers = fixture
    response = await client.post(
        PATH,
        headers=headers["alice"],
        json={
            "topic": "logistics_check",
            "tone": "concise",
            "ticket_version": 1,
            "request_id": str(uuid4()),
        },
    )
    assert response.status_code == expected, response.text
    return response.json()


async def _decide(fixture, item):
    """另一名坐席编辑语气后批准，后续恢复必须沿用该决定。"""
    client, _, headers = fixture
    return await client.post(
        f"{PATH}/{item['id']}/decision",
        headers=headers["bob"],
        json={
            "decision": "edit",
            "tone": "empathetic",
            "ticket_version": 1,
            "thread_id": item["thread_id"],
            "interrupt_id": item["interrupt_id"],
        },
    )


async def test_restore_graph_after_business_interruption(approval_client, monkeypatch):
    """模拟图已保存回执而进程在业务提交前退出，租约到期后只补一条消息。"""
    client, sessions, headers = approval_client
    item = await _propose(approval_client)
    resume = approval_graph.resume_approval

    async def disconnect(*args):
        """模拟断电，保留未释放的业务租约和已完成的图。"""
        await resume(*args)
        raise ConnectionError("worker stopped")

    monkeypatch.setattr(approval_graph, "resume_approval", disconnect)
    with pytest.raises(ConnectionError, match="worker stopped"):
        await _decide(approval_client, item)
    monkeypatch.setattr(approval_graph, "resume_approval", resume)
    retry = f"{PATH}/{item['id']}/retry"
    assert (await client.post(retry, headers=headers["bob"])).status_code == 409
    async with sessions.begin() as db:
        row = await db.get(ComplaintApproval, item["id"])
        assert row.status == "processing" and row.final_tone == "empathetic"
        assert await db.scalar(select(Message)) is None
        row.lease_until = now_utc() - timedelta(seconds=1)
    assert (await client.post(retry, headers=headers["alice"])).status_code == 409
    response = await client.post(retry, headers=headers["bob"])
    assert response.status_code == 200
    assert response.json()["final_text"] == item["previews"]["empathetic"]
    assert (await client.post(retry, headers=headers["bob"])).status_code == 409
    assert (await _decide(approval_client, item)).json()["message_id"] == item["id"]
    async with sessions.begin() as db:
        repo = MessageRepository(db)
        messages = await repo.get_undelivered_messages("chat", "user")
        assert [m.id for m in messages] == [item["id"]]
        await repo.mark_as_delivered([item["id"]])
        assert not await repo.get_undelivered_messages("chat", "user")
    assert ws_manager.send_to_role.await_count == 2


async def test_timeout_recovers_original_thread(approval_client, monkeypatch):
    """创建中断后丢失响应，重试不产生第二个中断。"""
    client, sessions, headers = approval_client
    original = approval_graph.open_approval
    recorded = {}

    async def timeout(*args):
        """第一个调用完成检查点写入，但网络层无可用回执。"""
        recorded.update(await original(*args))
        raise TimeoutError

    monkeypatch.setattr(approval_graph, "open_approval", timeout)
    await _propose(approval_client, 503)
    item = (await client.get(PATH, headers=headers["alice"])).json()["items"][0]
    assert item["can_retry"] and item["status"] == "preparing"
    monkeypatch.setattr(approval_graph, "open_approval", original)
    response = await client.post(f"{PATH}/{item['id']}/retry", headers=headers["alice"])
    assert response.json()["interrupt_id"] == recorded["interrupt_id"]
    async with sessions() as db:
        assert (await db.scalars(select(ComplaintApproval))).one().status == "pending"


@pytest.mark.parametrize("change", ["expired", "version", "takeover", "review", "risk", "template"])
async def test_revalidate_after_checkpoint(approval_client, monkeypatch, change):
    """图等待期间可独立更新业务表。即便图已批准，外发前也必须校验最新状态。"""
    client, sessions, headers = approval_client
    item = await _propose(approval_client)
    original = approval_graph.resume_approval

    async def intervene(*args):
        """在两个存储的提交之间模拟真实的状态变化。"""
        result = await original(*args)
        async with sessions() as db:
            ticket = await db.get(ComplaintTicket, "ticket")
            row = await db.get(ComplaintApproval, item["id"])
            match change:
                case "version":
                    ticket.version += 1
                case "expired":
                    row.expires_at = now_utc() - timedelta(seconds=1)
                case "takeover":
                    handoff = HandoffService(db)
                    await handoff.start_handoff("chat", operator="agent")
                    await handoff.end_handoff("chat", operator="agent")
                case "review":
                    task = await db.get(ComplaintTask, "task")
                    task.review_status = "rejected"
                case "risk":
                    ticket.risk_level = "high"
                case "template":
                    row.previews = {**row.previews, "empathetic": "替换后的文案"}
            await db.commit()
        return result

    monkeypatch.setattr(approval_graph, "resume_approval", intervene)
    assert (await _decide(approval_client, item)).status_code == 409
    page = (await client.get(PATH, headers=headers["bob"])).json()
    assert page["items"][0]["status"] == ("expired" if change == "expired" else "cancelled")
    async with sessions() as db:
        assert await db.scalar(select(Message)) is None
    ws_manager.send_to_role.assert_not_awaited()


async def test_patrol_expires_without_approval(approval_client, monkeypatch):
    """定时任务不在线时也立即拒绝过期操作，巡查只固化过期状态。"""
    _, sessions, _ = approval_client
    item = await _propose(approval_client)
    async with sessions.begin() as db:
        row = await db.get(ComplaintApproval, item["id"])
        row.expires_at = now_utc() - timedelta(seconds=1)
    assert (await _decide(approval_client, item)).status_code == 409
    monkeypatch.setattr(settings, "COMPLAINT_PATROL_ENABLED", True)
    monkeypatch.setattr(
        "app.scheduler.tasks.complaint_patrol.PatrolService.run_patrol", AsyncMock(return_value=[])
    )
    await ComplaintPatrolTask().run()
    async with sessions() as db:
        assert (await db.get(ComplaintApproval, item["id"])).status == "expired"
        assert await db.scalar(select(Message)) is None


async def test_notification_failure_keeps_receipt(approval_client, monkeypatch):
    """推送失败时保留离线消息，不因重复批准再试一次外发。"""
    _, sessions, _ = approval_client
    item = await _propose(approval_client)
    monkeypatch.setattr(ws_manager, "send_to_role", AsyncMock(side_effect=ConnectionError))
    for _ in range(2):
        assert (await _decide(approval_client, item)).json()["status"] == "sent"
    assert ws_manager.send_to_role.await_count == 2
    async with sessions() as db:
        assert not (await db.scalars(select(Message))).one().is_delivered


async def test_approved_text_cannot_be_edited_in_chat(approval_client):
    """客服普通消息仍能修改，已经过两人审批的消息不能绕过复核改写。"""
    _, sessions, _ = approval_client
    item = await _propose(approval_client)
    response = await _decide(approval_client, item)
    assert response.status_code == 200
    async with sessions.begin() as db:
        repo = MessageRepository(db)
        assert await repo.edit_message(item["id"], "任意文案", "agent") is None
        assert (await db.get(Message, item["id"])).content == response.json()["final_text"]
        await repo.create(
            Message(id="manual", conversation_id="chat", role="human_agent", content="普通回复")
        )
        assert (await repo.edit_message("manual", "已更正", "agent")).content == "已更正"
