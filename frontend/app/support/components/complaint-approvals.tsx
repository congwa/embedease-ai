"use client";

/** 专用审批身份仅在当前问题单的组件内存中有效。切换会话、问题单或退出时取消在途请求。 */
import { useEffect, useRef, useState } from "react";
import { ClipboardCheck, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  getApprovalCapabilities,
  ticketApprovals,
  type ApprovalCommand,
  type ApprovalItem,
  type ApprovalQueue,
} from "@/lib/api/complaint-approvals";
import {
  isApiError,
  isForbidden,
  isNotFound,
  isUnauthorized,
} from "@/lib/errors";
import {
  approvalLabels,
  approvalState,
  canSubmitApproval,
} from "../lib/approval-state";
import {
  ComplaintApprovalDialog,
  approvalTime,
} from "./complaint-approval-dialog";

/** 只展示用户可读的服务端提示，不回显请求内容、凭据或原始校验数据。 */
function failureHint(error: unknown, secret: string) {
  const fallback = "无法确认审批状态，请刷新后重试。";
  if (!isApiError(error)) return fallback;
  let message = error.message;
  if (message.startsWith("{")) {
    try {
      message = JSON.parse(message).message;
    } catch {
      return fallback;
    }
  }
  if (
    typeof message !== "string" ||
    !message ||
    message.startsWith("[") ||
    message.includes(secret)
  )
    return fallback;
  return message;
}

interface ApprovalProps {
  ticketId: string;
  revision: string;
}

/** 旧服务或未配置审批的实例不展示登录入口。列表由专用操作人权限控制，禁用跨会话缓存。 */
export function ComplaintApprovals({ ticketId, revision }: ApprovalProps) {
  const [enabled, setEnabled] = useState(false);
  const [page, setPage] = useState<ApprovalQueue | null>(null);
  const [loadedRevision, setLoadedRevision] = useState<string | null>(null);
  const [target, setTarget] = useState<
    ApprovalItem | { request_id: string } | null
  >(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [now, setNow] = useState(() => Date.now());
  const input = useRef<HTMLInputElement>(null);
  const token = useRef("");
  const active = useRef<AbortController | null>(null);
  const unconfirmed = useRef<{ key: string; requestId: string } | null>(null);
  const stale = page && revision !== loadedRevision;

  useEffect(() => {
    const controller = new AbortController();
    getApprovalCapabilities(controller.signal)
      .then(({ enabled }) => {
        if (!controller.signal.aborted) setEnabled(enabled === true);
      })
      .catch(() => {});
    return () => {
      controller.abort();
      active.current?.abort();
      token.current = "";
    };
  }, []);

  // 仅在下一条审批到期时刷新界面，不轮询服务器或持续重绘侧栏。
  useEffect(() => {
    if (!page) return;
    const deadline = Math.min(
      ...page.items
        .filter((item) =>
          ["pending", "preparing", "processing"].includes(item.status),
        )
        .map((item) => Date.parse(item.expires_at))
        .filter((time) => time > now),
    );
    if (!Number.isFinite(deadline)) return;
    const timeout = window.setTimeout(
      () => setNow(Date.now()),
      Math.min(deadline - Date.now(), 2147483647),
    );
    return () => window.clearTimeout(timeout);
  }, [page, now]);

  /** 清空工作台中的登录信息，旧请求即使在下次登录后完成也不得恢复原身份。 */
  function logout() {
    active.current?.abort();
    active.current = null;
    token.current = "";
    unconfirmed.current = null;
    setTarget(null);
    setPage(null);
    setLoadedRevision(null);
    setError("");
    setBusy(false);
  }

  /** 请求串行执行，提交失败也重读队列。只在列表确认后才重新开放下一次操作。 */
  async function refresh(secret: string, command?: ApprovalCommand) {
    if (active.current || !secret) return;
    if (
      command &&
      (!page || stale || !canSubmitApproval(page, command, Date.now()))
    ) {
      setTarget(null);
      setError("该操作已失效，请刷新审批。");
      setNow(Date.now());
      return;
    }
    const controller = new AbortController();
    active.current = controller;
    const { signal } = controller;
    setBusy(true);
    setError("");
    try {
      // 某次请求超时后允许手动刷新，切换会话产生的取消则不得改动任何状态。
      const requestSignal = AbortSignal.any([
        signal,
        AbortSignal.timeout(30000),
      ]);
      const api = ticketApprovals(ticketId, secret, requestSignal);
      if (command && page) {
        // 同一提请在网络中断后沿用原请求号，防止重复创建待审批项。
        if (command.type === "propose") {
          const key = [page.ticket_version, command.topic, command.tone].join(
            "/",
          );
          const requestId =
            unconfirmed.current?.key === key
              ? unconfirmed.current.requestId
              : command.request_id;
          unconfirmed.current = { key, requestId };
          command = { ...command, request_id: requestId };
        }
        try {
          await api.submit(page.ticket_version, command);
          if (signal.aborted) return;
          unconfirmed.current = null;
        } catch (cause) {
          if (signal.aborted) return;
          if (isUnauthorized(cause) || isForbidden(cause)) throw cause;
          setError(failureHint(cause, secret));
        }
        if (signal.aborted) return;
      }
      const result = await api.list();
      if (signal.aborted) return;
      token.current = secret;
      setPage(result);
      setNow(Date.now());
      setLoadedRevision(revision);
    } catch (cause) {
      if (signal.aborted) return;
      if (isUnauthorized(cause) || isForbidden(cause) || isNotFound(cause))
        logout();
      setLoadedRevision(null);
      setError(failureHint(cause, secret));
    } finally {
      if (!signal.aborted) {
        active.current = null;
        setTarget(null);
        setBusy(false);
      }
    }
  }

  if (!enabled) return null;
  return (
    <section className="space-y-3 border-b border-border pb-5">
      <div className="flex items-center justify-between gap-2">
        <h3 className="flex items-center gap-2 text-xs font-semibold">
          <ClipboardCheck className="size-3.5" aria-hidden="true" />
          消息审批
        </h3>
        {page && (
          <div className="flex items-center gap-1">
            <Button
              variant="ghost"
              size="icon-xs"
              disabled={busy}
              aria-label="刷新审批"
              onClick={() => refresh(token.current)}
            >
              <RefreshCw className={busy ? "animate-spin" : undefined} />
            </Button>
            <Button size="xs" variant="ghost" onClick={logout}>
              退出审批
            </Button>
          </div>
        )}
      </div>
      {error && (
        <p role="alert" className="text-xs leading-5 text-destructive">
          {error}
        </p>
      )}
      {!page ? (
        <form
          className="flex items-center gap-2"
          autoComplete="off"
          onSubmit={(event) => {
            event.preventDefault();
            if (!input.current || active.current) return;
            const secret = input.current.value.trim();
            input.current.value = "";
            if (secret) void refresh(secret);
            else setError("请输入审批令牌。");
          }}
        >
          <Input
            ref={input}
            type="password"
            required
            aria-label="审批令牌"
            placeholder="审批令牌"
            disabled={busy}
            autoComplete="off"
            spellCheck={false}
            className="h-8 md:text-xs"
          />
          <Button type="submit" size="sm" variant="outline" disabled={busy}>
            {busy ? "登录中…" : "登录"}
          </Button>
        </form>
      ) : (
        <>
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs text-muted-foreground">
              {page.operator}
            </span>
            {page.can_propose && page.options.length > 0 && (
              <Button
                size="sm"
                variant="outline"
                disabled={busy || !!stale}
                onClick={() => {
                  if (!crypto.randomUUID)
                    setError("请使用 HTTPS 或本机地址发起审批。");
                  else setTarget({ request_id: crypto.randomUUID() });
                }}
              >
                发起审批
              </Button>
            )}
          </div>
          {stale && (
            <p className="text-xs text-muted-foreground">
              审批状态有变，请刷新审批。
            </p>
          )}
          {!page.items.length && (
            <p className="text-xs text-muted-foreground">暂无审批记录</p>
          )}
          {!!page.items.length && (
            <ul
              className="max-h-72 divide-y divide-border overflow-auto"
              aria-label="最近 50 条审批"
            >
              {page.items.slice(0, 50).map((item) => {
                const { status, retry } = approvalState(page, item, now);
                const badge = retry
                  ? "support-danger"
                  : status === "sent"
                    ? "support-success"
                    : status === "pending"
                      ? "support-warning"
                      : "bg-secondary text-muted-foreground";
                return (
                  <li key={item.id}>
                    <Button
                      variant="ghost"
                      disabled={busy || !!stale}
                      onClick={() => setTarget(item)}
                      className="h-auto w-full justify-between px-1 py-2 text-left whitespace-normal"
                    >
                      <span className="space-y-1 text-xs">
                        <span className="block">{item.label}</span>
                        <span className="block text-[11px] text-muted-foreground">
                          {item.created_by} · {approvalTime(item.created_at)}
                        </span>
                      </span>
                      <span className={`support-badge ${badge}`}>
                        {retry ? "可重试" : approvalLabels[status]}
                      </span>
                    </Button>
                  </li>
                );
              })}
            </ul>
          )}
          {target && !stale && (
            <ComplaintApprovalDialog
              page={page}
              target={target}
              now={now}
              busy={busy}
              onClose={() => setTarget(null)}
              onSubmit={(command) => refresh(token.current, command)}
            />
          )}
        </>
      )}
    </section>
  );
}
