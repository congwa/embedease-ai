/** 回放逐项审批中的授权、到期和恢复边界，并核对浏览器发出的凭据及请求体。 */
import assert from "node:assert/strict";
import {
  approvalState,
  canSubmitApproval,
} from "../app/support/lib/approval-state";
import {
  getApprovalCapabilities,
  ticketApprovals,
  type ApprovalItem,
  type ApprovalQueue,
} from "../lib/api/complaint-approvals";

const now = Date.parse("2026-01-01T08:00:00Z");
const option = {
  topic: "logistics_check" as const,
  label: "询问物流核实意向",
  basis: "延迟发货",
  previews: {
    concise: "需要核实物流吗？",
    empathetic: "抱歉让您久等了，需要核实物流吗？",
  },
};
const item: ApprovalItem = {
  ...option,
  id: "one/二",
  ticket_id: "case/A",
  ticket_version: 2,
  thread_id: "thread",
  interrupt_id: "interrupt",
  tone: "concise",
  draft: option.previews.concise,
  status: "pending",
  allowed_decisions: ["approve", "edit", "reject"],
  response_schema: {
    discriminator: {
      mapping: {
        approve: "#/$defs/ApproveDecision",
        edit: "#/$defs/EditDecision",
        reject: "#/$defs/RejectDecision",
      },
    },
  },
  created_by: "小陈",
  created_at: new Date(now).toISOString(),
  expires_at: new Date(now + 1000).toISOString(),
  decided_by: null,
  decided_at: null,
  decision: null,
  reason: null,
  message_id: null,
  final_text: null,
  can_retry: false,
};
const page: ApprovalQueue = {
  ticket_id: item.ticket_id,
  ticket_version: item.ticket_version,
  operator: "小李",
  can_propose: true,
  can_decide: true,
  options: [option],
  items: [item],
};
const proposal = {
  type: "propose",
  topic: option.topic,
  tone: "concise",
  request_id: crypto.randomUUID(),
} as const;
const approve = { type: "approve", item } as const;
const edit = { type: "edit", item, tone: "empathetic" } as const;
const reject = { type: "reject", item, reason: "  请补充依据  " } as const;
assert.equal(canSubmitApproval(page, proposal, now), true);
assert.equal(canSubmitApproval({ ...page, options: [] }, proposal, now), false);
assert.equal(
  canSubmitApproval({ ...page, can_propose: false }, proposal, now),
  false,
);
assert.equal(canSubmitApproval(page, approve, now), true);
for (const schema of [
  {},
  { discriminator: {} },
  { discriminator: { mapping: { approve: "" } } },
]) {
  const missing = { ...item, response_schema: schema };
  assert.deepEqual(approvalState(page, missing, now).decisions, []);
  assert.equal(
    canSubmitApproval({ ...page, items: [missing] }, approve, now),
    false,
  );
}
const partial: ApprovalItem = {
  ...item,
  allowed_decisions: ["approve", "reject"],
  response_schema: {
    discriminator: {
      mapping: {
        edit: "#/$defs/EditDecision",
        reject: "#/$defs/RejectDecision",
      },
    },
  },
};
assert.deepEqual(approvalState(page, partial, now).decisions, ["reject"]);
assert.equal(
  canSubmitApproval({ ...page, items: [partial] }, approve, now),
  false,
);
assert.equal(
  canSubmitApproval({ ...page, items: [partial] }, edit, now),
  false,
);
assert.equal(
  canSubmitApproval({ ...page, items: [partial] }, reject, now),
  true,
);
assert.equal(
  canSubmitApproval({ ...page, operator: item.created_by }, approve, now),
  false,
);
assert.equal(
  canSubmitApproval({ ...page, can_decide: false }, approve, now),
  false,
);
assert.equal(
  canSubmitApproval(
    { ...page, items: [{ ...item, allowed_decisions: ["reject"] }] },
    approve,
    now,
  ),
  false,
);
assert.equal(
  canSubmitApproval(
    page,
    { ...approve, item: { ...item, interrupt_id: "stale" } },
    now,
  ),
  false,
);
assert.equal(canSubmitApproval(page, approve, now + 1000), false);
assert.equal(canSubmitApproval(page, { ...edit, tone: item.tone }, now), false);
assert.equal(canSubmitApproval(page, edit, now), true);
for (const reason of [" ", "字".repeat(501)]) {
  assert.equal(canSubmitApproval(page, { ...reject, reason }, now), false);
}
assert.equal(canSubmitApproval(page, reject, now), true);
assert.equal(
  approvalState(page, { ...item, ticket_version: 1 }, now).status,
  "cancelled",
);
assert.equal(
  approvalState(page, { ...item, status: "sent" }, now + 1000).status,
  "sent",
);
for (const status of ["preparing", "processing"] as const) {
  const waiting = { ...item, status, can_retry: true };
  assert.equal(approvalState(page, waiting, now).retry, true);
  assert.equal(approvalState(page, waiting, now + 1000).retry, false);
  assert.deepEqual(approvalState(page, waiting, now).decisions, []);
}

/** 模拟两道 API 边界，确保提请、审批与恢复各自只携带所需字段。 */
async function verifyRequests() {
  const original = globalThis.fetch;
  const token = crypto.randomUUID();
  const { signal } = new AbortController();
  const api = ticketApprovals(page.ticket_id, token, signal);
  const base = "/api/v1/support/tickets/case%2FA/approvals";
  const calls: { path: string; body: unknown }[] = [];
  let result = page;
  try {
    globalThis.fetch = async (url, options) => {
      const path = new URL(String(url), "http://localhost").pathname;
      assert.equal(String(url).includes(token), false);
      assert.equal(options?.cache, "no-store");
      assert.equal(options?.signal, signal);
      const auth = new Headers(options?.headers).get("authorization");
      if (path === "/api/v1/support/approvals/capabilities") {
        assert.equal(auth, null);
        return Response.json({ enabled: true });
      }
      assert.equal(auth === `Bearer ${token}`, true);
      assert.equal(options?.redirect, "error");
      if (options?.method !== "POST") {
        assert.equal(path, base);
        return Response.json(result);
      }
      calls.push({
        path,
        body: options.body ? JSON.parse(String(options.body)) : undefined,
      });
      return Response.json(item);
    };
    assert.equal((await getApprovalCapabilities(signal)).enabled, true);
    assert.deepEqual(await api.list(), page);
    result = { ...page, ticket_id: "case/B" };
    await assert.rejects(api.list(), /不匹配/);
    for (const command of [
      proposal,
      approve,
      edit,
      reject,
      { type: "retry", item },
    ] as const) {
      await api.submit(page.ticket_version, command);
    }
    const endpoint = `${base}/one%2F%E4%BA%8C`;
    const path = `${endpoint}/decision`;
    const expected = {
      ticket_version: 2,
      thread_id: "thread",
      interrupt_id: "interrupt",
    };
    assert.deepEqual(calls, [
      {
        path: base,
        body: {
          ticket_version: 2,
          topic: option.topic,
          tone: "concise",
          request_id: proposal.request_id,
        },
      },
      { path, body: { ...expected, decision: "approve" } },
      { path, body: { ...expected, decision: "edit", tone: "empathetic" } },
      { path, body: { ...expected, decision: "reject", reason: "请补充依据" } },
      { path: `${endpoint}/retry`, body: undefined },
    ]);
  } finally {
    globalThis.fetch = original;
  }
}

void verifyRequests().then(() => console.log("逐项审批状态与请求契约检查通过"));
