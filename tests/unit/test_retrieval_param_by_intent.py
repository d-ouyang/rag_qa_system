"""检索形态分化与相邻片召回的单元测试（retrieval-param-by-intent）。

观察边界（AGENTS.md 测试缝）：classify() 的返回值、retriever 实参、
落库 rerank JSON 字段、API 响应 sources。不得断言内部函数调用次数。
"""
from core.retrieval_profile import classify


def test_profile_classifier_basic() -> None:
    """否定/例外类 → neg；条款/流程类 → clause；其余 → default。"""
    assert classify("不可以跨年报销吗") == "neg"
    assert classify("有没有例外情况") == "neg"
    assert classify("差旅报销的办理流程") == "clause"
    assert classify("员工使用公司账号有哪些明令禁止的行为") == "default"


def test_profile_neg_overrides_clause() -> None:
    """同时命中 neg 与 clause 词表时，neg 优先（放宽只该发生在否定类上）。"""
    assert classify("超过三十天不能申请报销的规定") == "neg"
