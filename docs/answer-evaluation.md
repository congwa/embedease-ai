# 知识库答复回归与真实模型评测

在 `backend/` 执行以下命令。默认离线，无需模型密钥或常驻数据库。

```bash
uv sync --locked
uv run --locked python -m scripts.evaluate_answers --report answers.json
uv run --locked pytest tests/test_answer_evaluation.py -q -o addopts=
```

如需评测实际聊天模型，使用后端既有的 `LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_CHAT_MODEL` 和 `LLM_API_KEY` 配置，确认已选择预期的模型服务商。以下命令会向该服务商发送内置合成问题与合成资料，最多 12 次模型调用，按服务商规则计费。

```bash
uv run --locked python -m scripts.evaluate_answers --live --report answers-live.json
```

## 结果判定

- 每轮创建独立临时 SQLite 数据库和内存 Qdrant。十个合成版本中包含过期、停用、删除与另一知识源的资料。为固定检索输入，使用名称匹配的本地编码器，实际调用项目的知识库检索工具、SQL 复查、分块登记和引用签发。
- 12 题覆盖不同会员的退货期限、保修、运费、容量、两条资料对比、与用户说法冲突的现行条款，以及四条缺乏可用依据的请求。每题新建上下文，答案与工具输出分开判定。没有依据时只允许回答「暂无依据」，检索服务出错会单独计为失败。
- 离线模式从检索结果抽取事实来回放，普通 PR 的 pytest 会执行这一组及故意填错数字、调换出处、编造引用的反例。真实模式使用项目的聊天模型，温度为 0，单题超时 45 秒，关闭 SDK 重试。模型需要给出对象、数值、单位和引用，评分同时核对原文、版本与签名。题目和判分规则在 [evaluate_answers.py](../backend/scripts/evaluate_answers.py)。
- JSON 记录模式、模型、通过数、逐题错误类型、引用数、生成耗时与已上报的输入输出用量。缺失用量保留为空。报告不保存原文、模型回复或凭据。返回码 0 代表全数通过，1 代表答错或未完成，2 代表初始化或参数错误。执行异常会中止剩余请求。
- 这组评测衡量给定资料时的事实与引用准确性。问题由程序交给检索工具，真实向量模型召回率、工具选择和开放式措辞质量需分别评估。真实资料入库和对象存储可见 [verify_rag.py](../backend/scripts/verify_rag.py)。

## GitHub Actions

[Live answer evaluation](../.github/workflows/answer-evaluation.yml) 仅允许在 `main` 上运行评测步骤。先配置仓库 Secret `EVAL_LLM_API_KEY` 以及 Variables `EVAL_LLM_PROVIDER`、`EVAL_LLM_BASE_URL`、`EVAL_LLM_CHAT_MODEL`。请使用单独限额的评测凭据。手动触发可执行以下命令。

```bash
gh workflow run answer-evaluation.yml --ref main
```

仓库变量 `AUTO_EVAL_ANSWERS=true` 时，主分支变更知识库、模型适配、评测脚本或依赖锁文件会触发真实评测。删除该变量即可停用自动调用。只有评测步骤读取模型密钥。任务摘要展示每题状态和总分，缺少配置时任务明确失败。普通 PR 检查不读取该密钥。公开仓库标准托管运行器和模型服务商分别计费。
