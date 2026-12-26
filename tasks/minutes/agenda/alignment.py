"""agenda alignment -- 统一议题对齐与原文切片引擎 (零第三方依赖、零硬编码实例).

核心能力:
1. 三类 ASR 文本统一解析 (group_transcript_blocks):
   - 格式 1: 姓名 xx:xx:xx \\n 发言内容 (实名)
   - 格式 2: 说话人x xx:xx:xx \\n 发言内容 (匿名代号)
   - 格式 3: 发言内容 \\n 发言内容 (无说话人、无时间戳纯换行)
   同时兼容常见冒号/方括号时间戳变体，并通过自适应微块聚合归一化为 150~250 字语义块。
2. 统一多信号融合对齐 (align_agenda_with_transcript):
   - 取消双轨硬切换与单向死锁状态机，支持议题乱序与话题回环；
   - 融合汇报人锚点、正文点名、双语专名、通用转场路标、动态 BM25 (整词 + 字符 Bigram) 与时序惯性；
   - 孤岛平滑 + 纯客观证据剔除未讨论议题 (无硬编码仪式词表)。
3. 零丢失结构化切片 (build_tagged_transcript_with_head_tail):
   - 保留开场背景、会末定调与中间未归类补充上下文，毫秒级完成对齐。
"""
from __future__ import annotations

import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .embedding import aembed_texts, cosine_similarity_matrix
from .parser import (
    AgendaItemParsed,
    AgendaPlan,
    ensure_agenda_plan,
    match_presenter_name,
    normalize_lang,
)

logger = logging.getLogger("tasks.minutes.agenda.alignment")

# ── 基础数据结构 ─────────────────────────────────────────────────────────────


@dataclass
class DiscussionBlock:
    """归一化后的讨论微块."""

    speaker: str
    timestamp: str
    content: str
    index: int = 0
    is_named: bool = False
    speakers: list[str] = field(default_factory=list)


@dataclass
class ValidAgendaItem:
    """经客观对齐确认现场实际讨论的有效议题."""

    seq: str
    title: str
    presenters: list[str] = field(default_factory=list)
    start_index: int = -1
    end_index: int = -1
    matched_blocks: list[DiscussionBlock] = field(default_factory=list)


@dataclass
class AgendaProcessResult:
    """议题提纯与全文打标综合处理结果."""

    has_valid_agenda: bool
    valid_agendas: list[ValidAgendaItem]
    tagged_transcript: str


# ── 三类 ASR 文本解析与自适应微块聚合 ────────────────────────────────────────

_CHUNK_TARGET_CHARS = 250
_CHUNK_MAX_CHARS = 400
_SHORT_MEETING_CHARS = 800

# 精确匹配 "姓名/说话人x xx:xx:xx" 独立头部行（排除含句末标点的普通正文）
_HEADER_LINE_RE = re.compile(
    r"^(?P<speaker>[^。！？，,\n:：\[\]【】]{1,24})\s+"
    r"(?P<ts>\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)\s*$"
)

# 兼容带括号/冒号时间戳变体: [00:00:10] 张三: / 张三 [00:00:20]:
_VARIANT_TS_RE = re.compile(
    r"^(?:"
    r"\[(?P<ts1>\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)\]\s*(?P<sp1>[^\n:：]{1,24})\s*[:：]?"
    r"|"
    r"(?P<sp2>[^\n:：\[\]]{1,24})\s*\[(?P<ts2>\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?)\]\s*[:：]?"
    r")\s*(?P<body>.*)$"
)

# 兼容纯括号/冒号无时间戳头部行: 【赵六】 / 孙七：
_COLON_HEAD_RE = re.compile(
    r"^(?:【(?P<sp1>[^】\n]{1,24})】|(?P<sp2>[^\n\d:：。！？，,]{1,24})\s*[:：])\s*(?P<body>.*)$"
)

_ANON_SPEAKER_RE = re.compile(
    r"^(?:发言者|说话人|发言人|主讲人|参会人|与会人|Speaker|User|Participant)\s*[\-_#]?\s*\d+$",
    re.I,
)


def _is_anonymous_speaker(speaker: str) -> bool:
    s = (speaker or "").strip()
    if not s or s in {"现场发言人", "主持人", "评委", "MC", "会务"}:
        return True
    return bool(_ANON_SPEAKER_RE.match(s))


@dataclass
class _Utterance:
    speaker: str
    is_named: bool
    timestamp: str
    text: str


def _parse_utterances(transcript: str) -> list[_Utterance]:
    """将三类 ASR 文本统一解析为原子话轮列表."""
    raw = (transcript or "").strip()
    if not raw:
        return []
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.splitlines()
    non_empty_count = sum(1 for ln in lines if ln.strip())

    # 1. 优先探测标准头部行格式 (格式 1 & 格式 2: "姓名/说话人x xx:xx:xx") 及时间戳变体
    header_hits: list[tuple[int, str, str, str]] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        m = _HEADER_LINE_RE.match(stripped)
        if m:
            header_hits.append((idx, m.group("speaker").strip(), m.group("ts").strip(), ""))
            continue
        mv = _VARIANT_TS_RE.match(stripped)
        if mv:
            sp = (mv.group("sp1") or mv.group("sp2") or "").strip()
            ts = (mv.group("ts1") or mv.group("ts2") or "").strip()
            body = (mv.group("body") or "").strip()
            header_hits.append((idx, sp, ts, body))

    # 要求至少命中 2 条头部行（或短文本 >= 1 条且占主体），防止纯正文时间数字误判
    if len(header_hits) >= 2 or (len(header_hits) == 1 and non_empty_count <= 3):
        return _collect_from_headers(lines, header_hits)

    # 2. 探测纯冒号/方括号头部行格式
    colon_hits: list[tuple[int, str, str, str]] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        mc = _COLON_HEAD_RE.match(stripped)
        if mc:
            sp = (mc.group("sp1") or mc.group("sp2") or "").strip()
            body = (mc.group("body") or "").strip()
            colon_hits.append((idx, sp, "", body))

    if len(colon_hits) >= 2:
        return _collect_from_headers(lines, colon_hits)

    # 3. 格式 3: 无说话人、无时间戳，纯换行分隔
    utterances: list[_Utterance] = []
    for line in lines:
        s = line.strip()
        if s:
            utterances.append(_Utterance(speaker="", is_named=False, timestamp="", text=s))
    return utterances


def _collect_from_headers(
    lines: list[str], hits: list[tuple[int, str, str, str]]
) -> list[_Utterance]:
    utterances: list[_Utterance] = []
    for i, (line_idx, sp, ts, inline_body) in enumerate(hits):
        next_idx = hits[i + 1][0] if i + 1 < len(hits) else len(lines)
        body_lines = [inline_body] if inline_body else []
        for k in range(line_idx + 1, next_idx):
            s = lines[k].strip()
            if s:
                body_lines.append(s)
        body = "\n".join(body_lines).strip()
        if not body:
            continue
        utterances.append(
            _Utterance(
                speaker=sp,
                is_named=not _is_anonymous_speaker(sp),
                timestamp=ts,
                text=body,
            )
        )
    return utterances


def _split_long_text(text: str, target: int = _CHUNK_TARGET_CHARS, max_len: int = _CHUNK_MAX_CHARS) -> list[str]:
    """将超长独白按句末标点或换行切分为约 target 字的片段."""
    if len(text) <= max_len:
        return [text]
    sentences = [s.strip() for s in re.split(r"(?<=[。！？.!?\n])", text) if s.strip()]
    if len(sentences) <= 1:
        return [text[i : i + target] for i in range(0, len(text), target)]

    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for sent in sentences:
        if buf_len + len(sent) > max_len and buf:
            chunks.append("".join(buf).strip())
            buf = [sent]
            buf_len = len(sent)
        else:
            buf.append(sent)
            buf_len += len(sent)
            if buf_len >= target:
                chunks.append("".join(buf).strip())
                buf = []
                buf_len = 0
    if buf:
        chunks.append("".join(buf).strip())
    return [c for c in chunks if c]


def group_transcript_blocks(transcript: str) -> list[DiscussionBlock]:
    """将三类 ASR 文本统一解析并保留原子话轮结构 (供外部调用或下游微块聚合)."""
    utterances = _parse_utterances(transcript)
    return [
        DiscussionBlock(
            speaker=u.speaker or "现场发言人",
            timestamp=u.timestamp,
            content=u.text,
            index=i,
            is_named=u.is_named,
            speakers=[u.speaker] if u.speaker else [],
        )
        for i, u in enumerate(utterances)
    ]


def _build_semantic_chunks(transcript: str) -> list[DiscussionBlock]:
    """将三类 ASR 文本统一解析并归一化为语义微块.

    - 格式 1/2 (有说话人): 仅合并同一说话人的连续短句、拆分超长独白，绝不跨说话人合并。
    - 格式 3 (纯换行): 总字数 < 800 的短文本直接按行保留；长文本按 100 字左右聚合微块。
    """
    utterances = _parse_utterances(transcript)
    if not utterances:
        return []

    total_chars = sum(len(u.text) for u in utterances)
    has_any_speaker = any(bool(u.speaker) for u in utterances)

    # 先拆分超长独白
    expanded: list[_Utterance] = []
    for u in utterances:
        for part in _split_long_text(u.text):
            expanded.append(_Utterance(u.speaker, u.is_named, u.timestamp, part))

    # 格式 3 且总字数 < 800 的短文本，直接按原子行成块
    if not has_any_speaker and total_chars < _SHORT_MEETING_CHARS:
        return [
            DiscussionBlock(
                speaker="",
                timestamp="",
                content=u.text,
                index=i,
                is_named=False,
                speakers=[],
            )
            for i, u in enumerate(expanded)
        ]

    chunks: list[DiscussionBlock] = []
    cur_texts: list[str] = []
    cur_speakers: list[str] = []
    cur_ts = ""
    cur_named = False
    cur_len = 0

    def _flush() -> None:
        nonlocal cur_texts, cur_speakers, cur_ts, cur_named, cur_len
        if not cur_texts:
            return
        unique_spk = list(dict.fromkeys(s for s in cur_speakers if s))
        primary_spk = unique_spk[0] if unique_spk else ""
        chunks.append(
            DiscussionBlock(
                speaker=primary_spk,
                timestamp=cur_ts,
                content="\n".join(cur_texts),
                index=len(chunks),
                is_named=cur_named,
                speakers=unique_spk,
            )
        )
        cur_texts = []
        cur_speakers = []
        cur_ts = ""
        cur_named = False
        cur_len = 0

    for u in expanded:
        u_len = len(u.text)
        same_speaker = (not cur_texts) or (u.speaker == (cur_speakers[-1] if cur_speakers else ""))

        # 格式 1/2 只要切换说话人立即切块；同一说话人或格式 3 达标字数后切块
        if cur_texts and not same_speaker:
            _flush()
        elif cur_texts and cur_len >= _CHUNK_TARGET_CHARS:
            _flush()

        if not cur_texts:
            cur_ts = u.timestamp
        cur_texts.append(u.text)
        if u.speaker:
            cur_speakers.append(u.speaker)
        if u.is_named:
            cur_named = True
        cur_len += u_len

        if cur_len >= _CHUNK_TARGET_CHARS and re.search(r"[。！？.!?]$", u.text):
            _flush()

    _flush()
    return chunks


# ── 通用双语分词、字符 Bigram 与动态 BM25 ────────────────────────────────────

_GENERIC_TOKENS = {
    # 英文通用词
    "for", "and", "the", "with", "from", "that", "this", "have", "will",
    "about", "into", "over", "after", "before", "what", "when", "where",
    "topic", "agenda", "item", "meeting", "discussion", "review", "update",
    # 中文通用词
    "关于", "以及", "及其", "进行", "开展", "讨论", "汇报", "分享", "同步",
    "方案", "问题", "情况", "工作", "事项", "议题", "主题", "环节", "内容",
    "部分", "相关", "目前", "接下来", "下面", "大家", "我们", "你们", "他们",
}

_TRANSITION_ROADSIGN_ZH = re.compile(
    r"(?:接下来|下面|现在|进入|开启|有请|开始|切到|转到|下一个|下一项|下一议题)"
)
_TRANSITION_ROADSIGN_EN = re.compile(
    r"\b(?:next|moving on|let'?s move|up next|switching to|turn to|start with|begin with)\b",
    re.IGNORECASE,
)


def extract_distinctive_tokens(text: str, *, lang: str = "zh") -> list[str]:
    """提取去除通用泛词后的双语区分性词元."""
    if not text:
        return []
    en_tokens = [
        tok.lower()
        for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9_\-\.]{1,}", text)
        if tok.lower() not in _GENERIC_TOKENS and not re.match(r"^\d+(?:\.\d+)*$", tok)
    ]
    if normalize_lang(lang) == "en":
        return list(dict.fromkeys(en_tokens))

    segments = re.split(r"[与及和的在向从对关于、，,·\-_/\\|\s:：\(\)（）【】]+", text)
    generic_cn = sorted((g for g in _GENERIC_TOKENS if len(g) >= 2 and not g.isascii()), key=len, reverse=True)
    generic_split_re = re.compile("|".join(re.escape(g) for g in generic_cn)) if generic_cn else None

    cn_tokens: list[str] = []
    for seg in segments:
        clean = re.sub(r"[A-Za-z0-9_\-\.\s:：\(\)（）【】]", "", seg)
        for chunk in re.findall(r"[\u4e00-\u9fa5]{2,}", clean):
            parts = generic_split_re.split(chunk) if generic_split_re else [chunk]
            for part in parts:
                if len(part) >= 2 and part not in _GENERIC_TOKENS:
                    cn_tokens.append(part)
    return list(dict.fromkeys(en_tokens + cn_tokens))


def _extract_subwords(tokens: list[str], *, lang: str = "zh") -> list[str]:
    """对无空格长中文词元提取通用 4-gram 滑窗子词，解决长标题整词过长导致口语不命中的问题."""
    if normalize_lang(lang) == "en":
        return []
    subwords: list[str] = []
    token_set = set(tokens)
    for tok in tokens:
        if len(tok) >= 6 and re.fullmatch(r"[\u4e00-\u9fa5]+", tok):
            for i in range(len(tok) - 3):
                sw = tok[i : i + 4]
                if sw not in token_set and sw not in _GENERIC_TOKENS:
                    subwords.append(sw)
    return list(dict.fromkeys(subwords))


def _tokenize_for_bm25(text: str, *, lang: str = "zh") -> list[str]:
    """生成整词(2x权重) + 字符 Bigram/N-gram(1x权重) 混合词袋."""
    tokens: list[str] = []
    distinctive = extract_distinctive_tokens(text, lang=lang)
    for tok in distinctive:
        tokens.append(tok)
        tokens.append(tok)  # 完整专名词双倍权重

    if normalize_lang(lang) == "en":
        # 英文补充 4-gram 词干片段以容忍轻微词形变化 (如 optimize / optimization)
        for tok in distinctive:
            if len(tok) >= 5:
                tokens.append(tok[:4])
        return tokens

    # 中文提取连续 2 字 Bigram 抗 ASR 同音错字与切词差异
    for chunk in re.findall(r"[\u4e00-\u9fa5]{2,}", text or ""):
        if chunk in _GENERIC_TOKENS:
            continue
        for i in range(len(chunk) - 1):
            bg = chunk[i : i + 2]
            if bg not in _GENERIC_TOKENS:
                tokens.append(bg)
    return tokens


def _compute_bm25_matrix(
    chunks: list[DiscussionBlock],
    items: list[AgendaItemParsed],
    *,
    lang: str = "zh",
    k1: float = 1.0,
    b: float = 0.4,
) -> list[list[float]]:
    """以当前会议微块为语料库，计算每个块对每个议题的饱和归一化 BM25 分 ([0, 3.0])."""
    n_docs = len(chunks)
    if n_docs == 0 or not items:
        return []

    doc_tokens = [_tokenize_for_bm25(c.content, lang=lang) for c in chunks]
    doc_tfs = [Counter(dt) for dt in doc_tokens]
    doc_lens = [len(dt) for dt in doc_tokens]
    avgdl = sum(doc_lens) / max(n_docs, 1)

    df: Counter[str] = Counter()
    for tf in doc_tfs:
        for term in tf:
            df[term] += 1

    if n_docs <= 3:
        idf = {term: 1.0 for term in df}
    else:
        idf = {
            term: math.log((n_docs - freq + 0.5) / (freq + 0.5) + 1.0)
            for term, freq in df.items()
        }

    queries = [_tokenize_for_bm25(it.title or "", lang=lang) for it in items]
    query_sets = [set(q) for q in queries]
    query_topic_df: Counter[str] = Counter()
    for qs in query_sets:
        for term in qs:
            query_topic_df[term] += 1

    matrix: list[list[float]] = []

    for i in range(n_docs):
        tf = doc_tfs[i]
        dl = doc_lens[i]
        row: list[float] = []
        for qs in query_sets:
            raw = 0.0
            for term in qs:
                f = tf.get(term, 0)
                if f == 0:
                    continue
                term_idf = idf.get(term, 0.0)
                denom = f + k1 * (1.0 - b + b * dl / max(avgdl, 1.0))
                # 跨议题共享词按 1 / topic_df 平滑降权，突出各议题独占核心词
                topic_weight = 1.0 / max(query_topic_df.get(term, 1), 1)
                raw += topic_weight * term_idf * (f * (k1 + 1.0)) / max(denom, 1e-9)
            # 饱和压缩至 [0, 3.0]
            norm_score = 3.0 * raw / (raw + 2.5) if raw > 0 else 0.0
            row.append(norm_score)
        matrix.append(row)

    return matrix


def _match_token(token: str, text: str) -> bool:
    if not token or not text:
        return False
    if re.match(r"^[A-Za-z0-9_\-\.]+$", token):
        return bool(re.search(rf"\b{re.escape(token)}\b", text, re.IGNORECASE))
    return token.lower() in text.lower()


# ── 统一多信号融合对齐引擎 ───────────────────────────────────────────────────

_NONE_BASELINE = 0.28
_PENALTY_ENTER_TOPIC = 0.10
_PENALTY_TO_NONE = float("inf")  # 真实场景下议题一旦开启，默认延续至下一个议题，不半途退回 None
_PENALTY_SWITCH_EASY = 0.12
_PENALTY_SWITCH_HARD = 0.38
_EVIDENCE_THRESHOLD = 0.45
_STRONG_EVIDENCE_THRESHOLD = 0.90
_MIN_TOPIC_CHARS = 50
_SHORT_DECISION_CHARS = 25
_SEM_FLOOR = 0.50
_OVERVIEW_GUARD_RE = re.compile(
    r"(?:今天有|以下|第一项|第二项|第三项|几个议题|主要议题|"
    r"\b(?:today we have|following topics|first topic|second topic)\b)",
    re.IGNORECASE,
)


def _align_chunks_with_viterbi(
    plan: AgendaPlan,
    chunks: list[DiscussionBlock],
    *,
    sim_matrix: list[list[float]] | None = None,
    lang: str = "zh",
) -> list[ValidAgendaItem]:
    """统一核心对齐器：融合精确锚点、BM25 与可选 Embedding 相对语义分 + Viterbi 全局解码."""
    if not plan or not plan.items or not chunks:
        return []

    lang_key = normalize_lang(lang)
    items = plan.items
    n_chunks = len(chunks)
    n_topics = len(items)
    none_state = n_topics
    n_states = n_topics + 1

    item_tokens = [extract_distinctive_tokens(it.title, lang=lang_key) for it in items]
    item_subwords = [_extract_subwords(toks, lang=lang_key) for toks in item_tokens]

    token_topic_df: Counter[str] = Counter()
    for toks in item_tokens:
        for tok in set(toks):
            token_topic_df[tok] += 1

    sub_topic_df: Counter[str] = Counter()
    for sws in item_subwords:
        for sw in set(sws):
            sub_topic_df[sw] += 1

    bm25_matrix = _compute_bm25_matrix(chunks, items, lang=lang_key)
    roadsign_re = _TRANSITION_ROADSIGN_EN if lang_key == "en" else _TRANSITION_ROADSIGN_ZH

    # 若有向量相似度矩阵，计算每个块的参考均值（单议题时取全场均值，多议题时取块内均值）
    has_sim = bool(sim_matrix) and len(sim_matrix) == n_chunks
    single_topic_mean = (
        sum(row[0] for row in sim_matrix) / n_chunks
        if has_sim and n_topics == 1
        else 0.0
    )

    # ── 第一层：纯粹的发射得分 Emit(i, state)，不掺杂路标与惯性 ───────────────
    emit = [[0.0] * n_states for _ in range(n_chunks)]

    for i, chunk in enumerate(chunks):
        chunk_sim_mean = (
            (single_topic_mean if n_topics == 1 else sum(sim_matrix[i]) / n_topics)
            if has_sim
            else 0.0
        )
        for j, it in enumerate(items):
            score = 0.0
            presenters = it.presenters or []
            presenter_hit = False

            # 1. 汇报人姓名强锚点 (仅格式 1 有真实姓名时触发)
            if chunk.is_named and presenters:
                for p in presenters:
                    if any(match_presenter_name(p, sp) >= 0.8 for sp in (chunk.speakers or [chunk.speaker])):
                        score += 1.5
                        presenter_hit = True
                        break

            # 2. 正文中点名汇报人 (格式 1/2/3 均生效)
            if not presenter_hit and presenters:
                if any(p and p in chunk.content for p in presenters):
                    score += 0.6

            # 3. 议题专有词与 4-gram 子词命中 (独占词 1.0，跨议题共享词 0.5/df)
            tok_score = sum(
                0.45 * (1.0 if (df := token_topic_df.get(tok, 1)) <= 1 else 0.5 / df)
                for tok in item_tokens[j]
                if _match_token(tok, chunk.content)
            )
            sub_score = sum(
                0.20 * (1.0 if (df := sub_topic_df.get(sw, 1)) <= 1 else 0.5 / df)
                for sw in item_subwords[j]
                if _match_token(sw, chunk.content)
            )
            score += min(1.2, tok_score) + min(0.6, sub_score)

            # 4. 动态 BM25 语义分归一化到 [0, 1.0]
            score += bm25_matrix[i][j] / 3.0

            # 5. Embedding 相对语义优势分 (0 ~ 1.2)，以 max(块均值, _SEM_FLOOR) 为基准防止低分闲聊假激活
            if has_sim:
                base_sim = max(chunk_sim_mean, _SEM_FLOOR)
                rel_sem = min(1.2, max(0.0, (sim_matrix[i][j] - base_sim) * 10.0))
                score += rel_sem

            emit[i][j] = score

        # 开场“报菜名”总览保护：若短开头块同时高分命中多个议题，归入 None 状态
        if (
            len(chunk.content) < 120
            and _OVERVIEW_GUARD_RE.search(chunk.content)
            and sum(1 for j in range(n_topics) if emit[i][j] >= _EVIDENCE_THRESHOLD) >= 2
        ):
            for j in range(n_topics):
                emit[i][j] = 0.0

        emit[i][none_state] = _NONE_BASELINE

    # ── 第二层：Viterbi 全局最优路径解码 ──────────────────────────────────────
    dp = [[float("-inf")] * n_states for _ in range(n_chunks)]
    back = [[0] * n_states for _ in range(n_chunks)]

    for s in range(n_states):
        dp[0][s] = emit[0][s]

    for i in range(1, n_chunks):
        speaker_changed = (
            bool(chunks[i].speaker)
            and bool(chunks[i - 1].speaker)
            and chunks[i].speaker != chunks[i - 1].speaker
        )
        has_roadsign = bool(roadsign_re.search(chunks[i].content))
        topic_switch_penalty = _PENALTY_SWITCH_EASY if (speaker_changed or has_roadsign) else _PENALTY_SWITCH_HARD

        for cur_s in range(n_states):
            best_val = float("-inf")
            best_prev = 0
            for prev_s in range(n_states):
                if prev_s == cur_s:
                    penalty = 0.0
                elif cur_s == none_state:
                    penalty = _PENALTY_TO_NONE
                elif prev_s == none_state:
                    penalty = _PENALTY_ENTER_TOPIC
                else:
                    penalty = topic_switch_penalty
                val = dp[i - 1][prev_s] - penalty
                if val > best_val:
                    best_val = val
                    best_prev = prev_s
            dp[i][cur_s] = best_val + emit[i][cur_s]
            back[i][cur_s] = best_prev

    path = [0] * n_chunks
    path[-1] = max(range(n_states), key=lambda s: dp[-1][s])
    for i in range(n_chunks - 1, 0, -1):
        path[i - 1] = back[i][path[i]]
    assigned: list[int | None] = [None if s == none_state else s for s in path]

    # 组装并按客观证据过滤未实质讨论的议题
    valid_agendas: list[ValidAgendaItem] = []
    for j, it in enumerate(items):
        matched_indices = [i for i, a in enumerate(assigned) if a == j]
        if not matched_indices:
            continue
        matched_blocks = [chunks[i] for i in matched_indices]
        total_chars = sum(len(b.content) for b in matched_blocks)
        max_emit = max(emit[i][j] for i in matched_indices)

        is_regular = total_chars >= _MIN_TOPIC_CHARS and max_emit >= _EVIDENCE_THRESHOLD
        is_short_strong = total_chars >= _SHORT_DECISION_CHARS and max_emit >= _STRONG_EVIDENCE_THRESHOLD
        if not (is_regular or is_short_strong):
            continue

        valid_agendas.append(
            ValidAgendaItem(
                seq=it.seq,
                title=it.title,
                presenters=list(it.presenters or []),
                start_index=min(matched_indices),
                end_index=max(matched_indices),
                matched_blocks=matched_blocks,
            )
        )

    # 按现场实际开讲时序排序（支持议题乱序）
    valid_agendas.sort(key=lambda a: a.start_index)
    logger.info(
        "[AGENDA_ALIGN] Viterbi统一对齐完成: 议题数=%d, 有效议题=%d, 微块=%d, embedding=%s",
        n_topics, len(valid_agendas), n_chunks, "on" if has_sim else "off",
    )
    return valid_agendas


def align_agenda_with_transcript(
    plan: AgendaPlan,
    transcript: str,
    *,
    lang: str = "zh",
    sim_matrix: list[list[float]] | None = None,
) -> list[ValidAgendaItem]:
    """同步对齐入口 (支持传入预计算的 sim_matrix；默认零网络调用走本地打分 + Viterbi)."""
    if not plan or not plan.items or not (transcript or "").strip():
        return []
    chunks = _build_semantic_chunks(transcript)
    return _align_chunks_with_viterbi(plan, chunks, sim_matrix=sim_matrix, lang=lang)


async def aalign_agenda_with_transcript(
    plan: AgendaPlan,
    transcript: str,
    *,
    lang: str = "zh",
    chunk_vecs: list[list[float]] | None = None,
) -> list[ValidAgendaItem]:
    """异步对齐入口：并发调用 .env 配置的 Embedding 模型计算相对语义，异常时自动降级."""
    if not plan or not plan.items or not (transcript or "").strip():
        return []
    chunks = _build_semantic_chunks(transcript)
    if not chunks:
        return []

    topic_texts = [
        f"{it.title}（{'、'.join(it.presenters)}）" if it.presenters else it.title
        for it in plan.items
    ]
    if chunk_vecs is not None and len(chunk_vecs) == len(chunks):
        topic_vecs = await aembed_texts(topic_texts)
    else:
        import asyncio
        c_texts = [c.content for c in chunks]
        chunk_vecs, topic_vecs = await asyncio.gather(
            aembed_texts(c_texts),
            aembed_texts(topic_texts),
        )

    sim_matrix = (
        cosine_similarity_matrix(chunk_vecs, topic_vecs)
        if chunk_vecs and topic_vecs
        else None
    )
    return _align_chunks_with_viterbi(plan, chunks, sim_matrix=sim_matrix, lang=lang)


# ── 打标实录构建 ─────────────────────────────────────────────────────────────


def _format_block(b: DiscussionBlock) -> str:
    sp = (b.speaker or "").strip()
    ts = (b.timestamp or "").strip()
    content = (b.content or "").strip()
    if sp and ts:
        return f"{sp} {ts}：{content}"
    if sp:
        return f"{sp}：{content}"
    return content


def build_tagged_transcript_with_head_tail(
    all_blocks: list[DiscussionBlock],
    valid_agendas: list[ValidAgendaItem],
) -> str:
    """按议题切片打标，保留开场背景、会末定调与中间未归类补充上下文（零静默丢弃）."""
    if not all_blocks:
        return ""
    if not valid_agendas:
        return "\n\n".join(_format_block(b) for b in all_blocks)

    matched_set = {
        b.index
        for a in valid_agendas
        for b in a.matched_blocks
    }
    if not matched_set:
        return "\n\n".join(_format_block(b) for b in all_blocks)

    min_start_idx = min(matched_set)
    max_end_idx = max(matched_set)

    parts: list[str] = []

    # 0. 有效议题清单
    checklist_lines = [
        f"{i + 1}. 议题：{a.title}（汇报人：{'、'.join(a.presenters) or '未指定'}）"
        for i, a in enumerate(valid_agendas)
    ]
    parts.append("【现场审定的有效议题清单】：\n" + "\n".join(checklist_lines))

    # 1. 头部保护
    head_blocks = [b for b in all_blocks if b.index < min_start_idx]
    if head_blocks:
        head_text = "\n\n".join(_format_block(b) for b in head_blocks).strip()
        if head_text:
            parts.append(f"【会议开场背景与主线脉络】：\n{head_text}")

    # 2. 各有效议题切片
    for i, a in enumerate(valid_agendas, 1):
        item_text = "\n\n".join(_format_block(b) for b in a.matched_blocks).strip()
        pres_str = "、".join(a.presenters) if a.presenters else "未指定"
        parts.append(
            f"════════════════════════════════════════\n"
            f"【议题 {i}：{a.title}】（汇报人：{pres_str}）\n"
            f"{item_text}"
        )

    # 3. 中间未归类补充上下文（零丢失兜底）
    mid_unassigned = [
        b for b in all_blocks
        if min_start_idx <= b.index <= max_end_idx and b.index not in matched_set
    ]
    if mid_unassigned:
        mid_text = "\n\n".join(_format_block(b) for b in mid_unassigned).strip()
        if mid_text:
            parts.append(f"════════════════════════════════════════\n【补充讨论与背景上下文】：\n{mid_text}")

    # 4. 尾部保护
    tail_blocks = [b for b in all_blocks if b.index > max_end_idx]
    if tail_blocks:
        tail_text = "\n\n".join(_format_block(b) for b in tail_blocks).strip()
        if tail_text:
            parts.append(f"════════════════════════════════════════\n【会末收尾与全场定调】：\n{tail_text}")

    return "\n\n".join(parts)


# ── 顶层纯算法调用接口 ───────────────────────────────────────────────────────


def process_agenda_for_minutes(
    transcript: str,
    agenda: AgendaPlan | dict[str, Any] | str = "",
    *,
    lang: str = "zh",
    sim_matrix: list[list[float]] | None = None,
) -> AgendaProcessResult:
    """同步入口：提取有效讨论议题并生成带头尾与兜底保护的打标实录."""
    t = (transcript or "").strip()
    if not t or (not agenda and agenda != 0):
        return AgendaProcessResult(
            has_valid_agenda=False,
            valid_agendas=[],
            tagged_transcript=transcript or "",
        )

    plan = ensure_agenda_plan(agenda, transcript=t)
    if not plan or not plan.items:
        return AgendaProcessResult(
            has_valid_agenda=False,
            valid_agendas=[],
            tagged_transcript=transcript or "",
        )

    chunks = _build_semantic_chunks(t)
    valid_agendas = _align_chunks_with_viterbi(plan, chunks, sim_matrix=sim_matrix, lang=lang)
    if not valid_agendas:
        logger.info("[AGENDA] 实录中未对齐到任何实质讨论的有效议题，降级为普通纪要")
        return AgendaProcessResult(
            has_valid_agenda=False,
            valid_agendas=[],
            tagged_transcript=transcript or "",
        )

    tagged = build_tagged_transcript_with_head_tail(chunks, valid_agendas)
    return AgendaProcessResult(
        has_valid_agenda=True,
        valid_agendas=valid_agendas,
        tagged_transcript=tagged,
    )


async def aprocess_agenda_for_minutes(
    transcript: str,
    agenda: AgendaPlan | dict[str, Any] | str = "",
    *,
    lang: str = "zh",
    chunk_vecs: list[list[float]] | None = None,
) -> AgendaProcessResult:
    """异步入口：使用 .env 配置的 Embedding 模型增强对齐，异常时自动无感降级."""
    t = (transcript or "").strip()
    if not t or (not agenda and agenda != 0):
        return AgendaProcessResult(
            has_valid_agenda=False,
            valid_agendas=[],
            tagged_transcript=transcript or "",
        )

    plan = ensure_agenda_plan(agenda, transcript=t)
    if not plan or not plan.items:
        return AgendaProcessResult(
            has_valid_agenda=False,
            valid_agendas=[],
            tagged_transcript=transcript or "",
        )

    chunks = _build_semantic_chunks(t)
    valid_agendas = await aalign_agenda_with_transcript(plan, t, lang=lang, chunk_vecs=chunk_vecs)
    if not valid_agendas:
        logger.info("[AGENDA] 实录中未对齐到任何实质讨论的有效议题，降级为普通纪要")
        return AgendaProcessResult(
            has_valid_agenda=False,
            valid_agendas=[],
            tagged_transcript=transcript or "",
        )

    tagged = build_tagged_transcript_with_head_tail(chunks, valid_agendas)
    return AgendaProcessResult(
        has_valid_agenda=True,
        valid_agendas=valid_agendas,
        tagged_transcript=tagged,
    )


def probe_valid_agendas(
    transcript: str,
    agenda: AgendaPlan | dict[str, Any] | str = "",
    *,
    lang: str = "zh",
) -> list[ValidAgendaItem]:
    """快速探测是否包含与会议转写实质对齐的有效讨论议题."""
    res = process_agenda_for_minutes(transcript, agenda, lang=lang)
    return res.valid_agendas if res.has_valid_agenda else []
