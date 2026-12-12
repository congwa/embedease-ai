# 只向访客推送本轮 Agent 回复

访客问“推荐一款保温杯”时，导购可能先压缩历史、再搜索商品、最后撰写回复。启用消息流隔离后，聊天窗口能看到工具进度、经过筛选的商品卡片和导购回复。后台摘要、工具内部模型生成的文字、检索原文、原始工具参数和推理分片不会直接发给访客。

## 启用与回退

将后端环境变量设为 `AGENT_REPLY_STREAM_IDS='["shop-demo"]'`，用实际 Agent ID 替换示例，重启 API 实例以重建缓存。默认值为 `[]`。仅支持普通单 Agent。角色 Agent、客诉编排、Supervisor 专用图和结构化输出保持原流程。前端继续使用现有 SSE 协议。

先给一个测试 Agent 开启。确认每轮只显示一份正文、每个工具的开始和结束能配对、商品卡片和引用属于本轮。回退时移除对应 ID 并重启，已经开始的图不会切换协议重跑。

## 消息从哪里来

LangChain 已将 `astream_events(version="v3")` 标记为弃用，见[官方迁移说明](https://docs.langchain.com/oss/python/migrate/event-streaming)。适配层使用[流式模式](https://docs.langchain.com/oss/python/langchain/streaming)，每轮只调用一次 `agent.astream(version="v2", stream_mode=["messages", "tools", "updates"])`。

| 输入 | 展示规则 |
| --- | --- |
| messages | 只展示根图 model 节点中经答复中间件标记的模型正文和显式拒答。保留原来的字词顺序。 |
| tools | 工具真正开始执行且与本轮模型声明的调用 ID 和名称匹配时发送一次开始事件。 |
| updates | 使用框架完成的调用和结果核对归属、状态及卡片。由 LangChain 组装工具参数并执行调用。 |
| 中间件 | 保留模型调用边界、备用模型切换和允许的统计字段。待办、引用及最终回复沿用项目的收尾流程。 |

未启用时，原消息模式也会过滤带有摘要或工具内部节点标识的模型文字。要区分在同一个模型节点里运行的辅助模型，需要启用上述配置。

## 验证与边界

进入 `backend/` 后执行以下命令。模型 HTTP 响应和商品数据均为测试样本。

```bash
uv run --locked pytest -q tests/services/agent/streams/test_message_stream.py \
  tests/services/agent/core/test_langchain_runtime.py \
  tests/services/agent/core/test_model_fallback.py
```

测试涵盖并发会话、非流式模型、长回复、拒答、参数分片、工具失败、取消、主备切换、SQLite 检查点和 SDK 消息保存。无可展示正文且没有卡片时返回错误。已经输出部分正文后断流时保留已显示的片段，避免重放外部操作。

这项功能控制流向前端的事件。工具仍需自行验证访问范围。模型在正式正文中主动复述的内容需要由业务层审查。模型上下文、检查点和服务日志的保留策略独立管理。
