/** 回放客诉实际事件顺序，验证主站两种适配器的引用归属和历史重签。无需模型或后端。 */
import assert from "node:assert/strict";
import { LegacyTimelineManager } from "../lib/chat-adapter/legacy-adapter";
import { NewTimelineManager } from "../lib/chat-adapter/new-adapter";
import { parseCitations } from "../lib/chat-citations";
import type { ChatEvent, ChatEventType } from "../types/chat";

const source = {
  label: "S1",
  title: "发货规则",
  excerpt: "订单的发货期限以订单页为准。",
  source_url:
    "/api/v1/knowledge/citations/8c4826bb-1d3c-5f63-aa50-505a913a81c8?token=test.sig",
};
const content = "请查看发货规则 [S1]";

for (const Manager of [NewTimelineManager, LegacyTimelineManager]) {
  const manager = new Manager();
  let seq = 0;
  /** 与服务端一致，每轮消息用 meta.start 将本地 ID 替换为助手消息 ID。 */
  function send(
    type: ChatEventType,
    payload: Record<string, unknown>,
    id = "answer",
  ) {
    manager.dispatch({
      v: 1,
      id: String(++seq),
      seq,
      ts: Date.now(),
      conversation_id: "case",
      message_id: id,
      type,
      payload,
    } as ChatEvent);
  }
  /** 检查来源所在的具体模型调用，避免串到前一轮或前一个工具调用。 */
  function citations() {
    return manager
      .getState()
      .timeline.filter((item) => item.type === "llm.call.cluster")
      .map((item) => item.citations ?? []);
  }

  manager.startAssistantTurn("local");
  send("meta.start", { assistant_message_id: "answer" });
  send("llm.call.start", {});
  send("llm.call.end", {});
  send("llm.call.start", {});
  send("assistant.delta", { delta: content });
  send("llm.call.end", {});
  send("assistant.citations", { items: [source, source] });
  assert.deepEqual(citations(), [[], parseCitations([source])]);
  send("assistant.final", { content, citations: [source] });
  assert.deepEqual(
    citations().map((items) => items.length),
    [0, 1],
  );
  send("complaint.review.passed", { status: "passed" });
  send("complaint.ticket.updated", { ticket: { status: "in_progress" } });
  const review = manager.getState().timeline.find((item) => item.type === "complaint.event");
  assert.equal(review?.ticketStatus, "in_progress");
  manager.endTurn();

  manager.startAssistantTurn("next");
  send("llm.call.start", {}, "next");
  send("assistant.delta", { delta: content }, "next");
  send("llm.call.end", {}, "next");
  send("assistant.citations", { items: [source] });
  assert.deepEqual(
    citations().map((items) => items.length),
    [0, 1, 0],
  );
  send("assistant.final", { content, citations: [source] }, "next");
  assert.equal(citations()[2][0].source_url, source.source_url);

  const updated = {
    ...source,
    source_updated: true,
    source_url: source.source_url + "2",
  };
  manager.initFromHistory([
    {
      id: "user",
      role: "user",
      content,
      extra_metadata: { citations: [source] },
    },
    {
      id: "answer",
      role: "assistant",
      content,
      extra_metadata: { citations: [updated] },
    },
    {
      id: "next",
      role: "assistant",
      content,
      extra_metadata: { citations: [{ ...source, deleted: true }] },
    },
    { id: "plain", role: "assistant", content },
  ]);
  const [latest, deleted, plain] = citations();
  assert.equal(latest[0].source_url, updated.source_url);
  assert.equal(latest[0].excerpt, null);
  assert.equal(deleted[0].source_url, null);
  assert.equal(deleted[0].excerpt, null);
  assert.deepEqual(plain, []);
}

for (const url of [
  "https://example.org" + source.source_url,
  "//example.org" + source.source_url,
  source.source_url + "&original=true",
  source.source_url.replace("?token=", "/../?token="),
  "/api/v1/admin",
]) {
  assert.equal(
    parseCitations([{ ...source, source_url: url }])[0].source_url,
    null,
  );
}
assert.deepEqual(
  parseCitations([null, {}, { ...source, label: "internal" }]),
  [],
);
console.log("新旧聊天适配器的引用归属、历史重签及路径限制检查通过");
