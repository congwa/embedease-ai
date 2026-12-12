"""导购工具的本地中文检索。仅对 LangChain 本次传入的授权目录排序。"""

import re
import unicodedata
from collections.abc import Callable, Sequence
from typing import Any

from langchain.agents.middleware import ToolSearchMiddleware
from langchain.agents.middleware.tool_search import SearchHit, ToolSearchState
from langchain.agents.middleware.types import ToolCallRequest
from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from langgraph.runtime import Runtime
from langgraph.types import Command, Overwrite

from app.services.agent.tools.product.related_categories import CATEGORY_RELATIONS

# 只维护低频工具的业务别名。搜索、详情、价格、对比、引导以及新注册的工具均常驻。
# 复用业务维护的类目，避免「同类商品」和「相近品类」混淆。
_CATEGORY_NAMES = frozenset(CATEGORY_RELATIONS).union(*CATEGORY_RELATIONS.values())
_CATEGORY = re.compile(
    r"分类|类目|类别|品类|大类|种类|门类|板块|分区|目录|专区|[几哪这]一?类|category|categories"
)
# 售后、账号、政策等语境中的「购买」「链接」「分类」容易误召回商品工具。
_OUT_OF_SCOPE = re.compile(
    r"订单|售后|退款|退货|发票|收货|物流|快递|运费|手机号|账号|隐私|政策|协议|"
    r"购买记录|购买历史|垃圾分类|照片|文件分类"
)
_ALIASES = {
    "find_similar_products": (
        r"相似|类似|相近|接近|相仿|同款|同类|平替|替代|代替|替换|备选|差不多|一样的|"
        r"像这|同风格|长得像|照着|按.{1,12}样子|别的牌子|这种款|"
        r"同类型|近似|雷同|换一款|换个款|别的款|其他款|其它款|同档|同价位|similar|alternative"
    ),
    "get_product_purchase_links": (
        r"链接|连结|网址|直达|商品页|详情页|跳转|传送门|下单|"
        r"怎么.{0,3}买|哪.{0,4}买|如何.{0,3}买|"
        r"入手|求购|想买这|去买|购买|purchase|checkout|links?|url"
    ),
    "list_all_categories": (
        r"全店|全站|整店|完整目录|商品目录|品类目录|分类导航|按类|"
        r"分哪|分几|卖什么|卖哪|卖些啥|卖啥|经营范围|主营|allcategories"
    ),
    "list_featured_products": (
        r"精选|爆款|新品|新款|上新|新到|新上架|刚上架|新上市|最火|热门|人气|热销|畅销|卖得好|卖得最|"
        r"卖的最|销量|排行|榜单|推荐商品|商品推荐|高分|好评|必买|性价比|划算|超值|"
        r"值得买|主推|主打|镇店|热卖|流行|实惠|便宜又好|大家.{0,5}买|"
        r"店长推荐|featured|bestseller|popular|budget|hot"
    ),
    "list_products_by_attribute": (
        r"属性|特征|特点|关键词|关键字|筛选|筛一|过滤|标签|品牌|牌子|型号|款式|风格|"
        r"颜色|色系|尺寸|尺码|大小|规格|材质|面料|功能|适用|包含|带有|含有|带字|标明|"
        r"(?:名称|名字|品名|描述|标题).{0,3}[含带有写]|"
        r"防水|纯棉|真皮|轻薄|无线|蓝牙|简约|环保|[黑白红绿蓝黄紫灰粉橙金银]色|"
        r"attribute|keyword|filter|brand|colou?r"
    ),
    "list_products_by_category": (
        r"类下|类里|里面|旗下|该类|这类|里有|下有|下的|中的|下面|"
        r"(?:类|区|栏|目)的?(?:货|商品|产品|单品)|什么商品|"
        r"列出商品|列出产品|看商品|有哪些商品|有什么商品|有哪些产品|有哪些款|哪些货|"
        r"属于|逛逛|浏览|按页|翻页|下一页|第.{1,8}[页条件款]|前.{1,3}[条款件个]|bycategory"
    ),
    "get_category_overview": (
        r"概览|概况|概括|简介|介绍|了解|总览|概述|统计|汇总|分析|数据|分布|数量|总结|特色|"
        r"多少[件款种]|多少到|价格[段带]|价格区间|价格范围|价位|均价|最低价|最高价|"
        r"代表[性商产]|热门词|关键词|整体情况|大致情况|overview|statistics"
    ),
    "suggest_related_categories": (
        r"相关|关联|推荐分类|推荐类目|推荐品类|推荐其他|其他分类|其它分类|周边|搭配|"
        r"配套|延伸|相邻|联系|一起逛|还能逛|还可以[逛看]|还会看|感兴趣|举一反三|"
        r"接下来|跨品类|除了.{1,20}还|related|suggest"
    ),
}
DEFERRED_PRODUCT_TOOLS = frozenset(_ALIASES)
_PATTERNS = {name: re.compile(aliases) for name, aliases in _ALIASES.items()}


class ChineseProductToolRetriever:
    """按工具名、中文意图和分类上下文排序。查不到时返回空列表，不用无关工具补齐。"""

    def __init__(self, *, k: int = 5) -> None:
        """每次搜索最多加载 k 个低频工具。"""
        if k < 1:
            raise ValueError("k 必须为正数")
        self.k = k

    def retrieve(
        self, query: str, tools: Sequence[BaseTool], runtime: ToolRuntime
    ) -> list[SearchHit]:
        """目录来自当前 Agent，无跨请求缓存，禁止根据别名自行实例化工具。"""
        text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", query).casefold())
        candidates = {tool.name: tool for tool in tools if tool.name in DEFERRED_PRODUCT_TOOLS}
        if text in DEFERRED_PRODUCT_TOOLS:
            return [SearchHit(candidates[text], 1.0)] if text in candidates else []

        if not candidates or _OUT_OF_SCOPE.search(text):
            return []

        # 对商品目录、类内商品、类目概览和关联类目区分动作，不用同一个「分类」加载四个工具。
        scores = {name: len(set(pattern.findall(text))) for name, pattern in _PATTERNS.items()}
        category = _CATEGORY.search(text)
        named = any(name in text for name in _CATEGORY_NAMES)
        if category and scores["find_similar_products"]:
            scores["suggest_related_categories"] += scores.pop("find_similar_products") + 1
        if category and re.search(r"所有|全部|每个|各|总共|一共|多少|哪几|按类", text):
            scores["list_all_categories"] += 2
        if named and re.search(r"多少钱|[几多]少?[件款]|关键词|价格|价钱", text):
            scores["get_category_overview"] += 2
        if (category or named) and scores["suggest_related_categories"]:
            scores["suggest_related_categories"] += 2
        if not any(scores.values()):
            if named or re.search(r"(?:商品|产品|单品)(?:列表|清单)", text):
                scores["list_products_by_category"] = 1
            elif category:
                scores["list_all_categories"] = 1

        # 只在传入目录中物化结果。即使词表知道某项能力，也不能据此扩大调用权限。
        ranked = sorted(
            (name for name in candidates if scores.get(name)),
            key=lambda name: (-scores[name], name),
        )
        return [SearchHit(candidates[name], scores[name]) for name in ranked[: self.k]]


def _format_hits(hits: Sequence[SearchHit], loading: str | None) -> str:
    """参数说明随下一次模型调用的工具定义下发，避免在历史中重复存储。"""
    if not hits:
        return "未找到匹配工具。请使用当前可用工具或询问用户以澄清需求，不要猜测工具名。"
    return "已加载，可在下一步调用：" + "、".join(hit.tool.name for hit in hits)


class ProductToolSearchMiddleware(ToolSearchMiddleware):
    """按轮次发现导购工具，执行时同时校验建图授权和本轮搜索记录。"""

    def __init__(self, names: frozenset[str]) -> None:
        """只接受工厂从当前 Agent 已授权工具中取出的低频工具名。"""
        self.authorized = names & DEFERRED_PRODUCT_TOOLS
        super().__init__(
            searchable_tools=sorted(self.authorized),
            retriever=ChineseProductToolRetriever(),
            search_tool_description=(
                "按中文需求查找其他导购工具。例如查找平替、购买链接、商品分类或精选推荐。"
                "每轮先搜索，等结果返回后再调用找到的工具。"
            ),
            format_results=_format_hits,
        )

    def before_agent(self, state: ToolSearchState, runtime: Runtime) -> dict[str, Any]:
        """覆盖框架默认的历史恢复，避免旧检查点或复制的工具消息替新一轮授予权限。"""
        return {"tool_search_loaded": Overwrite({})}

    def _reject(self, request: ToolCallRequest) -> ToolMessage | None:
        """绑定只决定模型可见性。额外拦截猜测工具名、同批抢跑和越权调用。"""
        name = request.tool_call["name"]
        if request.tool is not None and request.tool.name == name:
            if name not in DEFERRED_PRODUCT_TOOLS:
                return None
            loaded = request.runtime.state.get("tool_search_loaded") or {}
            if name in self.authorized and name in loaded:
                return None
        return ToolMessage(
            "此工具当前不可用。请先使用 tool_search 查找可用工具或向用户澄清需求。",
            name=name,
            tool_call_id=request.tool_call["id"],
            status="error",
        )

    def wrap_tool_call(self, request: ToolCallRequest, handler: Callable) -> ToolMessage | Command:
        """同步调用同样要求先在本轮发现工具。"""
        return self._reject(request) or super().wrap_tool_call(request, handler)

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: Callable
    ) -> ToolMessage | Command:
        """只读取当前调用图的状态，不在缓存的中间件中保存会话数据。"""
        return self._reject(request) or await super().awrap_tool_call(request, handler)
