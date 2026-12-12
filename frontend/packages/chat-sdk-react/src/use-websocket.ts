/**
 * useWebSocket Hook
 *
 * WebSocket 连接管理 Hook
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  createUserWebSocketManager,
  createAgentWebSocketManager,
  type WebSocketManager,
  type ConnectionState,
  type WSMessage,
} from "@embedease/chat-sdk";

export interface UseWebSocketOptions {
  /** WebSocket 基础 URL */
  baseUrl?: string;

  /** 会话 ID */
  conversationId: string | null;

  /** 用户/客服 ID */
  userId: string | null;

  /** 是否启用 */
  enabled?: boolean;

  /** 角色类型 */
  role?: "user" | "agent";

  /** 消息处理器 */
  onMessage?: (message: WSMessage) => void;

  /** 状态变更处理器 */
  onStateChange?: (state: ConnectionState, prevState: ConnectionState) => void;

  /** 错误处理器 */
  onError?: (error: Error) => void;
}

export interface UseWebSocketReturn {
  /** 连接状态 */
  connectionState: ConnectionState;

  /** 是否已连接 */
  isConnected: boolean;

  /** 连接 ID */
  connectionId: string | null;

  /** 发送消息 */
  sendMessage: (action: string, payload: Record<string, unknown>) => string;

  /** 手动重连 */
  reconnect: () => void;

  /** 断开连接 */
  disconnect: () => void;
}

function getWebSocketBaseUrl(): string {
  if (typeof window === "undefined") return "";

  const envUrl = process.env.NEXT_PUBLIC_WS_URL;
  if (envUrl) return envUrl;

  if (process.env.NODE_ENV === "development") {
    return "ws://127.0.0.1:8000";
  }

  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}`;
}

export function useWebSocket(options: UseWebSocketOptions): UseWebSocketReturn {
  const {
    baseUrl,
    conversationId,
    userId,
    enabled = true,
    role = "user",
    onMessage,
    onStateChange,
    onError,
  } = options;

  // 登录身份、会话或开关变化时，在新连接建立前不能显示上一条连接的 ID。
  const target = useMemo(
    () => enabled && conversationId && userId
      ? { baseUrl, conversationId, userId, role }
      : null,
    [baseUrl, conversationId, userId, enabled, role]
  );
  type Target = NonNullable<typeof target>;
  const managerRef = useRef<{ target: Target; manager: WebSocketManager } | null>(null);
  const [snapshot, setSnapshot] = useState<{
    target: Target;
    state: ConnectionState;
    id: string | null;
  } | null>(null);

  // 刷新回调无需断开当前会话。
  const callbacksRef = useRef({ onMessage, onStateChange, onError });
  useEffect(() => {
    callbacksRef.current = { onMessage, onStateChange, onError };
  }, [onMessage, onStateChange, onError]);

  useEffect(() => {
    if (!target) return;
    const wsUrl = target.baseUrl || getWebSocketBaseUrl();
    const createManager = target.role === "agent"
      ? createAgentWebSocketManager
      : createUserWebSocketManager;
    const manager = createManager(wsUrl, target.conversationId, target.userId);
    managerRef.current = { target, manager };

    const unsubscribeMessage = manager.onMessage((msg) => {
      if (msg.action === "system.connected") {
        setSnapshot({ target, state: manager.getState(), id: manager.getConnectionId() });
      }
      callbacksRef.current.onMessage?.(msg);
    });
    const unsubscribeState = manager.onStateChange((state, previous) => {
      setSnapshot({ target, state, id: manager.getConnectionId() });
      callbacksRef.current.onStateChange?.(state, previous);
    });
    const unsubscribeError = manager.onError((error) => callbacksRef.current.onError?.(error));
    manager.connect();

    return () => {
      unsubscribeMessage();
      unsubscribeState();
      unsubscribeError();
      manager.destroy();
      managerRef.current = null;
    };
  }, [target]);

  // 旧页面保留的回调不能把消息发到新连接。
  const getManager = useCallback(() => {
    const current = managerRef.current;
    return current?.target === target ? current.manager : null;
  }, [target]);
  const sendMessage = useCallback(
    (action: string, payload: Record<string, unknown>) => getManager()?.send(action, payload) ?? "",
    [getManager]
  );
  const reconnect = useCallback(() => {
    const manager = getManager();
    manager?.disconnect();
    manager?.connect();
  }, [getManager]);
  const disconnect = useCallback(() => getManager()?.disconnect(), [getManager]);

  const current = snapshot?.target === target ? snapshot : null;
  const connectionState = current?.state ?? "disconnected";
  return {
    connectionState,
    isConnected: connectionState === "connected",
    connectionId: current?.id ?? null,
    sendMessage,
    reconnect,
    disconnect,
  };
}
