"""
检索模块 —— 封装底层向量库的相似度检索，并按配置决定是否做重排序（Rerank）。

--------------------------------------------------------------------------
为什么需要重排（面试常问）
--------------------------------------------------------------------------
向量检索用的是「双塔 / 句向量」：query 和文档各自独立编码成一个向量，
再用余弦或距离比较。优点是快（可预先建索引），缺点是两个向量之间**没有交互**，
丢掉了词级匹配信息，所以常见现象是：

    「正确的那条排在第 8 位，前 5 条里没有它」  → 召回率够，但排序不准。

重排（CrossEncoder）把「query + 文档」拼成一对一起送进模型打分，
有完整交互，精度高得多，但**必须对每个候选单独算一次**，代价是慢。

所以工业界的标准做法是两阶段：
    第一阶段（召回）：向量检索，快，多召回一些（比如目标条数的 4 倍）
    第二阶段（精排）：CrossEncoder 对候选打分，慢，只挑最好的几条返回

--------------------------------------------------------------------------
本模块要避开的三个经典错误
--------------------------------------------------------------------------
1. 只召回 TOP_K 就直接重排
   候选集本来就是那 K 条，重排只是「把同样的 K 条换个顺序」，召回率没有任何提升。
   → 必须先按 candidate_multiplier 放大候选池，再精排回到 TOP_K。

2. 重排后仍然返回向量分数
   bge-reranker 输出的是 sigmoid 后的 0~1 相关性（越大越相关），
   向量库那边经 vector_store 换算后也是「越大越像」的余弦相似度 [-1, 1]。
   两者数值范围不同（0~1 vs -1~1），但方向一致，都按降序排。
   重排完却把原向量分数返回去，上层就分不清拿到的是哪一套分。
   → 本模块把两种分数都放进 metadata，返回值统一用「那一刻真正用于排序的分数」。
   ⚠️ 注意：向量库**原生**返回的是平方 L2 距离（越小越像），换算发生在
      VectorStoreManager.similarity_search_with_score 里，不要绕过它直接读后端。

3. 用 Document 相等去反查原分数
   Document 的 __eq__ 比较的是 page_content + metadata，
   如果两个不同文件的正文恰好一样，就会匹配到错误的那条。
   → 用 id() 建立「对象 → 分数」的映射来反查。
"""

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Sequence

import httpx
from langchain_core.documents import Document
from langchain_core.documents.compressor import BaseDocumentCompressor
from langchain_core.retrievers import BaseRetriever
from pydantic import ConfigDict

from config.settings import settings
from core.bm25_index import get_bm25_index
from core.config_flags import flag_value
from core.vector_store import (
    VectorStoreManager,
    chunk_id_of_metadata,
    get_vector_store_manager,
)

logger = logging.getLogger(__name__)

# 本地目录名 -> HuggingFace 仓库名（本地缺失、需要联网下载时的兜底映射）
# 与嵌入模型同样的坑：settings 里填的是「本地目录名」，不能直接当 HF 仓库 id 用
RERANKER_HF_REPOS: dict[str, str] = {
    "bge_reranker_base": "BAAI/bge-reranker-base",
    "bge_reranker_large": "BAAI/bge-reranker-large",
}

# CrossEncoder 的输入最大长度（超出会被截断，与 bge-reranker 的训练设置一致）
RERANKER_MAX_LENGTH: int = 512


def _candidate_brief(doc: Document) -> dict[str, Any]:
    """
    从切片里取出调试轨迹需要的两个展示键：chunk_id 与原始文件名。

    ⚠️ 这里**刻意不 import rag_chain 的 _resolve_chunk_id**：
    rag_chain 依赖本模块，反向 import 会成环。两处判定保持同构，
    由 tests/test_module5_retrieval_observability.py 的同构断言守着不漂移。
    P3-4 起判定本体搬到 `core/vector_store.chunk_id_of_metadata`（契约所在处），
    这里与 rag_chain 都改调它 —— 第三处（BM25 索引）也要用同一份判定。
    """
    metadata = doc.metadata
    chunk_id = chunk_id_of_metadata(metadata)
    raw_name = metadata.get("file_name")
    file_name = str(raw_name) if raw_name else Path(str(metadata.get("source", ""))).name
    return {"chunk_id": chunk_id, "file_name": file_name}


def _rerank_trace(
    scored_all: Sequence[tuple[Document, float]],
    *,
    threshold: float | None,
) -> dict[str, Any]:
    """
    汇总一次重排的调试轨迹（P2-23）。

    :param scored_all: **阈值过滤前**的全量 (文档, 分数)，按分数降序
    :param threshold: 本次重排生效的分数阈值（未启用为 None）
    :return: {
        threshold, top1_before_filter, filtered_count,
        candidates: [{chunk_id, file_name, rerank_score, passed_threshold}, ...]
    }
    轨迹写在重排器实例的 `last_trace` 字段上（P2-23 观测用）。
    """
    candidates: list[dict[str, Any]] = []
    for doc, score in scored_all:
        candidates.append({
            **_candidate_brief(doc),
            "rerank_score": round(score, 6),
            "passed_threshold": True if threshold is None else score >= threshold,
        })
    return {
        "threshold": threshold,
        "top1_before_filter": scored_all[0][1] if scored_all else None,
        "filtered_count": (
            0 if threshold is None
            else sum(1 for _, score in scored_all if score < threshold)
        ),
        "candidates": candidates,
    }


def resolve_reranker_model_path(
    model_name: str | None = None,
) -> tuple[str, str]:
    """
    解析重排模型路径：**本地优先，本地没有才回退到 HuggingFace 仓库名**。

    :param model_name: settings 里配置的模型名（缺省取 settings.RERANKER_MODEL_NAME）
    :return: (实际用于加载的路径, 来源标记 "local" / "remote")
    :raises ValueError: 本地没有、且不知道该模型的远程仓库名时抛出
    """
    name = model_name or settings.RERANKER_MODEL_NAME

    # 本地目录命名规则与嵌入模型一致：把仓库名里的 "/" 换成 "_"
    local_dir = settings.MODELS_DIR / name.replace("/", "_")
    if local_dir.is_dir():
        logger.info("使用本地重排模型：%s", local_dir)
        return str(local_dir), "local"

    # 本地没有 -> 查表拿远程仓库名
    remote_repo = RERANKER_HF_REPOS.get(name)
    if remote_repo is None:
        raise ValueError(
            f"重排模型 '{name}' 本地不存在（期望目录：{local_dir}），"
            f"且未登记对应的 HuggingFace 仓库名（可在 core/retriever.py 的 "
            f"RERANKER_HF_REPOS 中补充）"
        )
    logger.warning("本地未找到重排模型，将从 HuggingFace 下载：%s", remote_repo)
    return remote_repo, "remote"


class CrossEncoderReranker(BaseDocumentCompressor):
    """
    基于交叉编码器（CrossEncoder）的重排序器。

    同时满足两种用法：
        ① 作为 LangChain 的 BaseDocumentCompressor，塞进 ContextualCompressionRetriever
           （实现 compress_documents）
        ② 单独调用 rerank()，拿到「文档 + 重排分数」，便于上层做阈值过滤与溯源
           （实现 rerank，返回 None 表示重排不可用）
    """

    # —— pydantic 字段 ——
    # BaseDocumentCompressor 继承自 pydantic BaseModel，成员变量必须声明成字段，
    # 否则赋值不会生效（或直接被当成未声明属性而报错）。
    model_path: str = ""                       # 模型加载路径（本地目录或 HF 仓库名）
    top_k: int = 5                             # 精排后保留的条数
    score_threshold: float | None = None       # 重排分数阈值，低于它的候选直接丢弃
    model: Any = None                          # 延迟加载的 CrossEncoder 实例
    # 最近一次重排的调试轨迹（P2-23）。⚠️ 共享实例上的「最近一次」口径：
    # 并发请求会互相覆盖，低并发部署下可接受（见迭代文档 §7）。
    last_trace: dict[str, Any] | None = None
    # 最近一次重排被阈值过滤掉的候选原文（Groundedness judge 补充依据用）
    last_rejected_docs: Any = None

    # CrossEncoder 不是 pydantic 能识别的标准类型，需开放任意类型
    model_config = ConfigDict(arbitrary_types_allowed=True)

    # ------------------------------------------------------------------ #
    # 模型加载（延迟）
    # ------------------------------------------------------------------ #
    def _load_model(self) -> Any:
        """
        首次调用时加载模型，失败则返回 None（由调用方降级处理）。

        为什么延迟加载：模型权重 1GB+，进程启动时就加载会让首屏很慢，
        而「没配 USE_RERANKER」或「用户从不提问」的场景根本用不到它。
        """
        if self.model is not None:
            return self.model
        try:
            from sentence_transformers import CrossEncoder

            logger.info("开始加载重排模型（首次调用时加载，之后复用）：%s", self.model_path)
            start = time.perf_counter()
            self.model = CrossEncoder(self.model_path, max_length=RERANKER_MAX_LENGTH)
            logger.info(
                "重排模型加载完成 | 路径=%s 耗时=%.1fs",
                self.model_path,
                time.perf_counter() - start,
            )
        except Exception as e:
            # 加载失败不应该让检索整个挂掉 —— 明确标记不可用，交给上层降级
            logger.error(
                "重排模型加载失败，重排功能将自动关闭：%s | 错误：%s",
                self.model_path,
                e,
                exc_info=True,
            )
            self.model = None
        return self.model

    # ------------------------------------------------------------------ #
    # 对外：带分数的重排
    # ------------------------------------------------------------------ #
    def rerank(
        self,
        query: str,
        documents: Sequence[Document],
        top_k: int | None = None,
    ) -> list[tuple[Document, float]] | None:
        """
        对候选文档按「与 query 的相关性」重新打分并排序。

        :param query: 用户问题
        :param documents: 候选文档
        :param top_k: 返回条数，缺省用 self.top_k
        :return: [(文档, 重排分数), ...]，按分数降序；
                 返回 None 表示「重排不可用」（模型没加载成功），调用方应保留原顺序
        """
        if not documents:
            return []

        if self._load_model() is None:
            return None

        keep = int(top_k or self.top_k)
        start = time.perf_counter()
        try:
            # 交叉编码器的输入必须是「查询-文档对」，而不是单独两个文本
            pairs = [[query, doc.page_content] for doc in documents]
            raw_scores = self.model.predict(pairs)

            # 统一转 Python 原生 float：模型返回的是 numpy.float32，
            # 直接返回会在接口层 JSON 序列化时报错（与模块3 的向量分数是同一个坑）
            scored = [
                (doc, float(score)) for doc, score in zip(documents, raw_scores)
            ]
            # 分数越高越相关 -> 降序
            scored.sort(key=lambda item: item[1], reverse=True)

            # P2-23：阈值过滤**前**先记下原始 top1 —— 被全过滤时
            # （scored 变空）分数区间会退化成 [0, 0]，原始 top1 就是
            # 「拒答差多少分」的唯一证据，必须在过滤前抢救出来。
            scored_all = list(scored)                 # 过滤前的全量（降序）
            top1_before_filter = scored_all[0][1] if scored_all else None
            if self.score_threshold is not None:
                kept = [item for item in scored if item[1] >= self.score_threshold]
                rejected = [item for item in scored_all if item[1] < self.score_threshold]
                filtered_count = len(scored) - len(kept)
                scored = kept
            else:
                rejected = []
                filtered_count = 0
            # 被阈值过滤的候选原文：没进回答，但仍是知识库原文，
            # 供 Groundedness judge 作为补充依据（按分数降序）。
            self.last_rejected_docs = [doc for doc, _ in rejected]

            # 调试轨迹：基于过滤前的全量分数（scored 马上要被截断，先算）
            self.last_trace = _rerank_trace(scored_all, threshold=self.score_threshold)

            selected = scored[:keep]
            logger.info(
                "重排完成 | 候选=%d 保留=%d 耗时=%.2fs 分数区间=[%.4f, %.4f] "
                "过滤前top1=%s 阈值过滤=%d",
                len(documents),
                len(selected),
                time.perf_counter() - start,
                selected[-1][1] if selected else 0.0,
                selected[0][1] if selected else 0.0,
                f"{top1_before_filter:.4f}" if top1_before_filter is not None else "无",
                filtered_count,
            )
            return selected
        except Exception as e:
            # 打分失败（如超长输入导致 OOM）也不能中断检索链路
            logger.error("重排打分失败，降级为原顺序：%s", e, exc_info=True)
            return None

    # ------------------------------------------------------------------ #
    # LangChain 压缩器接口
    # ------------------------------------------------------------------ #
    def compress_documents(
        self,
        documents: Sequence[Document],
        query: str,
        callbacks: Any = None,
    ) -> Sequence[Document]:
        """
        LangChain BaseDocumentCompressor 要求的接口，供 ContextualCompressionRetriever 调用。

        注意：这里返回的是 Document 列表（不含分数）。
        需要分数时用上面的 rerank()。
        """
        if not documents:
            return []

        reranked = self.rerank(query, documents, top_k=self.top_k)
        if reranked is None:
            # 重排不可用：保持向量检索给出的顺序，只截断到 top_k
            logger.warning("重排不可用，保持原顺序返回前 %d 条", self.top_k)
            return list(documents[: self.top_k])

        # 把重排分数写进元数据，方便链下游 / 前端展示溯源依据
        results: list[Document] = []
        for doc, score in reranked:
            metadata = dict(doc.metadata)
            metadata["rerank_score"] = round(score, 6)
            results.append(Document(page_content=doc.page_content, metadata=metadata))
        return results


class SiliconFlowReranker(BaseDocumentCompressor):
    """
    硅基流动 /v1/rerank。不在本机加载 CrossEncoder。

    返回的 relevance_score 是 0~1、越大越相关，和本地 bge-reranker 的方向一致，
    所以 RERANK_SCORE_THRESHOLD 不用另写一套。
    """

    model_path: str = ""
    top_k: int = 5
    score_threshold: float | None = None
    model_config = ConfigDict(arbitrary_types_allowed=True)
    # 最近一次重排的调试轨迹（P2-23），与 CrossEncoderReranker 同口径
    last_trace: dict[str, Any] | None = None
    # 最近一次重排被阈值过滤掉的候选原文（Groundedness judge 补充依据用）
    last_rejected_docs: Any = None

    def rerank(
        self,
        query: str,
        documents: Sequence[Document],
        top_k: int | None = None,
    ) -> list[tuple[Document, float]] | None:
        if not documents:
            return []
        if not settings.SILICONFLOW_API_KEY:
            logger.error("重排走硅基流动但未配置 SILICONFLOW_API_KEY，降级为原顺序")
            return None

        keep = int(top_k or self.top_k)
        start = time.perf_counter()
        try:
            url = settings.SILICONFLOW_BASE_URL.rstrip("/") + "/rerank"
            req_body = json.dumps({
                "model": self.model_path or settings.SILICONFLOW_RERANK_MODEL,
                "query": query,
                "documents": [doc.page_content for doc in documents],
                "top_n": len(documents),
                "return_documents": False,
            })
            headers = {
                "Authorization": f"Bearer {settings.SILICONFLOW_API_KEY}",
                "Content-Type": "application/json",
            }
            # ⚠️ trust_env=False：与旧实现的 `ProxyHandler({})` 同语义 —— 刻意绕代理直连。
            # ⚠️ local_address="0.0.0.0" 强制 IPv4：api.siliconflow.cn 带AAAA记录，
            #    而本机 IPv6 路由黑洞（实测 connect 75s 超时）。urllib 串行回退，
            #    每次重排挂 120~150s（P4-5c 实测：同 payload curl 0.55s / urllib 150.38s，
            #    返回分数完全一致——纯连接层问题）。绑定 v4 源地址后 anyio 只搜 v4。
            # v4.1.0-p2.2（API 韧性）：硅基流动 502 间歇性故障 → 重试 2 次（退避 1s/2s）。
            # 只对 5xx/连接层错误重试（4xx 是请求问题，重试无意义）；重试耗尽仍失败
            # 则抛出——调用方（compress_documents/_rerank_docs）已有「降级为原顺序」兜底。
            # 全走 API 不做本地降级（2026-11-16 用户拍板：同模型本地副本成本/资源不划算，
            # 异模型嵌入空间不兼容）。
            last_err: Exception | None = None
            body: dict | None = None
            for attempt in range(3):
                try:
                    with httpx.Client(
                        trust_env=False,
                        timeout=settings.LLM_TIMEOUT,
                        transport=httpx.HTTPTransport(local_address="0.0.0.0"),
                    ) as client:
                        resp = client.post(url, content=req_body, headers=headers)
                        resp.raise_for_status()
                    body = resp.json()
                    break
                except (httpx.HTTPStatusError, httpx.TransportError) as e:
                    status = getattr(getattr(e, "response", None), "status_code", 0)
                    if isinstance(e, httpx.HTTPStatusError) and status < 500:
                        raise  # 4xx：请求本身的问题，重试无意义
                    last_err = e
                    if attempt < 2:
                        wait = 2 ** attempt  # 1s / 2s
                        logger.warning(
                            "远程重排第 %d 次失败（%s），%.0fs 后重试",
                            attempt + 1, e, wait,
                        )
                        time.sleep(wait)
            if body is None:
                assert last_err is not None
                raise last_err

            scored: list[tuple[Document, float]] = []
            for item in body.get("results") or []:
                index = int(item["index"])
                score = float(item.get("relevance_score", 0.0))
                if 0 <= index < len(documents):
                    scored.append((documents[index], score))
            scored.sort(key=lambda item: item[1], reverse=True)
            scored_all = list(scored)                 # 过滤前的全量（降序）
            top1_before_filter = scored_all[0][1] if scored_all else None
            if self.score_threshold is not None:
                kept = [item for item in scored if item[1] >= self.score_threshold]
                rejected = [item for item in scored_all if item[1] < self.score_threshold]
                filtered_count = len(scored) - len(kept)
                scored = kept
            else:
                rejected = []
                filtered_count = 0
            # 被阈值过滤的候选原文：没进回答，但仍是知识库原文，
            # 供 Groundedness judge 作为补充依据（按分数降序）。
            self.last_rejected_docs = [doc for doc, _ in rejected]
            self.last_trace = _rerank_trace(scored_all, threshold=self.score_threshold)
            selected = scored[:keep]
            logger.info(
                "远程重排完成 | 模型=%s 候选=%d 保留=%d 耗时=%.2fs "
                "过滤前top1=%s 阈值过滤=%d",
                self.model_path,
                len(documents),
                len(selected),
                time.perf_counter() - start,
                f"{top1_before_filter:.4f}" if top1_before_filter is not None else "无",
                filtered_count,
            )
            return selected
        except Exception as e:
            logger.error("远程重排失败，降级为原顺序：%s", e, exc_info=True)
            return None

    def compress_documents(
        self,
        documents: Sequence[Document],
        query: str,
        callbacks: Any = None,
    ) -> Sequence[Document]:
        if not documents:
            return []
        reranked = self.rerank(query, documents, top_k=self.top_k)
        if reranked is None:
            return list(documents[: self.top_k])
        results: list[Document] = []
        for doc, score in reranked:
            metadata = dict(doc.metadata)
            metadata["rerank_score"] = round(score, 6)
            results.append(Document(page_content=doc.page_content, metadata=metadata))
        return results


class _PipelineRetriever(BaseRetriever):
    """
    RAGRetriever.retrieve() 的 LangChain Retriever 薄壳（P3-4 修订 2）。

    存在的理由只有一个：**让链上检索与 retrieve() 成为同一条管线**。
    旧实现用 ContextualCompressionRetriever 在链上复刻了一遍
    「召回→重排」，于是任何只改在 retrieve() 里的检索改动（如混合融合）
    都会静默地不生效 —— 评测过、测试绿、线上没变，三种信号互相矛盾时
    根本查不出来。现在 Retriever 只转发，不复刻。

    k 语义 = 最终返回条数（retrieve() 内部自己放大候选池）。
    """

    rag: Any
    k: int
    # RAGRetriever 是普通类不是 pydantic 模型，需开放任意类型
    model_config = ConfigDict(arbitrary_types_allowed=True)

    def _get_relevant_documents(
        self, query: str, *, run_manager: Any = None, **kwargs: Any
    ) -> list[Document]:
        return self.rag.retrieve(query, top_k=self.k)


class RAGRetriever:
    """
    RAG 检索器 —— 串联「向量召回」与「可选重排」。

    职责边界：只负责把相关片段找出来并重排，
    不负责拼接 prompt、不调用大模型（那是 rag_chain 的事）。
    """

    def __init__(
        self,
        vector_store: VectorStoreManager | None = None,
        use_reranker: bool | None = None,
        reranker_model: str | None = None,
        top_k: int | None = None,
        candidate_multiplier: int | None = None,
        score_threshold: float | None = None,
        bm25_index: Any | None = None,
    ) -> None:
        """
        :param vector_store: 向量库管理器，缺省用全局单例
        :param use_reranker: 是否启用重排，缺省读 settings.USE_RERANKER
        :param reranker_model: 重排模型名，缺省读 settings.RERANKER_MODEL_NAME
        :param top_k: 最终返回条数，缺省读 settings.SEARCH_TOP_K
        :param candidate_multiplier: 候选池倍数，缺省读 settings.RERANK_CANDIDATE_MULTIPLIER
        :param score_threshold: 重排分数阈值，缺省读 settings.RERANK_SCORE_THRESHOLD
        :param bm25_index: BM25 索引（P3-4）。缺省用全局单例 —— **前提是
            vector_store 也用全局单例**（两者必须看同一个库，否则 BM25 的
            chunk_id 和向量召回的对不上号）。注入自定义 vector_store 的测试
            必须同时注入一个绑到同一库上的 BM25Index。
        """
        self.vector_store: VectorStoreManager = vector_store or get_vector_store_manager()
        # P4-2：top_k / 阈值改为**属性热读**——显式构造参数仍最高优先（测试契约不变），
        #       缺省时每次检索都走 ConfigService（管理端改了即时生效）。见 _effective_*。
        self._top_k_override: int | None = int(top_k) if top_k else None
        self.candidate_multiplier: int = int(
            candidate_multiplier or settings.RERANK_CANDIDATE_MULTIPLIER
        )
        # 构造时初始阈值：仍是「显式参数 > settings」，重排器对象拿它做初始值；
        # 但每次检索的**实际**阈值走 _effective_threshold()（热读）。
        self.score_threshold: float | None = (
            score_threshold if score_threshold is not None else settings.RERANK_SCORE_THRESHOLD
        )
        self._threshold_override: float | None = score_threshold
        # 混合检索（P3-4）。⚠️ 开关在**每次检索时**读而不是构造时读：
        # 它是本次 P3-4 A/B 的被测变量，读一次锁死会让「同一进程内对比两种配置」
        # 变成必须重启 —— 重启会让 A/B 之间多出一个冷启动变量。
        self.last_hybrid_trace: dict[str, Any] | None = None
        self._bm25_override = bm25_index
        # P4-2 热开启去重标记：rerank_enabled 从关到开时只尝试构建一次
        self._reranker_build_attempted = False

        enable: bool = settings.USE_RERANKER if use_reranker is None else use_reranker
        # P4-2：显式构造参数 = **实例级锁死**（测试契约「这个实例不重排」不许被
        # 热开启绕过）；不传（None）才走配置热读 + 热构建。生产单例不传参 → 热路径。
        self._rerank_override: bool | None = None if use_reranker is None else bool(use_reranker)
        self.reranker: CrossEncoderReranker | SiliconFlowReranker | None = (
            self._build_reranker(reranker_model) if enable else None
        )
        if not enable:
            logger.info("重排未启用（settings.USE_RERANKER=False）")

        logger.info(
            "检索器初始化完成 | top_k=%d 候选池倍数=%d 重排=%s 后端=%s",
            self.top_k,
            self.candidate_multiplier,
            self.reranker.model_path if self.reranker else "关闭",
            self.vector_store.store_type,
        )

    # ------------------------------------------------------------------ #
    # 热读属性（P4-2）：显式构造参数 > ConfigService（DB > .env > 代码默认）
    # ------------------------------------------------------------------ #
    @property
    def top_k(self) -> int:
        """最终返回条数。做成属性而不是构造快照：它是运维随时会调的参数，
        而它只影响「本次取几条」这种每次检索都能重新决定的事，没有快照的理由。"""
        if self._top_k_override is not None:
            return self._top_k_override
        return int(flag_value("search_top_k"))

    def _effective_threshold(self) -> float | None:
        """本次检索实际使用的重排分数阈值；0 视为「关闭过滤」（None）。"""
        if self._threshold_override is not None:
            return self._threshold_override
        value = float(flag_value("rerank_score_threshold"))
        return value if value > 0 else None

    def _rerank_active(self) -> bool:
        """
        本次检索重排是否真的会跑。三层判定，语义各有出处：

            ① 开关关 → 关（热更新，本次检索立即生效）；
            ② 重排器对象**在** → 开（对象是事实：显式构建的、测试注入的都算，
               module20「构造禁用后注入打桩器」的惯例依赖这一点）；
            ③ 对象不在且构造时**显式禁用过** → 关（不许为了绕过显式禁用而
               热构建一个真重排器去打测试/打网络）；
            ④ 对象不在且构造时未表态 → 热构建（仅 siliconflow，见 _maybe_build_reranker）。
        """
        if not flag_value("rerank_enabled"):
            return False
        if self.reranker is not None:
            return True
        if self._rerank_override is False:
            return False
        self._maybe_build_reranker()
        return self.reranker is not None

    def _maybe_build_reranker(self) -> None:
        """
        rerank_enabled 从关到开的热构建。

        siliconflow 后端零权重加载（一个 HTTP 客户端），可安全即时构建；
        local 后端要拉 ~1.1GB CrossEncoder 权重，**保持「重启生效」语义**——
        内存预算（PLAN §11.1）不该被一个拨开关的动作悄悄打爆。
        """
        if self._reranker_build_attempted:
            return
        self._reranker_build_attempted = True
        if settings.RERANK_BACKEND != "siliconflow":
            logger.info("rerank_enabled 已开启，但重排后端为 local（需加载本地权重），维持「重启生效」语义")
            return
        logger.info("rerank_enabled 配置热开启，构建硅基流动重排器")
        self.reranker = self._build_reranker(None)

    # ------------------------------------------------------------------ #
    # 初始化
    # ------------------------------------------------------------------ #
    def _build_reranker(
        self, reranker_model: str | None
    ) -> CrossEncoderReranker | SiliconFlowReranker | None:
        """
        构建重排序器。siliconflow 不加载本地权重；local 仍延迟加载 CrossEncoder。
        """
        if settings.RERANK_BACKEND == "siliconflow":
            model_name = settings.SILICONFLOW_RERANK_MODEL
            logger.info("重排走硅基流动 | 模型=%s", model_name)
            return SiliconFlowReranker(
                model_path=model_name,
                top_k=self.top_k,
                score_threshold=self.score_threshold,
            )
        try:
            model_path, source = resolve_reranker_model_path(reranker_model)
        except ValueError as e:
            logger.error("重排序器初始化失败，将降级为纯向量检索：%s", e)
            return None
        logger.info("重排走本地 CrossEncoder | 来源=%s 路径=%s", source, model_path)
        return CrossEncoderReranker(
            model_path=model_path,
            top_k=self.top_k,
            score_threshold=self.score_threshold,
        )

    # ------------------------------------------------------------------ #
    # 核心检索
    # ------------------------------------------------------------------ #
    def _candidate_k(self, target_k: int) -> int:
        """
        计算向量召回阶段要取多少候选。

        启用重排时必须放大候选池，否则「重排」退化成「给同样的 K 条换个顺序」，
        召回率没有任何提升 —— 这是重排落地时最常见的无效实现。
        （P4-2：判定走 _rerank_active() 热读，开关关的当次检索不放大候选池。）
        """
        if not self._rerank_active() or self.candidate_multiplier <= 1:
            return target_k
        candidate_k = target_k * self.candidate_multiplier
        logger.debug(
            "启用重排，扩大候选池：%d -> %d（倍数=%d）",
            target_k,
            candidate_k,
            self.candidate_multiplier,
        )
        return candidate_k

    def retrieve(
        self,
        query: str,
        top_k: int | None = None,
        filter_dict: dict[str, str] | None = None,
        return_score: bool = False,
        vector_query: str | None = None,
        trace_out: dict[str, Any] | None = None,
        score_threshold: float | None = None,
    ) -> list[Document] | list[tuple[Document, float]]:
        """
        检索与 query 相关的文档片段。

        :param query: 用户问题（用于 BM25 关键词召回与日志；HyDE 场景下它是真实问句）
        :param top_k: 最终返回条数，缺省用 self.top_k
        :param filter_dict: 元数据过滤条件，如 {"source": "/path/to/file.txt"}
        :param return_score: True 时返回 [(Document, 分数), ...]，分数**越大越相关**
        :param vector_query: 可选，用于**向量召回**的 embedding 文本（HyDE：用假设答案
            的 embedding 替代原问句）。为 None 时向量召回仍用 query。BM25 关键词召回
            **始终**用 query（真实问句关键词），不受此参数影响。
        :param trace_out: 可选「出参」字典（P4-5）。本次调用的检索轨迹写进它
            （`rerank` / `hybrid` 两段），供上层随轮落库做流程回溯。
            传 None 则完全不采集 —— 与 P4-5 之前的行为逐字节一致，
            既有调用方（含测试注入的打桩重排器）零影响。
        :param score_threshold: 单次调用的重排分数阈值覆盖（retrieval-param-by-intent）。
            None = 沿用 `_effective_threshold()`（全局热读，含 0→None 折叠）；
            传值则以本次为准——这是**服务端**按问句形态下发的策略，
            不是模型/调用方可选的开关。实际使用的参数会写进轨迹
            （`rerank.effective_top_k` / `rerank.effective_threshold`）。
        :return: Document 列表，或 (Document, 分数) 列表
        """
        if not query or not query.strip():
            logger.warning("收到空查询，直接返回空结果")
            return []

        # 阈值口径（retrieval-param-by-intent）：调用方覆盖 > 全局热读。
        # None/0 在 _effective_threshold 里折叠为「不过滤」，调用方传的 0.05 是
        # 一个真实存在的合格线——两者语义不同，不能混。
        effective_threshold = (
            self._effective_threshold() if score_threshold is None else score_threshold
        )

        # 目标条数做一次防御：0 或负数会让底层检索行为不可预期
        target_k = int(top_k or self.top_k)
        if target_k <= 0:
            logger.warning("top_k 必须为正数（收到 %d），已回退为 %d", target_k, self.top_k)
            target_k = self.top_k

        # 向量召回实际用的文本：HyDE 时为假设答案，否则为原问句
        embed_query = vector_query if vector_query else query

        start = time.perf_counter()
        candidate_k = self._candidate_k(target_k)

        # ① 向量召回：拿到候选 + 向量分数（HyDE 时用 vector_query 的 embedding）
        pairs = self.vector_store.similarity_search_with_score(
            embed_query, k=candidate_k, filter_dict=filter_dict
        )

        # ①b 混合召回（P3-4，开关关时这一行都不会进）。BM25 关键词召回仍用真实问句 query。
        if settings.RETRIEVAL_HYBRID:
            pairs = self._hybrid_merge(query, pairs, candidate_k)

        # P4-5：混合轨迹在**本次调用内**即时取走。
        # 关开关时写 None 而不是留着上一次的残值 ——「没开混合」和「开了但没命中」
        # 是两回事（与 _retrieval_debug_event 里 bm25_hits 的口径保持一致）。
        if trace_out is not None:
            trace_out["hybrid"] = (
                self.last_hybrid_trace if settings.RETRIEVAL_HYBRID else None
            )

        # ② 精排 / 或直接截断
        scored = self._rank(
            query, pairs, target_k, trace_out=trace_out,
            effective_threshold=effective_threshold,
        )

        # p4.16b：曾加过"零召回放宽阈值抢救"（阈值×0.5 重试一次），线上实测撤掉——
        # 0.1 本就是低阈值，低于它的切片基本是噪声；喂给 LLM 它也会诚实拒答
        # （冒烟实测 top1=0.059 进 LLM 后仍答"未查到"），白付一次重排成本。
        # 零召回即拒答，口径收口在 _log_rejection。

        logger.info(
            "检索完成 | 候选=%d 返回=%d 重排=%s 混合=%s 耗时=%.2fs | query=%.24s",
            len(pairs),
            len(scored),
            "开" if self._rerank_active() else "关",
            "开" if settings.RETRIEVAL_HYBRID else "关",
            time.perf_counter() - start,
            query,
        )
        return scored if return_score else [doc for doc, _ in scored]

    # ------------------------------------------------------------------ #
    # 混合召回：向量 + BM25 → RRF 融合（P3-4）
    # ------------------------------------------------------------------ #
    def _resolve_bm25(self) -> Any | None:
        """
        解析本检索器可用的 BM25 索引；不可用时返回 None（退回纯向量）。

        同源性规则：
            · 显式注入的 override 永远优先（测试注入的就是与测试库同源的实例）；
            · 检索器用的是**全局**向量库单例 → 全局 BM25 单例与它同源，可用；
            · 检索器绑定了别的向量库（测试常见）→ 全局单例的语料来自另一个库，
              用它就是语料错配，返回 None。
        """
        if self._bm25_override is not None:
            return self._bm25_override
        if self.vector_store is get_vector_store_manager():
            return get_bm25_index()
        return None

    def _hybrid_merge(
        self,
        query: str,
        pairs: Sequence[tuple[Document, float]],
        candidate_k: int,
    ) -> list[tuple[Document, float]]:
        """
        把 BM25 的关键词命中与向量召回融合成一个候选池。

        ⚠️ **它只动候选池，不动裁决**：融合结果仍原样送进后面的 reranker
        （`_rank` 一行不改，bge-reranker-v2-m3 与 0.1 阈值完全不变）。
        这样「混合检索有没有用」就只剩一个问题：它送进去的候选是不是更好。

        RRF 公式：`score(d) = Σ_i 1/(k + rank_i(d))`，逐路累加名次倒数。
        为什么用 RRF 而不是「把两路分数归一化后加权相加」：
            · BM25 分数是无上界的正数，向量分数是 [-1,1] 的余弦 —— 量纲不同，
              归一化要先定上下界，而 BM25 的上下界**随语料变化**，定不出来；
            · RRF 只看名次，对量纲与分布完全不敏感，是融合异构检索器的标准做法。

        :return: [(Document, RRF 分数), ...]，按 RRF 降序，最多 candidate_k 条
        """
        self.last_hybrid_trace = None
        rrf_k = int(settings.RRF_K or 60)
        index = self._resolve_bm25()
        if index is None:
            # 防语料错配（P3-4 修订 2）：检索器绑定了**非全局**向量库、又没注入
            # 同源的 BM25 索引时，全局单例的语料来自另一个库 —— 融合进来的
            # chunk_id 与向量结果对不上号，等于把别的库的内容混进本次检索
            # （module4 曾因此混入真库切片）。此时退回纯向量召回并告警。
            logger.warning("混合检索跳过：BM25 索引与当前向量库不同源（未注入同源索引）")
            return pairs
        bm25_hits = index.search(query, candidate_k) if candidate_k > 0 else []

        # —— 候选池 chunk_id → Document ——
        pool: dict[str, Document] = {}
        vector_ids: list[str] = []
        for doc, _ in pairs:
            cid = chunk_id_of_metadata(doc.metadata)
            if cid is None:
                continue                      # 对不上号的切片无法参与融合（契约见 vector_store）
            vector_ids.append(cid)
            pool.setdefault(cid, doc)
        # BM25 命中但向量没捞到的，正是这一路的价值所在 —— 物化成 Document 补进池子
        missing = [cid for cid, _ in bm25_hits if cid not in pool]
        if missing:
            for doc in index.materialize(missing):
                cid = chunk_id_of_metadata(doc.metadata)
                if cid is not None:
                    pool.setdefault(cid, doc)

        # —— RRF：两路名次各算一份贡献，同一个 chunk_id 累加 ——
        rrf: dict[str, float] = {}
        for rank, cid in enumerate(vector_ids, start=1):
            rrf[cid] = rrf.get(cid, 0.0) + 1.0 / (rrf_k + rank)
        for rank, (cid, _) in enumerate(bm25_hits, start=1):
            rrf[cid] = rrf.get(cid, 0.0) + 1.0 / (rrf_k + rank)

        ordered = sorted(rrf.items(), key=lambda kv: kv[1], reverse=True)[:candidate_k]
        merged = [(pool[cid], score) for cid, score in ordered if cid in pool]

        bm25_only = len([cid for cid, _ in bm25_hits if cid not in set(vector_ids)])
        # p4.2d：每个候选的召回来源（vector/bm25/both）——检索详情面板逐条标注，
        # 回答「哪几条是 BM25 捞的、哪几条是向量捞的」（此前只有聚合计数）。
        origin: dict[str, str] = {cid: "vector" for cid in vector_ids}
        for cid, _ in bm25_hits:
            origin[cid] = "both" if cid in origin else "bm25"
        self.last_hybrid_trace = {
            "bm25_hits": len(bm25_hits),
            "vector_hits": len(vector_ids),
            "bm25_only": bm25_only,           # 向量没捞到、靠 BM25 补进来的条数
            "merged": len(merged),
            "rrf_top": ordered[0][0] if ordered else None,
            "rrf_k": rrf_k,
            "sources": origin,                # chunk_id → vector/bm25/both
        }
        logger.info(
            "混合召回 | 向量=%d BM25=%d（独有=%d）融合=%d rrf_top=%s",
            len(vector_ids), len(bm25_hits), bm25_only, len(merged),
            self.last_hybrid_trace["rrf_top"],
        )
        return merged

    def _rank(
        self,
        query: str,
        pairs: Sequence[tuple[Document, float]],
        target_k: int,
        trace_out: dict[str, Any] | None = None,
        effective_threshold: float | None = None,
    ) -> list[tuple[Document, float]]:
        """
        把「候选 + 向量分数」整理成最终结果，并处理重排的降级路径。

        返回的分数语义（两者都是**越大越相关**）：
            · 未重排 -> 余弦相似度 [-1, 1]，vector_store 已从后端距离换算好
            · 已重排 -> 重排分数 0~1（越大越相关）
        两种分数都写进了 Document.metadata，避免上层只能二选一。

        :param trace_out: P4-5 出参，本次重排轨迹写进它的 `rerank` 键。
        """
        if not pairs:
            if trace_out is not None:
                trace_out["rerank"] = None
            return []

        docs = [doc for doc, _ in pairs]

        # 不重排：保持向量库的顺序，只截断到目标条数
        # （P4-2：热判——开关关的当次检索直接走这条降级路，重排器对象仍留在实例上）
        if not self._rerank_active():
            if trace_out is not None:
                # 没有重排就没有阈值过滤，也就没有「差多少分」这个问题（与 P2-23 同口径）
                trace_out["rerank"] = None
            return [(doc, float(score)) for doc, score in pairs[:target_k]]

        # 用 id() 建立「对象 -> 余弦相似度」映射，后续按同一个对象反查。
        # 不能靠 Document.__eq__ 反查：内容相同的两个不同文件会被判定为相等而错配。
        vector_similarities: dict[int, float] = {id(doc): float(score) for doc, score in pairs}

        # P4-2 阈值热更新：检索前把当前生效阈值写到重排器上（重排器内部逻辑一行不动）。
        # 并发说明：生产路径所有线程写的都是同一个全局配置值，竞态无害；
        # 测试直接调 rerank() 不经过这里，各自的 self.score_threshold 不受影响。
        # retrieval-param-by-intent：生效阈值由调用方传入（形态分化），
        # 无分化时即 _effective_threshold() 的全局热读值（P4-2 热更新模式不变）。
        self.reranker.score_threshold = effective_threshold
        reranked = self.reranker.rerank(query, docs, top_k=target_k)
        # P4-5：rerank() 一返回就立刻取走轨迹。
        # last_trace 是重排器**实例级**字段（P2-23 定的「最近一次」口径），这里把它
        # 缩到「本次 rerank 调用刚结束」这个最小窗口 —— 比等到 debug 事件组装 /
        # 落库时才去读（中间隔着整个生成过程）窄得多。
        # 为什么不做成真正的按请求隔离：那要改 rerank() 的返回值，而测试注入的打桩
        # 重排器签名是 rerank(query, documents, top_k=None)，加参会直接打挂 module20
        # —— 收益与破坏面不成比例，作为已知边界记在迭代文档 §6。
        if trace_out is not None:
            trace_out["rerank"] = self.reranker.last_trace
            # 实际使用的检索参数随轨迹落库（JSON 列内记录，免迁移）——
            # 事后能回答「这轮用的什么阈值 / 取了几条」（retrieval-param-by-intent）。
            if isinstance(trace_out["rerank"], dict):
                trace_out["rerank"]["effective_top_k"] = target_k
                trace_out["rerank"]["effective_threshold"] = effective_threshold
            if reranked is not None:
                # 被阈值过滤的候选原文（供 Groundedness judge 补充核对）。
                # 挂在 trace 的独立键上——_build_qa_trace 只读 rerank/hybrid，不会落库。
                rejected_docs = getattr(self.reranker, "last_rejected_docs", None) or []
                if rejected_docs:
                    trace_out.setdefault("candidate_docs", []).extend(rejected_docs)
        if reranked is None:
            # 重排不可用（模型没加载成功或打分失败）-> 降级为纯向量结果
            logger.warning("重排不可用，已降级为纯向量检索结果")
            return [(doc, vector_similarities[id(doc)]) for doc in docs[:target_k]]

        results: list[tuple[Document, float]] = []
        for doc, rerank_score in reranked:
            vector_similarity = vector_similarities.get(id(doc))
            # 重新构造 Document：避免改动上层可能还在引用的同一批对象
            metadata = dict(doc.metadata)
            # 键名用 vector_similarity 而不是 vector_score：明确它是「越大越像」的相似度，
            # 免得上层再按「越小越像的距离」去用（后端原生给的确实是距离，已在 vector_store 换算过）
            metadata["vector_similarity"] = round(vector_similarity, 6) if vector_similarity is not None else None
            metadata["rerank_score"] = round(rerank_score, 6)
            scored_doc = Document(page_content=doc.page_content, metadata=metadata)
            results.append((scored_doc, rerank_score))
        return results

    # ------------------------------------------------------------------ #
    # 适配 LangChain 链
    # ------------------------------------------------------------------ #
    def as_retriever(self, search_kwargs: dict[str, Any] | None = None) -> BaseRetriever:
        """
        返回可直接接入 LCEL 链的 Retriever。

        ⚠️ **它是 retrieve() 的薄壳，不是第二条管线**（P3-4 修订 2）。

        旧实现（vector_store.as_retriever + ContextualCompressionRetriever）
        与 retrieve() 是**两条平行管线**：混合融合接在 retrieve() 里，
        链上却整段绕过了它 —— 线上实测抓到（日志无「混合召回」、
        调试帧无 bm25_hits，而评测明明是过的）。教训与 chunk_id 契约同款：
        **同一件事不允许有两份实现**，Retriever 只能转发，不能复刻。

        :param search_kwargs: 可传 {"k": N}；**k 语义 = 最终返回条数**
            （retrieve() 内部自己按倍数放大候选池，调用方不再需要——
            也不再允许——自己算 candidate_k，那正是「复刻管线」的第一步）。
        """
        # FAISS 空库的报错时机与旧实现保持一致：构建时就给可读报错
        # （chroma 空库不报错——全新部署时库就是空的，链必须能建起来）
        if self.vector_store.store_type == "faiss" and self.vector_store.count() == 0:
            raise RuntimeError(
                "向量库为空（FAISS 空库时尚未创建索引），请先入库再构建 Retriever"
            )
        k = int((search_kwargs or {}).get("k", self.top_k))
        return _PipelineRetriever(rag=self, k=k)

    # ------------------------------------------------------------------ #
    # 状态信息
    # ------------------------------------------------------------------ #
    def get_last_rerank_trace(self) -> dict[str, Any] | None:
        """
        取最近一次重排的调试轨迹（P2-23）。

        供 rag_chain 在拒答分支 / debug 事件里读取「过滤前 top1 分数、
        被阈值过滤的候选清单」。⚠️ 两个已知口径（都不修，见迭代文档 §7）：
            · 「最近一次」是共享实例上的口径，并发请求会互相覆盖；
            · 重排关闭（USE_RERANKER=False）时恒为 None —— 此时没有
              阈值过滤，也就没有「差多少分」这个问题。
        """
        if self.reranker is None:
            return None
        return self.reranker.last_trace

    def get_last_hybrid_trace(self) -> dict[str, Any] | None:
        """
        取最近一次混合召回的轨迹（P3-4）：`bm25_hits` / `bm25_only` / `rrf_top`。

        与 `get_last_rerank_trace` 同样的两个已知口径（都不修，见迭代文档 §6）：
            · 「最近一次」是共享实例上的口径，并发请求会互相覆盖；
            · 开关关闭时恒为 None —— 没有融合就谈不上融合轨迹。
        """
        if not settings.RETRIEVAL_HYBRID:
            return None
        return self.last_hybrid_trace

    def get_retriever_info(self) -> dict[str, Any]:
        """返回检索器当前配置（供日志 / 状态页 / 接口展示）。"""
        return {
            "top_k": self.top_k,
            "candidate_multiplier": self.candidate_multiplier,
            "candidate_k": self._candidate_k(self.top_k),
            "use_reranker": self.reranker is not None,
            "reranker_model": self.reranker.model_path if self.reranker else None,
            "score_threshold": self.score_threshold,
            "vector_store_type": self.vector_store.store_type,
            "hybrid": bool(settings.RETRIEVAL_HYBRID),
            "rrf_k": int(settings.RRF_K or 60),
        }


# --------------------------------------------------------------------------- #
# 单例
# --------------------------------------------------------------------------- #
_rag_retriever: RAGRetriever | None = None
_rag_retriever_lock = threading.Lock()


def get_rag_retriever() -> RAGRetriever:
    """获取全局唯一的检索器实例（内部持有已连接的向量库，避免重复初始化）。"""
    global _rag_retriever
    if _rag_retriever is None:
        with _rag_retriever_lock:
            if _rag_retriever is None:          # 双检锁
                _rag_retriever = RAGRetriever()
                logger.debug("RAGRetriever 单例已创建")
    return _rag_retriever


def reset_rag_retriever() -> None:
    """重置单例（测试切换配置时用）。"""
    global _rag_retriever
    with _rag_retriever_lock:
        _rag_retriever = None
        logger.info("RAGRetriever 单例已重置")
