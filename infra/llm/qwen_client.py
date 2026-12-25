"""Qwen3 MEP `/predict` 流式客户端（适配 light）.

协议来源：AgentFlow/test_single_min.py。
- POST /predict?bId=&flowId=&uuId=
- CloudSOA-HMAC-SHA256 鉴权
- 请求体 data.stream=True
- 响应为 $@START_PREFIX@#{json}$@END_SUFFIX@# 分块
- partialText 增量 / finalText 结束
- Qwen3 思考内容为内联 <think>...</think>，这里在流式层过滤掉
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
import uuid as uuid_lib
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qsl, urlparse, urlunparse

import requests

logger = logging.getLogger("infra.llm.qwen")

START_TAG = "$@START_PREFIX@#"
END_TAG = "$@END_SUFFIX@#"
PLACEHOLDER_TEXT = "__last_word___"
NO_THINK_SUFFIX = "<think>\n\n</think>\n\n"
RETRYABLE_CODES = {"-1", "503", "-7"}


class QwenCallError(RuntimeError):
    """Qwen MEP 协议或业务错误。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = str(code or "")
        super().__init__(f"Qwen errorCode={self.code}: {message}")


def messages_to_chatml(messages: list[dict[str, Any]], *, no_think: bool = True) -> str:
    """Chat messages → Qwen3 裸 ChatML 单段 prompt。"""
    turns: list[str] = []
    for item in messages:
        role = str(item.get("role") or "user")
        content = str(item.get("content") or "").strip()
        if content:
            turns.append(f"<|im_start|>{role}\n{content}<|im_end|>")
    prompt = "\n".join(turns) + "\n<|im_start|>assistant\n"
    if no_think:
        prompt += NO_THINK_SUFFIX
    return prompt


class ThinkFilter:
    """流式过滤 <think>...</think> /  thinking...<｜end▁of▁thinking｜>。"""

    OPEN_TAGS = ("<think>", " thinking")
    CLOSE_TAGS = ("</think>", "<｜end▁of▁thinking｜>")

    def __init__(self) -> None:
        self.buf = ""
        self.in_think = False
        self.started = False

    @staticmethod
    def _max_prefix_suffix(text: str, tags: tuple[str, ...]) -> int:
        best = 0
        for tag in tags:
            for k in range(1, min(len(text), len(tag) - 1) + 1):
                if tag.startswith(text[-k:]):
                    best = max(best, k)
        return best

    def feed(self, text: str) -> str:
        self.buf += text
        out: list[str] = []

        while self.buf:
            if not self.in_think:
                stripped = False
                for tag in self.CLOSE_TAGS:
                    if self.buf.startswith(tag):
                        self.buf = self.buf[len(tag):]
                        stripped = True
                        break
                if stripped:
                    continue

            if self.in_think:
                idx = -1
                tag_len = 0
                for tag in self.CLOSE_TAGS:
                    i = self.buf.find(tag)
                    if i != -1 and (idx == -1 or i < idx):
                        idx = i
                        tag_len = len(tag)
                if idx == -1:
                    keep = self._max_prefix_suffix(self.buf, self.CLOSE_TAGS)
                    self.buf = self.buf[-keep:] if keep else ""
                    break
                self.buf = self.buf[idx + tag_len:]
                self.in_think = False
                continue

            idx = -1
            tag_len = 0
            for tag in self.OPEN_TAGS:
                i = self.buf.find(tag)
                if i != -1 and (idx == -1 or i < idx):
                    idx = i
                    tag_len = len(tag)
            if idx == -1:
                keep = self._max_prefix_suffix(self.buf, self.OPEN_TAGS)
                if keep:
                    out.append(self.buf[:-keep])
                    self.buf = self.buf[-keep:]
                else:
                    out.append(self.buf)
                    self.buf = ""
                break
            out.append(self.buf[:idx])
            self.buf = self.buf[idx + tag_len:]
            self.in_think = True

        result = "".join(out)
        if not self.started:
            result = result.lstrip()
            if result:
                self.started = True
        return result

    def flush(self) -> str:
        if self.in_think:
            self.buf = ""
            return ""
        text = self.buf
        self.buf = ""
        if not self.started:
            text = text.lstrip()
            if text:
                self.started = True
        return text


def _build_url(predict_url: str, bid: str, request_id: str) -> str:
    parsed = urlparse(predict_url)
    query = f"bId={bid}&flowId={bid}&uuId={request_id}"
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", query, ""))


def _calc_sign(payload: str, url: str, app_id: str, sign_key: str) -> tuple[int, str]:
    parsed = urlparse(url)
    path = parsed.path or "/predict"
    query_str = "&".join(f"{k}={v}" for k, v in parse_qsl(parsed.query))
    timestamp = int(time.time() * 1000)
    sign_str = (
        f"POST&{path}&{query_str}&{payload}"
        f"&appid={app_id}&timestamp={timestamp}"
    )
    sign = base64.b64encode(
        hmac.new(
            sign_key.encode("utf-8"),
            sign_str.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
    ).decode("utf-8")
    return timestamp, sign


def _build_payload(
    prompt: str,
    *,
    stream: bool,
    temperature: float,
    top_p: float,
    top_k: int,
    translocation_id: str,
) -> str:
    data = {
        "data": {
            "decodingPolicy": "sampling",
            "prompt": prompt,
            "stream": stream,
            "translocationId": translocation_id,
            "param": {
                "topp": float(top_p),
                "topkNum": int(top_k),
                "temperature": float(temperature),
            },
        }
    }
    return json.dumps(data, ensure_ascii=True)


def _post(
    *,
    predict_url: str,
    bid: str,
    app_id: str,
    sign_key: str,
    request_id: str,
    prompt: str,
    stream: bool,
    temperature: float,
    top_p: float,
    top_k: int,
    translocation_id: str,
    timeout: float,
) -> requests.Response:
    url = _build_url(predict_url, bid, request_id)
    payload = _build_payload(
        prompt,
        stream=stream,
        temperature=temperature,
        top_p=top_p,
        top_k=top_k,
        translocation_id=translocation_id,
    )
    timestamp, sign = _calc_sign(payload, url, app_id, sign_key)
    headers = {
        "Content-Type": "application/json",
        "Authorization": (
            f'CLOUDSOA-HMAC-SHA256 appid={app_id}, '
            f'timestamp={timestamp}, signature="{sign}"'
        ),
    }
    if stream:
        headers["Accept"] = "text/event-stream;charset=UTF-8"
    return requests.post(
        url,
        data=payload.encode("utf-8"),
        headers=headers,
        timeout=timeout,
        stream=stream,
    )


def _iter_blocks(response: requests.Response) -> Iterator[dict[str, Any]]:
    """增量解析 $@START_PREFIX@#{json}$@END_SUFFIX@# 块。"""
    buf = ""
    raw_all = ""
    yielded = 0
    try:
        for chunk in response.iter_content(chunk_size=4096):
            if not chunk:
                continue
            text = chunk.decode("utf-8", "ignore")
            raw_all += text
            buf += text
            while True:
                start = buf.find(START_TAG)
                if start < 0:
                    if len(buf) > len(START_TAG):
                        buf = buf[-len(START_TAG):]
                    break
                if start > 0:
                    buf = buf[start:]
                end = buf.find(END_TAG, len(START_TAG))
                if end < 0:
                    break
                payload = buf[len(START_TAG):end]
                buf = buf[end + len(END_TAG):]
                try:
                    block = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                code = str(block.get("errorCode") or "").strip()
                if code and code != "0":
                    raise QwenCallError(code, str(block.get("errorMsg") or ""))
                yielded += 1
                yield block
                if str(block.get("type") or "") == "finalText":
                    return

        # 服务端忽略 stream=True，直接返回普通 JSON 时兜底
        if yielded == 0:
            raw = raw_all.replace(START_TAG, "").replace(END_TAG, "").strip()
            if raw:
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    obj = None
                if isinstance(obj, dict):
                    text = str(obj.get("text") or "")
                    if text:
                        yield {"type": "finalText", "text": text}
    finally:
        response.close()


def _block_delta(block: dict[str, Any]) -> str:
    if str(block.get("type") or "") != "partialText":
        return ""
    text = str(block.get("text") or "")
    if not text or text == PLACEHOLDER_TEXT:
        return ""
    return text


def _backoff(attempt: int) -> None:
    time.sleep(min(1.0 * (2 ** attempt), 8.0))


def stream_qwen_sync(
    *,
    predict_url: str,
    bid: str,
    app_id: str,
    sign_key: str,
    messages: list[dict[str, Any]],
    temperature: float = 0.3,
    top_p: float = 1.0,
    top_k: int = 128,
    no_think: bool = True,
    uuid: str = "",
    translocation_id: str = "yw",
    timeout: float = 300.0,
    max_retries: int = 2,
) -> Iterator[str]:
    """流式调用 Qwen3，逐 delta 产出正文（已过滤思考内容）。"""
    if not sign_key:
        raise QwenCallError("config", "缺少 LLM_QWEN_SIGN_KEY 配置")

    prompt = messages_to_chatml(messages, no_think=no_think)
    request_id = (uuid or "").strip() or uuid_lib.uuid4().hex
    started = False

    for attempt in range(max_retries + 1):
        try:
            response = _post(
                predict_url=predict_url,
                bid=bid,
                app_id=app_id,
                sign_key=sign_key,
                request_id=request_id,
                prompt=prompt,
                stream=True,
                temperature=temperature,
                top_p=top_p,
                top_k=top_k,
                translocation_id=translocation_id,
                timeout=timeout,
            )
            response.raise_for_status()

            filt = ThinkFilter()
            partials = 0
            final_texts: list[str] = []
            for block in _iter_blocks(response):
                kind = str(block.get("type") or "")
                if kind == "partialText":
                    delta = _block_delta(block)
                    if delta:
                        partials += 1
                        filtered = filt.feed(delta)
                        if filtered:
                            started = True
                            yield filtered
                elif kind == "finalText":
                    text = str(block.get("text") or "")
                    if text and text != PLACEHOLDER_TEXT:
                        final_texts.append(text)

            tail = filt.flush()
            if tail:
                started = True
                yield tail

            if partials == 0 and final_texts:
                fallback = ThinkFilter()
                text = fallback.feed("".join(final_texts)) + fallback.flush()
                if text:
                    started = True
                    yield text
            return
        except QwenCallError as exc:
            if started or attempt >= max_retries or exc.code not in RETRYABLE_CODES:
                raise
            logger.warning("[QWEN] stream retry attempt=%d code=%s", attempt + 1, exc.code)
            _backoff(attempt)
        except (requests.RequestException, TimeoutError) as exc:
            if started or attempt >= max_retries:
                raise QwenCallError("-1", str(exc)) from exc
            logger.warning("[QWEN] stream retry attempt=%d err=%s", attempt + 1, exc)
            _backoff(attempt)


def complete_qwen_sync(
    *,
    predict_url: str,
    bid: str,
    app_id: str,
    sign_key: str,
    messages: list[dict[str, Any]],
    temperature: float = 0.3,
    top_p: float = 1.0,
    top_k: int = 128,
    no_think: bool = True,
    uuid: str = "",
    translocation_id: str = "yw",
    timeout: float = 300.0,
    max_retries: int = 2,
) -> str:
    """非流式调用 Qwen3，返回过滤思考后的完整正文。"""
    if not sign_key:
        raise QwenCallError("config", "缺少 LLM_QWEN_SIGN_KEY 配置")

    prompt = messages_to_chatml(messages, no_think=no_think)
    request_id = (uuid or "").strip() or uuid_lib.uuid4().hex

    for attempt in range(max_retries + 1):
        try:
            response = _post(
                predict_url=predict_url,
                bid=bid,
                app_id=app_id,
                sign_key=sign_key,
                request_id=request_id,
                prompt=prompt,
                stream=False,
                temperature=temperature,
                top_p=top_p,
                top_k=top_k,
                translocation_id=translocation_id,
                timeout=timeout,
            )
            response.raise_for_status()
            raw = response.content.decode("utf-8", "ignore")
            raw = raw.replace(START_TAG, "").replace(END_TAG, "").strip()
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                obj = None
            if isinstance(obj, dict):
                text = str(obj.get("text") or "")
            else:
                # 极端情况下服务端仍返回块流
                blocks: list[dict[str, Any]] = []
                rest = raw
                while START_TAG in rest:
                    start = rest.find(START_TAG)
                    end = rest.find(END_TAG, start)
                    if end < 0:
                        break
                    try:
                        blocks.append(json.loads(rest[start + len(START_TAG):end]))
                    except json.JSONDecodeError:
                        pass
                    rest = rest[end + len(END_TAG):]
                partials = "".join(_block_delta(b) for b in blocks)
                finals = "".join(
                    str(b.get("text") or "")
                    for b in blocks
                    if str(b.get("type") or "") == "finalText"
                )
                text = partials or finals
            filt = ThinkFilter()
            return filt.feed(text) + filt.flush()
        except QwenCallError as exc:
            if attempt >= max_retries or exc.code not in RETRYABLE_CODES:
                raise
            logger.warning("[QWEN] complete retry attempt=%d code=%s", attempt + 1, exc.code)
            _backoff(attempt)
        except (requests.RequestException, TimeoutError) as exc:
            if attempt >= max_retries:
                raise QwenCallError("-1", str(exc)) from exc
            logger.warning("[QWEN] complete retry attempt=%d err=%s", attempt + 1, exc)
            _backoff(attempt)

    raise QwenCallError("-1", "Qwen 调用超过最大重试次数")


__all__ = [
    "QwenCallError",
    "ThinkFilter",
    "complete_qwen_sync",
    "messages_to_chatml",
    "stream_qwen_sync",
]
