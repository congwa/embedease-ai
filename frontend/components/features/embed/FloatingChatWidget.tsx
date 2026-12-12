"use client";

import { useRef, useState, useSyncExternalStore } from "react";
import { usePathname } from "next/navigation";
import { MessageCircle, X, Trash2, Minus } from "lucide-react";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { EmbedChatContent } from "./EmbedChatContent";
import { useChatStore, useConversationStore, useUserStore } from "@/stores";

interface FloatingChatWidgetProps {
  className?: string;
}

const BUBBLE_SIZE = 56;
const EDGE_MARGIN = 16;
const SNAP_THRESHOLD = 24;
// 贴边时的长条尺寸：左右 20×80， 上下 80×20
const BAR_SHORT = 20;
const BAR_LONG = 80;
const PANEL_WIDTH = 380;
const PANEL_HEIGHT = 500;

const clamp = (value: number, min: number, max: number) => Math.max(min, Math.min(value, max));

type DockEdge = "left" | "right" | "top" | "bottom" | null;
type BubblePosition = { x: number; y: number; edge: DockEdge };

/** 订阅视口实际大小，使定位在水合后生效，缩放时保留已选的吸附边。 */
function subscribeViewport(notify: () => void) {
  window.addEventListener("resize", notify);
  return () => window.removeEventListener("resize", notify);
}

/** 拖动结束时只在距离最近的边缘吸附。 */
function snapEdge(x: number, y: number, width: number, height: number): DockEdge {
  const distances = [x, width - x - BUBBLE_SIZE, y, height - y - BUBBLE_SIZE];
  const nearest = Math.min(...distances);
  if (nearest > SNAP_THRESHOLD) return null;
  return (["left", "right", "top", "bottom"] as const)[distances.indexOf(nearest)];
}

/** 只在首页展示演示入口，避免遮挡独立聊天、管理后台和客服工作台。 */
export function FloatingChatWidget(props: FloatingChatWidgetProps) {
  const pathname = usePathname();
  return pathname === "/" ? <ChatBubble {...props} /> : null;
}

/** 首次打开时才初始化访客，所有聊天操作沿用主站的会话与时间线。 */
function ChatBubble({ className }: FloatingChatWidgetProps) {
  const viewportWidth = useSyncExternalStore(subscribeViewport, () => window.innerWidth, () => 0);
  const viewportHeight = useSyncExternalStore(subscribeViewport, () => window.innerHeight, () => 0);
  const [isOpen, setIsOpen] = useState(false);
  const [isDragging, setIsDragging] = useState(false);
  const [position, setPosition] = useState<BubblePosition | null>(null);
  const drag = useRef<{ id: number; x: number; y: number; offsetX: number; offsetY: number } | null>(null);
  const didDrag = useRef(false);
  const initializing = useRef(false);
  const sending = useRef(false);

  // 从 Store 获取状态
  const isUserLoading = useUserStore((s) => s.isLoading);
  const initUser = useUserStore((s) => s.initUser);

  const timeline = useChatStore((s) => s.timelineState.timeline);
  const isStreaming = useChatStore((s) => s.isStreaming);
  const error = useChatStore((s) => s.error);
  const sendMessageToStore = useChatStore((s) => s.sendMessage);
  const abortStream = useChatStore((s) => s.abortStream);
  const clearConversation = useConversationStore((s) => s.clearCurrentConversation);

  if (!viewportWidth || !viewportHeight) return null;

  /** 初始化和首条消息的请求都可能跨帧；快速点击只能发起一次。 */
  function toggleOpen() {
    if (!isOpen && !initializing.current) {
      initializing.current = true;
      void initUser().finally(() => {
        initializing.current = false;
      });
    }
    setIsOpen((prev) => !prev);
  }

  /** Store 在首条消息中自动创建会话，避免组件额外创建空会话。 */
  async function handleSendMessage(content: string) {
    if (sending.current || isStreaming) return;
    sending.current = true;
    try {
      await sendMessageToStore(content);
    } finally {
      sending.current = false;
    }
  }

  /** 清空只解除当前会话，直到用户再次发送才创建下一轮。 */
  function handleClearChat() {
    if (isStreaming) abortStream();
    clearConversation();
  }

  /** 用指针捕获同时支持鼠标与触屏，拖动期间离开气泡仍能收到释放事件。 */
  function startDrag(event: React.PointerEvent<HTMLButtonElement>) {
    if (event.button !== 0 || !event.isPrimary) return;
    const rect = event.currentTarget.getBoundingClientRect();
    event.currentTarget.setPointerCapture(event.pointerId);
    drag.current = {
      id: event.pointerId, x: event.clientX, y: event.clientY,
      offsetX: event.clientX - rect.left, offsetY: event.clientY - rect.top,
    };
    didDrag.current = false;
  }

  /** 点击不影响定位；一旦开始拖动，从吸附状态还原为圆形。 */
  function moveDrag(event: React.PointerEvent<HTMLButtonElement>, released: boolean) {
    const start = drag.current;
    if (!start || start.id !== event.pointerId) return;
    if (released) drag.current = null;
    if (!didDrag.current && Math.hypot(event.clientX - start.x, event.clientY - start.y) < 4) return;
    didDrag.current = true;
    setIsDragging(!released);
    const x = clamp(event.clientX - start.offsetX, 0, viewportWidth - BUBBLE_SIZE);
    const y = clamp(event.clientY - start.offsetY, 0, viewportHeight - BUBBLE_SIZE);
    setPosition({ x, y, edge: released ? snapEdge(x, y, viewportWidth, viewportHeight) : null });
  }

  const edge = position?.edge;
  const isVerticalDock = edge === "left" || edge === "right";
  const isDocked = !!edge;
  const bubbleWidth = isDocked ? (isVerticalDock ? BAR_SHORT : BAR_LONG) : BUBBLE_SIZE;
  const bubbleHeight = isDocked ? (isVerticalDock ? BAR_LONG : BAR_SHORT) : BUBBLE_SIZE;
  const maxX = viewportWidth - bubbleWidth;
  const maxY = viewportHeight - bubbleHeight;
  const x = edge === "right" ? maxX : edge === "left" ? 0 : clamp(position?.x ?? maxX - EDGE_MARGIN, 0, maxX);
  const y = edge === "bottom" ? maxY : edge === "top" ? 0 : clamp(position?.y ?? maxY - EDGE_MARGIN, 0, maxY);
  const panelWidth = Math.min(PANEL_WIDTH, viewportWidth - 2 * EDGE_MARGIN);
  const panelHeight = Math.min(PANEL_HEIGHT, viewportHeight - 2 * EDGE_MARGIN);
  const above = y - panelHeight - 12;
  const panelY = above < EDGE_MARGIN ? y + bubbleHeight + 12 : above;

  return (
    <>
      {/* 聊天面板 */}
      {isOpen && (
        <div
          className="fixed z-50 flex flex-col overflow-hidden rounded-2xl border border-zinc-200 bg-white shadow-2xl transition-all dark:border-zinc-700 dark:bg-zinc-900"
          style={{
            width: panelWidth,
            height: panelHeight,
            left: clamp(x, EDGE_MARGIN, viewportWidth - panelWidth - EDGE_MARGIN),
            top: clamp(panelY, EDGE_MARGIN, viewportHeight - panelHeight - EDGE_MARGIN),
          }}
        >
          {/* 头部 */}
          <div className="flex h-12 shrink-0 items-center justify-between border-b border-zinc-200 bg-zinc-50 px-4 dark:border-zinc-700 dark:bg-zinc-800">
            <div className="flex items-center gap-2">
              <div className="flex h-7 w-7 items-center justify-center rounded-full bg-orange-500/10">
                <span className="text-sm">🛒</span>
              </div>
              <span className="text-sm font-medium text-zinc-900 dark:text-zinc-100">
                商品推荐助手
              </span>
            </div>
            <div className="flex items-center gap-1">
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                onClick={handleClearChat}
                title="清空对话"
                disabled={isUserLoading}
              >
                <Trash2 className="h-4 w-4" />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7"
                onClick={toggleOpen}
                title="收起"
              >
                <Minus className="h-4 w-4" />
              </Button>
            </div>
          </div>

          {/* 聊天内容 */}
          <EmbedChatContent
            timeline={timeline}
            isStreaming={isStreaming}
            isLoading={isUserLoading}
            error={error}
            onSendMessage={handleSendMessage}
            onAbortStream={abortStream}
          />
        </div>
      )}

      {/* 悬浮气泡 */}
      <Button
        variant="ghost"
        size="icon"
        aria-label={isOpen ? "收起聊天" : "打开聊天"}
        aria-expanded={isOpen}
        onClick={(event) => {
          if (event.detail === 0 || !didDrag.current) toggleOpen();
        }}
        onPointerDown={startDrag}
        onPointerMove={(event) => moveDrag(event, false)}
        onPointerUp={(event) => moveDrag(event, true)}
        onLostPointerCapture={() => {
          drag.current = null;
          setIsDragging(false);
        }}
        className={cn(
          "fixed z-50 touch-none shadow-lg transition-all",
          "flex items-center justify-center p-0",
          isDocked ? "rounded-lg" : "rounded-full",
          isOpen
            ? "bg-zinc-600 hover:bg-zinc-700 text-white"
            : "bg-orange-500 hover:bg-orange-600 text-white",
          className
        )}
        style={{
          left: x,
          top: y,
          width: bubbleWidth,
          height: bubbleHeight,
          cursor: isDragging ? "grabbing" : "grab",
          transform: isDragging ? "scale(1.05)" : "scale(1)",
          transition: isDragging
            ? "none"
            : "left 120ms ease, top 120ms ease, transform 120ms ease, width 120ms ease, height 120ms ease",
        }}
      >
        {isOpen ? (
          <X className="h-5 w-5" />
        ) : (
          <MessageCircle className="h-5 w-5" />
        )}
      </Button>
    </>
  );
}
