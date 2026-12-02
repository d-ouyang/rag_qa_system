"""检索形态分化与相邻片召回的单元测试（retrieval-param-by-intent）。

观察边界（AGENTS.md 测试缝）：classify() 的返回值、retriever 实参、
落库 rerank JSON 字段、API 响应 sources。不得断言内部函数调用次数。
"""
import core.rag_chain as rc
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


from tests.unit.test_retry_on_low_recall import (
    _Intent,
    _LLMClient,
    _Retriever,
    _rerank,
)


class _CapturingRetriever(_Retriever):
    """记录每次 retrieve 实参的桩：参数分化只看「服务端传了什么」。"""

    def __init__(self, by_query: dict[str, tuple[list, dict | None]]) -> None:
        super().__init__(by_query)
        self.captured: list[dict] = []

    def retrieve(self, query, top_k=None, filter_dict=None, return_score=False,
                 vector_query=None, trace_out=None, score_threshold=None):
        self.captured.append({
            "query": query, "top_k": top_k, "score_threshold": score_threshold,
        })
        return super().retrieve(query, top_k=top_k, filter_dict=filter_dict,
                                return_score=return_score, vector_query=vector_query,
                                trace_out=trace_out, score_threshold=score_threshold)


def _capturing_chain(monkeypatch, question: str):
    from core.memory_manager import MemoryManager
    from core.session_store import MemorySessionStore
    from core.rag_chain import RAGChain
    from tests.unit.test_retry_on_low_recall import _LLMClient

    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    retriever = _CapturingRetriever({
        question: ([], _rerank(0.0728, threshold=0.1)),
        "*": ([], _rerank(0.0728, threshold=0.1)),
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(question),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    return chain, retriever


def test_neg_profile_passes_overrides_to_retriever(monkeypatch) -> None:
    """neg 形态：本轮所有检索实参 top_k=10 / score_threshold=0.05（review 预研参数）。"""
    question = "不可以跨年报销吗"
    chain, retriever = _capturing_chain(monkeypatch, question)
    result = chain.query(question, "s-neg-params", owner_id=None)
    main_calls = [c for c in retriever.captured if c["query"] == question]
    assert main_calls, f"没有主检索调用: {retriever.captured}"
    for c in main_calls:
        assert c["top_k"] == 10, f"主检索 top_k 未分化: {c}"
        assert c["score_threshold"] == 0.05, f"主检索 score_threshold 未分化: {c}"
    # 兜底路（p4.2d）/重试路（p4.6）按设计保持默认参数，不在断言范围内
    assert result["qa_trace"]["decision"] in ("zero_recall", "rag_qa")


def test_default_profile_unchanged(monkeypatch) -> None:
    """default 形态不传覆盖参——普通问句行为与改造前逐字段一致（防误伤快照）。"""
    question = "员工使用公司账号有哪些明令禁止的行为"
    chain, retriever = _capturing_chain(monkeypatch, question)
    result = chain.query(question, "s-default-params", owner_id=None)
    for c in retriever.captured:
        assert c["top_k"] is None, f"default 不应传 top_k: {c}"
        assert c["score_threshold"] is None, f"default 不应传 score_threshold: {c}"
    trace = result["qa_trace"]
    assert trace["threshold"] == 0.1
    assert trace["top1_before_filter"] == 0.0728


def test_profile_params_in_rerank_trace() -> None:
    """真实 retrieve() 路径：实际使用的参数写进 rerank 轨迹（JSON 免迁移）。

    module20「构造禁用后注入打桩器」惯例：use_reranker=False 不触发热构建，
    注入打桩器并撤销显式禁用标记，让真实 retrieve 代码路径跑起来。
    """
    from core.retriever import RAGRetriever
    from langchain_core.documents import Document

    class _Store:
        store_type = "fake"  # module20 同款：retrieve 日志会读它

        def similarity_search_with_score(self, query, k=5, filter_dict=None):
            docs = [
                Document(page_content=f"片段{i}", metadata={"chunk_id": f"d1:{i}"})
                for i in range(3)
            ]
            return [(d, 0.09 - i * 0.01) for i, d in enumerate(docs)]

    class _Reranker:
        """记录「被写入的生效阈值」——_rank 会检索前把它写回重排器（P4-2 热更新模式）。"""

        def __init__(self) -> None:
            self.score_threshold = 0.1
            self.last_trace: dict = {}
            self.last_rejected_docs: list = []
            self.seen_thresholds: list[float | None] = []

        def rerank(self, query, documents, top_k=None):
            self.seen_thresholds.append(self.score_threshold)
            scored = [(d, round(0.09 - i * 0.01, 6)) for i, d in enumerate(documents)]
            self.last_trace = {
                "threshold": self.score_threshold,
                "top1_before_filter": scored[0][1] if scored else None,
                "filtered_count": 0,
                "candidates": [
                    {"chunk_id": None, "rerank_score": sc, "passed_threshold": True}
                    for _, sc in scored
                ],
            }
            return scored[:top_k] if top_k else scored

    rr = RAGRetriever(vector_store=_Store(), use_reranker=False,  # type: ignore[arg-type]
                      top_k=5, score_threshold=0.1)
    rr.reranker = _Reranker()
    rr._rerank_override = None  # 撤销「显式禁用」，注入的打桩器生效

    # 带覆盖参：neg/clause 形态 → 生效阈值 0.05。⚠️ 必须传 trace_out——
    # 参数记录写在「本次调用的轨迹」里，不传就没有载体（教训：断言前先核载体）。
    trace1: dict = {}
    rr.retrieve("测试查询", score_threshold=0.05, trace_out=trace1)
    assert rr.reranker.seen_thresholds[-1] == 0.05
    assert trace1["rerank"]["effective_top_k"] == 5
    assert trace1["rerank"]["effective_threshold"] == 0.05

    # 不带覆盖参：回到全局热读值（构造时的 0.1）
    trace2: dict = {}
    rr.retrieve("测试查询", trace_out=trace2)
    assert rr.reranker.seen_thresholds[-1] == 0.1
    assert trace2["rerank"]["effective_threshold"] == 0.1
