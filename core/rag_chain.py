"""
RAG 链模块 —— 用 LCEL 把「问题重写 → 检索 → 提示词 → 大模型 → 解析器」串成完整链路，
并集成多轮记忆（MemoryManager）与意图路由（IntentClassifier），是系统的业务核心。

--------------------------------------------------------------------------
整体数据流（一次问答的完整旅程）
--------------------------------------------------------------------------
    用户问题 + session_id
        │
        ├─① 意图识别（core/intent_router.py）
        │      chitchat → 闲聊链（不检索，直接 LLM 回答）
        │      rag_qa   ↓
        ├─② 取记忆（core/memory_manager.py）：该会话的历史消息
        │
        ├─③ 问题重写（condense question）：
        │      「它多少钱？」+ 历史 → 「XX 产品多少钱？」
        │      多轮始终改写；单轮默认跳过（省一次 LLM 调用），
        │      QUERY_REWRITE 打开时单轮也过一次改写（§6.4 D 检索增强）
        │
        ├─④ 检索（core/retriever.py）：向量召回 + CrossEncoder 精排
        │
        ├─⑤ 拼 prompt：system(含检索到的 context) + 历史 + 当前问题
        │
        ├─⑥ LLM 生成 → StrOutputParser 转纯文本
        │
        └─⑦ 写回记忆：本轮 (question, answer) 存入该 session

--------------------------------------------------------------------------
为什么用 LCEL 管道（| 运算符）而不是函数串调（面试常问）
--------------------------------------------------------------------------
· 每个环节都是 Runnable：invoke / stream / batch / astream 自动全部支持，
  写流式接口时不用重写链路（.stream() 天然逐 token 产出）；
· 管道可以整体打日志、加回调、接 LangSmith 追踪，函数串调做不到；
· 声明式组合让「数据怎么流」一目了然：context 从哪来、history 在哪进。

关键技巧：RunnablePassthrough.assign(...)
    作用是「在字典上追加一个 key，其余 key 原样透传」。
    靠它把 standalone_question / docs / context 逐步补进数据包，
    最后 RunnableParallel 一次性取出「答案 + 溯源文档」两个结果，
    避免「链跑完只剩字符串、引用来源丢失」的经典问题。
"""

from langchain_core.language_models.chat_models import BaseChatModel
import logging
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from operator import itemgetter
from typing import Any

from langchain_core.documents import Document
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder
from langchain_core.runnables import (
    Runnable,
    RunnableBranch,
    RunnableLambda,
    RunnableParallel,
    RunnablePassthrough,
)

from config.settings import settings
from core.config_flags import flag_value
from core.config_service import config_service
from core.intent_router import Intent, IntentResult, get_intent_classifier
from core.llm_client import LLMClient, get_llm_client
from core.memory_manager import MemoryManager, get_memory_manager
from core.qa_cache import is_standalone_question, looks_anaphoric, lookup_answer, store_answer
from core.qa_direct import try_qa_direct_hit
from core.groundedness import (
    answer_admits_no_basis,
    append_groundedness_correction,
    check_groundedness,
    is_low_confidence,
)
from core.kb_conflicts import (
    append_conflict_notice,
    format_conflict_notice,
    match_conflicts,
)
from core import qa_flow
from core import qa_trace_repo
from core.retrieval_profile import PROFILE_PARAMS, classify as _classify_profile
from core.retriever import RAGRetriever
from core.tool_registry import get_registry
from core.vector_store import build_chunk_id, chunk_id_of_metadata

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# 提示词
# --------------------------------------------------------------------------- #
# ① 问题重写提示词：让模型把「依赖上下文的追问」改写成「独立成立的问题」。
#    只改写、不回答 —— 输出会直接喂给检索器，多一个字都污染检索。
#    ⚠️ 实测部分模型（如 Qwen3-8B）会违反「不要回答」的指令直接作答，
#    所以除了这里加强措辞，还有 _sanitize_rewrite 做输出消毒兜底。
_CONTEXTUALIZE_Q_SYSTEM_PROMPT = (
    "你是一个问题改写专家，"
    "给定一段对话历史和一个用户的最新问题，"
    "这个问题可能引用了对话历史中的内容（如「它」「这个」「上面说的」）。\n"
    "你的唯一任务是【改写问题】，绝对禁止回答问题。\n"
    "输出要求：\n"
    "- 只输出改写后的问题本身，不要任何前言、解释或多余内容\n"
    "- 不要输出答案，不要输出「无法回答」之类的回应\n"
    "- 如果问题本身已经是独立的，原样返回该问题（一行）\n"
    "- 如果一个问题里包含多个可以**各自独立回答**的子问题"
    "（例如「怎么请事假？事假扣不扣钱？」），把每个子问题改写成独立的一行，"
    "每行一个、按原顺序，最多 3 行；不要合并成一个长句"
)

_contextualize_q_prompt = ChatPromptTemplate.from_messages([
    ("system", _CONTEXTUALIZE_Q_SYSTEM_PROMPT),
    MessagesPlaceholder("chat_history"),     # 历史消息插在这里
    ("human", "{input}"),
])


def _sanitize_rewrite(rewritten: str, original: str) -> str:
    """
    问题重写输出的消毒兜底。

    重写模型偶尔会违反指令：直接回答问题、输出「无法回答」类回应、
    或附带大段解释。这些输出进检索器会污染查询，透传到接口会误导前端
    （standalone_question 字段显示成一段回答，实测 Qwen3-8B 就复现过）。

    判定规则（命中任一回退原问题 —— 改写失败最多损失一点检索精度，
    带着垃圾查询去检索才是真的灾难）：
        · 输出为空
        · 输出比原问题长得多（改写只该补全指代，不该长篇大论）
        · 含「无法回答 / 根据现有资料 / 抱歉」等作答痕迹
        · 作答形态：含句号/感叹号且不以问号结尾 —— 合法改写几乎总是疑问句
          （以 ？ 结尾或无句读），陈述句基本可以断定模型在「作答」。
          实测漏网案例：「根据公司规定，员工每年享有10天带薪年假。」
          命中规则前三条全部不触发，但陈述句形态一眼可辨。
          副作用：极少数陈述式改写（如「请介绍一下报销流程。」）会回退原问题，
          只损失一点改写质量，不影响正确性 —— 这是可接受的代价。
    """
    text = (rewritten or "").strip()
    if not text:
        return original
    if len(text) > max(len(original) * 4, len(original) + 30):
        logger.warning("重写输出超长，回退原问题 | 原问题=%.24s 输出长度=%d", original, len(text))
        return original
    for marker in ("无法回答", "根据现有资料", "抱歉", "对不起"):
        if marker in text:
            logger.warning("重写输出含作答痕迹，回退原问题 | 原问题=%.24s 输出=%.32s", original, text)
            return original
    has_declarative = "。" in text or "！" in text or "!" in text
    ends_question = text.endswith("？") or text.endswith("?")
    if has_declarative and not ends_question:
        logger.warning("重写输出为陈述句（疑似作答），回退原问题 | 原问题=%.24s 输出=%.32s", original, text)
        return original
    # 作答形态（补强）：含冒号但不像问句（「具体如下：」「5年以下：5天」），
    # 或出现列举词 —— 都是答案，不是问题。实测 Qwen2.5-7B 会把编号查询
    # 改写成「年假的天数根据司龄确定，具体如下：」这种答案体。
    if ("：" in text or ":" in text) and not ends_question:
        logger.warning("重写输出含冒号陈述/枚举，回退原问题 | 原问题=%.24s 输出=%.32s", original, text)
        return original
    if any(m in text for m in ("如下", "包括", "分别为")):
        logger.warning("重写输出含列举词（疑似作答），回退原问题 | 原问题=%.24s 输出=%.32s", original, text)
        return original
    # 精确实体保留：原问题里的编号 / 长数字 / 引号名，改写结果里必须还在。
    ids = _IDENTIFIER_RE.findall(original)
    if ids and not all(i in text for i in ids):
        logger.warning("重写丢失精确实体，回退原问题 | 原问题=%.24s 输出=%.32s", original, text)
        return original
    return text


# --------------------------------------------------------------------------- #
# 检索前 Query 增强（路线图 §6.4 D，v3.1.0-p3.7d）
# --------------------------------------------------------------------------- #
# 对外暴露的纯函数：生产链路（_prepare_parallel）与评测脚本（eval_retrieval.py
# 的 --enhance / --hyde）共用同一份改写与 HyDE 逻辑，避免两处各写一份漂移。
# 两者都复用主答模型（settings.LLM_*），不另起模型——改写延迟已被
# _prepare_parallel 的并行管线消化（改写与意图识别 / 投机检索并发执行）。
_HYDE_SYSTEM_PROMPT = (
    "你是一个严谨的企业知识库助手。用户会给你一个问题，"
    "请想象「如果知识库里有这个问题的标准答案，那段答案最可能长什么样」，"
    "然后只写出那段假设性答案文本本身（2~4 句，简明、贴近知识库文风）。\n"
    "绝对不要回答问题，不要输出「根据资料」之类的开场白，"
    "只输出那段假设答案文本本身。"
)


#: 疑问标记（不计问号本身——「怎么申请事假？」只有一个疑问标记，是单问句）
_QUESTION_MARKS: tuple[str, ...] = (
    "怎么", "如何", "多少", "几", "是否", "能不能", "会不会", "可不可以",
    "哪些", "什么", "吗", "呢",
)
#: 显式并列连词/分隔符
_PARALLEL_MARKS: tuple[str, ...] = (
    "以及", "另外", "还有", "同时", "并且", "而且", ";", "；", "且",
)


#: 精确标识：文件编号（GQ-HR-2026-006）、长数字、引号内的精确名称。
#: 这类查询靠 BM25 字面命中最好，改写只会把它扩写成一段话、毁掉命中。
_IDENTIFIER_RE = re.compile(
    r"[A-Z]{2,}[A-Z0-9]*(?:-[A-Z0-9]+){2,}"
    r"|\b\d{4,}\b"
    r"|「[^」]{2,}」"
    r"|\"[^\"]{2,}\""
)


def _looks_identifier(question: str) -> bool:
    return bool(_IDENTIFIER_RE.search(question or ""))


def _looks_compound(question: str) -> bool:
    """
    零成本判断：这个问句**疑似**包含多个可独立回答的子问题（P4-9b）。

    判定只是「要不要花一次 LLM 去做改写/分解」的门，不是分解本身——
    真正的拆分由改写模型按行输出。判宽一点的成本只是多一次调用，
    判窄了则复合问题根本得不到分解（q042 实测：复合问句不分解 → 流程切片缺席）。

    三条命中其一：
        ① 问号 ≥2（「怎么请事假？扣不扣钱？」）；
        ② 疑问标记 ≥2（「事假怎么申请，工资怎么算」——**无问号**也能触发）；
        ③ 有并列连词且 ≥1 个疑问标记（「怎么申请年假？以及需要哪些材料」）。
    刻意保守：单问号 + 单疑问标记（「怎么申请事假？」）不触发，避免误伤。
    """
    q = question or ""
    if q.count("？") + q.count("?") >= 2:
        return True
    marks = sum(q.count(m) for m in _QUESTION_MARKS)
    if marks >= 2:
        return True
    return marks >= 1 and any(m in q for m in _PARALLEL_MARKS)


def _sub_queries_from(raw: str, original: str) -> list[str]:
    """
    把改写模型的输出解析成 1~3 个子查询（P4-9）。

    口径：
        · 按行拆（模型被要求每行一个子问题）；剥掉「1. 」「- 」等列表前缀；
        · 每行过一遍 _sanitize_rewrite（作答痕迹 / 超长 / 陈述句 → 弃行）；
        · 去重、最多 3 行；全军覆没 → 回退 [original]（改写失败不致命）。
    """
    text = (raw or "").strip()
    if not text:
        return [original]
    lines: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        line = re.sub(r"^(?:\d+[.、)]\s*|[-*•]\s*)", "", line)   # 剥列表前缀
        if not line:
            continue
        line = _sanitize_rewrite(line, original).strip()
        if line and line not in lines:
            lines.append(line)
    if not lines:
        return [original]
    return lines[:3]


def rewrite_to_sub_queries(
    question: str,
    chat_history: list[Any] | None = None,
    llm: Any = None,
) -> list[str]:
    """
    问题改写 + 复合问题分解（P4-9），输出 1~3 个独立子查询。

    · 单子问题：与旧行为完全一致（含 P4-7b 的指代重试）；
    · 复合问题：模型按行输出子问题，每行独立改写。
    供生产链路（RAGChain._rewrite_question）与评测脚本共用同一份逻辑。

    :param llm: 可选注入（测试桩）；缺省走全局客户端。
    """
    llm = llm or get_llm_client().get_llm()
    history = list(chat_history or [])
    message = (_contextualize_q_prompt | llm).invoke(
        {"input": question, "chat_history": history}
    )
    sub_queries = _sub_queries_from(str(message.content), question)
    # P4-7b：原样返回 ≠ 一定合法——原问题含指代却原样返回 = 改写失败，重试一次
    if len(sub_queries) == 1 and sub_queries[0].strip() == question.strip() \
            and looks_anaphoric(question):
        logger.warning("改写原样返回但问题含指代，带强化指令重试一次 | q=%.32s", question)
        retry_message = (_contextualize_q_prompt | llm).invoke(
            {
                "input": (
                    f"{question}\n\n"
                    "（注意：上一轮你没有输出改写结果。这个问题依赖对话历史，必须消解指代——"
                    "例如「那病假呢？」应改写为「病假如何申请？」。只输出改写后的那一个问题。）"
                ),
                "chat_history": history,
            }
        )
        sub_queries = _sub_queries_from(str(retry_message.content), question)
    return sub_queries


def rewrite_query(
    question: str,
    chat_history: list[Any] | None = None,
    llm: Any = None,
) -> str:
    """
    `rewrite_to_sub_queries` 的字符串包装（评测脚本 --enhance 用）：
    多子查询以空格拼接成一个检索串；单子问题行为与旧版完全一致。
    """
    return " ".join(rewrite_to_sub_queries(question, chat_history, llm=llm))


#: 零召回兜底用的「严格改写」提示词：强调沿用上一问的意图、保留实体。
_STRICT_REWRITE_SYSTEM_PROMPT = (
    "你是问题改写专家。给定对话历史和用户的最新问题。最新问题可能省略了主题或意图。\n"
    "请结合历史里**上一问的意图**（在问天数、流程、材料、条件、金额还是时间），"
    "把最新问题改写成 1~3 个独立、可直接检索的子问题。\n"
    "硬性要求：\n"
    "- 保留所有主题词、数字、编号、专名；\n"
    "- 只输出问题本身，每行一个，不要回答、不要解释、不要列举答案；\n"
    "- 如果最新问题已经独立完整，原样返回。"
)


def _rewrite_strict(
    question: str, chat_history: list[Any] | None = None, llm: Any = None
) -> list[str]:
    """零召回时的二次改写（只用上一问的意图，避免完整回答把模型带偏）。"""
    llm = llm or get_llm_client().get_llm()
    prompt = ChatPromptTemplate.from_messages([
        ("system", _STRICT_REWRITE_SYSTEM_PROMPT),
        MessagesPlaceholder("chat_history"),
        ("human", "{input}"),
    ])
    message = (prompt | llm).invoke(
        {"input": question, "chat_history": list(chat_history or [])}
    )
    return _sub_queries_from(str(message.content), question)


def generate_hypo_answer(question: str) -> str:
    """
    为 HyDE 生成「假设答案」文本，用其 embedding 去做向量召回。

    BM25 仍用真实问句关键词（在 _prepare_parallel / retriever 里分离处理），
    所以这里只负责产出一段贴近知识库文风的假设答案。
    退化兜底：生成失败（空 / 异常）退回原问题，绝不带脏文本去 embedding。
    """
    prompt = ChatPromptTemplate.from_messages([
        ("system", _HYDE_SYSTEM_PROMPT),
        ("human", "{input}"),
    ])
    llm = get_llm_client().get_llm()
    message = (prompt | llm).invoke({"input": question})
    text = str(message.content).strip()
    return text or question


# ② 问答提示词：system 里带检索到的上下文，强约束「基于资料回答」。
#    「不知道就说不知道」是 RAG 防幻觉的第一道护栏。
#    {intent_instruction} 是意图专属的回答组织指令（见下面 INTENT_INSTRUCTIONS），
#    由运行时按当次意图填入 —— 链只建一次，模板随意图切换。
_QA_SYSTEM_PROMPT = (
    "你是一个严谨的企业知识库问答助手。请基于下面检索到的资料回答用户的问题。\n"
    "要求：\n"
    "1. 只能依据给定资料作答。资料里没有的信息，禁止用你的常识、经验或通用知识补充"
    "——即使你觉得答案显而易见；\n"
    "2. 制度 / 规则 / 流程类问题，如果资料中**完全没有**相关规定，整条答案只用一句话回答"
    "「根据现有制度未查到相关规定，请补充对应制度文档或联系人力资源部门确认」，禁止推测；\n"
    "3. 但「资料里没有明确规定」不等于「资料里什么都没有」——资料中有同类但不完全对应的数据时"
    "（例如问「某个对象 / 某个人的明细」而资料只到类别粒度，问「按人」而资料只到「按部门 / 按季度」），"
    "不要直接回答「未查到」：先用资料的原粒度把已有数据完整列出来（数字照抄），"
    "再另起一句如实说明资料缺少的是哪一维（例如「资料只按费用类别汇总，没有按讲师拆分的明细」）。\n"
    "   🔴 第 2 条与第 3 条**互斥**：一旦按第 3 条列出了资料中的数据，"
    "整条答案里**不得再出现**「根据现有制度未查到相关规定」这句话——"
    "开头不行、结尾也不行。说明局限时只描述资料范围本身"
    "（「资料只到城市级别」「资料未涉及审批时限」），不要给对方「查不到」的结论，"
    "也不要写「因此需要进一步确认」这类把已答内容又否掉的句子。\n"
    "   反例（这样写是错的）：「根据现有制度未查到相关规定。资料中提到一线城市 ≤500 元/晚…」"
    "——既说没查到又列出数据，看答案的人无法判断到底有没有规定。\n"
    "   正例（问「出差住宿一天能报多少」而资料只给限额）：「资料按城市级别规定住宿限额："
    "一线城市 ≤500 元/晚，其他城市 ≤350 元/晚。资料没有按天另列计算方式。」\n"
    "   正例（问「各个讲师的预算是多少」而资料只有按费用类别的预算表）：「资料按费用类别列出预算："
    "讲师课酬 180000 元、场地与设备 60000 元、教材与认证 45000 元、差旅 80000 元、线上平台 50000 元。"
    "资料没有按讲师拆分的明细。」\n"
    "   ⚠️ 这种情况下**必须把已有数字写出来**；只回一句「资料没有按讲师拆分的明细」等于把已有数据藏起来了。\n"
    "4. {intent_instruction}\n"
    "5. 如果资料与问题无关，忽略资料并如实告知。\n"
    "6. 不要输出任何乱码、特殊符号或者不连贯的句子。\n"
    "7. 不要在答案正文里写「依据：…」这类引用行；引用资料由界面在答案下方单独展示。\n"
    "8. 用户的问题包含多个子问题时，分子问题组织回答（每个子问题一小节）；"
    "任一子问题在资料中找不到依据的，在该子问题下明确说明「根据现有制度未查到相关规定」，"
    "不要把多个子问题混在一起含糊作答。\n"
    "9. 涉及数字、档位、期限、比例、金额时，必须原样引用资料中的表述，"
    "禁止改写成区间、档位或近似值（资料写「按司龄每增 1 年增 1 天」就照写，"
    "不要写成「5 年以下 5 天 / 5-10 年 10 天」）；资料没有的数字不许补充。\n"
    "10. 资料按级别、情形或对象分别规定时，按类别完整列出，"
    "不要因为不是单一数值就说「未查到」或「没有统一规定」。\n"
    "11. 问题问的是「扣不扣 / 能不能报 / 要不要 / 有没有」这类**是非**时，"
    "只依据资料里的直接表述回答，**禁止给反向结论**——资料没写「不扣」不等于「不扣」。\n"
    "12. 多个资料片段重复同一内容时，合并成一条即可，不要逐片罗列。\n"
    "13. 多份资料对同一件事**详略不同**时，以**更具体**的那条为准，"
    "不得因为另一份没写就判定「资料未规定」。例如《员工手册摘要》写「事假：全年累计不超过20天，**无薪**」，"
    "而《考勤管理制度》的请假表只列了天数和审批权限、没提工资——此时「事假无薪」是**有依据的**，"
    "不能回答「资料未规定事假工资」。只有当**所有**资料都没有相关表述时，才允许说「资料未规定」。\n\n"
    "检索到的资料：\n{context}"
)

# 意图 → 回答组织指令：同一个「基于资料回答」的底座，
# 按意图换「怎么组织答案」——这是细粒度意图分类的核心收益。
# chitchat 不在表里（走闲聊链，不进检索问答）。
INTENT_INSTRUCTIONS: dict[str, str] = {
    "knowledge_query": (
        "侧重讲清概念与原理，定义先行，再展开说明，必要时举例"
    ),
    "operation_guide": (
        "按操作步骤分条回答（1. 2. 3.），说明每一步要做什么、注意什么"
    ),
    "policy_consult": (
        "回答要包含政策依据、适用条件/范围、关键数字（如额度、时限）"
    ),
    "comparison_analysis": (
        "逐个维度对比，优先用表格或分条对照呈现相同点与不同点"
    ),
    "data_statistics": (
        "以数字为核心回答，给出具体数值、单位与口径（统计范围、时间区间）"
    ),
    "troubleshooting": (
        "按「可能原因 → 排查方法 → 解决步骤」的结构回答，可执行优先"
    ),
    # 兜底：模型给了不在表里的意图标签（理论不会发生，防御性默认）
    "default": "回答简洁准确，可以用条目列出要点",
}

_qa_prompt = ChatPromptTemplate.from_messages([
    ("system", _QA_SYSTEM_PROMPT),
    MessagesPlaceholder("chat_history"),
    ("human", "{input}"),
])

# ③ 闲聊提示词：不挂检索资料，只带历史自由对话。
_CHITCHAT_SYSTEM_PROMPT = (
    "你是一个友好的企业知识库助手。用户刚才在与你寒暄或闲聊，"
    "请自然地回应，保持简洁亲切，并可以顺带提示用户可以向你提问知识库相关的问题。"
)

_chitchat_prompt = ChatPromptTemplate.from_messages([
    ("system", _CHITCHAT_SYSTEM_PROMPT),
    MessagesPlaceholder("chat_history"),
    ("human", "{input}"),
])


# --------------------------------------------------------------------------- #
# 并行管线基础设施
# --------------------------------------------------------------------------- #
# 意图识别 / 投机检索 / 问题重写三者互不依赖，串行执行是纯等待浪费。
# 模块级线程池：跨请求复用线程（每次新建 ThreadPoolExecutor 反而更贵）。
_PIPELINE_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="rag-pipe")


def _usage_zero() -> dict[str, int]:
    """一次 LLM 调用的 token 用量零值结构。"""
    return {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}


def _merge_usage(target: dict[str, int], source: dict[str, int]) -> None:
    """把一次调用的用量合并进累计桶（一次问答 = 重写 + 主回答多次调用）。"""
    for key in target:
        target[key] += source.get(key, 0)


def _extract_usage(message: Any) -> dict[str, int]:
    """
    从 AIMessage / AIMessageChunk 提取 token 用量（统一 OpenAI 兼容与 ollama 格式）。

    langchain-core 的 usage_metadata 结构：
        {"input_tokens": N, "output_tokens": M, "total_tokens": N+M,
         "input_token_details": {"cache_read": K}}   # 命中 prompt 缓存时才有
    非流式 invoke 的响应默认带；流式需要 ChatOpenAI(stream_usage=True) 末帧才带。
    """
    meta = getattr(message, "usage_metadata", None) or {}
    details = meta.get("input_token_details") or {}
    return {
        "input_tokens": int(meta.get("input_tokens") or 0),
        "output_tokens": int(meta.get("output_tokens") or 0),
        "cache_read_tokens": int(details.get("cache_read") or 0),
    }


# 空库/零召回时的标准拒答话术。
# 为什么不用 prompt 约束而要短路：意图指令（如「以数字为核心回答」）
# 会与「不知道就说不知道」的护栏竞争，实测空上下文时模型可能编造数字。
# 检索结果为空 → 压根不进 LLM，直接返回固定话术，幻觉概率归零。
#: 零召回时的通用兜底答复。措辞刻意保持中性：它同时覆盖「库内没收录」和
#: 「能力边界」两种来源，不预设是哪一种（区分见 `_no_context_answer`）。
#: 旧文案「请先向知识库录入相关资料」已废弃——对「帮我订机票」这类请求，
#: 那句话把能力问题说成资料缺失，用户会去找管理员补文档，补了也没用。
_NO_CONTEXT_ANSWER = (
    "公司知识库里没有找到和这个问题相关的内容。"
    "如果问的是制度或业务规定，可能是资料尚未收录；"
    "如果需要查询个人数据或代办操作，请使用对应的业务系统。"
)

#: 「问的是我自己的业务记录」——答案在财务 / HR / OA 系统里，不在文档库。
#: 为什么单独识别：这类问题补文档永远补不出来（数据不在文档里），
#: 必须直接告诉用户去查系统，否则他会以为知识库缺资料。
_PERSONAL_DATA_RE = re.compile(
    r"(我|本人|自己).{0,12}(报销了|报销了多少|工资|年假|调休|余额|积分|还剩|剩余|考勤记录|加班时长)"
    r"|(还剩|剩余|累计).{0,8}(几天|多少天|多少小时|多少钱)"
)

#: 「让我替你办一件事」——代办不是问答。给流程可以，替代下单不行。
_ACTION_REQUEST_RE = re.compile(
    r"(帮我|替我|给我|帮忙).{0,8}(订|买|写|发|约|提交|申请|取消|退|改|查一下我的)"
)


def _no_context_answer(question: str) -> str:
    """零召回时按「问的是什么」分三种答复，而不是一刀切「资料没录入」。

    三种来源不同、用户下一步动作也不同：

    | 来源 | 用户该做什么 | 说「资料没录入」的后果 |
    |---|---|---|
    | 个人业务数据 | 去 OA / 财务 / HR 查 | 去找管理员补文档，补了也没用 |
    | 代办操作 | 自己走流程 | 同上，且显得系统在推诿 |
    | 库内确实没收录 | 找归口部门补文档 | 正确 |

    判断只用确定性正则、不调模型：兜底话术必须稳定可测，
    每次抖出一个不同说法的话，用户没法形成预期，测试也没法断言。
    """
    text = (question or "").strip()
    if _PERSONAL_DATA_RE.search(text):
        return (
            "你问的是个人业务数据（报销流水、工资、年假余额这类），"
            "它不在公司知识库里，我查不到。请到 OA 或联系财务 / HR 查询；"
            "相关规定本身我可以回答。"
        )
    if _ACTION_REQUEST_RE.search(text):
        return (
            "这个我做不到——我只能回答公司制度与业务知识，不能代为办理操作。"
            "需要的话，我可以告诉你对应的流程该怎么走。"
        )
    return _NO_CONTEXT_ANSWER


def _resolve_chunk_id(metadata: dict[str, Any]) -> str | None:
    """
    从切片元数据里取出引用键；元数据里没有就用 doc_id + chunk_index 现拼一个。

    存在的意义：P0-3a 与 P0-4a 之间入库的那批切片只有 doc_id / chunk_index，
    没有 chunk_id。它们的正文完好、反查通道也通，唯一缺的就是「键」。
    在这里补一次，等于让那批切片不必为了一个派生字段整库重建。

    两级都拿不到（P0-3 之前的遗留切片）返回 None —— 调用方（前端）据此
    把引用渲染成不可点击的纯文本。**不要**退化成返回 source 路径：
    那会让前端以为「有键可查」，点下去必然 404。
    """
    existing = metadata.get("chunk_id")
    if isinstance(existing, str) and existing:
        return existing

    doc_id = metadata.get("doc_id")
    chunk_index = metadata.get("chunk_index")
    if isinstance(doc_id, bool) or not isinstance(doc_id, int):
        return None
    if isinstance(chunk_index, bool) or not isinstance(chunk_index, int):
        return None
    return build_chunk_id(doc_id, chunk_index)


def _doc_id_from_chunk_id(chunk_id: str | None) -> int | None:
    """从 `<doc_id>:<chunk_index>` 里取 doc_id（P4.14+ 溯源回源文档用）。"""
    if not chunk_id or ":" not in chunk_id:
        return None
    head = chunk_id.split(":", 1)[0]
    return int(head) if head.isdigit() else None


def _summarize_async(memory: MemoryManager, session_id: str, owner_id: int | None) -> None:
    """把 P4-10 摘要钩子放到守护线程：LLM 调用不阻塞「用户看到结果」。

    流式路径在 done 之后调用（响应立即关闭）；同步/缓存路径在返回前启动，
    不等待摘要完成。失败只记日志（fail-open）。
    """
    if not memory.has_summarizer():
        return
    threading.Thread(
        target=memory.trigger_summary,
        args=(session_id,),
        kwargs={"owner_id": owner_id},
        daemon=True,
    ).start()


def _inject_budget() -> int:
    """资料注入字符预算（热开关 context_inject_max_chars；0 = 不限制）。"""
    from core.config_flags import flag_value

    return int(flag_value("context_inject_max_chars") or 0)


def format_docs(docs: list[Document]) -> str:
    """
    把检索到的文档片段格式化成注入 prompt 的 context 文本。

    带编号和来源：模型可以据此组织回答，人也方便在日志里对照
    「模型看到的资料」和「接口返回的 sources」是不是同一份。

    P4.14+：标签里补「文件：<原始文件名>」与正文中的「文件编号：…」。
    之前只给落盘路径（uuid），模型看不到文件名，依据行只能写「资料1」；
    补上这两个标签后，「依据：文件名 第X条」才有可写的东西。
    """
    blocks: list[str] = []
    for index, doc in enumerate(docs, start=1):
        md = doc.metadata or {}
        source = md.get("source", "未知来源")
        file_name = md.get("file_name")
        label = f"文件：{file_name}；" if file_name else ""
        m = re.search(r"文件编号[:：]\s*([A-Za-z0-9\-]+)", doc.page_content)
        if m:
            label += f"编号：{m.group(1)}；"
        blocks.append(f"【资料{index}】（{label}来源：{source}）\n{doc.page_content}")
    # v4.1.0-p1.2（①2 回灌规范）：统一字符预算——超限丢弃尾部整块（保序不截半块）
    from core.context_budget import budget_blocks

    return budget_blocks(blocks, _inject_budget()).text


def _dedupe_candidate_docs(docs: list[Any], limit: int = 10) -> list[Document]:
    """被阈值过滤的候选原文：去重后取前 N 条（调用方已按重排分降序）。

    去重键优先 chunk_id；老切片没有 chunk_id 时退化为 source + chunk_index + 内容哈希。
    """
    seen: set[str] = set()
    out: list[Document] = []
    for doc in docs:
        md = doc.metadata or {}
        key = str(
            md.get("chunk_id")
            or f"{md.get('source', '')}#{md.get('chunk_index', '')}#{hash(doc.page_content)}"
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(doc)
        if len(out) >= limit:
            break
    return out


def _format_candidate_docs(docs: list[Document]) -> str:
    """把「被阈值过滤的候选」格式成 judge 用的补充资料（与正式资料分区标注）。"""
    blocks: list[str] = []
    for i, doc in enumerate(docs, start=1):
        md = doc.metadata or {}
        src = md.get("file_name") or md.get("source") or "未知来源"
        blocks.append(f"【候选{i}】（来源：{src}，未进入回答）\n{doc.page_content}")
    from core.context_budget import budget_blocks

    return budget_blocks(blocks, _inject_budget()).text


# --------------------------------------------------------------------------- #
# 双路检索（改写路 + 原问题路）的合并 / 回退
# --------------------------------------------------------------------------- #
def _doc_key(doc: Document) -> str:
    md = doc.metadata or {}
    return str(
        md.get("chunk_id")
        or f"{md.get('source', '')}#{md.get('chunk_index', '')}#{hash(doc.page_content)}"
    )


def _doc_score(doc: Document) -> float:
    v = (doc.metadata or {}).get("rerank_score")
    return float(v) if isinstance(v, (int, float)) else 0.0


def _merge_rerank(
    primary: dict[str, Any] | None, extra: dict[str, Any] | None
) -> dict[str, Any] | None:
    """合并两路的重排轨迹：候选按 chunk_id 去重、保留更高分、top1 取两者最大。"""
    if not primary:
        return extra
    if not extra:
        return primary
    merged: dict[str, dict[str, Any]] = {}
    for c in list(primary.get("candidates") or []) + list(extra.get("candidates") or []):
        key = str(c.get("chunk_id") or f"{c.get('file_name')}#{c.get('rerank_score')}")
        prev = merged.get(key)
        if prev is None or (c.get("rerank_score") or 0) > (prev.get("rerank_score") or 0):
            merged[key] = dict(c)
    candidates = sorted(
        merged.values(), key=lambda c: c.get("rerank_score") or 0, reverse=True
    )[:20]
    top1s = [
        x for x in (primary.get("top1_before_filter"), extra.get("top1_before_filter"))
        if isinstance(x, (int, float))
    ]
    threshold = primary.get("threshold")
    if threshold is None:
        threshold = extra.get("threshold")
    return {
        "candidates": candidates,
        "threshold": threshold,
        "top1_before_filter": max(top1s) if top1s else None,
        "filtered_count": sum(1 for c in candidates if not c.get("passed_threshold")),
        "dual": True,
    }


def _merge_retrieval(
    primary_docs: list[Document],
    primary_trace: dict[str, Any] | None,
    extra_docs: list[Document],
    extra_trace: dict[str, Any] | None,
    limit: int = 5,
) -> tuple[list[Document], dict[str, Any]]:
    """双路检索合并：按 chunk_id 去重、保留更高重排分、按分数取前 limit 条。"""
    merged: dict[str, Document] = {}
    for doc in list(primary_docs) + list(extra_docs):
        key = _doc_key(doc)
        prev = merged.get(key)
        if prev is None or _doc_score(doc) > _doc_score(prev):
            merged[key] = doc
    docs = sorted(merged.values(), key=_doc_score, reverse=True)[:limit]
    trace: dict[str, Any] = dict(primary_trace or {})
    trace["rerank"] = _merge_rerank(
        (primary_trace or {}).get("rerank"), (extra_trace or {}).get("rerank")
    )
    if not trace.get("hybrid"):
        trace["hybrid"] = (extra_trace or {}).get("hybrid")
    cand = _dedupe_candidate_docs(
        list((primary_trace or {}).get("candidate_docs") or [])
        + list((extra_trace or {}).get("candidate_docs") or [])
    )
    if cand:
        trace["candidate_docs"] = cand
    return docs, trace


#: 极性问句（扣不扣 / 能不能报 / 发不发工资…）的口语化改写规则（p4.16）。
#:
#: 为什么需要这一路：2026-11-05 生产实测「怎么请事假？事假扣不扣钱？」，
#: 检索只召回「考勤制度」的请假表（只写了天数和审批权限，**没有工资口径**），
#: 而写「事假 无薪」的「员工手册摘要」在候选里只有 0.0055 分、被阈值挡掉。
#: 模型在缺口处补了个反向结论「事假不扣发工资」——与原文相反。
#: 实测同一知识库：「事假扣不扣钱」召回不到，「事假 工资」直接把员工手册排到 top1(0.329)。
#: 所以极性问句额外走一路「剥掉口语极性词 + 补被问及的名词」，两路结果合并。
#: 这不是同义改写，是**把被省略的宾语补回来**——口语里「扣不扣钱」的宾语就是「工资」。
_POLAR_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"扣不扣(钱|工资)?|扣钱吗|会不会扣|是否扣款|要不要扣"), "工资 规定"),
    (re.compile(r"能不能报|能报吗|可以报吗|可不可以报|报不报|报销吗|给报吗"), "报销 标准"),
    (re.compile(r"发不发(工资)?|有没有工资|有工资吗|给工资吗"), "工资 规定"),
    (re.compile(r"需不需要|要不要|用不用|必须吗"), "规定 要求"),
    (re.compile(r"算不算(违纪|旷工)?|会不会被(开除|辞退)"), "违纪 处理"),
]


#: 「整条资料无关」的专用拒答句（与 _QA_SYSTEM_PROMPT 规则 2 同一句）。
#: 它只能**整条答案**出现；只要答案别处还有实质内容，这句就是错误声明。
_REFUSAL_ONLY_RE = re.compile(
    r"^[\s*#\-—]*根据现有制度未查到相关规定[，,。.]?"
    r"(?:\s*请补充对应制度文档[，,]?\s*或?\s*联系人力资源部门确认[。.]?)?\s*$"
)
#: 句末切分：中文句号/问号/叹号/换行
_SENT_END_RE = re.compile(r"[。！？\n]")
#: 句中也可能带连接词（「因此，根据现有制度未查到相关规定，…」），一并识别
_REFUSAL_ANY_RE = re.compile(
    r"(?:因此[，,]?|所以[，,]?|故[，,]?)?\s*根据现有制度未查到相关规定[，,。.]?"
    r"(?:\s*请补充对应制度文档[，,]?\s*或?\s*联系人力资源部门确认[。.]?)?"
)


def _declutter_refusal(sentence: str) -> str:
    """删掉句中那句声明并清掉残留标点（「。，」→「。」、「，，」→「，」）。"""
    out = _REFUSAL_ANY_RE.sub("", sentence)
    out = re.sub(r"[，,]\s*([。！？])", r"\1", out)
    out = re.sub(r"^[，,、；;\s]+", "", out)
    out = re.sub(r"([。！？])\1+", r"\1", out)
    return out


class _RefusalSentenceFilter:
    """逐句过滤「未查到相关规定」这句错误声明（p4.16）。

    为什么是句级而不是只处理开头：生产实测模型会把它写在**中间**——
    「资料只规定了天数和审批权限，并未提及工资。因此，根据现有制度未查到相关规定，资料中明确指出事假无薪。」
    这种句子既否掉了已回答的内容，又与后半句自相矛盾。

    规则：该句**孤立出现**（整句就是这句话）且答案别处还有实质内容 → 丢弃；
    整条答案只有这句（真·无关问题）→ 原样保留。
    流式下按句缓冲：先扣住这句，等看到后续实质内容再决定发不发，
    所以用户看到的文本与落库文本始终一致（不会"发出去再撤回"）。
    """

    LOW_LATENCY_SENTENCES = 40   # 缓冲超过这个长度仍无句末标点，就先放出去，避免卡顿

    def __init__(self) -> None:
        self._buf = ""
        self._held = ""          # 被扣住的拒答句
        self._emitted = ""       # 已确认发出的实质内容（用于判断是否有存货）
        self._done = False

    # -- 内部：判定并按需输出 --
    def _push(self, sentence: str, final: bool) -> str:
        text = sentence
        out_parts: list[str] = []
        while True:
            m = _SENT_END_RE.search(text)
            if not m:
                break
            head, rest = text[: m.end()], text[m.end():]
            out_parts.append(self._decide_sentence(head, final=False))
            text = rest
        if text:
            out_parts.append(self._decide_sentence(text, final=final))
        return "".join(p for p in out_parts if p)

    def _decide_sentence(self, sentence: str, final: bool) -> str:
        if not sentence:
            return ""
        if _REFUSAL_ONLY_RE.match(sentence.strip()):
            if self._emitted.strip():        # 已有实质内容 → 这句是错的，丢掉
                logger.info("丢弃错误的拒答声明 | %.40s", sentence.strip())
                return ""
            self._held = (self._held + sentence) if self._held else sentence
            return ""
        if _REFUSAL_ANY_RE.search(sentence):
            # 句中含有该声明：删掉它本身，保留同句的其它内容
            cleaned = _declutter_refusal(sentence)
            if cleaned.strip():
                logger.info("清理句中的拒答声明 | 原=%.44s", sentence.strip())
                self._held = ""
                self._emitted += cleaned
                return cleaned
            if self._emitted.strip():
                return ""
            self._held = (self._held + sentence) if self._held else sentence
            return ""
        if not sentence.strip():
            return sentence
        # 实质内容出现：之前扣住的拒答句作废（除非它本来就是唯一内容）
        self._held = ""
        self._emitted += sentence
        return sentence

    def feed(self, text: str) -> str:
        if self._done:
            return text
        self._buf += text
        if not _SENT_END_RE.search(self._buf) and len(self._buf) < self.LOW_LATENCY_SENTENCES:
            return ""
        buf, self._buf = self._buf, ""
        return self._push(buf, final=False)

    def flush(self) -> str:
        if self._done:
            return ""
        self._done = True
        rest = self._buf
        self._buf = ""
        out = self._push(rest, final=True) if rest else ""
        if not self._emitted.strip() and self._held:
            out = self._held + out      # 整条就是拒答 → 原样给出
            self._held = ""
        return out


def _strip_refusal_prefix(answer: str) -> str:
    """同步链路：一次性跑同一条句级规则。"""
    f = _RefusalSentenceFilter()
    return f.feed(answer) + f.flush()


def _polar_secondary_query(question: str) -> str | None:
    """极性问句 → 补充检索语句；非极性问句返回 None。

    例：「事假扣不扣钱」→「事假 工资 规定」；「停车费能报吗」→「停车费 报销 标准」。
    """
    text = (question or "").strip()
    if not text:
        return None
    for pattern, noun in _POLAR_RULES:
        if pattern.search(text):
            core = pattern.sub(" ", text)
            core = re.sub(r"[？?！!。，,、；;：:]+", " ", core).strip()
            core = re.sub(r"\s+", " ", core)
            if not core:
                return None
            return f"{core} {noun}".strip()
    return None


# p4.2d：问句形态关键词兜底。线上实测（2026-11-17）：同一份「05_考勤管理制度」，
# 名词形态问「年假规定」「年假」top1 高达 0.39~0.66，而疑问句式「年假有几天？」
# 只有 0.0728 —— bge-reranker 对"名词+疑问词"的问句系统性拉低分数，0.1 阈值
# 把全部候选拦掉后固定拒答。这类问题出现过多次，根治方式是**提高 query 质量
# 而不是放宽质量门槛**（后者已被用户否决）：确定性剥掉疑问/请求词得到名词短语，
# 用**原阈值**再检索一次。纯规则零 LLM 成本，只在零召回的失败路径上多花一次检索。
# ⚠️ 两组正则都只从**句尾**往回剥（尾部锚定 $）——绝不全局替换：
# 句中的疑问词是有语义的（「怎么申请报销」剥掉"怎么"就变味了）。
_QUESTION_TAIL_RE = re.compile(
    r"(是什么|有哪些|有多少|有几天|几天|几号|多少|哪些|怎么样|如何|怎么|什么|吗|么|呢|嘛)+"
    r"[?？!！。，,、；;：:\s]*$"
)
_QUESTION_TAIL_VERB_RE = re.compile(r"(需要|可以|能|会|想|要|有|是|问|咨询|了解|查)+$")
_QUESTION_LEAD_RE = re.compile(r"^(请问|帮我|麻烦|我想知道|我想了解|告诉我|说明|介绍一下|介绍下)")


def _keyword_fallback_query(question: str) -> str | None:
    """问句形态零召回兜底：剥掉疑问/请求词取名词核心；不可用返回 None。

    例：「年假有几天？」→「年假」；「公司管理制度是什么？」→「公司管理制度」。
    剥完为空、与原问相同、或长度 < 2 时不兜底（避免把噪声查询喂进检索）。
    """
    text = (question or "").strip()
    if not text:
        return None
    text = _QUESTION_LEAD_RE.sub("", text).strip()
    prev = None
    while prev != text and text:
        prev = text
        text = _QUESTION_TAIL_RE.sub("", text).strip()
        text = _QUESTION_TAIL_VERB_RE.sub("", text).strip()
    text = re.sub(r"\s+", " ", text)
    if not text or len(text) < 2 or text == (question or "").strip():
        return None
    return text


def _low_recall_retry_query(question: str, llm) -> str | None:
    """零召回且尾部归一拒绝改写时，向模型要一条不同的检索问句。

    空串、与原问相同、或调用失败都返回 None：调用方不检索，请求仍按零召回结束。
    """
    prompt = (
        "把下面的问题改写成一条更适合检索制度文档的问句。"
        "只输出问句本身，不要解释。\n"
        f"{(question or '').strip()}"
    )
    try:
        message = llm.invoke(prompt)
        text = str(getattr(message, "content", "") or "").strip()
    except Exception:
        logger.warning("低召回重试问句生成失败，忽略", exc_info=True)
        return None
    line = text.splitlines()[0].strip() if text else ""
    if not line or line == (question or "").strip():
        return None
    return line


def _reconcile_dual(
    primary_docs: list[Document],
    primary_trace: dict[str, Any] | None,
    fallback_docs: list[Document],
    fallback_trace: dict[str, Any] | None,
    question: str,
    primary_queries: list[str],
    primary_standalone: str,
) -> tuple[list[Document], dict[str, Any] | None, str, list[str], bool, bool]:
    """双路检索的裁决：合并 / 回退原问题 / 保持原样。

    返回 (docs, trace, standalone, sub_queries, dual_used, fallback_used)。
    """
    if not primary_docs and not fallback_docs:
        return primary_docs, primary_trace, primary_standalone, primary_queries, False, False
    if not primary_docs:
        logger.info("改写查询零召回，回退原问题检索 | q=%.32s", question)
        return fallback_docs, fallback_trace, question, [question], False, True
    if not fallback_docs:
        return primary_docs, primary_trace, primary_standalone, primary_queries, False, False
    docs, trace = _merge_retrieval(primary_docs, primary_trace, fallback_docs, fallback_trace)
    logger.info(
        "双路检索合并 | 改写=%d 原文=%d 合并=%d",
        len(primary_docs), len(fallback_docs), len(docs),
    )
    return docs, trace, primary_standalone, primary_queries, True, False


def _has_chat_history(inputs: dict[str, Any]) -> bool:
    """
    RunnableBranch 的分支条件：有没有历史消息。

    单独写成函数而不是 lambda，是为了让「输入是 dict」这件事有类型注解：
    LCEL 内部的 Input 类型对 pyright 是不透明的，lambda 的形参会被推断成未知类型，
    后面的 inputs.get(...) 就成了「访问未知属性」。
    """
    return bool(inputs.get("chat_history"))


def _has_no_docs(inputs: dict[str, Any]) -> bool:
    """
    RunnableBranch 的分支条件：检索结果是不是空的（零召回）。

    同 _has_chat_history：写成带注解的函数而不是 lambda，
    否则 lambda 形参会被推断成 object，inputs["docs"] 就成了「对 object 取下标」。
    """
    return not inputs.get("docs")


def _empty_context_result(inputs: dict[str, Any]) -> dict[str, Any]:
    """
    零召回分支的返回值：固定拒答，并把 docs / standalone_question 原样透传。

    透传是为了让上层拿到的结果结构与正常回答一致（接口层与流式都要读这两个字段），
    用 .get + 默认值是因为这两个键由上游 assign 写入，理论上必有、仍按缺失兜底。
    """
    return {
        # 零召回也要分情况说话：链路的 inputs 里 question 的键名是 "input"，
        # 取不到就退回通用话术（这种链路本身已经异常，话术不是重点）。
        "answer": _no_context_answer(str(inputs.get("input") or "")),
        "docs": inputs.get("docs", []),
        "standalone_question": inputs.get("standalone_question", ""),
    }


def _log_rejection(
    standalone_question: str | None,
    trace: dict[str, Any] | None,
) -> None:
    """
    拒答分支的结构化 INFO 日志（P2-23）。

    立项动机：p2.22 验收时 Q2 被阈值短路拒答，但被全过滤时
    `重排完成` 的分数区间退化成 [0, 0]，原始 top1 不可见 ——
    「差多少分」这个最关键的问题答不了。top1 从重排轨迹取
    （retriever 在阈值过滤前抢救出来的那份），取不到时如实写「不可得」，
    不编造 0.0（0.0 会被误读成「模型给了 0 分」）。
    """
    top1 = trace.get("top1_before_filter") if trace else None
    threshold = trace.get("threshold") if trace else None
    logger.info(
        "拒答 | 原因=检索为空 | 改写后查询=%s | top1分数=%s | 阈值=%s",
        (standalone_question or "").strip() or "（无）",
        f"{top1:.4f}" if isinstance(top1, (int, float)) else "不可得",
        f"{threshold:.4f}" if isinstance(threshold, (int, float)) else "未启用",
    )


def _retrieval_debug_event(
    intent_result: IntentResult,
    prepared: dict[str, Any],
    trace: dict[str, Any] | None,
    hybrid: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    组装 NDJSON `retrieval` 调试事件（P2-23，/ask/stream debug=true 时下发）。

    候选清单的来源优先级：
        · 有重排轨迹 —— 直接用（含被阈值过滤掉的候选，passed_threshold=false，
          这是「拒答差多少分」的核心数据）；
        · 没有轨迹（重排关闭）—— 用返回 docs 的溯源信息凑，
          全部标 passed_threshold=true（没有阈值就谈不上没过）。

    :param hybrid: 混合召回轨迹（P3-4）。开关关闭时为 None，
                   此时 `bm25_hits` / `rrf_top` 一律下发 None 而不是 0 / ""：
                   「没开混合检索」和「开了但 BM25 一条都没命中」是两回事，
                   用同一份 0 表示会让排查的人往错误的方向上查。
    """
    if trace:
        # p4.2d：混合轨迹里的逐条来源（chunk_id → vector/bm25/both）映射到候选上
        sources = (hybrid or {}).get("sources") if isinstance(hybrid, dict) else None
        candidates = []
        for c in trace.get("candidates") or []:
            item = dict(c)
            if sources:
                item["recall_source"] = sources.get(item.get("chunk_id"))
            candidates.append(item)
        threshold = trace.get("threshold")
        top1 = trace.get("top1_before_filter")
        filtered_count = trace.get("filtered_count", 0)
    else:
        candidates = [
            {
                "chunk_id": s.get("chunk_id"),
                "file_name": s.get("file_name"),
                "rerank_score": s.get("rerank_score"),
                "vector_similarity": s.get("vector_similarity"),
                "passed_threshold": True,
            }
            for s in RAGChain._extract_sources(list(prepared.get("docs") or []))
        ]
        threshold = None
        top1 = None
        filtered_count = 0
    return {
        "type": "retrieval",
        "rewritten_query": prepared.get("standalone_question"),
        # HyDE 假设答案（向量召回实际用的 embedding 文本）；未启用时为 null（不是空串）
        "vector_query": prepared.get("vector_query"),
        "intent": intent_result.intent.value,
        "route": intent_result.route,
        "candidates": candidates,
        "threshold": threshold,
        "top1_before_filter": top1,
        "filtered_count": filtered_count,
        "docs_returned": len(prepared.get("docs") or []),
        # —— P3-4 混合召回：关时为 None（不是 0）——
        "bm25_hits": hybrid.get("bm25_hits") if hybrid else None,
        "bm25_only": hybrid.get("bm25_only") if hybrid else None,
        "rrf_top": hybrid.get("rrf_top") if hybrid else None,
    }


def _cache_qa_trace(
    question: str, intent: str, route: str, elapsed_ms: float, sources_count: int
) -> dict[str, Any]:
    """
    缓存命中轮的回溯轨迹（P4-5）。

    复用缓存不跑检索，所以没有候选 / 阈值 / top1 —— 这些一律写 None 而不是 0：
    「没跑检索」和「跑了但一条没捞到」是两种完全不同的排查方向，
    与 `_retrieval_debug_event` 里 bm25_hits 的口径同款。
    """
    return {
        "question": question,
        "decision": "cache_hit",
        "intent": intent,
        "route": route,
        "intent_source": "cache",
        "rewritten_query": None,
        "vector_query": None,
        "candidates": [],
        "threshold": None,
        "top1_before_filter": None,
        "filtered_count": 0,
        "docs_returned": sources_count,
        "bm25_hits": None,
        "bm25_only": None,
        "rrf_top": None,
        "hyde_used": False,
        "elapsed_ms": elapsed_ms,
        "sources_count": sources_count,
        "rejected": False,
    }


def _build_qa_trace(
    question: str,
    intent_result: IntentResult,
    prepared: dict[str, Any] | None,
    decision: str,
    elapsed_ms: float,
    sources_count: int,
) -> dict[str, Any]:
    """
    组装本轮的流程回溯轨迹（P4-5），随 turn_meta 落进 `chat_message`。

    `decision` 是这一轮最终走到的**终端状态**（四选一，见 PLAN-v4.0.0 P4-5）：
        cache_hit / chitchat / zero_recall / rag_qa

    检索细节**复用 `_retrieval_debug_event`**（同一份口径，只剥掉流式用的 type 键）——
    「流式面板看到的」和「落库里存的」必须是同一份数据，否则两套口径迟早漂移。
    """
    if prepared is None:
        # 闲聊：压根没检索。同上，一律 None 而不是 0。
        retrieval: dict[str, Any] = {
            "rewritten_query": None,
            "vector_query": None,
            "candidates": [],
            "threshold": None,
            "top1_before_filter": None,
            "filtered_count": 0,
            "docs_returned": 0,
            "bm25_hits": None,
            "bm25_only": None,
            "rrf_top": None,
        }
    else:
        rtrace = prepared.get("retrieval_trace") or {}
        event = _retrieval_debug_event(
            intent_result, prepared, rtrace.get("rerank"), rtrace.get("hybrid")
        )
        event.pop("type", None)
        retrieval = event

    trace: dict[str, Any] = {
        "question": question,
        "decision": decision,
        "intent": intent_result.intent.value,
        "route": intent_result.route,
        "intent_source": intent_result.source,
        "hyde_used": bool(prepared and prepared.get("vector_query")),
        "elapsed_ms": elapsed_ms,
        "sources_count": sources_count,
        "rejected": decision == "zero_recall",
    }
    trace.update(retrieval)
    if prepared is not None:
        trace["retry_query"] = prepared.get("retry_query")
        trace["retry_top1_before"] = prepared.get("retry_top1_before")
    return trace


_QA_DOC_ID_CACHE: dict[str, int | None] = {}


def _resolve_doc_id_by_name(name: str) -> int | None:
    """按 QA 条目的 source_doc 名称映射 document 表（LIKE file_name），进程内缓存。

    映射不到返回 None（前端据此不显示「查看原文档」），绝不挡回答。
    """
    key = (name or "").strip()
    if not key:
        return None
    if key in _QA_DOC_ID_CACHE:
        return _QA_DOC_ID_CACHE[key]
    doc_id: int | None = None
    try:
        from core import document_repo

        rec = document_repo.find_by_name_like(key)
        doc_id = rec.doc_id if rec else None
    except Exception:
        logger.warning("QA 直击按名解析 doc_id 失败（不影响回答）| name=%s", key, exc_info=True)
    _QA_DOC_ID_CACHE[key] = doc_id
    return doc_id


def _qa_hit_sources(hit: dict[str, Any]) -> list[dict[str, Any]]:
    """
    QA 直击轮的溯源列表：标准答案来自 QA 集（策划资产），不是检索切片，
    因此没有 chunk_id / rerank_score —— 用 qa_id + 命中方式 + 分数代替，
    溯源页据此显示「这条答案来自 QA 集，不是模型生成的」。

    doc_id：QA 条目只记录 source_doc 名称（如「考勤管理制度」），按名映射
    document 表后带出，前端据此提供「查看原文档」。
    """
    entry = hit["entry"]
    return [
        {
            # ⚠️ index/chunk_id 是接口层 SourceItem 的契约字段（api/routes/qa.py）：
            # index 必填；chunk_id=None → 直击答案没有切片可反查。
            "index": 1,
            "chunk_id": None,
            "doc_id": _resolve_doc_id_by_name(entry.source_doc or ""),
            "source": entry.source_doc or "QA 问答集",
            "file_name": entry.source_doc or None,
            "snippet": entry.answer[:200],
            "qa_id": entry.id,
            "section": entry.source_section or None,
            "match_via": hit["via"],
            "match_score": hit["score"],
        }
    ]


def _record_qa_trace(
    session_id: str,
    owner_id: int | None,
    trace: dict[str, Any],
    usage: dict[str, int] | None = None,
) -> None:
    """
    轨迹镜像进 `qa_trace` 分析表（P4-5b），**fail-open**。

    为什么吞异常而 quota / 会话不吞：这份表是运营分析用的镜子，
    镜子碎了该有的症状是「溯源页缺数据」，绝不是「用户问不了」。
    与 qa_cache.store_answer 的姿态一致（缓存写失败只记日志）；
    与 audit_repo.record 的分工是「仓库层抛、调用方定姿态」——
    测试要断言镜像内容时，让 record 原样炸出来比吞掉更好查。
    """
    try:
        # v4.1.0-p2.3（usage 归因）：当轮 token 用量镜像进轨迹——qa_trace.id 自成
        # query_id，一行即得「谁/哪个会话/什么流程/多少 token」的全量归因。
        if usage:
            trace.setdefault("usage_input_tokens", int(usage.get("input_tokens") or 0))
            trace.setdefault("usage_output_tokens", int(usage.get("output_tokens") or 0))
            trace.setdefault("usage_cache_read_tokens", int(usage.get("cache_read_tokens") or 0))
        qa_trace_repo.record(session_id=session_id, owner_id=owner_id, trace=trace)
    except Exception:
        logger.warning("qa_trace 镜像落库失败（不影响本轮回答）", exc_info=True)


def _strip_leading_blank(text: str) -> str:
    """
    裁掉答案**开头**的空白，中间与结尾一律不动。

    为什么要这一步：模型偶尔以 `\\n\\n` 开头（2026-09 真实使用中出现过一次）。
    前端气泡是 `white-space: pre-wrap` 的纯文本容器，前导换行会渲染成空首行 ——
    看起来像「气泡顶部凭空多了一块空白」，首帧恰为 `\\n\\n` 时甚至只剩一个空气泡。
    答案开头的空白没有任何语义（本项目气泡不渲染 Markdown），所以在这里裁掉。

    只在「答案成为结果的那一处」调用，让**流式增量 / 缓存回放 / 同步返回 / 落库正文**
    四个出口口径一致 —— 否则会出现「当下看着对、刷新后冒空行」这类只在历史里复现的错。
    """
    return text.lstrip()


class RAGChain:
    """
    生产级 RAG 链：意图路由 + 多轮记忆 + LCEL 检索问答。

    对外只有两个方法：
        query(question, session_id)   —— 同步问答，返回完整结构化结果
        stream(question, session_id)  —— 流式问答，逐段产出文本增量
    """

    def __init__(
        self,
        retriever: RAGRetriever | None = None,
        llm_client: LLMClient | None = None,
        memory: MemoryManager | None = None,
    ) -> None:
        """
        三个依赖全部缺省用全局单例：
        检索器（向量库连接）/ LLM 客户端（HTTP 连接池）/ 记忆管理器都是
        「进程级共享资源」，每个请求新建会反复建连，必须用单例。
        """
        # v4.1.0-p1.1（①1b）：检索器经 registry 取用——链路无绕过直调（评测可 override 注入 Fake）
        self.retriever: RAGRetriever = retriever or get_registry().get("retriever")()
        self.llm_client: LLMClient = llm_client or get_llm_client()
        self.memory: MemoryManager = memory or get_memory_manager()

        # LCEL 链延迟到首次问答时构建：
        # 构建会触发底层 LLM 连接初始化，服务启动阶段不该背这个成本
        # LCEL 链的 Input 统一是 {"input": ..., "chat_history": ...}，
        # 两条链的区别只在 Output：主链返回结构化 dict，闲聊链返回纯文本
        self._rag_chain: Runnable[dict[str, Any], dict[str, Any]] | None = None
        self._chitchat_chain: Runnable[dict[str, Any], str] | None = None
        # 「重写→消毒→检索→格式化」前置管道：构建主链时顺带产出，
        # 流式路径复用它（先同步跑 prepare 拿 docs，再单独流式生成）
        self._prepare_chain: Runnable[dict[str, Any], dict[str, Any]] | None = None
        self._build_lock = threading.Lock()

        logger.info(
            "RAGChain 初始化完成 | llm=%s/%s 检索重排=%s",
            self.llm_client.provider,
            self.llm_client.model_name,
            "开" if self.retriever.reranker else "关",
        )

    # ------------------------------------------------------------------ #
    # LCEL 链构建
    # ------------------------------------------------------------------ #
    def _build_prepare_chain(self) -> Runnable[dict[str, Any], dict[str, Any]]:
        """
        构建「问题重写 → 检索 → 格式化」前置管道。

        同步链与流式链共用这一段：两条路径对「重写 + 检索」的要求完全一致，
        分开写两份迟早改一处漏一处 —— 本次重写消毒就是两处都要挂，
        曾经就出现过「主链有消毒、流式链漏了」的版本冲突事故。

        输入：{"input": 问题, "chat_history": [...]}
        输出：原输入 + standalone_question / docs / context 三个新键
        """
        llm = self.llm_client.get_llm()
        retriever = self.retriever.as_retriever()

        # 问题重写子链：prompt → LLM → 纯文本 → 消毒（模型违反指令作答时回退原问题）
        contextualize_chain = _contextualize_q_prompt | llm | StrOutputParser()

        def rewrite_with_guard(inputs: dict[str, Any]) -> str:
            """重写 + 消毒：闭包捕获原问题，交给 _sanitize_rewrite 判定。"""
            return _sanitize_rewrite(contextualize_chain.invoke(inputs), inputs["input"])

        # 分支：有历史才重写；没历史直接用原问题（省一次 LLM 往返）
        rewrite_or_passthrough = RunnableBranch(
            (_has_chat_history, RunnableLambda(rewrite_with_guard)),
            itemgetter("input"),
        )

        prepare_chain: Runnable[dict[str, Any], dict[str, Any]] = (
            RunnablePassthrough.assign(standalone_question=rewrite_or_passthrough)
            | RunnablePassthrough.assign(docs=itemgetter("standalone_question") | retriever)
            | RunnablePassthrough.assign(context=lambda inputs: format_docs(inputs["docs"]))
        )
        return prepare_chain

    def _build_rag_chain(self) -> Runnable[dict[str, Any], dict[str, Any]]:
        """
        构建检索问答主链（LCEL 管道）。

        输入字典：{"input": 用户问题, "chat_history": [Message, ...]}
        输出字典：{"answer": str, "docs": [Document], "standalone_question": str}

        管道拆解（每个 | 是一级）：
            第一级（prepare，见 _build_prepare_chain）
                有历史 → 重写 prompt → LLM → 消毒 → 独立问题
                无历史 → 原问题透传（省一次 LLM 往返）
            第二级 检索：用独立问题去检索，保留原始 Document 列表做溯源
            第三级 格式化：docs → prompt 用的 context 文本
            第四级 零召回短路 或 RunnableParallel 生成
                answer：context + 历史 + 问题 → 问答 prompt → LLM → 字符串
                docs / standalone_question：原样透传，随答案一起返回
        """
        llm: BaseChatModel = self.llm_client.get_llm()
        prepare_chain = self._build_prepare_chain()
        # 存一份引用给流式路径用：流式需要先跑完 prepare 拿 docs（meta 帧要带溯源），
        # 再单独对生成段做流式，不能直接复用整条主链
        self._prepare_chain = prepare_chain

        rag_chain = prepare_chain | RunnableBranch(
            # 零召回短路：检索结果为空时跳过 LLM，直接返回固定拒答。
            # 这样既省一次（可能编造的）生成调用，也保证所有意图下拒答口径一致。
            (_has_no_docs, _empty_context_result),
            RunnableParallel(
                answer=_qa_prompt | llm | StrOutputParser(),
                docs=itemgetter("docs"),
                standalone_question=itemgetter("standalone_question"),
            ),
        )
        logger.info("RAG 主链构建完成（LCEL：重写→消毒→检索→格式化→生成）")
        return rag_chain

    def _build_chitchat_chain(self) -> Runnable[dict[str, Any], str]:
        """构建闲聊链：不检索，历史 + 问题直接给 LLM。"""
        chain = _chitchat_prompt | self.llm_client.get_llm() | StrOutputParser()
        logger.info("闲聊链构建完成")
        return chain

    def _get_chains(self) -> tuple[Runnable[dict[str, Any], dict[str, Any]], Runnable[dict[str, Any], str]]:
        """
        双检锁延迟构建两条链。

        两条链是一次性成对构建的，所以用局部变量接住结果再一次性赋给实例属性，
        返回值也就天然是「非空」的，不必再靠 type: ignore 掩盖 Optional。
        """
        rag_chain = self._rag_chain
        chitchat_chain = self._chitchat_chain
        if rag_chain is None or chitchat_chain is None:
            with self._build_lock:
                rag_chain = self._rag_chain
                chitchat_chain = self._chitchat_chain
                if rag_chain is None or chitchat_chain is None:
                    rag_chain = self._build_rag_chain()
                    chitchat_chain = self._build_chitchat_chain()
                    self._rag_chain = rag_chain
                    self._chitchat_chain = chitchat_chain
        return rag_chain, chitchat_chain

    def _rewrite_question(
        self, question: str, chat_history: list[Any]
    ) -> tuple[list[str], dict[str, int]]:
        """
        问题重写 + 复合分解 + 指代重试，返回 (子查询列表 1~3 个, 重写用量)。

        P4-7c：必须走模块级单一入口（本方法在 P4-7b 曾内联自己的调用，
        指代重试在生产链路完全没生效——修逻辑不修入口 = 没修）。
        P4-9：入口升级为 rewrite_to_sub_queries（复合问题按行拆子查询）。
        """
        llm = self.llm_client.get_llm()
        sub_queries = rewrite_to_sub_queries(question, chat_history, llm=llm)
        usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0}
        return sub_queries, usage

    def _prepare_parallel(
        self, question: str, chat_history: list[Any]
    ) -> tuple[IntentResult, dict[str, Any] | None]:
        """
        并行管线前段：意图识别 ∥ 投机检索（原问题）∥ 问题重写（多轮或开关开启时）。

        三个环节互不依赖，串行执行是纯浪费（实测串行多花 ~2s）：
            · 意图识别（ollama 小模型 ~2s）决定路由；
            · 投机检索：先用原问题检索。首轮必中（无重写）；改写后若与原问题一致也可复用；
            · 问题重写（有历史，或 QUERY_REWRITE / QUERY_HYDE 开关开启时）与意图/检索并行。
               开关经 ConfigService 读取（DB > .env > 代码默认），管理端可热更新。

        检索前 Query 增强（§6.4 D，v3.1.0-p3.7d）：
            开关关闭时行为与原版完全一致（无历史 → 不重写、不 HyDE）；
            开关打开时，单轮问题也过一次改写 prompt，可选再做 HyDE
            （用假设答案的 embedding 去做向量召回，BM25 仍用真实问句）。
        chitchat 路由时 prepared=None（投机检索白跑一次本地检索，成本可忽略）。

        :return: (意图结果, prepared) —— prepared 含 standalone_question/docs/context/
                 rewrite_usage，以及 HyDE 用的 vector_query（None = 未启用）
                 与 P4-5 的 retrieval_trace（本次检索轨迹，随轮落库）
        """
        classifier = get_intent_classifier()
        retriever = self.retriever  # 直接用 RAGRetriever：retrieve 支持 vector_query（HyDE 透传）

        # 检索前 Query 增强：多轮（有历史）或任一开关开启时都跑改写
        # 开关改走 ConfigService（v4.0.0 P4-1）：取值优先级 DB > .env > 代码默认，
        # 管理端改了即时生效，不再需要 recreate 容器。settings.XXX 仅作默认档。
        rewrite_on = config_service.get_flag("query_rewrite", settings.QUERY_REWRITE)
        hyde_on = config_service.get_flag("query_hyde", settings.QUERY_HYDE)
        enhance_on = rewrite_on or hyde_on
        # P4-9：复合问题在**首轮**就会出现（无历史），不能依赖「有历史才改写」。
        # 零成本预检 → 触发改写/分解（真正的分解由改写模型按行输出，不是按符号切）。
        looks_compound = _looks_compound(question)
        # 精确标识查询（文件编号 / 长数字 / 引号内名称）跳过改写：
        # 改写模型很容易把它扩写成一段话，反而毁掉 BM25 的字面命中。
        # 含指代的问句（「那 GQ-... 呢」）仍走改写。
        skip_rewrite = _looks_identifier(question) and not looks_anaphoric(question)
        should_rewrite = (
            (not skip_rewrite)
            and (bool(chat_history) or enhance_on or looks_compound)
        )
        if skip_rewrite:
            logger.info("识别为精确标识查询，跳过改写 | q=%.32s", question)

        # P4-5：本次调用的检索轨迹（按请求一份），随轮落库做流程回溯。
        # spec_trace 专属于「原问题」的投机检索；改写变化时另开 trace，
        # 原问题那条路仍保留 —— 它就是双路检索的第二条路。
        spec_trace: dict[str, Any] = {}
        intent_future = _PIPELINE_EXECUTOR.submit(classifier.classify, question)
        # 投机检索用原问题（与改写并行；改写无变化时复用其结果，与原行为一致）
        # retrieval-param-by-intent：按问句形态分化检索参数（design D2）。
        # 形态只由问句文本决定（服务端策略）；default 形态不传覆盖参，行为零变化。
        profile = _classify_profile(question)
        retrieve_kwargs: dict[str, Any] = dict(PROFILE_PARAMS.get(profile) or {})
        retrieve_future = _PIPELINE_EXECUTOR.submit(
            retriever.retrieve, question, trace_out=spec_trace, **retrieve_kwargs
        )
        rewrite_future = (
            _PIPELINE_EXECUTOR.submit(self._rewrite_question, question, chat_history)
            if should_rewrite
            else None
        )

        intent_result: IntentResult = intent_future.result()
        if intent_result.route == "chitchat":
            # 投机任务不取消（已在跑），结果丢弃即可；线程池复用，不会泄漏
            return intent_result, None

        rewrite_usage = _usage_zero()
        vector_query: str | None = None
        used_dual = False
        used_fallback = False
        if rewrite_future is not None:
            sub_queries, rewrite_usage = rewrite_future.result()
            standalone = " / ".join(sub_queries)   # 展示口径：多个子查询一并可见
            if hyde_on and len(sub_queries) == 1:
                # HyDE 只服务单子查询（复合问题的每路各自真实检索，不掺假设答案）
                vector_query = generate_hypo_answer(sub_queries[0])
            if sub_queries == [question] and not hyde_on:
                # 改写无变化 → 复用投机结果（省 ~1s 检索+重排）
                docs = retrieve_future.result()
                trace = spec_trace
            elif len(sub_queries) == 1:
                # 单子查询：重新检索；再与原问题路做双路合并/回退
                trace = {}
                docs = retriever.retrieve(
                    sub_queries[0], vector_query=vector_query, trace_out=trace,
                    **retrieve_kwargs
                )
                docs, trace, standalone, sub_queries, used_dual, used_fallback = _reconcile_dual(
                    docs, trace, retrieve_future.result(), spec_trace,
                    question, sub_queries, standalone,
                )
            else:
                # P4-9 复合问题：每个子查询各检索一路，候选池去重合并
                trace = {}
                docs = self._multi_retrieve(sub_queries, trace, **retrieve_kwargs)
                docs, trace, standalone, sub_queries, used_dual, used_fallback = _reconcile_dual(
                    docs, trace, retrieve_future.result(), spec_trace,
                    question, sub_queries, standalone,
                )
        else:
            sub_queries = [question]
            standalone = question
            docs = retrieve_future.result()
            trace = spec_trace

        # 极性问句补充路（p4.16）：口语化的「扣不扣 / 能不能报」把宾语省掉了，
        # 检索引擎拿它去匹配「工资 / 报销」这类正文会掉分（实测 top1 只 0.17，
        # 写着「事假无薪」的那片甚至被阈值挡在门外）。补一路「剥极性词 + 补宾语」
        # 的检索并与主路合并 —— 只加召回，不改阈值，避免把噪声放进上下文。
        polar_used = False
        polar_query = _polar_secondary_query(question)
        if polar_query:
            polar_trace: dict[str, Any] = {}
            try:
                polar_docs = retriever.retrieve(polar_query, trace_out=polar_trace)
            except Exception as e:  # noqa: BLE001 - 补充路失败不能影响主链路
                logger.warning("极性问句补充检索失败，忽略 | q=%.32s | %s", polar_query, e)
                polar_docs = []
            if polar_docs:
                docs, trace = _merge_retrieval(docs, trace, polar_docs, polar_trace)
                polar_used = True
                logger.info(
                    "极性问句补充检索 | 原问=%.24s → 补问=%.32s | 合并后=%d 条",
                    question, polar_query, len(docs),
                )

        # 零召回兜底：改写路与原问题路都没召回时，用「严格改写」再试一次。
        # 只对含指代的追问做（独立问句严格改写会原样返回，没必要多花一次 LLM）。
        if not docs and rewrite_future is not None and looks_anaphoric(question):
            retry_queries = _rewrite_strict(question, chat_history, llm=self.llm_client.get_llm())
            if retry_queries and retry_queries != [question]:
                logger.info(
                    "双路检索均零召回，严格改写重试 | q=%.32s -> %.48s",
                    question, " / ".join(retry_queries),
                )
                trace = {}
                if len(retry_queries) == 1:
                    docs = retriever.retrieve(retry_queries[0], trace_out=trace)
                else:
                    docs = self._multi_retrieve(retry_queries, trace)
                if docs:
                    sub_queries = retry_queries
                    standalone = " / ".join(retry_queries)
                    used_fallback = True

        # 被阈值过滤的候选原文：给 Groundedness judge 补充依据。
        # pop 出来而不是留在 trace 里 —— 它含 Document 对象，不该随轨迹落库。
        # p4.2d：问句形态关键词兜底（在零召回之后）。「年假有几天？」这类
        # "名词+疑问词"问句会被重排系统性拉低分数（同库名词形态 top1 0.39~0.66，
        # 疑问句只 0.073，线上复测），0.1 阈值拦掉全部候选后固定拒答。
        # 兜底：确定性剥掉疑问词得到名词短语，用**原阈值**再检索一次——
        # 提高的是 query 质量，不放宽质量门槛（区别于已否决的"降阈值抢救"）；
        # 纯规则零 LLM 成本，只在失败路径多花一次检索。仍为空才拒答。
        if not docs:
            kw_query = _keyword_fallback_query(question)
            if kw_query:
                kw_trace: dict[str, Any] = {}
                try:
                    docs = retriever.retrieve(kw_query, trace_out=kw_trace)
                except Exception as e:  # noqa: BLE001 - 兜底失败不影响主链路拒答
                    logger.warning("问句形态关键词兜底检索失败，忽略 | q=%.32s | %s", kw_query, e)
                    docs = []
                if docs:
                    trace = kw_trace
                    trace["keyword_fallback"] = {"from": question, "to": kw_query}
                    sub_queries = [kw_query]
                    standalone = kw_query
                    used_fallback = True
                    logger.info(
                        "问句形态关键词兜底命中 | %.24s -> %.32s | %d 条",
                        question, kw_query, len(docs),
                    )

        # 尾部归一拒绝改写、但仍有重排分：原阈值再检索一次。
        retry_query: str | None = None
        retry_top1_before: float | None = None
        if not docs:
            rerank = trace.get("rerank") if isinstance(trace, dict) else None
            top1 = rerank.get("top1_before_filter") if isinstance(rerank, dict) else None
            # 「有最高分」= 大于 0 的数字。复合检索一路都没有重排分时
            # best_top1 停在初始 0.0，is not None 会把 0.0 误当成有分（review ②）。
            try:
                has_top1 = top1 is not None and float(top1) > 0
            except (TypeError, ValueError):
                has_top1 = False
            if (
                has_top1
                and _keyword_fallback_query(question) is None
                and not _PERSONAL_DATA_RE.search(question or "")
                and not _ACTION_REQUEST_RE.search(question or "")
            ):
                produced = _low_recall_retry_query(question, self.llm_client.get_llm())
                if produced:
                    retry_query = produced
                    retry_top1_before = top1
                    retry_threshold = rerank.get("threshold") if isinstance(rerank, dict) else None
                    retry_trace: dict[str, Any] = {}
                    retry_ok = False
                    try:
                        retried = retriever.retrieve(produced, trace_out=retry_trace)
                        retry_ok = True
                    except Exception as e:  # noqa: BLE001 - 重试失败不能挡拒答
                        logger.warning("低召回重试检索失败，忽略 | q=%.32s | %s", produced, e)
                        retried = []
                    retry_rerank = retry_trace.get("rerank") if isinstance(retry_trace, dict) else None
                    retry_top = (
                        retry_rerank.get("top1_before_filter")
                        if isinstance(retry_rerank, dict) else None
                    )
                    # 阈值口径与 retriever 对齐（review ①④）：热开关把 0 折叠成 None，
                    # 留在轨迹里的 0 在重排器那边仍是过滤下限（score >= 0 全过）——
                    # None 和 0 都意味着「这路结果没经过阈值判定」，必须整体丢弃；
                    # retry_top 缺失/不是数字时同样丢弃（无法证明合格 = 不合格）。
                    # 类型清洗放在独立 try：最高分不是数字时降级为丢弃，
                    # 异常不得逃出 _prepare_parallel，这一轮仍要落到固定拒答。
                    try:
                        threshold_bar = (
                            float(retry_threshold) if retry_threshold not in (None, 0) else None
                        )
                        retry_top_val = float(retry_top) if retry_top is not None else None
                    except (TypeError, ValueError):
                        threshold_bar = None
                        retry_top_val = None
                    if threshold_bar is None or retry_top_val is None or retry_top_val < threshold_bar:
                        retried = []
                    if retried:
                        docs = retried
                        trace = retry_trace or trace
                        sub_queries = [produced]
                        standalone = produced
                    elif retry_ok and retry_trace:
                        # 重试走完但没找回：换上重试轨迹（top1_before_filter 是重试那一路的）。
                        # 检索中途抛异常时 retry_trace 是半成品（hybrid 已写、rerank 未写），
                        # 不能拿它换掉主轨迹——主轨迹的 top1_before_filter/threshold 会一起消失（review ③）。
                        trace = retry_trace

        judge_docs = _dedupe_candidate_docs(
            trace.pop("candidate_docs", []) if isinstance(trace, dict) else []
        )
        return intent_result, {
            "standalone_question": standalone,
            "sub_queries": sub_queries,    # P4-9：本轮实际检索的子查询（1~3 个）
            "docs": docs,
            "context": format_docs(docs),
            "rewrite_usage": rewrite_usage,
            "vector_query": vector_query,  # HyDE 假设答案；None = 未启用
            "retrieval_trace": trace,      # P4-5：本次检索轨迹（rerank / hybrid 两段）
            "judge_docs": judge_docs,      # 被拒候选原文（仅 judge 用，不落库/不下发）
            "polar_used": polar_used,      # p4.16：极性问句补了一路「剥极性词 + 补宾语」
            "dual_used": used_dual,        # 改写路 + 原问题路都召回并合并
            "fallback_used": used_fallback,  # 改写/双路零召回后回退（原问题或严格改写）
            "retry_query": retry_query,
            "retry_top1_before": retry_top1_before,
        }

    def _multi_retrieve(
        self, sub_queries: list[str], trace: dict[str, Any],
        top_k: int | None = None, score_threshold: float | None = None,
    ) -> list[Document]:
        """
        复合问题的多路检索（P4-9）：每个子查询各走一遍完整检索
        （混合召回 + 重排 + 阈值），候选池按 chunk_id 去重合并。

        合并口径：同一切片多路命中 → 保留 rerank 分最高的那份 Document；
        合并后按 rerank 分降序输出。轨迹合成：rerank.top1 取各路最大值
        （低置信带判定用它），candidates 为合并池全量（均过阈值），
        hybrid 的 bm25_hits 逐路累加——「每路都看到」比「精确到路」更有用。
        """
        merged: dict[str, tuple[Document, float]] = {}
        best_top1 = 0.0
        threshold: float | None = None
        bm25_total = 0
        rrf_top: str | None = None
        for sq in sub_queries:
            sub_trace: dict[str, Any] = {}
            docs = self.retriever.retrieve(
                sq, trace_out=sub_trace, top_k=top_k, score_threshold=score_threshold
            )
            for d in docs:
                cid = chunk_id_of_metadata(d.metadata)
                if cid is None:
                    continue
                score = float(d.metadata.get("rerank_score") or 0.0)
                if cid not in merged or score > merged[cid][1]:
                    merged[cid] = (d, score)
            rr = sub_trace.get("rerank") or {}
            best_top1 = max(best_top1, float(rr.get("top1_before_filter") or 0.0))
            if threshold is None and rr.get("threshold") is not None:
                threshold = float(rr["threshold"])
            hy = sub_trace.get("hybrid") or {}
            bm25_total += int(hy.get("bm25_hits") or 0)
            if rrf_top is None and hy.get("rrf_top"):
                rrf_top = str(hy["rrf_top"])

        ordered = sorted(merged.values(), key=lambda t: t[1], reverse=True)
        trace["rerank"] = {
            "top1_before_filter": best_top1,
            "threshold": threshold,
            "filtered_count": 0,   # 各路已各自过阈值，合并池不再过滤
            "candidates": [
                {
                    "chunk_id": chunk_id_of_metadata(d.metadata),
                    "file_name": d.metadata.get("file_name"),
                    "rerank_score": round(score, 6),
                    "vector_similarity": d.metadata.get("vector_similarity"),
                    "passed_threshold": True,
                }
                for d, score in ordered
            ],
        }
        trace["hybrid"] = {
            "bm25_hits": bm25_total,
            "bm25_only": None,     # 多路合并后「独有」语义模糊，不下发（None = 不适用）
            "rrf_top": rrf_top,
        }
        logger.info(
            "复合检索 | 子查询=%d 合并候选=%d best_top1=%.4f | %.24s",
            len(sub_queries), len(ordered), best_top1, " / ".join(sub_queries),
        )
        return [d for d, _ in ordered]

    @staticmethod
    def _stream_answer(
        prompt: ChatPromptTemplate,
        variables: dict[str, Any],
        llm: BaseChatModel,
        usage_box: dict[str, int],
    ) -> Iterator[str]:
        """
        流式生成回答；捕获到的 usage_metadata 实时写入 usage_box（调用方迭代结束后读）。

        不走 prompt | llm | StrOutputParser() 的 LCEL 写法：StrOutputParser 会把
        AIMessageChunk 拍扁成字符串，usage_metadata（stream_usage=True 末帧携带）
        就丢了。直接用 llm.stream(PromptValue)，文本与用量都要。
        """
        chunks = llm.stream(prompt.invoke(variables))
        started = False  # 是否已吐出过正文：答案开头的空白只裁一次，中间换行照旧保留
        try:
            for chunk in chunks:
                text = chunk.content if isinstance(chunk.content, str) else str(chunk.content)
                if text:
                    if started:
                        yield text
                    else:
                        # 首包可能整段都是空白（实测模型会以 "\n\n" 开头）：这一帧既不发、
                        # 也不算「已开始」，等真正的内容到达。否则前端会先渲染出空首行。
                        text = _strip_leading_blank(text)
                        if text:
                            started = True
                            yield text
                # 用量仍逐帧收：末帧常带 usage 而 content 为空，跳过它就漏账
                captured = _extract_usage(chunk)
                if captured["input_tokens"] or captured["output_tokens"]:
                    usage_box.update(captured)
        except GeneratorExit:
            # 客户端断开：停在当前 yield，关掉上游流，避免继续扣 token
            closer = getattr(chunks, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    logger.warning("关闭模型流失败", exc_info=True)
            raise

    # ------------------------------------------------------------------ #
    # 溯源信息整理
    # ------------------------------------------------------------------ #
    @staticmethod
    def _extract_sources(docs: list[Document]) -> list[dict[str, Any]]:
        """
        从检索结果整理接口层需要的溯源信息。

        同时透传两种分数（重排分 / 向量相似度）：两者量纲不同但方向一致，
        前端展示「相关度」用 rerank_score 优先，退化到 vector_similarity。

        `chunk_id` 是 P0-4a 加的**引用键**：前端据此调
        `GET /api/v1/chunks/{chunk_id}` 反查切片正文，`core/mysql_store.py`
        的 `_extract_ref_ids()` 也据它往 `chat_message.ref_ids` 落库 ——
        在那个键出现之前，`ref_ids` 列一直是空的。

        取值是「先读元数据、读不到再拼」的两级：
            · 元数据里有 chunk_id —— P0-4a 之后入库的切片，直接用；
            · 没有 —— P0-3a 期间入库的切片（那时只写了 doc_id 与 chunk_index），
              由这两个字段现拼一个。
        不这么做的话，那批切片在界面上会变成「点不开的引用」，
        而它们的正文其实好端端地躺在库里 —— 纯粹是键没带上而已。

        两级都拿不到（P0-3 之前的遗留切片，连 doc_id 都没有）就返回 None：
        这类切片**本来就无法反查**，前端应当把它渲染成不可点击的纯文本，
        而不是给一个点了报错的按钮。
        """
        sources: list[dict[str, Any]] = []
        for index, doc in enumerate(docs, start=1):
            metadata = doc.metadata
            source = metadata.get("source", "未知来源")
            # source 是落盘路径，文件名是 uuid。展示用入库时写入的原始文件名。
            raw_name = metadata.get("file_name")
            file_name = str(raw_name) if raw_name else Path(str(source)).name
            # 片段摘要：接口不把全文吐出去，前端需要全文可以按 chunk_id 反查。
            # P3-7a：title 模式下存储正文是 enriched（header_path 前缀），
            # 摘要优先取 metadata["content"] 原文，别让路径前缀占掉 200 字配额。
            stored_meta = metadata if isinstance(metadata, dict) else {}
            snippet_source = stored_meta.get("content") or doc.page_content
            chunk_id = _resolve_chunk_id(metadata)
            doc_id = _doc_id_from_chunk_id(chunk_id)
            if doc_id is None and str(metadata.get("doc_id") or "").isdigit():
                doc_id = int(metadata["doc_id"])
            sources.append({
                "index": index,
                "chunk_id": chunk_id,
                "doc_id": doc_id,
                "source": source,
                "file_name": file_name,
                "snippet": snippet_source[:200],
                "rerank_score": metadata.get("rerank_score"),
                "vector_similarity": metadata.get("vector_similarity"),
            })
        return sources

    # ------------------------------------------------------------------ #
    # 相同问题缓存
    # ------------------------------------------------------------------ #
    def _replay_cache(self, question: str, session_id: str, start: float, *,
                       owner_id: int | None, persist: bool = True) -> dict[str, Any] | None:
        """命中则写进当前会话并返回完整结果。未命中返回 None。persist=False 时不写会话。"""
        hit = lookup_answer(question)
        if hit is None:
            return None
        return self._finish_cached(
            question, session_id, start, hit, owner_id=owner_id, persist=persist,
        )

    def _finish_cached(
        self, question: str, session_id: str, start: float, hit: dict[str, Any], *,
        owner_id: int | None, persist: bool = True,
    ) -> dict[str, Any]:
        elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
        usage = _usage_zero()
        answer = _strip_leading_blank(str(hit.get("answer") or ""))
        sources = list(hit.get("sources") or [])
        intent = str(hit.get("intent") or "knowledge_query")
        route = str(hit.get("route") or "rag_qa")
        standalone = hit.get("standalone_question") or question
        exchange_meta = {
            "sources": sources,
            "intent": intent,
            "route": route,
            "standalone_question": standalone,
            "usage": dict(usage),
            "elapsed_ms": elapsed_ms,
            "ts": time.time(),
            "cache_hit": True,
            # P4-5：缓存命中也是一个终端状态，同样留一条轨迹（无检索细节）
            "qa_trace": _cache_qa_trace(
                question, intent, route, elapsed_ms, len(sources)
            ),
        }
        if persist:
            self.memory.add_exchange(session_id, question, answer, meta=exchange_meta,
                                     owner_id=owner_id, summarize=False)
            # P4-5b：缓存命中轮同样镜像进分析表（decision=cache_hit，无检索细节）
            _record_qa_trace(session_id, owner_id, exchange_meta["qa_trace"], exchange_meta.get("usage"))
            _summarize_async(self.memory, session_id, owner_id)
        logger.info(
            "问答缓存复用 | session_id=%s 耗时=%.0fms | query=%.24s",
            session_id, elapsed_ms, question,
        )
        return {
            "answer": answer,
            "intent": intent,
            "route": route,
            "intent_source": "cache",
            "standalone_question": standalone,
            "sources": sources,
            "session_id": session_id,
            "elapsed_ms": elapsed_ms,
            "usage": usage,
            "cache_hit": True,
            "qa_trace": exchange_meta["qa_trace"],
            "persisted": persist,
        }

    def _stream_cached(
        self, question: str, session_id: str, start: float, hit: dict[str, Any], *,
        owner_id: int | None,
    ) -> Iterator[dict[str, Any]]:
        result = self._finish_cached(question, session_id, start, hit, owner_id=owner_id)
        yield {
            "type": "meta",
            "intent": result["intent"],
            "route": result["route"],
            "intent_source": "cache",
            "standalone_question": result["standalone_question"],
            "sources": result["sources"],
            "cache_hit": True,
        }
        yield {"type": "chunk", "content": result["answer"]}
        yield {
            "type": "done",
            "elapsed_ms": result["elapsed_ms"],
            "usage": result["usage"],
            "session_usage": self.memory.get_usage(session_id, owner_id=owner_id),
            "cache_hit": True,
        }

    def _maybe_store_cache(self, question: str, result: dict[str, Any], history_used: bool) -> None:
        """
        把用户打出来的原问题写入公共缓存。

        有上文时，重写经常会把完整问句再扩写一遍，不能因此拒绝缓存。
        只拒绝短句和指代句（「它呢」「继续」）。重写结果和原问题不同时，
        仍按原问题存储：下次任何人打出同一句，直接复用这次回答。
        """
        if result.get("route") != "rag_qa" or not result.get("sources"):
            return
        if not is_standalone_question(question):
            logger.info(
                "跳过问答缓存 | 问题依赖上文或过短 | history=%s | q=%.24s",
                history_used, question,
            )
            return
        standalone = str(result.get("standalone_question") or question)
        store_answer(
            question,
            str(result.get("answer") or ""),
            list(result.get("sources") or []),
            str(result.get("intent") or ""),
            str(result.get("route") or ""),
            standalone,
        )

    # ------------------------------------------------------------------ #
    # 对外：同步问答
    # ------------------------------------------------------------------ #
    def query(self, question: str, session_id: str, *,
             owner_id: int | None, persist: bool = True) -> dict[str, Any]:
        """
        执行一次完整问答。

        :param question: 用户问题
        :param session_id: 会话 id（多轮记忆的隔离键）
        :param owner_id: 提问者归属（P2-12c）。决定这段历史记在谁名下；
                         与session_id **一起**构成隔离 —— session_id 只是
                         一个随机串，光有它不构成任何权限。
        :return: {
            answer, intent, route, intent_source, session_id,
            standalone_question, sources, elapsed_ms
        }
        :raises ValueError: 问题为空
        :raises SessionOwnershipError: session_id 属于别人（写了半截会被接口层拦下，
                                        所以这里是干净失败 —— 记忆层一个字节都没写）
        :raises Exception:  LLM 调用失败（接口层转成 502）
        """
        if not question or not question.strip():
            raise ValueError("问题不能为空")

        start = time.perf_counter()

        cached = self._replay_cache(
            question, session_id, start, owner_id=owner_id, persist=persist,
        )
        if cached is not None:
            return cached

        # ①②③④ 并行前段：意图识别 ∥ 投机检索 ∥ 问题重写（有历史时），见 _prepare_parallel
        chat_history = self.memory.get_recent_messages(session_id, owner_id=owner_id)
        # 优化 2（PLAN-v4.0.0）：QA 集直击 —— 缓存未命中后、并行前段之前先问离线标准问答。
        # 命中则跳过意图路由/检索/生成全程（0 tokens，一次 LLM 调用都没有）；
        # 门控（热开关缺省关 / 独立问句 / 精确+语义两级匹配 / fail-open）收口在 qa_direct。
        qa_hit = try_qa_direct_hit(question)
        if qa_hit is None:
            intent_result, prepared = self._prepare_parallel(question, chat_history)
            qa_sources: list[dict[str, Any]] | None = None
        else:
            # 合成意图结果：直击答案语义上属于知识问答（route=rag_qa），
            # 溯源/日志/缓存写入沿用同一套字段口径，只是 source 标记为 qa_set
            intent_result = IntentResult(
                intent=Intent.KNOWLEDGE_QUERY,
                source="qa_set",
                route="rag_qa",
                detail=f"qa_direct:{qa_hit['entry'].id}",
            )
            prepared = None
            qa_sources = _qa_hit_sources(qa_hit)
        llm = self.llm_client.get_llm()
        usage = _usage_zero()

        if qa_hit is not None:
            # QA 直击终端：标准答案原样返回，不进任何模型
            answer = qa_hit["entry"].answer
            result: dict[str, Any] = {
                "answer": answer,
                "intent": intent_result.intent.value,
                "route": intent_result.route,
                "intent_source": intent_result.source,
                "standalone_question": question,
                "sources": qa_sources,
            }
        elif prepared is None:
            # 闲聊链：无检索、无资料，answer 之后同样写记忆
            message = llm.invoke(
                _chitchat_prompt.invoke({"input": question, "chat_history": chat_history})
            )
            answer = _strip_leading_blank(str(message.content))
            _merge_usage(usage, _extract_usage(message))
            result: dict[str, Any] = {
                "answer": answer,
                "intent": intent_result.intent.value,
                "route": intent_result.route,
                "intent_source": intent_result.source,
                "standalone_question": None,    # 闲聊链不做问题重写
                "sources": [],                  # 没检索就没有溯源
            }
        else:
            _merge_usage(usage, prepared["rewrite_usage"])
            if not prepared["docs"]:
                # 零召回短路：不进 LLM，固定拒答（防幻觉护栏，与流式同口径）
                # P2-23：结构化日志留下「差多少分」的证据
                # P4-5：轨迹取本次调用那份（不再读实例级「最近一次」）
                _log_rejection(
                    prepared["standalone_question"],
                    (prepared.get("retrieval_trace") or {}).get("rerank"),
                )
                answer = _no_context_answer(question)
            else:
                # 知识型意图（六类）统一走 RAG 生成；意图标签换回答组织指令
                message = llm.invoke(
                    _qa_prompt.invoke({
                        "input": question,
                        "chat_history": chat_history,
                        "context": prepared["context"],
                        "intent_instruction": INTENT_INSTRUCTIONS.get(
                            intent_result.intent.value, INTENT_INSTRUCTIONS["default"]
                        ),
                    })
                )
                # 与流式同一规则：去掉「未查到相关规定」这种错误前缀声明
                answer = _strip_refusal_prefix(_strip_leading_blank(str(message.content)))
                _merge_usage(usage, _extract_usage(message))
            result = {
                "answer": answer,
                "intent": intent_result.intent.value,
                "route": intent_result.route,
                "intent_source": intent_result.source,
                "standalone_question": prepared["standalone_question"],
                "sources": self._extract_sources(prepared["docs"]),
            }

        # 每轮详情先算好再统一写记忆：sources/usage/耗时/时间戳随轮持久化，
        # 刷新页面后前端从历史接口原样恢复（引用不再丢失）
        elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
        # P4-5：终端状态 —— 这一轮最终走的是哪条分支（四选一）。
        # P4-5b 起判定收口到 qa_flow.resolve_decision（唯一出处，module27 穷举守着）
        # 优化 2：QA 直击轮 prepared 恒为 None，resolve_decision 会误判 chitchat，
        # 终端态在这里直接钉死为 qa_hit（判定收口仍是唯一出处 qa_flow 的常量）。
        decision = (
            qa_flow.QaFlowState.QA_HIT.value
            if qa_hit is not None
            else qa_flow.resolve_decision(
                prepared_present=prepared is not None,
                docs_count=len(prepared["docs"]) if prepared else 0,
            )
        )
        # P4-6：低置信带判定 + 依据校验（只在 rag_qa 轮；校验热开关可关）
        low_confidence = False
        grounded: dict[str, Any] | None = None
        if decision == "rag_qa":
            # p4.16 hotfix：retrieval_trace["rerank"] 在无候选/未重排时是 **None**
            # （_rank 早期返回写 None），`.get("rerank", {})` 拿到的是 None，
            # 直接 .get() 会 AttributeError 打断整条链路 —— 改成安全取值。
            low_confidence = is_low_confidence(
                ((prepared.get("retrieval_trace") or {}).get("rerank") or {}).get(
                    "top1_before_filter"
                )
            )
            if flag_value("groundedness_check"):
                grounded = check_groundedness(
                    question=question,
                    context=prepared["context"],
                    answer=answer,
                    candidate_context=_format_candidate_docs(
                        prepared.get("judge_docs") or []
                    ) or None,
                )
        # P4-6b：依据校验未通过 / 模型自认未查到 → 据实更正。
        # 追加更正块而不是静默替换：答案已流式流出，撤回做不到；
        # 最诚实的做法是把「没有依据、请勿采信」钉进正文并随轮落库。
        if answer_admits_no_basis(answer) and (grounded is None or grounded.get("grounded") is not False):
            # 模型自己在依据行承认了未查到 —— 覆盖 judge 结论（保守）
            grounded = {"grounded": False,
                        "unsupported": ["模型自述未在资料中查到依据"],
                        "note": "依据行自认未查到"}
        if grounded is not None and grounded.get("grounded") is False:
            answer = append_groundedness_correction(answer, grounded)
            result["answer"] = answer  # 缓存与调用方拿到的必须是更正后的版本
        # P4.5：知识库口径冲突提示。放在依据校验之后——两者都是「关于这段答案的
        # 警告」，更正块说「这句没依据」，冲突块说「这段依据本身有两份互相打架」。
        # 命中台账才追加，没命中时 answer 字节级不变（缓存与既有测试不受影响）。
        answer = append_conflict_notice(answer, result.get("sources") or [])
        result["answer"] = answer
        exchange_meta = {
            "sources": result["sources"],
            "intent": result["intent"],
            "route": result["route"],
            "standalone_question": result["standalone_question"],
            "usage": dict(usage),
            "elapsed_ms": elapsed_ms,
            "ts": time.time(),
            "cache_hit": False,
            # P4-6：依据校验与低置信徽标（前端据此后挂警示标记）
            "low_confidence": low_confidence,
            "grounded": grounded,
            # 流程回溯轨迹（P4-5）：随 turn_meta 落库，刷新后仍可回看整条链路
            "qa_trace": _build_qa_trace(
                question, intent_result, prepared, decision,
                elapsed_ms, len(result["sources"]),
            ),
        }
        if qa_hit is not None:
            # 直击轮附加命中元数据（溯源页据此显示「来自 QA 集」而非检索切片）
            exchange_meta["qa_trace"]["qa_id"] = qa_hit["entry"].id
            exchange_meta["qa_trace"]["qa_match_via"] = qa_hit["via"]
            exchange_meta["qa_trace"]["qa_match_score"] = qa_hit["score"]
        if prepared is not None:
            # 双路检索/零召回回退的可观测标记（溯源页/日志可据此区分）
            exchange_meta["qa_trace"]["dual_used"] = bool(prepared.get("dual_used"))
            exchange_meta["qa_trace"]["fallback_used"] = bool(prepared.get("fallback_used"))
        if grounded is not None:
            # 依据校验结果同时写进轨迹（镜像表经 _TRACE_KEYS 透传到 grounded/unsupported 列）
            exchange_meta["qa_trace"]["grounded"] = grounded.get("grounded")
            exchange_meta["qa_trace"]["unsupported"] = grounded.get("unsupported") or []
        if persist:
            self.memory.add_exchange(session_id, question, answer, meta=exchange_meta,
                                     owner_id=owner_id, summarize=False)
            # P4-5b：镜像进 qa_trace 分析表（fail-open —— 分析挂了不能挡问答）
            _record_qa_trace(session_id, owner_id, exchange_meta["qa_trace"], exchange_meta.get("usage"))
            self._maybe_store_cache(question, result, bool(chat_history))
            # token 用量：本次问答（重写 + 主回答）累加进会话。
            # persist=False（办公侧调用）不记进 RAG 额度，由调用方按 usage 入自己的账。
            self.memory.add_usage(
                session_id, usage["input_tokens"], usage["output_tokens"],
                usage["cache_read_tokens"], owner_id=owner_id,
            )
            _summarize_async(self.memory, session_id, owner_id)

        result["session_id"] = session_id
        result["elapsed_ms"] = elapsed_ms
        result["usage"] = usage
        result["cache_hit"] = False
        result["low_confidence"] = low_confidence
        result["grounded"] = grounded
        result["qa_trace"] = exchange_meta["qa_trace"]
        result["persisted"] = persist
        logger.info(
            "问答完成 | session_id=%s 意图=%s(%s) 引用=%d条 耗时=%.0fms tokens=%d+%d | query=%.24s",
            session_id,
            result["intent"],
            result["intent_source"],
            len(result["sources"]),
            elapsed_ms,
            usage["input_tokens"],
            usage["output_tokens"],
            question,
        )
        return result

    # ------------------------------------------------------------------ #
    # 对外：流式问答
    # ------------------------------------------------------------------ #
    def stream(self, question: str, session_id: str, *,
              owner_id: int | None, debug: bool = False) -> Iterator[dict[str, Any]]:
        """
        流式问答：逐段产出，最后产出一次完成事件。

        产出序列（dict，接口层序列化为 NDJSON 一行一个）：
            {"type": "meta",  ...}      第一帧：意图/溯源/重写后的问题
            {"type": "retrieval", ...}  仅 debug=True：检索调试事件（P2-23，
                                        meta 之后、chunk 之前；缓存命中与闲聊不下发）
            {"type": "chunk", "content": "..."}  × N：答案文本增量
            {"type": "done",  "elapsed_ms": ...} 最后一帧

        记忆在流结束后写回：必须等答案拼完整再写，
        半途写入会把「残缺答案」存进历史，污染下一轮。
        客户端断开时生成器在 yield 处退出，不写记忆、不再往下拉 token。

        :param owner_id: 见 query()。归属越权会在**吐字之前**（读历史那一次
                         load）就抛 `SessionOwnershipError`，所以不会出现
                         「已经吐了半屏才告诉你是别人的会话」。
        """
        if not question or not question.strip():
            raise ValueError("问题不能为空")

        start = time.perf_counter()
        cached = lookup_answer(question)
        if cached is not None:
            yield from self._stream_cached(question, session_id, start, cached,
                                           owner_id=owner_id)
            return

        chat_history = self.memory.get_recent_messages(session_id, owner_id=owner_id)
        # 并行前段：意图识别 ∥ 投机检索 ∥ 问题重写（有历史时）
        # 优化 2：QA 集直击 —— 与 query() 同口径，命中则跳过意图/检索/生成全程
        qa_hit = try_qa_direct_hit(question)
        if qa_hit is None:
            intent_result, prepared = self._prepare_parallel(question, chat_history)
            qa_sources: list[dict[str, Any]] | None = None
        else:
            intent_result = IntentResult(
                intent=Intent.KNOWLEDGE_QUERY,
                source="qa_set",
                route="rag_qa",
                detail=f"qa_direct:{qa_hit['entry'].id}",
            )
            prepared = None
            qa_sources = _qa_hit_sources(qa_hit)
        t_prepared = time.perf_counter()
        llm = self.llm_client.get_llm()
        usage = _usage_zero()

        if qa_hit is not None:
            # QA 直击终端：标准答案作为唯一 chunk 下发（与零召回短路的下发形态对齐）
            yield {
                "type": "meta",
                "intent": intent_result.intent.value,
                "route": intent_result.route,
                "intent_source": intent_result.source,
                "standalone_question": question,
                "sources": qa_sources,
            }
            yield {"type": "chunk", "content": qa_hit["entry"].answer}
            answer = qa_hit["entry"].answer
        elif prepared is None:
            yield {
                "type": "meta",
                "intent": intent_result.intent.value,
                "route": intent_result.route,
                "intent_source": intent_result.source,
                "standalone_question": None,
                "sources": [],
            }
            answer_parts: list[str] = []
            for text in self._stream_answer(
                _chitchat_prompt,
                {"input": question, "chat_history": chat_history},
                llm,
                usage,
            ):
                answer_parts.append(text)
                yield {"type": "chunk", "content": text}
            answer = "".join(answer_parts)
        else:
            _merge_usage(usage, prepared["rewrite_usage"])
            yield {
                "type": "meta",
                "intent": intent_result.intent.value,
                "route": intent_result.route,
                "intent_source": intent_result.source,
                "standalone_question": prepared["standalone_question"],
                "sources": self._extract_sources(prepared["docs"]),
            }
            # P2-23：检索调试事件（生成开始前下发；不传 debug 的调用方不会走到这）
            # P4-5：与落库用同一份本次调用轨迹（流式面板和库里存的是同一份数据）
            if debug:
                rtrace = prepared.get("retrieval_trace") or {}
                yield _retrieval_debug_event(
                    intent_result, prepared, rtrace.get("rerank"), rtrace.get("hybrid"),
                )
            if not prepared["docs"]:
                # 零召回短路：与同步链路同口径，不进 LLM，拒答作为唯一 chunk 下发
                _log_rejection(
                    prepared["standalone_question"],
                    (prepared.get("retrieval_trace") or {}).get("rerank"),
                )
                refusal = _no_context_answer(question)
                yield {"type": "chunk", "content": refusal}
                answer = refusal
            else:
                answer_parts = []
                prefix_filter = _RefusalSentenceFilter()
                for text in self._stream_answer(
                    _qa_prompt,
                    {
                        "input": question,
                        "chat_history": chat_history,
                        "context": prepared["context"],
                        "intent_instruction": INTENT_INSTRUCTIONS.get(
                            intent_result.intent.value, INTENT_INSTRUCTIONS["default"]
                        ),
                    },
                    llm,
                    usage,
                ):
                    out = prefix_filter.feed(text)
                    if out:
                        answer_parts.append(out)
                        yield {"type": "chunk", "content": out}
                tail = prefix_filter.flush()
                if tail:
                    answer_parts.append(tail)
                    yield {"type": "chunk", "content": tail}
                answer = "".join(answer_parts)

        t_generated = time.perf_counter()
        # 每轮详情随轮写入记忆（同 query 口径），历史接口按轮回填
        # 溯源只算一次：add_exchange / _maybe_store_cache / qa_trace 三处共用
        sources = (
            qa_sources if qa_sources is not None
            else ([] if prepared is None else self._extract_sources(prepared["docs"]))
        )
        # P4-5：终端状态 —— 这一轮最终走的是哪条分支（四选一）。
        # P4-5b 起判定收口到 qa_flow.resolve_decision（与 query() 同一出处）
        # 优化 2：QA 直击轮钉死 qa_hit（同 query 口径）
        decision = (
            qa_flow.QaFlowState.QA_HIT.value
            if qa_hit is not None
            else qa_flow.resolve_decision(
                prepared_present=prepared is not None,
                docs_count=len(prepared["docs"]) if prepared else 0,
            )
        )
        # P4-6：低置信带判定 + 依据校验（与 query() 同口径；校验在答案流完之后）
        low_confidence = False
        grounded: dict[str, Any] | None = None
        if decision == "rag_qa":
            # p4.16 hotfix：retrieval_trace["rerank"] 在无候选/未重排时是 **None**
            # （_rank 早期返回写 None），`.get("rerank", {})` 拿到的是 None，
            # 直接 .get() 会 AttributeError 打断整条链路 —— 改成安全取值。
            low_confidence = is_low_confidence(
                ((prepared.get("retrieval_trace") or {}).get("rerank") or {}).get(
                    "top1_before_filter"
                )
            )
            if flag_value("groundedness_check"):
                grounded = check_groundedness(
                    question=question,
                    context=prepared["context"],
                    answer=answer,
                    candidate_context=_format_candidate_docs(
                        prepared.get("judge_docs") or []
                    ) or None,
                )
                # 校验结果作为独立帧下发（答案已流出，不撤回，只挂标记）
                yield {
                    "type": "grounded",
                    "grounded": grounded.get("grounded"),
                    "unsupported": grounded.get("unsupported") or [],
                    "low_confidence": low_confidence,
                }
        # P4-6b：同 query 口径——未通过/自认未查到 → 更正块作为额外 chunk 下发并随轮落库
        if answer_admits_no_basis(answer) and (grounded is None or grounded.get("grounded") is not False):
            grounded = {"grounded": False,
                        "unsupported": ["模型自述未在资料中查到依据"],
                        "note": "依据行自认未查到"}
        if grounded is not None and grounded.get("grounded") is False:
            correction = append_groundedness_correction("", grounded).strip()
            answer = (answer.rstrip() + "\n\n" + correction) if answer else correction
            yield {"type": "chunk", "content": "\n\n" + correction}
        # P4.5：口径冲突提示，与同步链路同口径——作为额外 chunk 下发，
        # 同时计入 answer，保证「看到的」和「落库/缓存的」是同一份。
        conflict_notice = format_conflict_notice(match_conflicts(sources))
        if conflict_notice:
            answer = (answer.rstrip() + conflict_notice) if answer else conflict_notice.strip()
            yield {"type": "chunk", "content": conflict_notice}
        t_grounded = time.perf_counter()
        total_ms = round((time.perf_counter() - start) * 1000, 1)
        # 耗时明细（前端可展示「检索/改写 / 生成 / 依据校验 / 其他」）：
        # 特别是生成阶段，provider 60s 超时重试会在这里显形，而不是只看到一个总数。
        timings = {
            "prepare_ms": round((t_prepared - start) * 1000, 1),
            "generate_ms": round((t_generated - t_prepared) * 1000, 1),
            "grounded_ms": round((t_grounded - t_generated) * 1000, 1),
            "other_ms": max(0.0, round(total_ms - (t_grounded - start) * 1000, 1)),
            "total_ms": total_ms,
            # 生成阶段超过这个值，基本就是 provider 超时后自动重试（前端据此提示）
            "llm_timeout_ms": int(settings.LLM_TIMEOUT * 1000),
        }
        exchange_meta = {
            "sources": sources,
            "intent": intent_result.intent.value,
            "route": intent_result.route,
            "standalone_question": (
                question if qa_hit is not None
                else None if prepared is None else prepared["standalone_question"]
            ),
            "usage": dict(usage),
            "elapsed_ms": total_ms,
            "ts": time.time(),
            "cache_hit": False,
            # P4-6：依据校验与低置信徽标（前端据此后挂警示标记）
            "low_confidence": low_confidence,
            "grounded": grounded,
            # 流程回溯轨迹（P4-5）：随 turn_meta 落库，刷新后仍可回看整条链路
            "qa_trace": _build_qa_trace(
                question, intent_result, prepared, decision, total_ms, len(sources),
            ),
            "timings": timings,
        }
        if qa_hit is not None:
            # 直击轮附加命中元数据（与 query() 同口径）
            exchange_meta["qa_trace"]["qa_id"] = qa_hit["entry"].id
            exchange_meta["qa_trace"]["qa_match_via"] = qa_hit["via"]
            exchange_meta["qa_trace"]["qa_match_score"] = qa_hit["score"]
        if prepared is not None:
            # 双路检索/零召回回退的可观测标记（溯源页/日志可据此区分）
            exchange_meta["qa_trace"]["dual_used"] = bool(prepared.get("dual_used"))
            exchange_meta["qa_trace"]["fallback_used"] = bool(prepared.get("fallback_used"))
        if grounded is not None:
            exchange_meta["qa_trace"]["grounded"] = grounded.get("grounded")
            exchange_meta["qa_trace"]["unsupported"] = grounded.get("unsupported") or []
        # summarize=False：摘要钩子是 LLM 调用，不能卡在 done 之前（否则前端光标
        # 在最后一个字之后还要空转数秒）。done 帧发出后再用守护线程补跑。
        self.memory.add_exchange(session_id, question, answer, meta=exchange_meta,
                                 owner_id=owner_id, summarize=False)
        # P4-5b：镜像进 qa_trace 分析表（fail-open —— 分析挂了不能挡问答）
        _record_qa_trace(session_id, owner_id, exchange_meta["qa_trace"], exchange_meta.get("usage"))
        self._maybe_store_cache(
            question,
            {
                "answer": answer,
                "intent": intent_result.intent.value,
                "route": intent_result.route,
                "standalone_question": (
                    question if qa_hit is not None
                    else None if prepared is None else prepared["standalone_question"]
                ),
                "sources": sources,
            },
            bool(chat_history),
        )
        self.memory.add_usage(
            session_id, usage["input_tokens"], usage["output_tokens"],
            usage["cache_read_tokens"], owner_id=owner_id,
        )
        session_usage = self.memory.get_usage(session_id, owner_id=owner_id)
        logger.info(
            "流式问答完成 | session_id=%s 意图=%s 耗时=%.0fms tokens=%d+%d | query=%.24s",
            session_id,
            intent_result.intent.value,
            total_ms,
            usage["input_tokens"],
            usage["output_tokens"],
            question,
        )
        # done 帧：本次用量 + 会话累计，前端据此展示 token 统计与耗时明细
        yield {
            "type": "done",
            "elapsed_ms": total_ms,
            "timings": timings,
            "usage": usage,
            "session_usage": session_usage,
        }
        # P4-10：摘要为「下一轮」服务，放在 done 之后异步跑，响应立即关闭。
        _summarize_async(self.memory, session_id, owner_id)

    # ------------------------------------------------------------------ #
    # 状态信息
    # ------------------------------------------------------------------ #
    def get_chain_info(self) -> dict[str, Any]:
        """返回链路当前配置（健康检查/状态页用，不含密钥）。"""
        return {
            "llm": self.llm_client.get_model_info(),
            "retriever": self.retriever.get_retriever_info(),
            "memory": {
                "max_turns": self.memory.max_turns,
                "ttl_seconds": self.memory.ttl_seconds,
                "session_count": self.memory.session_count(),
            },
            "intent_classifier": {
                "provider": get_intent_classifier().provider,
                "llm_available": not get_intent_classifier()._llm_broken,
                "intents": [intent.value for intent in Intent],
            },
        }


# --------------------------------------------------------------------------- #
# 单例
# --------------------------------------------------------------------------- #
_rag_chain: RAGChain | None = None
_rag_chain_lock = threading.Lock()


def get_rag_chain() -> RAGChain:
    """获取全局唯一的 RAG 链实例（双检锁，与项目内其他单例同风格）。"""
    global _rag_chain
    if _rag_chain is None:
        with _rag_chain_lock:
            if _rag_chain is None:
                _rag_chain = RAGChain()
                logger.debug("RAGChain 单例已创建")
    return _rag_chain


def reset_rag_chain() -> None:
    """重置单例（测试切换配置时用）。"""
    global _rag_chain
    with _rag_chain_lock:
        _rag_chain = None
        logger.info("RAGChain 单例已重置")
