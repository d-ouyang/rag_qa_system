"""零召回提交前的一次原阈值重检索。

观察边界只有问答结果里的 decision / answer / sources，以及 qa_trace 字段。
"""

from types import SimpleNamespace

import pytest
from langchain_core.documents import Document

import core.rag_chain as rc
from core import qa_trace_repo
from core.intent_router import Intent, IntentResult
from core.memory_manager import MemoryManager
from core.rag_chain import RAGChain
from core.schema import qa_trace_table
from core.session_store import MemorySessionStore


class _LLM:
    def __init__(self, text: str) -> None:
        self.text = text

    def invoke(self, _prompt):
        return SimpleNamespace(content=self.text, usage_metadata=None)

    def stream(self, _prompt):
        yield SimpleNamespace(content=self.text, usage_metadata=None)


class _LLMClient:
    provider = "fake"
    model_name = "fake"

    def __init__(self, text: str) -> None:
        self._llm = _LLM(text)

    def get_llm(self):
        return self._llm

    def get_model_info(self) -> dict:
        return {"provider": "fake"}


class _Retriever:
    def __init__(self, by_query: dict[str, tuple[list, dict | None]]) -> None:
        self.by_query = by_query
        self.reranker = object()

    def retrieve(self, query, top_k=None, filter_dict=None, return_score=False,
                 vector_query=None, trace_out=None, score_threshold=None):
        if query in self.by_query:
            docs, rerank = self.by_query[query]
        else:
            docs, rerank = self.by_query["*"]
        if trace_out is not None:
            trace_out["rerank"] = None if rerank is None else dict(rerank)
            trace_out["hybrid"] = None
        return list(docs)

    def get_last_rerank_trace(self):
        return None

    def get_last_hybrid_trace(self):
        return None


class _Intent:
    def classify(self, _question: str) -> IntentResult:
        return IntentResult(intent=Intent.POLICY_CONSULT, source="rule")


def _rerank(top1: float, *, threshold: float = 0.1) -> dict:
    return {
        "threshold": threshold,
        "top1_before_filter": top1,
        "filtered_count": 1,
        "candidates": [
            {
                "chunk_id": "1:0",
                "file_name": "a.md",
                "rerank_score": top1,
                "passed_threshold": top1 >= threshold,
            }
        ],
    }


def _ask(monkeypatch, question: str, *, top1: float | None, rewrite: str, session_id: str = "s-retry"):
    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    rerank = None if top1 is None else _rerank(top1)
    retriever = _Retriever({
        question: ([], rerank),
        "*": ([], rerank),
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(rewrite),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    return chain.query(question, session_id, owner_id=None)


def test_no_retry_without_top_score(monkeypatch) -> None:
    result = _ask(monkeypatch, "怎么申请报销", top1=None, rewrite="报销申请规定", session_id="s-no-top1")
    trace = result["qa_trace"]
    assert "retry_query" in trace, f"retry_query 缺失，实际键 {sorted(trace)}"
    assert trace["retry_query"] is None
    assert trace["retry_top1_before"] is None
    assert trace["decision"] == "zero_recall"


def test_no_second_retry_after_tail_normalization(monkeypatch) -> None:
    result = _ask(monkeypatch, "年假有几天？", top1=0.0728, rewrite="年假规定", session_id="s-tail")
    trace = result["qa_trace"]
    assert "retry_query" in trace, f"retry_query 缺失，实际键 {sorted(trace)}"
    assert trace["retry_query"] is None
    assert trace["decision"] == "zero_recall"


def test_no_retry_for_personal_data(monkeypatch) -> None:
    result = _ask(
        monkeypatch, "我的年假余额", top1=0.0728, rewrite="年假余额查询", session_id="s-personal",
    )
    trace = result["qa_trace"]
    assert "你问的是个人业务数据" in result["answer"]
    assert trace["retry_query"] is None
    assert trace["decision"] == "zero_recall"


def test_no_retry_for_action_request(monkeypatch) -> None:
    result = _ask(
        monkeypatch, "给我订一张机票", top1=0.0728, rewrite="机票预订流程", session_id="s-action",
    )
    trace = result["qa_trace"]
    assert "这个我做不到" in result["answer"]
    assert trace["retry_query"] is None
    assert trace["decision"] == "zero_recall"


def test_retry_query_when_score_present_and_tail_unchanged(monkeypatch) -> None:
    """原问与重试问给不同 rerank：retry_top1_before 必须是「重试前」的主检索分（review ③）。"""
    question = "怎么申请报销"
    top1 = 0.0728
    retriever = _Retriever({
        question: ([], _rerank(top1, threshold=0.1)),
        "*": ([], _rerank(0.05, threshold=0.1)),
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient("报销申请规定"),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    result = chain.query(question, "s-retry", owner_id=None)
    trace = result["qa_trace"]
    assert "retry_query" in trace, f"retry_query 缺失，实际键 {sorted(trace)}"
    assert trace["retry_query"] != question
    assert trace["retry_top1_before"] == top1
    assert trace["top1_before_filter"] == 0.05


def test_same_query_does_not_retry(monkeypatch) -> None:
    question = "怎么申请报销"
    result = _ask(
        monkeypatch, question, top1=0.0728, rewrite=question, session_id="s-same",
    )
    trace = result["qa_trace"]
    assert trace["decision"] == "zero_recall"
    assert trace["retry_query"] is None


def test_below_threshold_retry_stays_zero_recall(monkeypatch) -> None:
    """重试最高分仍低于原阈值时，不把文档送进回答。"""
    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    real_flag = rc.flag_value

    def _flag(key: str):
        if key == "groundedness_check":
            return False
        return real_flag(key)

    monkeypatch.setattr(rc, "flag_value", _flag)
    question = "怎么申请报销"
    rewrite = "报销申请规定"
    low_doc = Document(
        page_content="低于阈值的片段",
        metadata={"doc_id": 1, "chunk_index": 0, "file_name": "a.md", "chunk_id": "1:0"},
    )
    retriever = _Retriever({
        question: ([], _rerank(0.0728, threshold=0.1)),
        rewrite: ([low_doc], _rerank(0.05, threshold=0.1)),
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(rewrite),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    result = chain.query(question, "s-below", owner_id=None)
    trace = result["qa_trace"]
    assert trace["decision"] == "zero_recall"
    assert trace["docs_returned"] == 0
    assert trace["threshold"] == 0.1
    assert result["sources"] == []


def test_retry_query_is_a_single_string(monkeypatch) -> None:
    """重试失败时落库的 retry_query 必须是一条非空单行问句。"""
    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    real_flag = rc.flag_value

    def _flag(key: str):
        if key == "groundedness_check":
            return False
        return real_flag(key)

    monkeypatch.setattr(rc, "flag_value", _flag)
    question = "怎么申请报销"
    rewrite = "报销申请规定\n请查制度原文"
    low_doc = Document(
        page_content="低于阈值的片段",
        metadata={"doc_id": 1, "chunk_index": 0, "file_name": "a.md", "chunk_id": "1:0"},
    )
    below = ([low_doc], _rerank(0.05, threshold=0.1))
    retriever = _Retriever({
        question: ([], _rerank(0.0728, threshold=0.1)),
        "报销申请规定": below,
        rewrite: below,
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(rewrite),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    result = chain.query(question, "s-single", owner_id=None)
    trace = result["qa_trace"]
    q = trace.get("retry_query")
    assert isinstance(q, str) and q.strip()
    assert "\n" not in q


def test_failed_retry_keeps_no_context_answer(monkeypatch) -> None:
    """重试失败后的拒答话术不得带上重试过程。rejected 只是 decision 的派生值。"""
    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    real_flag = rc.flag_value

    def _flag(key: str):
        if key == "groundedness_check":
            return False
        return real_flag(key)

    monkeypatch.setattr(rc, "flag_value", _flag)
    question = "怎么申请报销"
    rewrite = "报销申请规定\n请查制度原文"
    low_doc = Document(
        page_content="低于阈值的片段",
        metadata={"doc_id": 1, "chunk_index": 0, "file_name": "a.md", "chunk_id": "1:0"},
    )
    below = ([low_doc], _rerank(0.05, threshold=0.1))
    retriever = _Retriever({
        question: ([], _rerank(0.0728, threshold=0.1)),
        "报销申请规定": below,
        rewrite: below,
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(rewrite),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    result = chain.query(question, "s-copy", owner_id=None)
    trace = result["qa_trace"]
    retry_query = trace.get("retry_query")
    assert isinstance(retry_query, str) and retry_query.strip()
    assert trace.get("decision") == "zero_recall"
    # rejected 由 decision == "zero_recall" 派生，不是独立证据。
    assert trace.get("rejected") is True
    answer = result["answer"]
    assert "公司知识库里没有找到和这个问题相关的内容" in answer
    assert "重试" not in answer and retry_query not in answer


def test_successful_retry_is_rag_qa(monkeypatch) -> None:
    """重试找回不低于阈值的文档后，按检索作答。"""
    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    real_flag = rc.flag_value

    def _flag(key: str):
        if key == "groundedness_check":
            return False
        return real_flag(key)

    monkeypatch.setattr(rc, "flag_value", _flag)
    question = "怎么申请报销"
    rewrite = "报销申请规定"
    hit_doc = Document(
        page_content="报销需要提交申请单。",
        metadata={"doc_id": 1, "chunk_index": 0, "file_name": "a.md", "chunk_id": "1:0"},
    )
    retriever = _Retriever({
        question: ([], _rerank(0.0728, threshold=0.1)),
        rewrite: ([hit_doc], _rerank(0.42, threshold=0.1)),
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(rewrite),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    result = chain.query(question, "s-hit", owner_id=None)
    trace = result["qa_trace"]
    retry_query = trace.get("retry_query")
    assert isinstance(retry_query, str) and retry_query.strip()
    assert trace.get("decision") == "rag_qa"
    assert trace.get("rejected") is False
    assert result["sources"]
    assert "公司知识库里没有找到和这个问题相关的内容" not in result["answer"]


def test_failed_retry_keeps_one_trace_row(monkeypatch) -> None:
    """失败重试只留一条轨迹，重试前最高分和最后一次最高分分开保存。"""
    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    real_flag = rc.flag_value

    def _flag(key: str):
        if key == "groundedness_check":
            return False
        return real_flag(key)

    monkeypatch.setattr(rc, "flag_value", _flag)
    question = "怎么申请报销"
    rewrite = "报销申请规定"
    before = 0.0728
    after = 0.05
    low_doc = Document(
        page_content="低于阈值的片段",
        metadata={"doc_id": 1, "chunk_index": 0, "file_name": "a.md", "chunk_id": "1:0"},
    )
    retriever = _Retriever({
        question: ([], _rerank(before, threshold=0.1)),
        rewrite: ([low_doc], _rerank(after, threshold=0.1)),
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(rewrite),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    result = chain.query(question, "s-one", owner_id=None)
    rows = chain.memory.get_exchange_meta("s-one", owner_id=None)
    assert len(rows) == 1
    trace = result["qa_trace"]
    mem_trace = rows[0].get("qa_trace")
    for key in ("decision", "retry_query", "retry_top1_before", "top1_before_filter"):
        assert trace.get(key) == (mem_trace or {}).get(key), key
    assert trace.get("decision") == "zero_recall"
    assert trace.get("retry_top1_before") != trace.get("top1_before_filter")
    assert trace.get("retry_top1_before") == before
    assert trace.get("top1_before_filter") == after


def test_stream_persists_same_retry_fields(monkeypatch) -> None:
    """流式落库的 retry 字段必须与同步一致（_build_qa_trace 是唯一构建点）。"""
    captured: list[dict] = []
    monkeypatch.setattr(
        rc, "_record_qa_trace",
        lambda sid, oid, trace, usage=None: captured.append(dict(trace)),
    )
    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    real_flag = rc.flag_value

    def _flag(key: str):
        if key == "groundedness_check":
            return False
        return real_flag(key)

    monkeypatch.setattr(rc, "flag_value", _flag)
    question = "怎么申请报销"
    rewrite = "报销申请规定"
    low_doc = Document(
        page_content="低于阈值的片段",
        metadata={"doc_id": 1, "chunk_index": 0, "file_name": "a.md", "chunk_id": "1:0"},
    )
    below = ([low_doc], _rerank(0.05, threshold=0.1))
    retriever = _Retriever({
        question: ([], _rerank(0.0728, threshold=0.1)),
        "报销申请规定": below,
        rewrite: below,
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(rewrite),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]

    sync_result = chain.query(question, "s-retry-sync", owner_id=None)
    frames = list(chain.stream(question, "s-retry-stream", owner_id=None))
    assert frames[-1]["type"] == "done"

    sync_trace = sync_result["qa_trace"]
    assert captured, "流式路径没有产出可落库的 qa_trace"
    stream_trace = captured[-1]
    # 前置：确实发生了重试，否则两边都是 None 的比较是空转。
    assert sync_trace.get("retry_query")
    for key in ("decision", "retry_query", "retry_top1_before"):
        assert sync_trace.get(key) == stream_trace.get(key), key
    assert stream_trace["decision"] == "zero_recall"


def test_trace_keys_carry_retry_fields() -> None:
    """qa_trace 写入键集必须带上 retry 两键。纯元组断言，不连库。"""
    assert "retry_query" in qa_trace_repo._TRACE_KEYS
    assert "retry_top1_before" in qa_trace_repo._TRACE_KEYS


def test_schema_has_retry_columns() -> None:
    """qa_trace 表必须有 retry 两列。读 Table 对象，不连库。"""
    cols = {c.name for c in qa_trace_table.columns}
    assert "retry_query" in cols
    assert "retry_top1_before" in cols


def test_trace_detail_has_retry_fields_and_existing_terminal(monkeypatch) -> None:
    """镜像行必须能读回 retry 两字段；decision 只落在 zero_recall / rag_qa。

    qa_trace 带 mysql 方言列，sqlite create_all 建不了——按元数据用通用类型
    现场镜像建表（schema 漂移时自动跟随，不会出现「手写 DDL 缺列」）。
    """
    import sqlalchemy as sa_mod
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool
    import core.db as dbmod

    meta = sa_mod.MetaData()
    mirror_cols = []
    for c in qa_trace_table.columns:
        tname = type(c.type).__name__
        if c.name == "id":
            # sqlite 只对 INTEGER PRIMARY KEY 自增，BIGINT 不行（usage 测试同款教训）
            mirror_cols.append(sa_mod.Column("id", sa_mod.Integer(), primary_key=True))
            continue
        if tname == "DOUBLE":
            st = sa_mod.Double()
        elif tname == "DATETIME":
            st = sa_mod.DateTime()
        elif isinstance(c.type, sa_mod.Text):
            st = sa_mod.Text()
        elif isinstance(c.type, sa_mod.BigInteger):
            st = sa_mod.BigInteger()
        elif isinstance(c.type, sa_mod.Boolean):
            st = sa_mod.Boolean()
        elif isinstance(c.type, sa_mod.JSON):
            st = sa_mod.JSON()
        elif isinstance(c.type, sa_mod.String):
            st = sa_mod.String(c.type.length or 64)
        elif isinstance(c.type, sa_mod.Integer):
            st = sa_mod.Integer()
        else:
            st = sa_mod.String(255)
        mirror_cols.append(sa_mod.Column(
            c.name, st, nullable=c.nullable, primary_key=c.primary_key,
            server_default=c.server_default,
        ))
    mirror = sa_mod.Table("qa_trace", meta, *mirror_cols)
    eng = create_engine("sqlite:///:memory:", poolclass=StaticPool,
                        connect_args={"check_same_thread": False})
    meta.create_all(eng)
    monkeypatch.setattr(dbmod, "get_session_factory",
                        lambda: __import__("sqlalchemy").orm.sessionmaker(bind=eng))

    trace = {
        "decision": "zero_recall",
        "intent": "policy_consult",
        "route": "rag_qa",
        "question": "怎么申请报销",
        "threshold": 0.1,
        "top1_before_filter": 0.05,
        "docs_returned": 0,
        "rejected": True,
        "retry_query": "报销申请规定",
        "retry_top1_before": 0.0728,
    }
    qid = qa_trace_repo.record(session_id="s-detail", owner_id=None, trace=trace)
    detail = qa_trace_repo.get_trace(qid)
    assert detail is not None
    assert detail["retry_query"] == "报销申请规定"
    assert float(detail["retry_top1_before"]) == 0.0728
    assert detail["decision"] == "zero_recall"


def test_retry_without_threshold_bar_discards_retry(monkeypatch) -> None:
    """轨迹里没有可用阈值（None/0）时，重试结果未经阈值判定，必须整体丢弃（review ①）。"""
    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    real_flag = rc.flag_value

    def _flag(key: str):
        if key == "groundedness_check":
            return False
        return real_flag(key)

    monkeypatch.setattr(rc, "flag_value", _flag)
    question = "怎么申请报销"
    rewrite = "报销申请规定"
    unfiltered = Document(
        page_content="没有经过阈值判定的片段",
        metadata={"doc_id": 1, "chunk_index": 0, "file_name": "a.md", "chunk_id": "1:0"},
    )
    # 主检索轨迹里 threshold=None：热开关开启时 retriever 会把 0 折叠成 None，
    # 这一路的重试结果没经过任何阈值判定（retriever.py 只在 score_threshold 非 None 时过滤）。
    no_bar = {"threshold": None, "top1_before_filter": 0.85,
              "filtered_count": 0, "candidates": []}
    good = Document(
        page_content="重试找回、但同样没有阈值依据的片段",
        metadata={"doc_id": 2, "chunk_index": 0, "file_name": "b.md", "chunk_id": "2:0"},
    )
    retriever = _Retriever({
        question: ([], no_bar),
        rewrite: ([good], {"threshold": None, "top1_before_filter": 0.9,
                           "filtered_count": 0, "candidates": []}),
        "*": ([good], {"threshold": None, "top1_before_filter": 0.9,
                       "filtered_count": 0, "candidates": []}),
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(rewrite),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    result = chain.query(question, "s-no-bar", owner_id=None)
    trace = result["qa_trace"]
    assert trace["decision"] == "zero_recall"
    assert result["sources"] == []
    assert trace["retry_query"] == rewrite


def test_retry_retrieval_error_keeps_main_trace(monkeypatch) -> None:
    """重试检索抛异常时，不得用半成品 retry_trace 换掉主轨迹（review ③）。"""
    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    question = "怎么申请报销"
    rewrite = "报销申请规定"

    class _HalfTraceRetriever(_Retriever):
        """主检索正常；重试那一路写到一半（hybrid 已写、rerank 未写）就炸。"""

        def retrieve(self, query, top_k=None, filter_dict=None, return_score=False,
                     vector_query=None, trace_out=None, score_threshold=None):
            if query == rewrite and trace_out is not None:
                trace_out["hybrid"] = {"bm25_hits": 0}
                raise RuntimeError("重试检索半路爆炸")
            return super().retrieve(query, top_k=top_k, filter_dict=filter_dict,
                                    return_score=return_score,
                                    vector_query=vector_query, trace_out=trace_out)

    retriever = _HalfTraceRetriever({
        question: ([], _rerank(0.0728, threshold=0.1)),
        "*": ([], _rerank(0.05, threshold=0.1)),
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(rewrite),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    result = chain.query(question, "s-boom", owner_id=None)
    trace = result["qa_trace"]
    assert trace["decision"] == "zero_recall"
    assert trace.get("top1_before_filter") == 0.0728, "主轨迹的 top1_before_filter 被半成品重试轨迹覆盖"
    assert trace.get("retry_query") == rewrite


def test_retry_top_non_numeric_keeps_zero_recall(monkeypatch) -> None:
    """重试最高分不是数字时不得让整轮抛错，降级为零召回（review ④）。"""
    monkeypatch.setattr(rc, "get_intent_classifier", lambda: _Intent())
    monkeypatch.setattr(rc, "lookup_answer", lambda _q: None)
    monkeypatch.setattr(rc, "try_qa_direct_hit", lambda _q: None)
    question = "怎么申请报销"
    rewrite = "报销申请规定"
    low_doc = Document(
        page_content="低于阈值的片段",
        metadata={"doc_id": 1, "chunk_index": 0, "file_name": "a.md", "chunk_id": "1:0"},
    )
    retriever = _Retriever({
        question: ([], _rerank(0.0728, threshold=0.1)),
        rewrite: ([low_doc], {"threshold": 0.1, "top1_before_filter": "high",
                              "filtered_count": 1, "candidates": []}),
    })
    chain = RAGChain(
        retriever=retriever,
        llm_client=_LLMClient(rewrite),
        memory=MemoryManager(
            max_turns=2, ttl_seconds=60, store=MemorySessionStore(ttl_seconds=60),
        ),
    )
    chain._maybe_store_cache = lambda *a, **k: None  # type: ignore[method-assign]
    result = chain.query(question, "s-nonnum", owner_id=None)
    trace = result["qa_trace"]
    assert trace["decision"] == "zero_recall"
    assert result["sources"] == []
    assert trace["retry_query"] == rewrite


def test_zero_top1_does_not_retry(monkeypatch) -> None:
    """最高分 0.0 = 没有重排分，不算「有最高分」，不触发重试（review ②）。"""
    result = _ask(
        monkeypatch, "怎么申请报销", top1=0.0, rewrite="报销申请规定", session_id="s-zero-top1",
    )
    trace = result["qa_trace"]
    assert trace["decision"] == "zero_recall"
    assert trace["retry_query"] is None
