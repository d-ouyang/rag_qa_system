"""retry-on-low-recall 的行为测试（占位，尚未写断言）。

为什么这里没有断言
------------------
SDD/TDD 组合流程里，测试要对着 **delta spec 写明的场景** 写。行为还没被问清楚
就先写测试，等于把想象焊死——以后实现会去迁就一个没人确认过的预期。

使用顺序
--------
1. `/grill-with-docs`：把「低召回」这个词问清楚（阈值不过 / 零召回 / grounding
   不通过 / 拒答 是四件不同的事，必须在 GLOSSARY.md 里各占一条）。
2. `/openspec-propose retry-on-low-recall`：生成 proposal、delta spec、design、tasks。
3. 把 spec 里第一条场景翻译成下面 `test_` 开头的函数，先运行
   `make test-unit T=tests/unit/test_retry_on_low_recall.py`，**看到它红**。
4. 写刚好让它绿的实现，再重构（保持绿）。
5. 重复 3~4 直到 tasks 勾完，最后 `/openspec-archive-change` 合并进主规格。

测试缝（观察边界）
------------------
只从这两处观察行为：
  · qa_flow 的状态转移（terminal state 落在哪个 decision）
  · 对外返回/落库的字段（decision、重试次数、最终是否生成答案）
不要断言 retriever 内部调用次数、私有函数名、日志文本——内部改名不该让测试变红。
"""

import pytest


@pytest.mark.skip(reason="等 openspec change retry-on-low-recall 的场景定稿后替换本函数")
def test_placeholder() -> None:
    """占位：让 pytest 能收集到本文件，同时明确「这里还没有任何行为被约定」。"""
