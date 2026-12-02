"""检索形态分类：neg / clause / default（retrieval-param-by-intent 任务 1.x）。

确定性正则、不调模型：检索参数必须稳定可测——同一个问句两轮行为不同，评测就没法归因
（design D1）。词表从最保守起步：误放宽的代价（噪声文档进上下文）比漏放宽更难收拾；
调整词表必须回跑 golden_gaps 15 题 + 42 题对照（design D5）。
"""
from __future__ import annotations

import re

# 否定 / 例外类问法：库里往往有正面规定，问的是「什么情况不适用」。
# 注意「禁止」不在此列——「哪些行为是禁止的」是在问成文内容，归 clause 更贴切。
_NEG_PATTERN = re.compile(
    r"不可以|不能|无法|是否(?:可以|能够|允许)|有没有(?:例外|可能)|例外情况|不得"
)

# 条款 / 流程类问法：答案是成文的制度条文，加大召回面能把相关条款整段带进来。
_CLAUSE_PATTERN = re.compile(
    r"规定|制度|流程|办法|条例|第[一二三四五六七八九十\d]+条|申(?:请|报|办)|手续|审批"
)


def classify(question: str) -> str:
    """把问句分为 neg / clause / default 三种检索形态。

    neg 优先于 clause（同时命中按 neg）。返回值只供服务端选检索参数，
    不暴露给模型与 API 层（执行落位是服务端策略）。
    """
    text = (question or "").strip()
    if not text:
        return "default"
    if _NEG_PATTERN.search(text):
        return "neg"
    if _CLAUSE_PATTERN.search(text):
        return "clause"
    return "default"


# 形态 → 检索参数覆盖（design D2/D5）。初始值来自 review 预研：
# 否定/条款类需要更大召回面（放宽阈值 + 加大 top_k），default 不在表里 = 零行为变化。
# 调整数值必须回跑 golden_gaps 15 题 + 42 题对照（design D5）。
PROFILE_PARAMS: dict[str, dict[str, float | int]] = {
    "neg": {"top_k": 10, "score_threshold": 0.05},
    "clause": {"top_k": 10, "score_threshold": 0.05},
}
