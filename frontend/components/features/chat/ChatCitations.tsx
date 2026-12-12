"use client";

/** 回答末尾的原文摘录和按需阅读入口。主站与嵌入窗口共用，原文按纯文本处理。 */
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { loadCitation, type CitationResult } from "@/lib/chat-citations";
import type { ChatCitation } from "@/types/chat";
import styles from "./ChatCitations.module.css";

/** 只在访客主动查看时读取原文。收起时释放正文，再次打开时重新核对访问权限。 */
function Source({
  item,
  apiBaseUrl,
}: {
  item: ChatCitation;
  apiBaseUrl: string;
}) {
  const id = useId();
  const request = useRef<AbortController | null>(null);
  const [view, setView] = useState<{
    path: string;
    result: CitationResult | { status: "loading" | "closed" };
    updated?: boolean;
    title?: string;
  }>();
  const current = view?.path === item.source_url ? view : undefined;
  const result = current?.result;
  const loading = result?.status === "loading";
  const updated = item.source_updated || current?.updated;
  const title = current?.title || item.title;
  const document = result?.status === "ready" ? result : null;

  useEffect(() => () => request.current?.abort(), [item.source_url]);

  /** 原文可能在消息发出后刚刚被修订，重新读取时一并移除过期摘录。 */
  async function toggleSource() {
    if (!item.source_url) return;
    if (document && current) {
      setView({ ...current, result: { status: "closed" } });
      return;
    }
    const controller = new AbortController();
    request.current = controller;
    const path = item.source_url;
    setView({ ...current, path, result: { status: "loading" } });
    const response = await loadCitation(apiBaseUrl, path, controller.signal);
    if (controller.signal.aborted) return;
    setView({
      path,
      result: response,
      updated: updated || (response.status === "ready" && response.updated),
      title: response.status === "ready" ? response.title : title,
    });
  }

  const gone = item.deleted || result?.status === "gone";
  const expired = result?.status === "expired";
  return (
    <li>
      <div className={styles.heading}>
        <strong>
          [{item.label}] {gone ? "原文已删除或不可用" : title}
        </strong>
        {!gone && !expired && item.source_url && (
          <Button
            type="button"
            variant="link"
            size="xs"
            className={styles.action}
            aria-expanded={!!document}
            aria-controls={id}
            onClick={toggleSource}
            disabled={loading}
          >
            {loading
              ? "读取中…"
              : document
                ? "收起原文"
                : result?.status === "error"
                  ? "重试"
                  : "查看原文"}
          </Button>
        )}
      </div>
      {!gone && updated && (
        <p>
          {document?.notice ||
            item.notice ||
            "原文已更新，历史回答可能已过时。"}
        </p>
      )}
      {!gone && !updated && !document && item.excerpt && (
        <blockquote>{item.excerpt}</blockquote>
      )}
      <div id={id} aria-live="polite">
        {document && (
          <div
            className={styles.document}
            role="region"
            aria-label={title}
            tabIndex={0}
          >
            {document.text}
          </div>
        )}
        {expired && <p>访问凭证失效，请重新打开会话再试。</p>}
        {result?.status === "error" && <p>暂时无法读取原文。</p>}
        {!gone && !item.source_url && <p>当前无法查看原文。</p>}
      </div>
    </li>
  );
}

/** 消息只展示自身关联的来源，历史记录也使用重新签发的地址。 */
export function ChatCitations({
  items,
  apiBaseUrl,
}: {
  items?: ChatCitation[];
  apiBaseUrl: string;
}) {
  if (!items?.length) return null;
  return (
    <ul className={styles.sources} aria-label="参考资料">
      {items.map((item) => (
        <Source key={item.label} item={item} apiBaseUrl={apiBaseUrl} />
      ))}
    </ul>
  );
}
