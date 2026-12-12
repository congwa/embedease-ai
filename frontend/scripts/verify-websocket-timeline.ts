/** 在可控时钟下重放断网、恢复和手动断开，确保每个会话只有一条可用连接。 */
import assert from "node:assert/strict";
import { mock } from "node:test";
import { createUserWebSocketManager } from "../packages/chat-sdk/src/client/websocket";

const network = new EventTarget();
const sockets: TestSocket[] = [];

/** 仅替换传输层，由测试决定打开、身份回执和关闭时机。 */
class TestSocket {
  static CONNECTING = 0;
  static OPEN = 1;

  readyState = TestSocket.CONNECTING;
  sent: string[] = [];
  onopen?: () => void;
  onmessage?: (event: { data: string }) => void;
  onclose?: (event: { code: number }) => void;

  constructor() {
    sockets.push(this);
  }

  /** 按真实协议先进入已连接状态，再接收连接 ID。 */
  open(id: string) {
    this.readyState = TestSocket.OPEN;
    this.onopen?.();
    this.onmessage?.({
      data: JSON.stringify({ action: "system.connected", payload: { connection_id: id } }),
    });
  }

  /** 用消息 ID 核对离线重发次数。 */
  send(text: string) {
    assert.equal(this.readyState, TestSocket.OPEN);
    this.sent.push(JSON.parse(text).id);
  }

  /** 客户端清理连接时应先解除回调，服务端掉线则应触发重连。 */
  close(code: number) {
    this.readyState = 3;
    this.onclose?.({ code });
  }
}

const originalWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
const originalSocket = Object.getOwnPropertyDescriptor(globalThis, "WebSocket");
Object.defineProperty(globalThis, "window", { configurable: true, value: network });
Object.defineProperty(globalThis, "WebSocket", { configurable: true, value: TestSocket });
mock.timers.enable({ apis: ["setTimeout", "setInterval"] });

const manager = createUserWebSocketManager("wss://chat.invalid", "demo", "user");
try {
  network.dispatchEvent(new Event("online"));
  assert.equal(sockets.length, 0, "尚未发起连接时不应自行上线");
  manager.connect();
  sockets[0].open("first");
  sockets[0].close(1006);
  assert.equal(manager.getState(), "reconnecting");
  assert.equal(manager.getConnectionId(), null);
  const queued = manager.send("client.message", { content: "等待恢复" });

  // 浏览器比退避计时器先恢复。旧定时器触发时间到达后，已恢复的连接仍须唯一。
  mock.timers.tick(200);
  network.dispatchEvent(new Event("online"));
  sockets[1].open("second");
  mock.timers.tick(1000);
  assert.equal(sockets.length, 2, "网络恢复后不应再创建重复连接");
  assert.equal(manager.isConnected(), true);
  assert.equal(manager.getConnectionId(), "second");
  assert.deepEqual(sockets[1].sent, [queued]);

  // 手动 connect 同样会提前结束退避，但没有网络事件时仍会按时重连。
  sockets[1].close(1006);
  manager.connect();
  sockets[2].open("manual");
  mock.timers.tick(1000);
  assert.equal(sockets.length, 3);
  sockets[2].close(1006);
  mock.timers.tick(999);
  assert.equal(sockets.length, 3);
  mock.timers.tick(1);
  sockets[3].open("automatic");
  assert.equal(manager.getConnectionId(), "automatic");

  network.dispatchEvent(new Event("offline"));
  assert.equal(manager.getState(), "disconnected");
  network.dispatchEvent(new Event("online"));
  sockets[4].open("online");
  manager.disconnect();
  network.dispatchEvent(new Event("offline"));
  network.dispatchEvent(new Event("online"));
  mock.timers.tick(3000);
  assert.equal(sockets.length, 5, "主动断开后必须等到显式 connect");
  assert.equal(manager.getConnectionId(), null);

  // 状态订阅者可以在收到重连通知时立即退出会话。
  manager.connect();
  sockets[5].open("resumed");
  manager.onStateChange((state) => {
    if (state === "reconnecting") manager.disconnect();
  });
  sockets[5].close(1006);
  mock.timers.tick(1000);
  assert.equal(sockets.length, 6);
  assert.equal(manager.getState(), "disconnected");
  assert.ok(sockets.every((socket) => socket.readyState === 3));
} finally {
  manager.destroy();
  mock.timers.reset();
  for (const [name, original] of [["window", originalWindow], ["WebSocket", originalSocket]] as const) {
    if (original) Object.defineProperty(globalThis, name, original);
    else Reflect.deleteProperty(globalThis, name);
  }
}
console.log("WebSocket 重连、离线消息和主动断开检查通过");
