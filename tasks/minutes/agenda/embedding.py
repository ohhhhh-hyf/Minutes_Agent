"""轻量 Embedding 客户端：直接读取 .env 中的 KNOWLEDGE_EMBEDDING_* 与 SILICONFLOW_API_KEY 配置，
支持分批并发请求与超时/异常无感降级（零额外第三方依赖）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Sequence

logger = logging.getLogger("tasks.minutes.agenda.embedding")

_ENV_PATH = Path(__file__).resolve().parents[3] / ".env"
_DEFAULT_BATCH_SIZE = 32
_DEFAULT_TIMEOUT = 8.0


def _load_env_file() -> dict[str, str]:
    """兜底读取项目根目录 .env（当调用方未提前 load_dotenv 时生效）."""
    values: dict[str, str] = {}
    if not _ENV_PATH.is_file():
        return values
    try:
        for raw in _ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        return values
    return values


def _get_embedding_config() -> tuple[str, str, str] | None:
    """获取 (base_url, model, api_key)，未配置完整时返回 None."""
    file_env = _load_env_file()
    base_url = (
        os.getenv("KNOWLEDGE_EMBEDDING_BASE_URL")
        or file_env.get("KNOWLEDGE_EMBEDDING_BASE_URL")
        or ""
    ).strip()
    model = (
        os.getenv("KNOWLEDGE_EMBEDDING_MODEL")
        or file_env.get("KNOWLEDGE_EMBEDDING_MODEL")
        or ""
    ).strip()
    api_key = (
        os.getenv("SILICONFLOW_API_KEY")
        or file_env.get("SILICONFLOW_API_KEY")
        or os.getenv("LLM_API_KEY")
        or file_env.get("LLM_API_KEY")
        or ""
    ).strip()
    if not base_url or not model or not api_key:
        return None
    return base_url.rstrip("/") + "/embeddings", model, api_key


def _fetch_batch_sync(
    url: str,
    model: str,
    api_key: str,
    texts: Sequence[str],
    timeout: float = _DEFAULT_TIMEOUT,
) -> list[list[float]] | None:
    """同步请求单个批次的向量（供 asyncio.to_thread 并发调用）."""
    if not texts:
        return []
    payload = json.dumps({"model": model, "input": list(texts)}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            body = json.loads(resp.read().decode("utf-8"))
            items = sorted(body.get("data", []), key=lambda x: x.get("index", 0))
            if len(items) != len(texts):
                return None
            return [it["embedding"] for it in items]
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
        logger.warning("[AGENDA_EMBED] 向量请求降级 (%s: %s)", type(exc).__name__, exc)
        return None
    except Exception as exc:
        logger.warning("[AGENDA_EMBED] 向量请求异常降级 (%s: %s)", type(exc).__name__, exc)
        return None


async def aembed_texts(
    texts: Sequence[str],
    *,
    batch_size: int = _DEFAULT_BATCH_SIZE,
    timeout: float = _DEFAULT_TIMEOUT,
) -> list[list[float]] | None:
    """异步分批并发获取文本向量；配置缺失或任一批次失败时返回 None（触发无感降级）."""
    if not texts:
        return []
    cfg = _get_embedding_config()
    if cfg is None:
        return None
    url, model, api_key = cfg

    batches = [list(texts[i : i + batch_size]) for i in range(0, len(texts), batch_size)]
    results = await asyncio.gather(
        *(asyncio.to_thread(_fetch_batch_sync, url, model, api_key, b, timeout) for b in batches)
    )
    merged: list[list[float]] = []
    for res in results:
        if res is None:
            return None
        merged.extend(res)
    return merged


def cosine_similarity_matrix(
    chunk_vecs: Sequence[Sequence[float]],
    topic_vecs: Sequence[Sequence[float]],
) -> list[list[float]]:
    """计算微块与议题的余弦相似度矩阵 S[i][j]."""
    if not chunk_vecs or not topic_vecs:
        return []
    topic_norms = [math.sqrt(sum(x * x for x in tv)) or 1e-9 for tv in topic_vecs]
    matrix: list[list[float]] = []
    for cv in chunk_vecs:
        cn = math.sqrt(sum(x * x for x in cv)) or 1e-9
        row = [
            sum(a * b for a, b in zip(cv, tv)) / (cn * tn)
            for tv, tn in zip(topic_vecs, topic_norms)
        ]
        matrix.append(row)
    return matrix
