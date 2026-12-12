# 客诉工作台的双人审批

例如客户问“一直没发货，能赔多少”。[政策核验](complaint-evidence.md)负责查条款和确认缺失信息。客服还可分别提请两条跟进消息，询问客户是否需要核实物流、是否需要核实补偿条件。另一位坐席可以同意一条、驳回另一条。每条都能查看依据、外发原文、决定和消息编号。

## 配置与停用

功能默认关闭。启用前准备两个独立坐席和一个客诉 Agent。浏览器到 API 使用 HTTPS。不要通过 URL、客服昵称或访客 ID 传递审批身份。使用密钥管理工具分别生成至少 32 个随机字节的令牌，按 URL 安全的 Base64 保存。下面的命令从隐藏输入读取一枚令牌，只打印它的 SHA-256 摘要。

```bash
python3 -c 'import getpass, hashlib; print(hashlib.sha256(getpass.getpass().encode()).hexdigest())'
```

后端环境变量 `COMPLAINT_APPROVAL_OPERATORS` 接收单行 JSON 数组。下面使用占位符，替换为每个人不同的 64 位小写十六进制摘要和实际 Agent ID 后再启动。每个 `name` 代表唯一坐席，避免改名、复用或共享。即使拥有两项权限也不能自批。

```json
[
  {"name":"support-a","sha256":"<提请人摘要>","agent_ids":["<客诉 Agent ID>"],"permissions":["propose"]},
  {"name":"review-b","sha256":"<复核人摘要>","agent_ids":["<客诉 Agent ID>"],"permissions":["decide"]}
]
```

- 空配置、格式错误、重名或重复摘要会关闭入口。令牌仅在当前工作台问题单页面的内存中使用。切换问题单、退出或刷新后重新输入。
- `COMPLAINT_APPROVAL_TTL_MINUTES` 控制新提请的有效期，默认 30 分钟，范围 1 到 1440 分钟。过期立即失效，定时巡查只更新过期状态。
- 确保所有 API 实例使用相同的坐席配置、业务库与持久检查点。启动时业务库创建 `complaint_approvals` 表。检查点沿用项目的 SQLite 或 PostgreSQL 配置。备份和清理时一并考虑审批记录与对应线程。
- 清空配置并重启全部实例可停用。停用保留记录，原有动作仍按原到期时间计算。若需撤销未决动作，先转人工或更新工单，再重新启用。该配置只管理审批模块，现有人工客服和管理接口仍需部署方控制访问。

## 工作台操作

1. 在客服工作台打开当前的延迟发货问题单，输入专用审批令牌。仅在 AI 接待中、当前执行任务已完成且质检通过、工单仍在处理中且无需转人工时允许提请。高风险工单不可提请。补偿核实还要求工单记录了对应的补偿诉求。
2. 选择“发起审批”，核对依据和简洁或关怀语气的逐字预览，提交后等待另一位坐席处理。等待期间客户可以继续聊天。
3. 复核人打开同一问题单，登录审批，必要时刷新审批列表。按原文批准、选择另一种语气后批准，或填写 1 至 500 字内部原因后驳回。只有批准的模板正文进入会话。不得借此下发金额、承诺赔付、发起退款、改订单或自动结单。
4. “已发送”表示消息已经写入会话，未必已读。在线时通过 WebSocket 推送，离线时按同一消息 ID 补收。已批准的文案不能从普通聊天编辑入口改写。
5. 若中断保存或恢复失败，原操作人在记录里重试。进程意外退出时，等最长 60 秒后刷新再试。工单版本、风险、质检结论、接管状态或模板变化会阻止旧审批继续发送。转人工后再恢复 AI，旧审批也不会复活。

## 接口与恢复机制

| 方法与路径 | 用途 |
| --- | --- |
| GET `/api/v1/support/approvals/capabilities` | 公开的启用标记 |
| GET `/api/v1/support/tickets/{ticket_id}/approvals` | 本坐席可见的动作和最近 50 条记录，待处理优先 |
| POST 同一路径 | 使用 UUIDv4 的 `request_id`、`ticket_version`、`topic` 和 `tone` 提请 |
| POST 同一路径下的 `/{action_id}/decision` | 传入版本、`thread_id`、`interrupt_id` 和 `decision`，编辑附 `tone`，驳回附 `reason` |
| POST 同一路径下的 `/{action_id}/retry` | 恢复原操作，不接收替换决定 |

除启用标记外，各请求都要求 `Authorization: Bearer <坐席令牌>`。缺少有效凭证返回 401，权限不足或自批返回 403，范围外返回 404。409 时重新读取工单，503 时先检查原审批记录。

[审批图](../backend/app/services/complaint/approval_graph.py)使用 LangChain [逐调用中断](https://docs.langchain.com/oss/python/langchain/human-in-the-loop)。每条询问独立成线程，工作台只展示中断结构与权限同时允许的决定。图只核对参数，等待和重试均不调用聊天模型。[业务服务](../backend/app/services/complaint/approval_service.py)在短事务中固定原操作人及决定，锁外推进图，重新检查工单后同时保存最终状态和消息。若图先完成但业务事务失败，重试读取已完成的回执。消息主键使用动作 ID，重复请求复用原记录。网络层可能按相同消息 ID 重投，客户端按 ID 去重。

## 本地验证

在 `backend/` 运行 `uv run --locked pytest tests/routers/approvals tests/core/test_checkpoint_setup.py tests/services/complaint/test_approval_graph.py tests/services/complaint/test_evidence.py`。在 `frontend/` 运行 `pnpm exec tsx scripts/verify-approval-timeline.ts`。测试使用合成坐席、临时业务表和检查点。默认用 SQLite。将 `CHECKPOINT_TEST_POSTGRES_DSN` 设为专用测试库的 PostgreSQL 连接 URL 后，同一组审批接口测试还会在 PostgreSQL 中执行。每个用例创建、清理自己的 schema，测试账号需要创建 schema 的权限。
