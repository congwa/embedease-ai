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

from app.core.config import settings
from app.services.agent.tools.product.related_categories import CATEGORY_RELATIONS

# 只维护低频工具的业务别名。搜索、详情、价格、对比、引导以及新注册的工具均常驻。
# 复用业务维护的类目，避免「同类商品」和「相近品类」混淆。
_CATEGORY_NAMES = frozenset(CATEGORY_RELATIONS).union(*CATEGORY_RELATIONS.values())
_CATEGORY = re.compile(
    r"分类|类目|类别|品类|大类|种类|门类|板块|分区|目录|专区|频道|栏目|[这那一]栏|"
    r"[几哪这该那]一?类|[哪这那]个区|(?<!同)(?:类|区|栏)(?:[的有里下共从卖都还中分能]|$)|category|categories"
)
# 售后、账号、政策等语境中的「购买」「链接」「分类」容易误召回商品工具。
_OUT_OF_SCOPE = re.compile(
    r"订单|售后|退款|退货|发票|收货|物流|快递|运费|手机号|账号|隐私|政策|协议|"
    r"优惠券|新人券|折扣码|代金券|结账失败|支付问题|购买记录|购买历史|支付失败|付款后|付过款|付完款|扣款|改地址|取消下单|"
    r"人工客服|密码|保修|维修|垃圾分类|照片.{0,6}分类|文件分类|新闻|音乐榜|无线网络|"
    r"连接不上|连不上|打不开|排查|故障|无法连接|怎么设置|无法开机|怎么用|坏了怎么办"
)
# “这双鞋是什么材质”是在查单品详情，“找材质为棉的鞋”才需要按属性列商品。
_DETAIL_QUERY = re.compile(
    r"(?:参数|[a-z]+[0-9]{2,}|[这那][一只个件台款双条辆本袋盒把瓶杯支张套]|刚[才刚发].{0,5}[款台件]|第.{1,4}[个件款台]).{0,14}"
    r"(?:多少|什么|哪些功能|几[斤克寸码]|是否|[吗么?]|如何|怎么样|能不能用)"
)
_FILTER_QUERY = re.compile(r"筛|列[出一下给]|过滤|挑|找|哪些|哪几款|只[看要列]|含有|带有|展示|选出|只留|在售|现货")
# 识别字段约束和带单位的数值，避免为每个类目逐一硬编码属性值。
_ATTRIBUTE_VALUE = re.compile(
    r"[\u4e00-\u9fff]{2,6}(?:是|为|等于|来自|限定在|=)[^什么多少哪几?，,。]{1,15}的(?:单品|商品|产品|款)|"
    r"(?:产地|能效|功率|电压|电量|净含量|内存|分辨率|口味|香型|含量|型号)(?:是|为|=|等于|在)|"
    r"(?<![0-9])[0-9]{1,8}(?:[.][0-9]{1,5})?(?:毫升|升|千克|斤|克|毫安时|毫米|厘米|英寸|寸|码|瓦|伏|赫兹|匹|毫安|[km]?w|mah|ml|kg|cm|mm|[gt]b|hz|英尺)"
)
_COMPARE_ITEMS = re.compile(
    r"(?:[两几]个?[款件台只种]|这[俩两]|这[些几]款|上[一面]款).{0,12}(?:哪个|哪款|哪件|对比|比较|区别)"
)
_ALIASES = {
    "find_similar_products": (
        r"相似|类似|相近|接近|相仿|同款|同类|平替|替代|代替|替换|备选|差不多|一样的|"
        r"像这|同风格|长得像|照着|按.{1,12}样子|别的牌子|这种款|"
        r"同类型|近似|雷同|换一款|换个款|别的款|其他款|其它款|同档|同价位|"
        r"[和跟与].{1,12}(?:很像|挺像|像[的吗么啊呀?]|像$|一样)|外观像|同样|同系列|"
        r"同一个档次|同一种|相当的|差不离|差不太多|换[一几]个款|"
        r"参照|仿照|以.{1,12}为原型|换成别的|替它|同等|同级|同一款|一个风格|similar|alternative"
    ),
    "get_product_purchase_links": (
        r"链接|连结|网址|直达|商品页|详情页|跳转|传送门|下单|购买页|店铺页|直拍|"
        r"怎么.{0,3}买|哪.{0,4}买|如何.{0,3}买|"
        r"入手|求购|想买这|去买|购买|直购|选购页|"
        r"(?:支付|付款|结算|结账|拍下|加购)(?:页|地址|入口|渠道|按钮)|"
        r"(?:怎么|哪|点|去|直接).{0,8}(?:付款|支付|拍下|拍这|结账|结算|加购)|"
        r"(?:商城|商店|网店|店铺|平台|商品|产品|网页|官网)(?:页面|地址|入口|网址)|"
        r"(?:买|拍|购).{0,15}(?:页面|入口|地址)|purchase|checkout|links?|url"
    ),
    "list_all_categories": (
        r"全店|全站|整店|整家店|整个店|整站|完整目录|商品目录|品类目录|分类导航|按类|类目树|"
        r"分(?:成|为|了|成了|有)?[哪几多]|卖哪|卖些?啥|卖些?什么|都卖|有哪几种|经营范围|主营|allcategories"
    ),
    "list_featured_products": (
        r"精选|特选|推荐位|推荐榜|推荐区|钦点|口碑款|爆款|新品|新款|上新|新到|最火|热度|热门|人气|热销|畅销|卖得最|"
        r"卖的最|销量|排行|榜单|推荐商品|商品推荐|高分|好评|必买|性价比|划算|超值|"
        r"值得买|主推|主打|镇店|热卖|力推|力荐|甄选|严选|优选|橱窗|重点展示|强推|强烈推荐|流行|实惠|便宜又好|大家.{0,5}买|"
        r"(?:店长|店主|小编|平台|店铺|商家|商城|首页|官方|本店|店里).{0,6}推荐|"
        r"推荐的?(?:款|清单|榜|区|好物|产品|商品|单品)|招牌|爆品|明星单品|口碑|回购率|叫座|抢手|"
        r"卖[得的]?[好快]|本[月周]推荐|上架不久|新来的|最近.{0,4}上架|"
        r"(?:新|刚|刚刚|才|最近)(?:到货|上架|推出|发布|出的|上市)|"
        r"卖得?最[多快]|最受欢迎|最畅销|最有人气|新货|上榜|畅卖|featured|bestseller|popular|budget|hot"
    ),
    "list_products_by_attribute": (
        r"属性|特征|特点|关键词|关键字|筛选|筛一|过滤|标签|品牌|牌子|型号|款式|风格|"
        r"颜色|色系|尺寸|尺码|大小|规格|材质|面料|功能|适用|包含|带有|含有|带字|标明|"
        r"(?:名称|名字|品名|描述|介绍|标题|摘要).{0,4}(?:[含带有写]|出现|提到|标注)|"
        r"字样|筛出|按字|只留|具备|支持.{1,8}的(?:商品|产品|款)|"
        r"不含|不带|零[糖脂乳卡]|无[糖油盐醇乳]|[一二三四五]级能效|不粘|无添加|无香|低脂|低糖|高蛋白|"
        r"容量|重量|宽度|长度|厚度|成分|大码|小码|短袖|长袖|皮质|纯色|金属|有机|防尘|"
        r"防水|防晒|静音|降噪|防滑|羊毛|不锈钢|可折叠|纯棉|真皮|轻薄|无线|蓝牙|简约|环保|"
        r"[黑白红绿蓝黄紫灰粉橙金银]色|"
        r"attribute|keyword|filter|brand|colou?r"
    ),
    "list_products_by_category": (
        r"类下|类里|里面|旗下|该类|这类|里有|下有|下的|中的|下面|"
        r"(?:类|区|栏|目)的?(?:货|商品|产品|单品)(?!数|总数|均价|价格)|什么商品|"
        r"列出商品|列出产品|看商品|有哪些商品|有什么商品|有哪些产品|有哪些款|哪些货|"
        r"属于|逛逛|浏览|往后翻|继续看一页|按页|翻页|下一页|第[一二三四五六七八九十百0-9]+页|"
        r"换一页|bycategory"
    ),
    "get_category_overview": (
        r"概览|概况|概括|总览|概述|统计|汇总|分布|小结|总结|特色|盘点|概貌|"
        r"件数|价格波动|有多[少大]种|总量|数量|一共几|大盘|价差|(?:多少|几)个?(?:商品|产品|种类|型号)|规模|有几[款件种]|平均价|价格跨度|最[高低]多少钱|"
        r"多少[件款种]|多少到|价格[段带]|价格区间|价格范围|价位|均价|最低价|最高价|"
        r"代表[性商产]|典型商品|热门词|整体情况|大致情况|overview|statistics"
    ),
    "suggest_related_categories": (
        r"相关|关联|推荐分类|推荐类目|推荐品类|推荐其他|其他分类|其它分类|周边|搭配|"
        r"配套|延伸|相邻|联系|一起逛|还能逛|还可以[逛看]|还会看|感兴趣|举一反三|"
        r"接下来|跨品类|顺便看|联动|相配|除了.{1,20}还|连带|顺带|顺路|搭着|一并逛|"
        r"一起[买看]|还[会能想]逛|连着逛|适合搭|搭边|相连|挨着|匹配的[分品]类|"
        r"看完.{0,16}还|逛完|看过.{0,10}还|下一个.{0,10}[逛看]|关系.{0,4}[大近密]|"
        r"(?:别的|其[他它]|类似的)(?:区|类目|类别|大类|品类|专区)|related|suggest"
    ),
}
DEFERRED_PRODUCT_TOOLS = frozenset(_ALIASES)
_PATTERNS = {name: re.compile(aliases) for name, aliases in _ALIASES.items()}


# 只有存在类目语境时才将“介绍”“价格”和“第几件”等歧义词解释为类目动作。
_CATEGORY_OVERVIEW = re.compile(
    r"介绍|了解|简介|分析|数量|数据|规模|多少[件款种]|[几多]少?钱|价[格钱差]|"
    r"标价|高价|低价|平均|通常|普遍|一般|大多|大概|几百|上千|贵不贵|关键词|特征|特点|"
    r"情况|讲讲|说说|整体|总体|行情|范围|有多[少大]|售价|价格带|价差|区间|集中|大致"
)
_CATEGORY_ITEMS = re.compile(
    r"在卖|在售|卖[啥哪些什]|(?<!不用)一件件|一件一件|都有|能选|可选|挑[几一]|列[一出]|"
    r"(?:看|哪些|哪几|什么|全部|所有).{0,3}(?:商品|产品|单品|宝贝|货品|东西|款式)|"
    r"列下|发几|展示|单独列|能看到|进到|打开|展开|几件|可买|按顺序|上架的|"
    r"第.{1,8}[条件款个]|前.{1,3}[条款件个]|一批|所有单品|商品列表|产品清单"
)
_ALL_CATEGORIES = re.compile(
    r"全店|整家店|整个店|全站|总共|一共|按类|几类|一级|分类表|各有|没显示全|完整|全部|所有.{0,8}专区|"
    r"(?:有啥|什么|都有啥|有哪些|卖啥|卖什么|分[为成]?).{0,4}"
    r"(?:品类|分类|类目|种类|目录|大类|门类|类别)|"
    r"(?:所有|全部|每个|各|哪些|多少|哪几)(?:个|种|大|商品|产品)?"
    r"(?:类|品类|分类|大类|门类|分区|板块)"
)
_CATEGORY_NEIGHBORS = re.compile(
    r"关系|有关|相连|搭档|常[买看]|除此之外|还(?:会|适合|推荐).{0,6}[看买逛]|"
    r"(?<!类)别的|其他|其它|另外|别处|相邻|延展|补充|一块|配着|一同|相配"
)
_RELATED_CATEGORY = re.compile(
    r"(?:相似|相近|接近|类似|相仿|同类)的?(?:其他|别的|商品|产品)?"
    r"(?:品类|类目|类别|分类|大类|专区)|"
    r"(?:品类|类目|类别|分类|大类|专区).{1,12}(?:相似|相近|接近|类似|相仿)"
)


def _intent_scores(text: str) -> dict[str, int]:
    """分别给商品动作和类目动作打分，避免多个弱提示压过明确的购买、筛选或浏览需求。"""
    scores = {name: len(set(pattern.findall(text))) for name, pattern in _PATTERNS.items()}
    category = _CATEGORY.search(text)
    named = any(name in text for name in _CATEGORY_NAMES)
    # “书名列一下”“台灯一款款展示”可以省略类目二字。单品问询仍由常驻工具处理。
    if re.search(
        r"(?<!现)在[售卖]|有啥可以买|一款款|一件件|有的款|所有款|款式都|各款|"
        r"这(?:一)?块.{0,10}(?:有啥|有什么|有哪些)|都(?:列|发|摆|拿|展示)|整[排列]|商品清单|产品列表|"
        r"(?:货架|柜台|专区|分区|栏目|频道|品类|类目|目录).{0,8}(?:逛|买|浏览|全部|上架|看看)|"
        r"(?:哪些|全部|列出|都[有什么]).{0,10}(?:可买|可选|在售|清单|列表|在卖|款式)|"
        r"(?:分类|类目|专区|系列|这一栏|区|频道).{0,6}(?:有哪些|卖啥|都有什么|有啥|全部|现货)",
        text,
    ):
        scores["list_products_by_category"] += 1
    if category or named:
        if scores["find_similar_products"] and _RELATED_CATEGORY.search(text):
            scores["suggest_related_categories"] += scores["find_similar_products"]
            scores["find_similar_products"] = 0
        if _CATEGORY_NEIGHBORS.search(text):
            scores["suggest_related_categories"] += 1
        if scores["suggest_related_categories"]:
            scores["suggest_related_categories"] += 3

        # “各类别的数量”查整个目录，“某个类别的数量”查该类统计。
        if category and _ALL_CATEGORIES.search(text):
            scores["list_all_categories"] += 3
        else:
            if _CATEGORY_OVERVIEW.search(text):
                scores["get_category_overview"] += 2
            if _CATEGORY_ITEMS.search(text):
                scores["list_products_by_category"] += 2

        # 只点明一个类目而未给动作时，保留目录和类内列表供模型消歧。
        if not any(scores.values()):
            scores["list_products_by_category"] = 1
            if not named:
                scores["list_all_categories"] = 1

    if _ATTRIBUTE_VALUE.search(text) and (
        _FILTER_QUERY.search(text) or re.search(r"的(?:单品|商品|产品|款|型号)", text)
    ):
        scores["list_products_by_attribute"] += 1
    if (
        scores["list_products_by_attribute"]
        and _DETAIL_QUERY.search(text)
        and (not _FILTER_QUERY.search(text) or "哪些功能" in text)
    ):
        scores["list_products_by_attribute"] = 0
    if _COMPARE_ITEMS.search(text):
        # 两件指定商品比性价比归常驻比较工具，不等同于请求推荐高性价比款。
        scores["list_featured_products"] = 0
    if scores["get_product_purchase_links"] and (
        not scores["find_similar_products"] or re.search(r"链接|地址|页面|入口|网址|下单", text)
    ):
        scores["get_product_purchase_links"] += 2
    if scores["find_similar_products"]:
        scores["find_similar_products"] += 1
    elif scores["list_featured_products"] and not scores["get_category_overview"]:
        # “新品款式”优先取新品，“按款式筛选”则仍由属性工具处理。
        scores["list_featured_products"] += 2
    elif scores["list_products_by_attribute"]:
        scores["list_products_by_attribute"] += 1

    if not any(scores.values()) and re.search(r"(?:商品|产品|单品)(?:列表|清单)", text):
        scores["list_products_by_category"] = 1

    return scores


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

        scores = _intent_scores(text)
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

    def __init__(self, names: frozenset[str], *, agent_id: str | None = None) -> None:
        """只接受工厂从当前 Agent 已授权工具中取出的低频工具名。"""
        self.authorized = names & DEFERRED_PRODUCT_TOOLS
        retriever = ChineseProductToolRetriever()
        if agent_id and agent_id in settings.PRODUCT_TOOL_EMBEDDING_AGENT_IDS:
            from app.services.agent.middleware.semantic_search import SemanticProductToolRetriever
            from app.services.agent.retrieval.product import get_default_product_embeddings

            try:
                retriever = SemanticProductToolRetriever(get_default_product_embeddings())
            except Exception:
                # 仅增强工具搜索，缺失可选服务时仍允许按本地规则选择已授权工具。
                from app.core.logging import get_logger

                get_logger("agent.tool_search").warning("嵌入服务配置不可用，沿用本地检索")
        super().__init__(
            searchable_tools=sorted(self.authorized),
            retriever=retriever,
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
