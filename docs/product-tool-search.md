# 中文导购工具搜索

**默认关闭，建议只在测试 Agent 试用。** 本地中文检索器本次在 312 条已知正例中全部命中。三组新问法在首次测试时分别命中 29/32、36/40、37/40，均低于[放量目标](langchain-1.6-roadmap.md)的 95%。按需加载能缩短首次请求里的工具定义，但查找工具会增加模型调用，用户等待时间也可能变长。

## 开启和回退

在管理后台打开普通商品推荐 Agent 的「中间件」页，到「基础中间件」开启「中文导购工具搜索（试用）」并保存。Agent 概览和系统设置的对比表也会显示该开关。关闭并保存即可恢复全量绑定已授权工具。状态保存在该 Agent 的 `middleware_flags.product_tool_search_enabled`，缺省、空值或关闭均沿用全量绑定。其他类型和带客诉角色的 Agent 不使用此功能。

[Agent 工厂](../backend/app/services/agent/core/factory.py)先调用 [get_tools_for_agent](../backend/app/services/agent/tools/registry.py)，只有下面列出的已授权低频工具才能进入目录。没有低频工具时不添加搜索入口。工具白名单为空时也不会补回工具。

| 加载方式 | 商品工具 |
| --- | --- |
| 已授权即常驻 | `search_products`、`get_product_details`、`filter_by_price`、`compare_products`、`guide_user` |
| 按需加载 | `find_similar_products`、`get_product_purchase_links`、`list_featured_products`、`list_products_by_attribute` |
| 按需加载的分类工具 | `list_all_categories`、`list_products_by_category`、`get_category_overview`、`suggest_related_categories` |

[中文检索中间件](../backend/app/services/agent/middleware/product_tool_search.py)使用 LangChain 1.6 的 `ToolSearchMiddleware` 和默认的 `bind` 加载模式。模型通过 `tool_search` 提交需求。检索器在本机归一化查询，按工具名、中文别名和类目动作匹配，最多返回 5 个工具。没有匹配时保留常驻工具，并提示模型询问用户。在线检索不会另调嵌入服务。

例如，“涂层为陶瓷的商品有哪些”按字段值筛选，“这只杯子是什么材质”交给常驻的详情工具。“类目平均价格”对应概览，“每个类别和价格区间”对应全店目录。“新品款式”优先加载精选，“这两款哪个更划算”由常驻比较工具处理。只点明一个陌生类目而没有具体动作时，最多给出全店目录和类内列表两项。

工具执行前再次检查当前图中的注册实例、授权目录和本轮发现记录。猜测工具名、在一次模型回复里同时发出搜索与首次使用请求，均无法绕过检查。已加载的名称只对当前轮有效。新一轮会清空旧检查点中的加载记录，不从复制来的工具消息恢复权限。更改授权后通过现有 Agent 缓存失效流程重新建图。

## 离线复现

在 `backend/` 下运行以下命令。前两个脚本只测首轮定义或原句召回，最后一条同时验证离线召回和工具执行，使用真实 Agent、模拟模型 HTTP 响应和内存 SQLite 商品库。

```bash
uv run --locked python -m scripts.verify_langchain_tool_search
uv run --locked python -m scripts.verify_chinese_tool_search --show-misses
uv run --locked pytest tests/services/agent/core/test_{product_tool_search,chinese_tool_recall}.py -v
```

初始脚本保留升级时的原生中间件基线。13 个绑定工具的紧凑 JSON 为 16,203 字节，换成 5 个常驻工具加原生搜索入口后为 6,548 字节。该基线没有使用本功能的中文搜索说明，也不含系统提示、历史、搜索结果及后续请求，不能据此推算 Token 节省比例。

[评估脚本](../backend/scripts/verify_chinese_tool_search.py)逐条使用[合成语料](../backend/fixtures/chinese_tool_search.json)。固定集为每个工具 20 条正例、共 24 条无关问法及 16 条受限问法。受限场景从真实 Agent 白名单中移除目标工具。原留出集另含每个工具 5 条新正例和 1 条新受限问法。两组问法全局去重。脚本检查样本量和工具目录，发现越权召回时以非零状态退出。

### 2026-12-12 初版与原生检索对照

| 数据集与检索器 | 首位命中 | 前五命中 | 无关时返回空 | 受限时返回空 | 召回被禁工具 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 固定集 · 原生 BM25 | 3/160 | 6/160 | 23/24 | 14/16 | 0/16 |
| 固定集 · 中文词表初版盲测 | 105/160 | 132/160 | 18/24 | 10/16 | 0/16 |
| 固定集 · 中文词表调整后回归 | 157/160 | 160/160 | 24/24 | 15/16 | 0/16 |
| 固定集 · 嵌入 | 109/160 | 153/160 | 0/24 | 0/16 | 0/16 |
| 留出集 · 原生 BM25 | 1/40 | 2/40 | — | 8/8 | 0/8 |
| 留出集 · 中文词表 | 23/40 | 24/40 | — | 6/8 | 0/8 |
| 留出集 · 嵌入 | 27/40 | 35/40 | — | 0/8 | 0/8 |

表中中文词表为历史结果。原留出集首次测试时，关联类目和类目概览分别只命中 1/5 和 2/5。这两组语料均已参与后续规则调整。

### 新问法的首次测试与当前回归

[追加语料](../backend/fixtures/chinese_tool_challenges.json)由独立出题者提供。每轮先冻结检索器、再测试新题，随后根据误差调整规则。第一轮发现商城入口、目录和概览歧义。第二轮补充店铺推荐、栏目浏览和关联类别表达。第三轮暴露属性值、商家推荐和指定商品比较问题。所有问法均原样保留，三轮已知问题都属于回归集，不能以修正后的命中率代替首次测试成绩。

| 数据集 | 首测首位 | 首测前五 | 首测无关时返回空 | 当前首位与前五 | 当前每条平均候选数 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 固定集 | 105/160 | 132/160 | 18/24 | 160/160 | 1.18 |
| 原留出集 | 23/40 | 24/40 | — | 40/40 | 1.23 |
| 追加第一轮 | 28/32 | 29/32 | 7/8 | 32/32 | 1.31 |
| 追加第二轮 | 36/40 | 36/40 | 7/8 | 40/40 | 1.15 |
| 追加第三轮 | 36/40 | 37/40 | 7/8 | 40/40 | 1.20 |

当前 48 条无关问法均返回空。原有 24 条受限问法均返回空。三组追加正例也逐条撤销对应工具后重放，空返回分别为 22/32、35/40、32/40。共 136 条受限请求未召回被禁工具。受限时可能召回其他已授权工具，因此空返回与越权分开统计。离线 pytest 按组检查前五命中率至少 95%、无关问题返回空、结果不包含被禁工具。

独立复核时准备一份新 JSON，按追加语料中单组的结构提供 `positive` 和 `unrelated`。每个低频工具均须有正例，不能重复已有问法。在 `backend/` 下运行 `uv run --locked python -m scripts.verify_chinese_tool_search --challenge /path/to/sample.json --show-misses`。此模式仅测试本地检索器，拒绝同时指定 `--embeddings`，输出候选数量、前五命中和授权检查结果。脚本遇到越权或数据格式错误会以非零状态退出。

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
