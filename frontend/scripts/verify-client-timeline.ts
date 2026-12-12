/** 用同一 SDK 客户端并发消费两条客服时间线，确保取消、报错和退出都只结束原会话。 */
import assert from "node:assert/strict";
import { ChatClient } from "../packages/chat-sdk/src/client/sse-client";

/** 使用独立的合成 SSE 流，手动控制中断时机，无需模型或外部网络。 */
async function verifyIndependentStreams() {
  const client = new ChatClient({ baseUrl: "https://test.invalid" });
  const original = globalThis.fetch;
  const signals = new Map<string, AbortSignal>();
  const cancelled = new Set<string>();
  const open = (id: string) =>
    client.streamWithTimeline({ conversation_id: id, user_id: "user", message: "你好" });

  globalThis.fetch = async (_, options) => {
    const id = JSON.parse(String(options?.body)).conversation_id as string;
    const signal = options?.signal;
    assert.ok(signal);
    signals.set(id, signal);
    if (id === "failed") return new Response("service failed", { status: 503 });
    return new Response(new ReadableStream({
      start(stream) {
        const frame = JSON.stringify({ type: "meta.start", conversation_id: id, payload: {} });
        stream.enqueue(new TextEncoder().encode(`data: ${frame}\n\n`));
        signal.addEventListener("abort", () => stream.error(signal.reason), { once: true });
      },
      cancel() {
        cancelled.add(id);
      },
    }));
  };

  try {
    const first = open("first");
    const second = open("second");
    assert.equal((await first.events.next()).value?.conversation_id, "first");
    assert.equal((await second.events.next()).value?.conversation_id, "second");
    first.abort();
    assert.equal(signals.get("first")?.aborted, true);
    assert.equal(signals.get("second")?.aborted, false);
    assert.equal((await first.events.next()).done, true);
    assert.equal(first.getTimeline().activeTurn.isStreaming, false);
    assert.ok(!first.getTimeline().timeline.some((item) => item.type === "waiting"));
    assert.equal(second.getTimeline().activeTurn.isStreaming, true);
    client.abort();
    assert.equal((await second.events.next()).done, true);

    const early = open("early");
    early.abort();
    assert.equal((await early.events.next()).done, true);
    assert.equal(signals.has("early"), false);
    assert.equal(early.getTimeline().activeTurn.isStreaming, false);

    const exit = open("exit");
    await exit.events.next();
    await exit.events.return();
    assert.ok(cancelled.has("exit"));
    assert.equal(exit.getTimeline().activeTurn.isStreaming, false);

    const failed = open("failed");
    await assert.rejects(failed.events.next(), /service failed/);
    assert.equal(failed.getTimeline().activeTurn.isStreaming, false);
  } finally {
    globalThis.fetch = original;
  }
}

verifyIndependentStreams().then(() => console.log("聊天 SDK 并发会话取消和结束状态检查通过"));
