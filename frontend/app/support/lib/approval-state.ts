/** 显示和发送前使用同一组审批约束。最终权限、版本和有效期由后端事务重新确认。 */
import type {
  ApprovalItem,
  ApprovalQueue,
  ApprovalCommand,
  ApprovalDecision,
} from "@/lib/api/complaint-approvals";

const supportedDecisions: ApprovalDecision[] = ["approve", "edit", "reject"];

export const approvalLabels = {
  pending: "待审批",
  preparing: "准备中",
  processing: "处理中",
  rejected: "已驳回",
  sent: "已发送",
  cancelled: "已失效",
  expired: "已超时",
};

/** 保留已完成的回执，未完成动作按所属问题单版本和本地时钟即时禁用。 */
export function approvalState(
  page: ApprovalQueue,
  item: ApprovalItem,
  now: number,
) {
  let status = item.status;
  const current =
    item.ticket_id === page.ticket_id &&
    item.ticket_version === page.ticket_version;
  const pending = ["pending", "preparing", "processing"].includes(status);
  if (pending && !current) status = "cancelled";
  else if (pending && !(Date.parse(item.expires_at) > now)) status = "expired";
  // 当前中断允许的决定与操作人授权必须同时存在，无法识别的中断只能查看。
  const mapping = item.response_schema?.discriminator?.mapping;
  const canReview =
    status === "pending" &&
    !!item.thread_id &&
    !!item.interrupt_id &&
    page.can_decide &&
    page.operator !== item.created_by &&
    Array.isArray(item.allowed_decisions);
  return {
    status,
    decisions: canReview
      ? supportedDecisions.filter(
          (decision) =>
            item.allowed_decisions.includes(decision) &&
            typeof mapping?.[decision] === "string" &&
            mapping[decision].trim(),
        )
      : [],
    retry:
      item.can_retry && (status === "preparing" || status === "processing"),
  };
}

/** 提交时再次校验可选语气、驳回原因、审批时限及服务端允许的决定。 */
export function canSubmitApproval(
  page: ApprovalQueue,
  command: ApprovalCommand,
  now: number,
) {
  if (command.type === "propose") {
    return (
      page.can_propose &&
      page.options.some(
        (option) =>
          option.topic === command.topic && option.previews[command.tone],
      )
    );
  }
  const item = page.items.find((candidate) => candidate.id === command.item.id);
  if (
    !item ||
    item.ticket_id !== command.item.ticket_id ||
    item.ticket_version !== command.item.ticket_version ||
    item.thread_id !== command.item.thread_id ||
    item.interrupt_id !== command.item.interrupt_id
  )
    return false;
  const state = approvalState(page, item, now);
  if (command.type === "retry") return state.retry;
  if (!state.decisions.includes(command.type)) return false;
  if (command.type === "edit")
    return item.tone !== command.tone && !!item.previews[command.tone];
  if (command.type === "reject") {
    const length = command.reason.trim().length;
    return length > 0 && length <= 500;
  }
  return true;
}
