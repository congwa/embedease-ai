/** 逐项审批的凭据只通过当前请求的授权头传递，永不加入 URL 或全局 API 配置。 */
import { apiRequest } from "./client";

export type ApprovalTone = "concise" | "empathetic";
export type ApprovalDecision = "approve" | "edit" | "reject";
export interface ApprovalOption {
  topic: "compensation_review" | "logistics_check";
  label: string;
  basis: string;
  previews: Record<ApprovalTone, string>;
}

export interface ApprovalItem extends ApprovalOption {
  id: string;
  ticket_id: string;
  ticket_version: number;
  thread_id: string;
  interrupt_id: string | null;
  tone: ApprovalTone;
  draft: string;
  status:
    | "preparing"
    | "pending"
    | "processing"
    | "sent"
    | "rejected"
    | "expired"
    | "cancelled";
  allowed_decisions: ApprovalDecision[];
  response_schema: {
    discriminator?: { mapping?: Partial<Record<ApprovalDecision, string>> };
  };
  created_by: string;
  created_at: string;
  expires_at: string;
  decided_by: string | null;
  decided_at: string | null;
  decision: ApprovalDecision | null;
  reason: string | null;
  message_id: string | null;
  final_text: string | null;
  can_retry: boolean;
}

export interface ApprovalQueue {
  ticket_id: string;
  ticket_version: number;
  operator: string;
  can_propose: boolean;
  can_decide: boolean;
  options: ApprovalOption[];
  items: ApprovalItem[];
}

/** 能力探测不发送令牌，旧版服务器不提供该接口时隐藏整个入口。 */
export function getApprovalCapabilities(signal: AbortSignal) {
  return apiRequest<{ enabled: boolean }>(
    "/api/v1/support/approvals/capabilities",
    {
      signal,
      cache: "no-store",
    },
  );
}

export type ApprovalCommand =
  | {
      type: "propose";
      topic: ApprovalOption["topic"];
      tone: ApprovalTone;
      request_id: string;
    }
  | { type: "retry"; item: ApprovalItem }
  | { type: "approve"; item: ApprovalItem }
  | { type: "edit"; item: ApprovalItem; tone: ApprovalTone }
  | { type: "reject"; item: ApprovalItem; reason: string };

/** 每次操作独立绑定当前工单、令牌和取消信号。禁止重定向重放带有专用令牌的请求。 */
export function ticketApprovals(
  ticketId: string,
  token: string,
  signal: AbortSignal,
) {
  const base = `/api/v1/support/tickets/${encodeURIComponent(ticketId)}/approvals`;
  const options: RequestInit = {
    signal,
    cache: "no-store",
    redirect: "error",
    headers: { Authorization: `Bearer ${token}` },
  };
  return {
    /** 拒绝其他工单的迟到或错误数据，即使其中某个动作 ID 碰巧相同。 */
    async list() {
      const page = await apiRequest<ApprovalQueue>(base, options);
      if (
        page.ticket_id !== ticketId ||
        page.items.some((item) => item.ticket_id !== ticketId)
      ) {
        throw new Error("审批工单不匹配");
      }
      return page;
    },
    /** 只发送服务器签发的中断定位信息与选中项，绝不回传草稿或操作者。 */
    submit(ticketVersion: number, command: ApprovalCommand) {
      const post = { ...options, method: "POST" };
      if (command.type === "propose") {
        return apiRequest<ApprovalItem>(base, {
          ...post,
          body: JSON.stringify({
            ticket_version: ticketVersion,
            topic: command.topic,
            tone: command.tone,
            request_id: command.request_id,
          }),
        });
      }
      const item = command.item;
      if (
        item.ticket_id !== ticketId ||
        item.ticket_version !== ticketVersion
      ) {
        throw new Error("问题单已更新");
      }
      const endpoint = `${base}/${encodeURIComponent(item.id)}`;
      if (command.type === "retry") {
        return apiRequest<ApprovalItem>(`${endpoint}/retry`, post);
      }
      return apiRequest<ApprovalItem>(`${endpoint}/decision`, {
        ...post,
        body: JSON.stringify({
          ticket_version: ticketVersion,
          thread_id: item.thread_id,
          interrupt_id: item.interrupt_id,
          decision: command.type,
          tone: command.type === "edit" ? command.tone : undefined,
          reason: command.type === "reject" ? command.reason.trim() : undefined,
        }),
      });
    },
  };
}
