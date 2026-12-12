"""只从用户明确表达的中文条件提取会话事实。状态跟随会话检查点，不进入共享 Agent。"""

import re
from collections.abc import Iterable
from typing import Literal

from langchain_core.messages import AnyMessage, HumanMessage
from pydantic import BaseModel, Field

FACTS_KEY = "embedease_facts_v1"
HANDOFF_KEY = "embedease_handoff_v1"
CURSOR_KEY = "embedease_handoff_cursor"

_NUMBER = r"[0-9]{1,8}(?:\.[0-9]{1,2})?"
_AMOUNT = rf"{_NUMBER}(?:\s*元?\s*[-~～至到]\s*{_NUMBER})?"
_CHANGE = r"(?:调整|改|提高|增加|降|减|更正|换|纠正)(?:为|成|到)"
_BUDGET = re.compile(
    rf"(?:预算(?:上限)?\s*(?:(?:从\s*)?{_NUMBER}\s*元?\s*(?={_CHANGE}))?\s*"
    rf"(?:{_CHANGE}|是|为|最多|不超过|控制在|[:：])?\s*[¥￥]?\s*"
    rf"|(?:最多|不超过)\s*(?={_NUMBER}\s*元))"
    rf"(?P<amount>{_AMOUNT})\s*(?:元|块)?(?![0-9.a-zA-Z万千百折%美欧英日港韩刀])"
)
_ORDER = re.compile(
    rf"(?:订单(?:编号|号码|号)|单号)\s*(?:{_CHANGE}|是|为|[:：])?\s*#?"
    r"\s*(?P<id>[A-Za-z0-9][A-Za-z0-9_-]{2,39})(?![A-Za-z0-9_-])"
)
# 仅保留已知属性，避免将任意聊天正文或指令复制到后续摘要。
_PREFERENCES = {
    "颜色": "黑色|白色|红色|蓝色|绿色|粉色|灰色|金色|银色|紫色|黄色|橙色|米色",
    "品牌": "苹果|华为|小米|索尼|三星|联想|荣耀|戴尔|华硕|漫步者|森海塞尔|JBL|Bose",
    "功能": "降噪|防水|无线|有线|轻便|轻薄|便携|长续航|快充|大容量",
}
_TOPICS = {
    "发货": "发货",
    "物流": "物流|快递",
    "退款": "退款",
    "退换货": "退货|换货",
    "赔付": "赔付|赔偿",
}
_REQUEST = re.compile(
    r"帮|请|查|跟进|确认|催|想|需要|能否|什么|怎么|多久|何时|什么时候|还没|没有|进度|[吗呢？?]"
)
_RESOLVED = re.compile(r"不用|不必|无需|取消|已解决|解决了|已收到|收到了|已到账|到账了|别再")
_WANTS = re.compile(r"喜欢|偏好|优先|想要|想买|只要|首选|倾向|要选|考虑|改成|改为|换成")
_WITHDRAW = re.compile(
    r"撤回|取消|不限|无所谓|都行|不挑|不限制|不再要求|不再偏好|不需要|随意|不要了"
)
_FIELDS = Literal["预算", "订单号", "颜色", "品牌", "功能"]


class ConversationFacts(BaseModel):
    """摘要只展示最新值。另存上次废弃的预算用于识别工具是否沿用旧筛选参数。"""

    confirmed: dict[_FIELDS, str] = Field(default_factory=dict)
    corrected: list[_FIELDS] = Field(default_factory=list)
    pending: list[str] = Field(default_factory=list)
    replaced_budget: str | None = None

    def _set(self, field: _FIELDS, value: str | None) -> None:
        """替换或撤销单个条件，避免重复记录和回放旧值。"""
        old = self.confirmed.get(field)
        if field == "预算" and old and old != value:
            self.replaced_budget = old
        if (value is None or (old and old != value)) and field not in self.corrected:
            self.corrected.append(field)
        if value is None:
            self.confirmed.pop(field, None)
        else:
            self.confirmed[field] = value

    def apply(self, text: str) -> None:
        """按分句顺序处理，金额和订单号必须有明确的字段提示。"""
        text = re.sub(r"(?<=[0-9]),(?=[0-9]{3}(?![0-9]))", "", text)
        for clause in re.split(r"[，,。；;！!\n]", text):
            clause = clause.strip()
            if not clause or re.search(r"假如|如果|假设|举例|例如|比如", clause):
                continue
            if re.search(
                r"预算(?:已)?(?:取消|不限|不限制|没限制|无上限|撤回)|(?:取消|撤回|不设|不限)预算",
                clause,
            ):
                self._set("预算", None)
            elif budget := _BUDGET.search(clause):
                amount = budget["amount"]
                if not clause[: budget.start()].endswith(("不是", "不按")):
                    amount = re.sub(r"\s*元?\s*[-~～至到]\s*", "–", amount)
                    approx = (
                        "左右" if re.match(r"(?:左右|上下|附近)", clause[budget.end() :]) else ""
                    )
                    self._set("预算", amount + "元" + approx)
                    if re.search(_CHANGE, budget[0]) and "预算" not in self.corrected:
                        self.corrected.append("预算")
            elif within := re.search(rf"(?<![0-9.])({_NUMBER})\s*元(?:以内|以下|之内)", clause):
                self._set("预算", within[1] + "元")
            elif "预算" in self.confirmed and (
                changed := re.fullmatch(rf"{_CHANGE}\s*({_AMOUNT})\s*元?", clause)
            ):
                self._set("预算", changed[1] + "元")

            if "撤回偏好" in clause or "偏好全部取消" in clause:
                for field in _PREFERENCES:
                    if field in self.confirmed:
                        self._set(field, None)
            if re.search(
                r"单号(?:错了|有误|作废|撤回)|(?:忘掉|撤回|取消记录)(?:订单号|单号)", clause
            ):
                self._set("订单号", None)
            if order := _ORDER.search(clause):
                if any(c.isdigit() for c in order["id"]):
                    self._set("订单号", order["id"])

            for field, choices in _PREFERENCES.items():
                option = re.search(choices, clause)
                if _WITHDRAW.search(clause) and (field in clause or option or "所有偏好" in clause):
                    self._set(field, None)
                elif option and re.search(r"不要|不想要|不喜欢|排除", clause):
                    self._set(field, "排除" + option[0])
                elif option and _WANTS.search(clause):
                    self._set(field, option[0])

            for topic, pattern in _TOPICS.items():
                if not re.search(pattern, clause):
                    continue
                if _RESOLVED.search(clause):
                    if topic in self.pending:
                        self.pending.remove(topic)
                elif _REQUEST.search(clause) and topic not in self.pending:
                    self.pending.append(topic)

    def render(self) -> str:
        """不提供业务结论。更正仅列字段及撤回动作，不向模型重放过期值。"""
        confirmed = "、".join(f"{k}={v}" for k, v in self.confirmed.items())
        changed = "、".join(
            f"{k}最终改为{self.confirmed[k]}"
            if k in self.confirmed
            else ("订单号已撤回" if k == "订单号" else f"{k}已撤回（不限）")
            for k in self.corrected
        )
        return (
            "会话摘要（用户陈述，价格、订单归属及状态以业务系统为准）\n"
            f"已确认的用户条件：{confirmed or '无'}\n"
            f"用户更正：{changed or '无'}\n"
            f"用户要求查询的待核实事项：{'、'.join(self.pending) or '无'}"
        )


def is_summary(message: AnyMessage) -> bool:
    """只认框架附带的标记，不从用户提供的文本解析历史摘要。"""
    return (
        isinstance(message, HumanMessage)
        and message.additional_kwargs.get("lc_source") == "summarization"
    )


def collect_facts(messages: Iterable[AnyMessage]) -> ConversationFacts:
    """从已压缩历史或交接快照开始，按时间应用后续用户修订。"""
    facts = ConversationFacts()
    for message in messages:
        if not isinstance(message, HumanMessage):
            continue
        metadata = message.additional_kwargs
        if is_summary(message):
            if FACTS_KEY in metadata:
                facts = ConversationFacts.model_validate(metadata[FACTS_KEY])
            continue
        if HANDOFF_KEY in metadata:
            facts = ConversationFacts.model_validate(metadata[HANDOFF_KEY])
        facts.apply(message.text)
    return facts


class NoConversationFacts(Exception):
    """无可结构化的内容时交由现有摘要模型处理。"""


def summarize_facts(messages: list[AnyMessage]) -> str:
    """供 LangChain 调用。仅对要压缩的历史生成摘要，保留区由模型请求单独处理。"""
    facts = collect_facts(messages)
    if not (facts.confirmed or facts.pending or facts.corrected):
        raise NoConversationFacts
    return facts.render()
