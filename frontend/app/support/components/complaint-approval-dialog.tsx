/** 一次只核对一条询问。所有可发送文案来自服务端，驳回原因只留在内部记录。 */
import { useState } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";
import { Textarea } from "@/components/ui/textarea";
import type {
  ApprovalCommand,
  ApprovalDecision,
  ApprovalItem,
  ApprovalQueue,
  ApprovalTone,
} from "@/lib/api/complaint-approvals";
import {
  approvalLabels,
  approvalState,
  canSubmitApproval,
} from "../lib/approval-state";

const toneLabels = { concise: "简洁", empathetic: "关怀" };
const actionLabels = {
  propose: "提交审批",
  approve: "批准并发送",
  edit: "调整并发送",
  reject: "确认驳回",
  retry: "重试",
};

/** 同屏核对提请、决定和截止时间，均按本地时区显示。 */
export function approvalTime(value: string) {
  return new Date(value).toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

interface ApprovalDialogProps {
  page: ApprovalQueue;
  target: ApprovalItem | { request_id: string };
  now: number;
  busy: boolean;
  onSubmit: (command: ApprovalCommand) => void;
  onClose: () => void;
}

/** 提请人选模板和语气，审批人只看到当前中断允许的决定，已完成项展示实际回执。 */
export function ComplaintApprovalDialog({
  page,
  target,
  now,
  busy,
  onSubmit,
  onClose,
}: ApprovalDialogProps) {
  const item = "id" in target ? target : null;
  const state = item && approvalState(page, item, now);
  const [topic, setTopic] = useState(page.options[0]?.topic);
  const [tone, setTone] = useState<ApprovalTone>("concise");
  const [decision, setDecision] = useState<ApprovalDecision | null>(null);
  const [reason, setReason] = useState("");
  const option =
    item ?? page.options.find((candidate) => candidate.topic === topic);
  if (!option) return null;

  const alternative = item?.tone === "concise" ? "empathetic" : "concise";
  const canDecide = !!state?.decisions.length;
  let command: ApprovalCommand | null = null;
  if ("request_id" in target) {
    command = {
      type: "propose",
      topic: option.topic,
      tone,
      request_id: target.request_id,
    };
  } else if (state?.retry) {
    command = { type: "retry", item: target };
  } else if (canDecide && decision) {
    if (decision === "edit")
      command = { type: decision, item: target, tone: alternative };
    if (decision === "reject")
      command = { type: decision, item: target, reason };
    if (decision === "approve") command = { type: decision, item: target };
  }
  const preview = !item
    ? option.previews[tone]
    : command?.type === "edit"
      ? item.previews[alternative]
      : (item.final_text ?? item.draft);

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <DialogContent
        showCloseButton={false}
        className="support-theme dark max-h-[90dvh] gap-5 overflow-y-auto rounded-2xl bg-card text-sm text-foreground [overflow-wrap:anywhere]"
      >
        <DialogHeader className="text-left">
          <DialogTitle>{item ? item.label : "发起消息审批"}</DialogTitle>
          <DialogDescription className="sr-only">
            核对询问依据和客户可见的文案
          </DialogDescription>
        </DialogHeader>
        {item && state ? (
          <div className="space-y-1 text-xs leading-5 text-muted-foreground">
            <p>
              {item.created_by} 提请 · {approvalTime(item.created_at)}
            </p>
            <p className="text-foreground">
              {approvalLabels[state.status]}
              {item.decided_by && ` · ${item.decided_by}`}
              {item.decided_at && ` · ${approvalTime(item.decided_at)}`}
              {state.status === "pending" &&
                ` · ${approvalTime(item.expires_at)} 截止`}
            </p>
          </div>
        ) : (
          <>
            <RadioGroup
              aria-label="询问事项"
              value={topic}
              disabled={busy}
              onValueChange={(value) => setTopic(value as typeof topic)}
              className="flex flex-wrap gap-4"
            >
              {page.options.map((choice) => (
                <Label key={choice.topic}>
                  <RadioGroupItem value={choice.topic} />
                  {choice.label}
                </Label>
              ))}
            </RadioGroup>
            <RadioGroup
              aria-label="语气"
              value={tone}
              disabled={busy}
              onValueChange={(value) => setTone(value as ApprovalTone)}
              className="flex flex-wrap gap-4"
            >
              {Object.entries(toneLabels).map(([value, label]) => (
                <Label key={value}>
                  <RadioGroupItem value={value} />
                  {label}
                </Label>
              ))}
            </RadioGroup>
          </>
        )}
        <dl className="space-y-1">
          <dt className="text-xs text-muted-foreground">核实依据</dt>
          <dd className="leading-6">{option.basis}</dd>
        </dl>
        {canDecide && (
          <RadioGroup
            aria-label="审批决定"
            disabled={busy}
            value={decision ?? ""}
            onValueChange={(value) => setDecision(value as ApprovalDecision)}
            className="flex flex-wrap gap-4"
          >
            {state.decisions.map((value) => (
              <Label key={value}>
                <RadioGroupItem value={value} />
                {
                  {
                    approve: "批准原文",
                    edit: `改为${toneLabels[alternative]}语气`,
                    reject: "驳回",
                  }[value]
                }
              </Label>
            ))}
          </RadioGroup>
        )}
        <dl className="space-y-1">
          <dt className="text-xs text-muted-foreground">
            {state?.status === "sent"
              ? "已发送给客户"
              : command?.type === "reject" || item?.decision === "reject"
                ? "原文"
                : "发送预览"}
          </dt>
          <dd
            aria-live="polite"
            className="whitespace-pre-wrap text-[15px] leading-7"
          >
            {preview}
          </dd>
        </dl>
        {command?.type === "reject" && (
          <Label className="flex-col items-start">
            驳回原因（仅内部可见）
            <Textarea
              maxLength={500}
              disabled={busy}
              value={reason}
              placeholder="填写原因，最多 500 字"
              onChange={(event) => setReason(event.currentTarget.value)}
            />
          </Label>
        )}
        {item?.reason && (
          <p className="whitespace-pre-wrap">驳回原因 · {item.reason}</p>
        )}
        {state?.status === "pending" && !canDecide && (
          <p className="text-xs text-muted-foreground">
            {item?.created_by === page.operator
              ? "请由其他审批人处理。"
              : "当前账号仅可查看此项。"}
          </p>
        )}
        {state?.retry && (
          <p className="text-xs text-muted-foreground">
            {state.status === "preparing"
              ? "提请未完成，重试后仍需审批。"
              : item?.decision === "reject"
                ? "重试会继续驳回，不会向客户发送消息。"
                : "重试会继续向客户发送已批准的消息。"}
          </p>
        )}
        <DialogFooter>
          <Button disabled={busy} variant="outline" onClick={onClose}>
            {command || canDecide ? "取消" : "返回"}
          </Button>
          {(command || canDecide) && (
            <Button
              disabled={
                busy || !command || !canSubmitApproval(page, command, now)
              }
              onClick={() => command && onSubmit(command)}
            >
              {busy
                ? "处理中…"
                : command
                  ? actionLabels[command.type]
                  : "请选择审批决定"}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
