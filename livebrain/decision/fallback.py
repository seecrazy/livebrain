"""兜底话术池（DESIGN §6.10）：LLM 全链熔断时的大话术池。

防"短周期机械重复"（平台反录播规则）：
- 每品多模板乱序轮播，不连续重复；
- 通过占位符注入实时元素（在线人数），即使同一模板每次内容也不同。
"""
import random
from typing import Dict, List, Optional

from ..util import uid
from . import slots
from .field_controller import StageStrategy
from .types import PRIORITY_MID, SpeechTask, TRACK_FALLBACK

_POOL: List[str] = [
    "{product_name}这款我们主打的就是性价比，详情页说得明明白白，喜欢的宝宝先加购～",
    "刚进来的宝宝看下 {product_name}，有不懂的随时问，我看到都会说～",
    "现在 {online} 位宝宝在线，{product_name} 链接就在下方小黄车，去哪拍我再说一遍哈～",
    "{product_name} 怎么选、适不适合，一句话说不完，宝宝们看详情页的说明图，很清楚～",
    "老粉都知道我们家节奏，{product_name} 今天价格给到位了，犹豫的宝宝先领券加购～",
    "有宝宝问效果，我不敢乱说，{product_name} 的成分和用法详情页都有，看完再拍不亏～",
]

# 含 {online} 的模板：真实数据模式下在线数未知（0）时跳过——
# 对真观众播「现在 0 位宝宝在线」是伪造数据，宁可少一句
_ONLINE_TEMPLATES = frozenset(i for i, t in enumerate(_POOL) if "{online}" in t)


class FallbackSpeaker:
    def __init__(self) -> None:
        self._order: List[int] = []
        self._pos = 0
        self._recent: List[int] = []

    def _next_index(self, exclude: frozenset) -> int:
        eligible = [i for i in range(len(_POOL)) if i not in exclude]
        if not eligible:                              # 理论不可达：仅 1 个 online 模板
            eligible = list(range(len(_POOL)))
        # 池过滤条件变了（online 从未知变为有值等）：重建乱序，防止旧轮播序泄漏
        if not self._order or set(self._order) != set(eligible):
            self._order = eligible
            random.shuffle(self._order)
            self._pos = 0
        index = self._order[self._pos]
        self._pos += 1
        if self._pos >= len(self._order):
            self._order = []
        return index

    def next(self, product_name: str, online: int, strategy: StageStrategy,
             origin: str = "", clock=None,
             facts: Optional[Dict[str, str]] = None) -> SpeechTask:
        exclude = _ONLINE_TEMPLATES if not online or int(online) <= 0 \
            else frozenset()
        # 避免与最近 2 次重复
        for _ in range(4):
            index = self._next_index(exclude)
            if index not in self._recent:
                break
        self._recent.append(index)
        if len(self._recent) > 2:
            self._recent = self._recent[-2:]

        template = _POOL[index]
        all_facts = {"product_name": product_name, "online": str(online)}
        if facts:
            all_facts.update(facts)
        text, unfilled = slots.fill(template, all_facts)
        if text is None:  # 理论不可达：兜底模板只用 product_name/online
            text = "宝宝们稍等哈，马上继续讲～"
        now = clock.now() if clock else 0.0
        return SpeechTask(
            task_id=uid("spk"), track=TRACK_FALLBACK, sentences=[text],
            priority=PRIORITY_MID, emotion=strategy.emotion, ops=[],
            origin=origin, source="fallback_pool",
            facts=all_facts, created_ts=now)
