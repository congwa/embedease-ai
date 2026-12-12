"""智能体相关 Schema

定义 Agent、KnowledgeConfig、FAQ 等的 API 请求/响应模型。
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

# ========== 枚举类型 ==========

AgentTypeEnum = Literal["product", "faq", "kb", "custom"]
KnowledgeTypeEnum = Literal["faq", "vector", "graph", "product", "http_api", "mixed"]
AgentStatusEnum = Literal["enabled", "disabled"]
GreetingTriggerEnum = Literal["first_visit", "every_session"]


# ========== 开场白配置 ==========


class GreetingCTASchema(BaseModel):
    """开场白 CTA 按钮"""

    text: str = Field(..., min_length=1, max_length=50, description="按钮文本")
    payload: str = Field(..., max_length=200, description="点击后触发的消息/动作")


class GreetingChannelSchema(BaseModel):
    """单个渠道的开场白配置"""

    title: str | None = Field(default=None, max_length=100, description="标题")
    subtitle: str | None = Field(default=None, max_length=200, description="副标题")
    body: str = Field(..., min_length=1, description="正文内容（Markdown）")
    cta: GreetingCTASchema | None = Field(default=None, description="渠道专属 CTA")


class GreetingConfigSchema(BaseModel):
    """开场白完整配置"""

    enabled: bool = Field(default=False, description="是否启用开场白")
    trigger: GreetingTriggerEnum = Field(
        default="first_visit", description="触发策略：首次访问/每次会话"
    )
    delay_ms: int = Field(default=1000, ge=0, le=10000, description="展示延迟（毫秒）")
    channels: dict[str, GreetingChannelSchema] = Field(
        default_factory=dict, description="渠道配置（web/support/api/default）"
    )
    cta: GreetingCTASchema | None = Field(default=None, description="默认 CTA")
    variables: list[str] | None = Field(
        default=None, description="自定义变量列表（如 product_name）"
    )


class GreetingConfigUpdate(BaseModel):
    """更新开场白配置"""

    enabled: bool | None = Field(default=None)
    trigger: GreetingTriggerEnum | None = Field(default=None)
    delay_ms: int | None = Field(default=None, ge=0, le=10000)
    channels: dict[str, GreetingChannelSchema] | None = Field(default=None)
    cta: GreetingCTASchema | None = Field(default=None)
    variables: list[str] | None = Field(default=None)


# ========== 工具策略 ==========


class ToolPolicySchema(BaseModel):
    """工具调用策略"""

    min_tool_calls: int = Field(default=0, description="最小工具调用次数")
    allow_direct_answer: bool = Field(default=True, description="是否允许直接回答")
    fallback_tool: str | None = Field(default=None, description="无工具调用时的回退工具")
    clarification_tool: str | None = Field(default=None, description="信息不足时的澄清工具")


# ========== Supervisor 配置 ==========

RoutingPolicyTypeEnum = Literal["keyword", "intent", "hybrid"]


class SubAgentConfig(BaseModel):
    """子 Agent 配置"""

    agent_id: str = Field(..., description="子 Agent ID")
    name: str = Field(..., min_length=1, max_length=100, description="显示名称")
    description: str | None = Field(default=None, max_length=500, description="描述")
    routing_hints: list[str] = Field(default_factory=list, description="路由提示关键词")
    priority: int = Field(default=0, ge=0, le=1000, description="优先级，越大越优先")


class RoutingCondition(BaseModel):
    """路由条件"""

    type: Literal["keyword", "intent"] = Field(..., description="条件类型")
    keywords: list[str] | None = Field(default=None, description="关键词列表（type=keyword 时）")
    intents: list[str] | None = Field(default=None, description="意图列表（type=intent 时）")


class RoutingRule(BaseModel):
    """路由规则"""

    condition: RoutingCondition = Field(..., description="触发条件")
    target: str = Field(..., description="目标 Agent ID")
    priority: int = Field(default=0, ge=0, le=1000, description="规则优先级")


class RoutingPolicy(BaseModel):
    """路由策略"""

    type: RoutingPolicyTypeEnum = Field(default="hybrid", description="策略类型")
    rules: list[RoutingRule] = Field(default_factory=list, description="路由规则列表")
    default_agent: str | None = Field(default=None, description="默认 Agent ID")
    allow_multi_agent: bool = Field(default=False, description="是否允许多 Agent 协作")


class SupervisorConfigSchema(BaseModel):
    """Supervisor 完整配置"""

    sub_agents: list[SubAgentConfig] = Field(default_factory=list, description="子 Agent 列表")
    routing_policy: RoutingPolicy = Field(default_factory=RoutingPolicy, description="路由策略")
    supervisor_prompt: str | None = Field(default=None, description="Supervisor 专用提示词")


class MiddlewareFlagsSchema(BaseModel):
    """中间件开关配置

    支持 Agent 级别的中间件配置，未设置的字段使用全局默认值。
    """

    # ========== 基础开关 ==========
    todo_enabled: bool | None = Field(default=None, description="TODO 规划中间件")
    product_tool_search_enabled: bool | None = Field(
        default=False, description="仅允许普通导购 Agent 按需搜索已授权的低频工具"
    )
    tool_retry_enabled: bool | None = Field(default=None, description="工具重试")
    tool_limit_enabled: bool | None = Field(default=None, description="工具调用限制")
    memory_enabled: bool | None = Field(default=None, description="记忆系统")

    # ========== 滑动窗口配置 ==========
    sliding_window_enabled: bool | None = Field(default=None, description="滑动窗口裁剪")
    sliding_window_strategy: str | None = Field(
        default=None, description="裁剪策略: messages | tokens"
    )
    sliding_window_max_messages: int | None = Field(
        default=None, ge=10, le=500, description="最大消息数"
    )
    sliding_window_max_tokens: int | None = Field(
        default=None, ge=1000, le=100000, description="最大 Token 数"
    )

    # ========== 上下文压缩配置 ==========
    summarization_enabled: bool | None = Field(default=None, description="上下文压缩")
    summarization_facts_enabled: bool | None = Field(
        default=None, description="在上下文压缩中保留用户明确的会话条件，默认关闭"
    )
    summarization_trigger_messages: int | None = Field(
        default=None, ge=10, le=500, description="触发压缩的消息数阈值"
    )
    summarization_trigger_tokens: int | None = Field(
        default=None, ge=1000, le=100000, description="触发压缩的 Token 阈值"
    )
    summarization_keep_strategy: str | None = Field(
        default=None, description="保留策略: messages | tokens"
    )
    summarization_keep_messages: int | None = Field(
        default=None, ge=5, le=100, description="保留的消息数"
    )
    summarization_keep_tokens: int | None = Field(
        default=None, ge=500, le=50000, description="保留的 Token 数"
    )
    summarization_model: str | None = Field(
        default=None, description="摘要专用模型（留空使用主模型）"
    )

    # ========== 噪音过滤配置 ==========
    noise_filter_enabled: bool | None = Field(default=None, description="噪音过滤")
    noise_filter_max_chars: int | None = Field(
        default=None, ge=500, le=10000, description="最大输出字符数"
    )
    noise_filter_preserve_head: int | None = Field(
        default=None, ge=100, le=2000, description="截断时保留头部字符数"
    )
    noise_filter_preserve_tail: int | None = Field(
        default=None, ge=100, le=5000, description="截断时保留尾部字符数"
    )

    # ========== PII 检测配置 ==========
    pii_enabled: bool | None = Field(default=None, description="PII 检测总开关")
    pii_rules: list["PIIRuleSchema"] | None = Field(
        default=None, description="PII 检测规则列表"
    )

    # ========== 模型重试配置 ==========
    model_retry_enabled: bool | None = Field(default=None, description="模型重试总开关")
    model_retry_max_retries: int | None = Field(
        default=None, ge=0, le=10, description="最大重试次数（0=不重试）"
    )
    model_retry_backoff_factor: float | None = Field(
        default=None, ge=0.0, le=5.0, description="指数退避因子（0=固定延迟）"
    )
    model_retry_initial_delay: float | None = Field(
        default=None, ge=0.1, le=30.0, description="初始延迟（秒）"
    )
    model_retry_max_delay: float | None = Field(
        default=None, ge=1.0, le=300.0, description="最大延迟（秒）"
    )
    model_retry_jitter: bool | None = Field(
        default=None, description="是否添加随机抖动（±25%）"
    )
    model_retry_on_failure: Literal["continue", "error"] | None = Field(
        default=None, description="重试耗尽后行为"
    )

    # ========== 模型降级配置 ==========
    model_fallback_enabled: bool | None = Field(default=None, description="模型降级总开关")
    model_fallback_models: list[str] | None = Field(
        default=None, description="备选模型列表，格式: ['provider:model_name']"
    )

    # ========== 模型调用限制配置 ==========
    model_call_limit_enabled: bool | None = Field(default=None, description="模型调用限制总开关")
    model_call_limit_thread: int | None = Field(
        default=None, ge=1, le=1000, description="线程累计限制（跨多次对话）"
    )
    model_call_limit_run: int | None = Field(
        default=None, ge=1, le=100, description="单次运行限制"
    )
    model_call_limit_exit_behavior: Literal["end", "error"] | None = Field(
        default=None, description="超限行为"
    )

    # ========== 上下文编辑配置 ==========
    context_editing_enabled: bool | None = Field(default=None, description="上下文编辑总开关")
    context_editing_token_count_method: Literal["approximate", "model"] | None = Field(
        default=None, description="Token 计数方式"
    )
    context_editing_trigger: int | None = Field(
        default=None, ge=1000, le=500000, description="触发清理的 token 阈值"
    )
    context_editing_keep: int | None = Field(
        default=None, ge=0, le=20, description="保留最近 N 个工具结果"
    )
    context_editing_clear_at_least: int | None = Field(
        default=None, ge=0, description="每次至少清理的 token 数"
    )
    context_editing_clear_tool_inputs: bool | None = Field(
        default=None, description="是否清理工具调用参数"
    )
    context_editing_exclude_tools: list[str] | None = Field(
        default=None, description="不清理的工具名列表"
    )
    context_editing_placeholder: str | None = Field(
        default=None, max_length=50, description="清理后的占位符"
    )


class PIIRuleSchema(BaseModel):
    """PII 检测规则"""

    id: str | None = Field(default=None, description="规则 ID")
    pii_type: str = Field(..., min_length=1, max_length=50, description="PII 类型名称")
    strategy: str = Field(
        default="redact", description="处理策略: block/redact/mask/hash"
    )
    detector: str | None = Field(
        default=None, max_length=500, description="自定义正则表达式（内置类型留空）"
    )
    apply_to_input: bool = Field(default=True, description="应用于用户输入")
    apply_to_output: bool = Field(default=False, description="应用于 Agent 输出")
    apply_to_tool_results: bool = Field(default=False, description="应用于工具结果")
    enabled: bool = Field(default=True, description="规则开关")


# 更新 MiddlewareFlagsSchema 的 forward reference
MiddlewareFlagsSchema.model_rebuild()


# ========== Knowledge Config ==========


class KnowledgeConfigBase(BaseModel):
    """知识源配置基础"""

    name: str = Field(..., min_length=1, max_length=100)
    type: KnowledgeTypeEnum = Field(default="vector")
    index_name: str | None = Field(default=None, max_length=100)
    collection_name: str | None = Field(default=None, max_length=100)
    embedding_model: str | None = Field(default=None, max_length=100)
    top_k: int = Field(default=10, ge=1, le=100)
    similarity_threshold: float | None = Field(default=None, ge=0, le=1)
    rerank_enabled: bool = Field(default=False)
    filters: dict[str, Any] | None = Field(default=None)


class KnowledgeConfigCreate(KnowledgeConfigBase):
    """创建知识源配置"""

    pass


class KnowledgeConfigUpdate(BaseModel):
    """更新知识源配置"""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    type: KnowledgeTypeEnum | None = Field(default=None)
    index_name: str | None = Field(default=None)
    collection_name: str | None = Field(default=None)
    embedding_model: str | None = Field(default=None)
    top_k: int | None = Field(default=None, ge=1, le=100)
    similarity_threshold: float | None = Field(default=None, ge=0, le=1)
    rerank_enabled: bool | None = Field(default=None)
    filters: dict[str, Any] | None = Field(default=None)


class KnowledgeConfigResponse(KnowledgeConfigBase):
    """知识源配置响应"""

    id: str
    data_version: str | None = None
    fingerprint: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


# ========== Agent ==========


class AgentBase(BaseModel):
    """智能体基础配置"""

    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    type: AgentTypeEnum = Field(default="product")
    system_prompt: str = Field(..., min_length=1)
    middleware_flags: dict[str, Any] | None = Field(default=None)
    tool_policy: dict[str, Any] | None = Field(default=None)
    tool_categories: list[str] | None = Field(default=None)
    knowledge_config_id: str | None = Field(default=None)
    response_format: str | None = Field(default=None)
    status: AgentStatusEnum = Field(default="enabled")
    is_default: bool = Field(default=False)
    greeting_config: GreetingConfigSchema | None = Field(default=None, description="开场白配置")
    # 客诉角色扩展字段
    role_tag: str | None = Field(default=None, max_length=50, description="客诉角色标识，如 front_desk/planner/executor/reviewer")
    business_domain: str | None = Field(default=None, max_length=100, description="业务领域，如 complaint/ecommerce")
    skill_bundle_ids: list[str] | None = Field(default=None, description="绑定的技能包 ID 列表")
    knowledge_scope: str | None = Field(default=None, max_length=200, description="知识检索范围标识")
    review_schema_name: str | None = Field(default=None, max_length=100, description="审查模板名称")
    handoff_rules: dict[str, Any] | None = Field(default=None, description="转人工规则配置")


class AgentCreate(BaseModel):
    """创建智能体 - system_prompt 可选，为空时使用默认值"""

    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    type: AgentTypeEnum = Field(default="product")
    system_prompt: str | None = Field(default=None, min_length=1, description="系统提示词，为空时根据 type 使用默认值")
    middleware_flags: dict[str, Any] | None = Field(default=None)
    tool_policy: dict[str, Any] | None = Field(default=None)
    tool_categories: list[str] | None = Field(default=None)
    knowledge_config_id: str | None = Field(default=None)
    response_format: str | None = Field(default=None)
    status: AgentStatusEnum = Field(default="enabled")
    is_default: bool = Field(default=False)
    greeting_config: GreetingConfigSchema | None = Field(default=None, description="开场白配置")
    # 客诉角色扩展字段
    role_tag: str | None = Field(default=None, max_length=50)
    business_domain: str | None = Field(default=None, max_length=100)
    skill_bundle_ids: list[str] | None = Field(default=None)
    knowledge_scope: str | None = Field(default=None, max_length=200)
    review_schema_name: str | None = Field(default=None, max_length=100)
    handoff_rules: dict[str, Any] | None = Field(default=None)


class AgentUpdate(BaseModel):
    """更新智能体"""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None)
    type: AgentTypeEnum | None = Field(default=None)
    system_prompt: str | None = Field(default=None, min_length=1)
    middleware_flags: dict[str, Any] | None = Field(default=None)
    tool_policy: dict[str, Any] | None = Field(default=None)
    tool_categories: list[str] | None = Field(default=None)
    knowledge_config_id: str | None = Field(default=None)
    response_format: str | None = Field(default=None)
    status: AgentStatusEnum | None = Field(default=None)
    is_default: bool | None = Field(default=None)
    greeting_config: GreetingConfigSchema | None = Field(default=None)
    # 客诉角色扩展字段
    role_tag: str | None = Field(default=None, max_length=50)
    business_domain: str | None = Field(default=None, max_length=100)
    skill_bundle_ids: list[str] | None = Field(default=None)
    knowledge_scope: str | None = Field(default=None, max_length=200)
    review_schema_name: str | None = Field(default=None, max_length=100)
    handoff_rules: dict[str, Any] | None = Field(default=None)


class AgentResponse(AgentBase):
    """智能体响应"""

    id: str
    created_at: datetime
    updated_at: datetime
    knowledge_config: KnowledgeConfigResponse | None = None

    model_config = {"from_attributes": True}


class AgentListResponse(BaseModel):
    """智能体列表响应"""

    items: list[AgentResponse]
    total: int


# ========== Agent Tool ==========


class AgentToolBase(BaseModel):
    """Agent 工具白名单"""

    tool_name: str = Field(..., min_length=1, max_length=100)
    enabled: bool = Field(default=True)


class AgentToolCreate(AgentToolBase):
    """创建工具白名单"""

    pass


class AgentToolUpdate(BaseModel):
    """更新工具白名单"""

    enabled: bool


class AgentToolResponse(AgentToolBase):
    """工具白名单响应"""

    id: int
    agent_id: str

    model_config = {"from_attributes": True}


# ========== FAQ Entry ==========


class FAQEntryBase(BaseModel):
    """FAQ 条目基础"""

    question: str = Field(..., min_length=1)
    answer: str = Field(..., min_length=1)
    category: str | None = Field(default=None, max_length=100)
    tags: list[str] | None = Field(default=None)
    source: str | None = Field(default=None, max_length=200)
    priority: int = Field(default=0)
    enabled: bool = Field(default=True)


class FAQEntryCreate(FAQEntryBase):
    """创建 FAQ 条目"""

    agent_id: str | None = Field(default=None)


class FAQEntryUpdate(BaseModel):
    """更新 FAQ 条目"""

    question: str | None = Field(default=None, min_length=1)
    answer: str | None = Field(default=None, min_length=1)
    category: str | None = Field(default=None)
    tags: list[str] | None = Field(default=None)
    source: str | None = Field(default=None)
    priority: int | None = Field(default=None)
    enabled: bool | None = Field(default=None)


class FAQEntryResponse(FAQEntryBase):
    """FAQ 条目响应"""

    id: str
    agent_id: str | None
    vector_id: str | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class FAQImportRequest(BaseModel):
    """FAQ 批量导入请求"""

    agent_id: str | None = Field(default=None, description="绑定的 Agent ID")
    entries: list[FAQEntryBase] = Field(..., min_length=1)
    rebuild_index: bool = Field(default=True, description="导入后是否重建索引")


class FAQImportResponse(BaseModel):
    """FAQ 导入响应"""

    imported_count: int
    skipped_count: int
    errors: list[str] = Field(default_factory=list)


class FAQUpsertResponse(FAQEntryResponse):
    """FAQ Upsert 响应（含合并状态）"""

    merged: bool = Field(default=False, description="是否执行了合并")
    target_id: str | None = Field(default=None, description="合并目标 FAQ ID")
    similarity_score: float | None = Field(default=None, description="相似度分数")


class FAQExportRequest(BaseModel):
    """FAQ 导出请求参数"""

    agent_id: str | None = Field(default=None, description="按 Agent 过滤")
    category: str | None = Field(default=None, description="按分类过滤")
    enabled: bool | None = Field(default=None, description="按启用状态过滤")
    format: str = Field(default="json", description="导出格式: json, jsonl")


class FAQCategoryStats(BaseModel):
    """FAQ 分类统计"""

    name: str
    count: int


class FAQRecentUpdate(BaseModel):
    """FAQ 最近更新条目"""

    id: str
    question: str
    source: str | None
    updated_at: datetime


class FAQStatsResponse(BaseModel):
    """FAQ 统计响应"""

    total: int = Field(description="FAQ 总数")
    enabled: int = Field(description="启用数量")
    disabled: int = Field(description="禁用数量")
    unindexed: int = Field(description="未索引数量")
    categories: list[FAQCategoryStats] = Field(description="分类分布")
    recent_updates: list[FAQRecentUpdate] = Field(description="最近更新条目")


# ========== 运行时配置（内部使用） ==========


class AgentConfig(BaseModel):
    """运行时 Agent 配置（从 DB 加载后的完整配置）

    用于 AgentService 构建 Agent 实例。
    """

    agent_id: str
    name: str
    type: AgentTypeEnum
    system_prompt: str

    # 工具配置
    tool_categories: list[str] | None = None
    tool_whitelist: list[str] | None = None  # 从 agent_tools 加载
    tool_policy: ToolPolicySchema | None = None

    # 中间件配置
    middleware_flags: MiddlewareFlagsSchema | None = None

    # 知识源
    knowledge_config: KnowledgeConfigResponse | None = None

    # 输出格式
    response_format: str | None = None

    # 版本（用于缓存失效）
    config_version: str | None = None

    # 客诉角色扩展字段
    role_tag: str | None = None
    business_domain: str | None = None
    skill_bundle_ids: list[str] | None = None
    knowledge_scope: str | None = None
    review_schema_name: str | None = None
    handoff_rules: dict[str, Any] | None = None

    model_config = {"from_attributes": True}
