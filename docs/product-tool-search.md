# 中文导购工具搜索

**默认关闭，建议只在测试 Agent 试用。** 本地中文检索器在独立留出集上命中 24/40，低于[放量目标](langchain-1.6-roadmap.md)的 95%。按需加载能缩短首次请求里的工具定义，但查找工具会增加模型调用，用户等待时间也可能变长。

## 开启和回退

在管理后台打开普通商品推荐 Agent 的「中间件」页，到「基础中间件」开启「中文导购工具搜索（试用）」并保存。Agent 概览和系统设置的对比表也会显示该开关。关闭并保存即可恢复全量绑定已授权工具。状态保存在该 Agent 的 `middleware_flags.product_tool_search_enabled`，缺省、空值或关闭均沿用全量绑定。其他类型和带客诉角色的 Agent 不使用此功能。

[Agent 工厂](../backend/app/services/agent/core/factory.py)先调用 [get_tools_for_agent](../backend/app/services/agent/tools/registry.py)，只有下面列出的已授权低频工具才能进入目录。没有低频工具时不添加搜索入口。工具白名单为空时也不会补回工具。

| 加载方式 | 商品工具 |
| --- | --- |
| 已授权即常驻 | `search_products`、`get_product_details`、`filter_by_price`、`compare_products`、`guide_user` |
| 按需加载 | `find_similar_products`、`get_product_purchase_links`、`list_featured_products`、`list_products_by_attribute` |
| 按需加载的分类工具 | `list_all_categories`、`list_products_by_category`、`get_category_overview`、`suggest_related_categories` |

[中文检索中间件](../backend/app/services/agent/middleware/product_tool_search.py)使用 LangChain 1.6 的 `ToolSearchMiddleware` 和默认的 `bind` 加载模式。模型通过 `tool_search` 提交需求。检索器在本机归一化查询，按工具名、中文别名和类目动作匹配，最多返回 5 个工具。没有匹配时保留常驻工具，并提示模型询问用户。在线检索不会另调嵌入服务。

工具执行前再次检查当前图中的注册实例、授权目录和本轮发现记录。猜测工具名、在一次模型回复里同时发出搜索与首次使用请求，均无法绕过检查。已加载的名称只对当前轮有效。新一轮会清空旧检查点中的加载记录，不从复制来的工具消息恢复权限。更改授权后通过现有 Agent 缓存失效流程重新建图。

## 离线复现

在 `backend/` 下运行以下命令。前两个脚本只测首轮定义或原句召回，最后一条使用真实 Agent、模拟模型 HTTP 响应和内存 SQLite 商品库验证工具执行。

```bash
uv run --locked python -m scripts.verify_langchain_tool_search
uv run --locked python -m scripts.verify_chinese_tool_search --show-misses
uv run --locked pytest tests/services/agent/core/test_product_tool_search.py -v
```

初始脚本保留升级时的原生中间件基线。13 个绑定工具的紧凑 JSON 为 16,203 字节，换成 5 个常驻工具加原生搜索入口后为 6,548 字节。该基线没有使用本功能的中文搜索说明，也不含系统提示、历史、搜索结果及后续请求，不能据此推算 Token 节省比例。

[评估脚本](../backend/scripts/verify_chinese_tool_search.py)逐条使用[合成语料](../backend/fixtures/chinese_tool_search.json)。固定集为每个工具 20 条正例、共 24 条无关问法及 16 条受限问法。受限场景从真实 Agent 白名单中移除目标工具。独立留出集另含每个工具 5 条新正例和 1 条新受限问法。两组问法全局去重。脚本检查样本量和工具目录，发现越权召回时以非零状态退出。

### 2026-12-12 检索结果

| 数据集与检索器 | 首位命中 | 前五命中 | 无关时返回空 | 受限时返回空 | 召回被禁工具 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 固定集 · 原生 BM25 | 3/160 | 6/160 | 23/24 | 14/16 | 0/16 |
| 固定集 · 中文词表初版盲测 | 105/160 | 132/160 | 18/24 | 10/16 | 0/16 |
| 固定集 · 中文词表调整后回归 | 157/160 | 160/160 | 24/24 | 15/16 | 0/16 |
| 固定集 · 嵌入 | 109/160 | 153/160 | 0/24 | 0/16 | 0/16 |
| 留出集 · 原生 BM25 | 1/40 | 2/40 | — | 8/8 | 0/8 |
| 留出集 · 中文词表 | 23/40 | 24/40 | — | 6/8 | 0/8 |
| 留出集 · 嵌入 | 27/40 | 35/40 | — | 0/8 | 0/8 |

初版结果为调整前记录。当前代码可复现调整后的回归和留出集结果。固定集参与过词表调整，不能把 160/160 当作新问法的命中率。留出集在检索器冻结后独立加入，中文词表在关联类目和类目概览上分别只命中 1/5、2/5。受限时可能召回其他已授权工具，因此空返回与越权分开统计。

### 可选的外部模型对照

以下命令会调用项目配置的模型并可能计费。嵌入实验向配置的嵌入服务发送 248 条合成问法和 8 条公开工具说明。聊天实验使用环境变量中的聊天模型配置、4 个白名单工具和隔离的内存商品库。

```bash
uv run --locked python -m scripts.verify_chinese_tool_search --embeddings
RUN_LIVE_PRODUCT_TOOL_SEARCH=1 uv run --locked pytest -s -v \
  tests/services/agent/core/test_product_tool_search.py::test_live_product_tool_search
```

嵌入对照使用 `Qwen/Qwen3-Embedding-8B` 和 LangChain 的 `EmbeddingToolRetriever(k=5)`。各授权目录分开建索引。没有设置相似度阈值，无关请求也会返回候选。留出集前五命中 87.5%，5 条未命中均为类目概览。这个对照只用于评估。

聊天对照使用 `deepseek-ai/DeepSeek-V3.2`。两组都仅授权购买链接、全部分类、类目概览和分类商品列表。合成原句为「P0079 这个杯子我想要，能发个让我直接下单的地址吗？」。

| 模式 | 模型提交的查询 | 实际工具调用 | 各次模型输入 Token | 合计 |
| --- | --- | --- | --- | ---: |
| 全量绑定 | 无 | `get_product_purchase_links` | 1,467 + 1,633 | 3,100 |
| 中文按需加载 | P0079 杯子购买链接 商品信息 | `tool_search` → `get_product_purchase_links` | 366 + 764 + 925 | 2,055 |

两组最终回答都包含内存库中的正确链接。表中输入量来自模型响应，复跑时改写和用量可能变化。这一次成功查询无法代表整批任务的成功率、成本或首字延迟。扩大使用前应在新问法上联合评估模型改写、最终执行、每个成功任务的输入 Token 与首字 P95。
