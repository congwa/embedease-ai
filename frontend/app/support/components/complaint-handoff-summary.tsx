/** 工作台和历史问题单共用交接内容，只展示客服接手需要的业务字段。 */
import { ClipboardCheck } from "lucide-react";
import { z } from "zod";

interface ComplaintHandoffSummaryProps {
  summary: Record<string, unknown> | null;
  reason?: string | null;
}

const evidenceLabels = { policy: "政策", faq: "常见问题", sop: "处理流程" };
const orderSchema = z.object({ order_id: z.union([z.string(), z.number()]) });
const evidenceSchema = z.object({
  kind: z.enum(["policy", "faq", "sop"]),
  title: z.string().trim().min(1),
  excerpt: z.string().trim().min(1),
  reference: z.string().trim().min(1),
  revision_id: z.string().nullish(),
});

const reasonLabels = new Map([
  ["review_escalated", "审查后转人工"],
  ["pending_review_timeout", "审查超时"],
  ["rework_loop", "多次返工仍未解决"],
  ["连续 review 驳回后升级人工", "多次审查未通过，转人工处理"],
  ["planner 已判定当前场景需要人工介入", "当前问题需要人工介入"],
]);

/** 旧版摘要可能使用单行文字或字符串数组。忽略对象，避免展示内部数据。 */
function lines(value: unknown): string[] {
  return (Array.isArray(value) ? value : [value])
    .filter((item): item is string => typeof item === "string")
    .map((item) => item.trim())
    .filter(Boolean);
}

/** 交接时优先展示下一步要核实的事实，原文作为参考，不拼接知识库链接。 */
export function ComplaintHandoffSummary({
  summary,
  reason,
}: ComplaintHandoffSummaryProps) {
  const slots = orderSchema.safeParse(summary?.slot_data);
  const reasons = [
    ...lines(summary?.handoff_reason || summary?.reason || reason),
    ...lines(summary?.reasons),
  ].map((item) => reasonLabels.get(item) ?? item);
  const fields = [
    ["转接原因", [...new Set(reasons)].join("\n")],
    ["订单号", slots.success ? String(slots.data.order_id) : ""],
    [
      "客户诉求",
      lines(summary?.user_request ?? summary?.issue_summary).join("\n"),
    ],
    ["处理摘要", lines(summary?.summary).join("\n")],
    ["当前进展", lines(summary?.current_progress).join("\n")],
    ["已收集信息", lines(summary?.collected_info).join("\n")],
    [
      "建议下一步",
      lines(summary?.suggested_action ?? summary?.suggested_solution).join(
        "\n",
      ),
    ],
  ].filter(([, value]) => value);
  const checks = [
    ...new Set([
      ...lines(summary?.pending_checks),
      ...lines(summary?.missing_information),
    ]),
  ];
  const evidence = Array.isArray(summary?.evidence)
    ? summary.evidence.flatMap((item) => {
        const parsed = evidenceSchema.safeParse(item);
        return parsed.success ? [parsed.data] : [];
      })
    : [];

  if (!fields.length && !checks.length && !evidence.length) return null;

  return (
    <div className="space-y-3 border-b border-border pb-5 text-xs leading-5 text-foreground [overflow-wrap:anywhere]">
      <h3 className="flex items-center gap-2 font-semibold">
        <ClipboardCheck className="size-3.5" aria-hidden="true" />
        交接摘要
      </h3>
      {fields.length > 0 && (
        <dl className="space-y-2">
          {fields.map(([label, value]) => (
            <div key={label} className="flex gap-3">
              <dt className="w-15 shrink-0 text-muted-foreground">{label}</dt>
              <dd className="min-w-0 text-pretty whitespace-pre-wrap">
                {value}
              </dd>
            </div>
          ))}
        </dl>
      )}
      {checks.length > 0 && (
        <div>
          <h4 className="mb-1 font-medium">待核实事项</h4>
          <ul className="list-disc space-y-1 pl-4 text-pretty marker:text-muted-foreground">
            {checks.map((item) => (
              <li key={item}>{item}</li>
            ))}
          </ul>
        </div>
      )}
      {evidence.length > 0 && (
        <div>
          <h4 className="mb-2 font-medium">已查资料</h4>
          <ul className="space-y-3">
            {evidence.map((item) => (
              <li key={item.reference}>
                <p className="font-medium">
                  <span
                    className="mr-2 text-muted-foreground"
                    title={item.revision_id ?? undefined}
                  >
                    {item.reference} · {evidenceLabels[item.kind]}
                  </span>
                  {item.title}
                </p>
                <blockquote className="mt-1 border-l-2 border-border pl-2 text-pretty whitespace-pre-wrap text-muted-foreground">
                  {item.excerpt}
                </blockquote>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
