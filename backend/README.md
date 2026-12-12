# 商品推荐 Agent 后端

基于 LangChain 1.6、LangGraph 1.3、FastAPI 和 Qdrant 的商品推荐与智能客服后端。

[升级记录、工具搜索实验与功能规划](../docs/langchain-1.6-roadmap.md)

[管理端成本报表](../docs/agent-costs.md)可配置授权范围和供应商费率，默认关闭。

[按 Agent 配置模型降级、超时和故障注入测试](../docs/model-fallback.md)

[知识库回归与真实模型评测](../docs/answer-evaluation.md)提供离线命令、真实模型开关和逐题 JSON 报告。

[访客消息流的来源隔离、配置与回归测试](../docs/agent-reply-stream.md)

## 快速开始

### 1. 安装依赖

```bash
cd backend
uv sync --locked
```

### 2. 配置环境变量

```bash
cp .env.example .env
# 编辑 .env，填入你的硅基流动 API Key
```

### 3. 确保 Qdrant 运行中

```bash
# Qdrant 应该在 localhost:6333 运行
docker ps | grep qdrant
```

### 4. 导入商品数据

```bash
uv run python scripts/import_products.py
```

### 5. 启动服务

```bash
uv run uvicorn app.main:app --reload --port 8000
```

### 6. 代码检查

```bash
uv run ruff check --fix
```

## API 接口

[客诉 Agent 的政策核验配置和转人工流程](../docs/complaint-evidence.md)

[客诉订单与物流只读查询](../docs/complaint-orders.md)默认关闭。文档包含 MCP 安装、商户身份签名、工具契约和本地验证方法。

### 健康检查

```
GET /health
```

### 用户

```
POST /api/v1/users           # 创建匿名用户
GET  /api/v1/users/{user_id} # 获取用户信息
```

### 会话

```
GET    /api/v1/conversations?user_id=xxx  # 获取用户会话列表
POST   /api/v1/conversations              # 创建新会话
GET    /api/v1/conversations/{id}         # 获取会话详情
DELETE /api/v1/conversations/{id}         # 删除会话
```

### 客诉跟进审批

[坐席授权、审批接口与故障恢复](../docs/complaint-approvals.md)说明如何启用逐项审批。默认关闭，批准和聊天消息在同一事务内落库。

### 聊天

```
POST /api/v1/chat  # 流式聊天（SSE）
```

不同用户、不同 Agent 的会话可以同时运行。同一会话每次只允许一轮运行，
重复提交返回 `409`；进程达到 `CHAT_MAX_CONCURRENT_RUNS`（默认 `16`）时返回 `503`。
请求省略 `agent_id` 时沿用会话绑定的 Agent，切换 Agent 需要新建会话。
并发机制、配置和验证方法见 [多用户与多 Agent 并发](../docs/agent-concurrency.md)。

[多 Agent 协作](../docs/agent-collaboration.md)包含主助手、专家名单、路由规则与回退方法。

[会话摘要配置与验证](../docs/conversation-summary.md)介绍长对话中的条件更正、人工接管后续聊和检查点回放。

## 目录结构

```
backend/
├── app/
│   ├── core/           # 核心配置
│   ├── models/         # SQLAlchemy 模型
│   ├── schemas/        # Pydantic 模型
│   ├── repositories/   # 数据访问层
│   ├── services/       # 业务逻辑层
│   │   └── agent/      # Agent 相关
│   ├── routers/        # API 路由
│   └── utils/          # 工具函数
├── scripts/            # 脚本
├── data/               # 数据文件
└── tests/              # 测试
```

## 日志调试

```bash
# 启动后端，观察控制台输出
cd backend && uv run python -m app.main

# 默认情况下，工具/LLM 调用日志为 DEBUG 级别，不会刷屏
# 如需调试，临时开启详细日志：
LOG_VERBOSE_AGENT=true uv run python -m app.main
```

**日志配置说明**：
| 配置项 | 作用 | 默认值 |
|--------|------|--------|
| `LOG_VERBOSE_AGENT` | 输出 Agent/LLM 详细日志 | `false` |
| `LOG_SLOW_THRESHOLD_MS` | 慢调用阈值（超过则输出完整日志） | `3000` |
| `LOG_AGENT_FILE_ENABLED` | 启用 `agent.log` 分流 | `true` |

## 技术栈

- **FastAPI**: Web 框架
- **LangChain 1.6**: AI Agent 框架
- **LangGraph 1.3**: 状态图管理
- **SQLite**: 数据库
- **Qdrant**: 向量数据库
- **硅基流动**: LLM + Embedding API

商品旧索引迁移、增量更新和回收策略见 [商品检索说明](../docs/product-retrieval.md)。

[中文导购工具搜索](../docs/product-tool-search.md)提供本地检索、可选的语义补召回、独立验收数据和实际工具调用测试。
