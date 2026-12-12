# 延迟发货赔付的政策核验与人工交接

访客问“订单一直没发货，能赔多少？”时，客服可以引用一条已发布的适用政策，说明还需要哪些信息。**只有政策，没有订单系统回执时，不能认定该订单符合条件、承诺金额或结单。** 访客可在主站、站内浮窗和独立嵌入组件中查看条款摘录并按需打开原文。

## 配置一个测试 Agent

1. 先按[托管知识库说明](rag-knowledge-base.md)启用独立的 vector 知识源、上传公开条款并等待入库完成。确认签名密钥有效，检索接口能召回相应原文。签名链接允许读取整篇文档，不能混入内部处理流程、客户资料或私密附件。
2. 通过管理接口 `POST /api/v1/admin/agents` 创建客诉 Agent。更新已有配置时使用 `PATCH /api/v1/admin/agents/{agent_id}`，保留原有的工具类别。将下方知识源 ID 替换为上一步的实际 ID。
3. 若已设置工具白名单，启用 `complaint_policy_search`。新建会话选择该 Agent。发送“延迟发货怎么赔”，确认回答有原文入口或明确要求补充信息。

```json
{
  "name": "售后客服",
  "type": "custom",
  "business_domain": "complaint",
  "role_tag": "executor",
  "system_prompt": "仅解释可核对的条款，个案由人工核实。",
  "knowledge_config_id": "<公开政策知识源 ID>",
  "knowledge_scope": "complaint_policy",
  "tool_categories": ["complaint_policy", "complaint_faq"]
}
```

可先用一条合成规则演练，如“超过约定发货时间仍未发货的普通订单，可以申请延迟发货补偿。” 模型必须选择本轮检索的一个编号。服务端只引用选中分块前 240 字内同时包含发货场景、延迟条件和赔付信息的完整句子。标题、跨段条款、复杂例外条件或其他场景无法由这项规则充分判断时，交由客服查阅原文和订单。短语识别覆盖首批中文场景，不能替代完整条款解释或订单资格审核。

| 访客操作或系统状态 | 聊天及工作台行为 |
| --- | --- |
| 延迟发货索赔，有可用条款 | 展示原文及编号，保持问题单处理中。未提供单号时追问，已有单号时提示可转人工核实 |
| 编号无效、条款已换版、未获授权或检索异常 | 不发送模型草稿。缺单号时追问，有单号时请求人工接手 |
| 首字前政策或接待状态改变 | 取消旧答复，提示刷新重试 |
| 明确要求人工或触发高风险规则 | 跳过两次模型调用，工作台保留同一工单的订单号、已查资料和待核实事项 |
| 等待人工期间继续补充 | 消息保存在会话中并转给客服，不重新调用 AI |
| 历史引用更新或删除 | 已发回答保持原样。更新时提示并展示最新原文，删除后关闭原文入口 |

## 数据和权限

- 每轮根据工具返回的 LangChain `ToolMessage.artifact` 分配编号。审查及首字前重新核对当前会话、问题单、Agent 授权、知识源、修订与分块。正文和引用凭证一起提交，历史消息只保存稳定元数据。
- `complaint_faq` 以当前 Agent 的有效问答为准。FAQ 不生成原文链接。内部流程需独立的 `complaint_sop` 知识范围和对应工具类别，只向客服提供处理资料。每个 Agent 仍只绑定一个知识源。
- 访客 SSE 和用户 WebSocket 不发送任务输出、内部交接摘要或审核草稿。客服工作台的已查资料是查询时的快照，人工决定前应再次核对有效期及例外条件。现有客服 WebSocket 身份校验仍是占位实现，管理 API、客服 API 和客服连接应置于可信的内部鉴权入口之后。
- 当前只支持核实与交接，不调用外部订单或赔付系统。需要停止公开政策查询时，移除 Agent 的 `complaint_policy` 类别或解除知识源绑定。已签发的历史链接遵循现有[引用有效期和删除策略](rag-knowledge-base.md)。

## 回归检查

后端覆盖真实路由、SQLite、签名原文与重签、双轮补单号、跨知识源、拒答、过期、人工接手和访客事件隔离。前端覆盖事件顺序、历史读取、无效链接和去重。

```bash
cd backend
uv run --locked pytest tests/services/complaint/ tests/routers/test_chat_complaint.py
uv run --locked python scripts/verify_chat_concurrency.py
cd ../frontend
pnpm build:packages
pnpm exec tsx scripts/verify-citation-timeline.ts
```
