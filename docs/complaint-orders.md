# 客诉订单与物流只读查询

服务默认关闭。此仓库提供聊天接入、MCP 客户端和本地合成服务。商户需提供已登录客户与会话的可信绑定、只读订单接口以及服务凭据。现有匿名聊天组件没有签发权限。

启用后，已登录客户问“能帮我查物流吗”，客服只追问一次订单号。客户补发 `TEST-12345` 后，系统在同一问题单上查询。回复“重试”时使用本轮重新核验的客户身份读取最新进度。更正单号后旧值失效。转人工和[延迟发货赔付审核](complaint-evidence.md)优先；查询不会结单、发起退款或作出赔付承诺。

## 先在本地验证

在 `backend/` 执行以下命令。

```bash
uv sync --locked
uv run --locked pytest tests/services/complaint/test_order_lookup.py -q
```

开发依赖包含[官方 Python MCP SDK](https://github.com/modelcontextprotocol/python-sdk)。测试在进程内启动 `MCPServer`，通过 ASGI 传输走真实的 Streamable HTTP 握手和工具调用。数据来自合成账号和订单，测试不访问商户服务。覆盖补单号、断流重连、重放、越权、超时、无记录、撤销权限及工具错误。

## 生产接入

在后端执行 `uv sync --locked --no-dev --extra orders`。用 `uv run` 启动时也应携带 `--no-dev --extra orders`，或直接从同步后的虚拟环境启动。配置以下服务端环境变量，按需重启后端。凭据由部署环境注入，禁止写入前端、Agent 配置或提示词。

| 环境变量 | 配置要求 |
| --- | --- |
| `ORDER_MCP_ENABLED` | 默认 `false`。需要停用时改回 `false` |
| `ORDER_MCP_AGENT_IDS` | JSON 数组，例如 `["after-sale"]`。仅开放列出的客诉 Agent。若 Agent 已设工具白名单，同时允许 `get_order_progress` |
| `ORDER_MCP_URL` | 商户固定 HTTPS MCP 端点，禁止 URL 凭据、查询串、片段和重定向 |
| `ORDER_MCP_BEARER` | 限制为只读查询的独立服务令牌，不含 Bearer 前缀 |
| `ORDER_MCP_SIGNING_KEY` | 商户后端和聊天后端共享的独立随机密钥，至少 32 个字符，不复用 MCP 服务令牌 |
| `ORDER_MCP_TIMEOUT_SECONDS` | 握手和调用的总时限。默认 4 秒，可设为大于 0 且不超过 15 秒 |

每套配置对应一个受信商户。商户后端必须先检查其登录会话、客户与本地用户和会话的绑定，剥离终端提交的 `X-Order-*` 头，自行推导客户身份。由商户后端通过 HTTPS 代理调用 `POST /api/v1/chat`，每轮生成新的签名并只向该登录客户转发 SSE。代理与网关不要记录签名头、凭据或订单服务正文。

| 请求头 | 来源 |
| --- | --- |
| `X-Order-Customer` | 登录客户的不透明商户标识，1–128 位字母、数字或 `_.@:-` |
| `X-Order-Timestamp` | Unix 秒数字符串，最多过去 60 秒或未来 5 秒 |
| `X-Order-Nonce` | 新的标准小写 UUIDv4。兼作持久化消息主键，重放返回 409 |
| `X-Order-Signature` | 以下紧凑 JSON 的 UTF-8 字节经过 HMAC-SHA256 产生的小写十六进制摘要 |

以下为商户后端签名示例。参数 `agent_id` 取会话实际绑定值，`images` 取聊天模型规范化后的附件数组。无附件时使用空数组。

```python
import hmac
import json
import time
import uuid

stamp, nonce = str(int(time.time())), str(uuid.uuid4())
fields = [
    "orders.v1", stamp, nonce, customer_id, user_id, conversation_id,
    agent_id, message, images or [],
]
body = json.dumps(fields, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
headers = {
    "X-Order-Customer": customer_id,
    "X-Order-Timestamp": stamp,
    "X-Order-Nonce": nonce,
    "X-Order-Signature": hmac.digest(signing_key.encode(), body.encode(), "sha256").hex(),
}
```

未带身份时不查询订单；签名过期或字段被改动会返回 403。断线时用新签名提交“重试”，无需重新描述问题。工单保留访客提供的订单号及限定同一客户、Agent 和工单的续查摘要。商户身份、密钥与查询回执不进入模型。订单进度只在本次已验证连接展示，公共历史保留查询提示；用户原文仍按聊天规则保存。

## 商户端接口

仅调用 `get_order_progress(customer_id, order_id)`，使用 `Authorization: Bearer …`。商户端必须先校验服务令牌，并且按已认证客户限定可访问的订单范围。订单号为 6–40 位 ASCII 字母、数字、下划线或连字符，首字符为字母或数字且至少包含一个数字。消息含多个候选时不查询。

成功时返回以下 `structuredContent`，字段严格匹配。客户端复核客户与单号，忽略工具文本，仅用本地枚举生成回复。

```json
{
  "customer_id": "synthetic-customer-1",
  "order_id": "TEST-12345",
  "result": "found",
  "order_state": "shipped",
  "shipment_state": "in_transit"
}
```

- 订单状态可用 `processing`、`shipped`、`completed`、`cancelled`。
- 物流状态可用 `pending`、`in_transit`、`out_for_delivery`、`delivered`、`unknown`。
- 无权访问或无匹配记录分别返回 `forbidden`、`not_found`，只回显请求中的客户与订单标识，不返回实际所有者或详情。
- 超时提示稍后重试。工具报错、额外字段或无法识别的状态均提示暂时不可用。上述情况都不能推断发货、签收或赔付结果。
