"""DeepSeek vision, web search, and answer selection for the WeRead quiz."""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
import re
import time
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol, TypeVar


API_URL = "https://api.deepseek.com/responses"
SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
DEFAULT_MODEL = "deepseek-flash"
MAX_IMAGE_BYTES = 15 * 1024 * 1024
SUPPORTED_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif"}
LOGGER = logging.getLogger("weread_quiz")
_T = TypeVar("_T")


class CancellationEvent(Protocol):
    def is_set(self) -> bool: ...


class AnalysisCancelled(Exception):
    """The screen or session changed; this result must no longer be used."""


class ApiTimeoutError(TimeoutError):
    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(f"{_stage_label(stage)}超时，本题已停止分析。")


class ApiRequestError(RuntimeError):
    def __init__(self, message: str, *, stage: str = "", status: int | None = None):
        self.stage = stage
        self.status = status
        super().__init__(message)


def _stage_label(stage: str) -> str:
    return {"vision": "识题", "search": "搜索", "decision": "答案判断"}.get(stage, "请求")


def _check_active(deadline: float, cancel_event: CancellationEvent | None,
                  stage: str, *, minimum_remaining: float = 0) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise AnalysisCancelled("画面或会话已变化，已丢弃本题分析。")
    if deadline - time.monotonic() <= minimum_remaining:
        raise ApiTimeoutError(stage)


def _run_stage(stage: str, deadline: float, cancel_event: CancellationEvent | None,
               operation: Callable[[], _T], *, request_id: str | int | None = None) -> _T:
    started = time.monotonic()
    try:
        _check_active(deadline, cancel_event, stage, minimum_remaining=0.5)
        LOGGER.info("API stage started stage=%s remaining=%.2fs job=%s", stage, deadline - started, request_id)
        result = operation()
        _check_active(deadline, cancel_event, stage)
    except AnalysisCancelled:
        LOGGER.info("API stage cancelled stage=%s elapsed=%.2fs job=%s",
                    stage, time.monotonic() - started, request_id)
        raise
    except Exception as exc:
        # Do not log exception text, response bodies, headers, or request payloads.
        LOGGER.warning("API stage failed stage=%s elapsed=%.2fs error_type=%s http_status=%s job=%s",
                       stage, time.monotonic() - started, type(exc).__name__, getattr(exc, "status", None), request_id)
        if isinstance(exc, TimeoutError):
            raise ApiTimeoutError(stage) from exc
        if isinstance(exc, ApiRequestError):
            exc.stage = stage
            raise
        raise ApiRequestError(f"{_stage_label(stage)}失败（{type(exc).__name__}）。", stage=stage) from exc
    if stage == "search" and isinstance(result, list):
        LOGGER.info("Search completed results=%d elapsed=%.2fs job=%s", len(result), time.monotonic() - started, request_id)
    else:
        LOGGER.info("%s completed elapsed=%.2fs job=%s", stage.capitalize(), time.monotonic() - started, request_id)
    return result

VISION_PROMPT = """读取微信读书截图中当前一道题及从上到下的全部选项。选项可能是单字、笔画或符号，尤其要分清“一、二、三”。
只返回 JSON 对象，格式为 {"question":"题干", "options":["第一项","第二项"], "search_query":"用于搜索答案的简短中文关键词"}。
填空题的 search_query 应包含空格前后的字和“填空”或“成语”。看不清题干或选项时，对应字段留空；不要编造。"""

QUICK_PROMPT = """这是限时 12 秒的选择题。根据题干、选项和已搜索到的网页摘要，判断从上到下第几个选项正确。
只返回 JSON 对象，格式为 {"answer_index":2}。answer_index 必须是整数，表示从上到下的选项序号。
搜索结果不足以判断时返回 {"answer_index":0}。不要添加解释、其他字段或猜测不存在的选项。"""

DETAIL_PROMPT = """根据已识别题目和网页搜索摘要给出建议。若证据不足，明确写无法判断。
严格按四行输出：
题目：<题干>
选项：<从上到下的选项>
建议：<第几个选项及原文，或无法判断>
依据：<一句话解释搜索证据>"""


@dataclass(frozen=True)
class QuizResult:
    question: str
    options: tuple[str, ...]
    answer_text: str
    answer_index: int | None = None
    details: str = ""
    duplicate: bool = False
    failure_reason: str = ""


def _parse_quick_answer(text: str, option_count: int) -> tuple[int | None, str, str]:
    """Accept a structured index or an unambiguous legacy label, never an embedded number."""
    value = unicodedata.normalize("NFKC", text).strip()
    fence = re.fullmatch(r"```(?:json)?\s*\n?([\s\S]*?)\s*```", value, re.IGNORECASE)
    if fence:
        value = fence.group(1).strip()
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and set(parsed) == {"answer_index"} and type(parsed["answer_index"]) is int:
        index, response_format = parsed["answer_index"], "json"
    elif type(parsed) is int:
        index, response_format = parsed, "number"
    else:
        if value in ("无法判断", "证据不足"):
            return None, "model_abstained", "abstain"
        match = re.fullmatch(r"(?:(?:正确答案|答案|建议|选项)\s*[:：]?\s*)?"
                             r"(?:第\s*(\d+)\s*(?:个选项|选项|项)|(\d+))[。.!！]?", value)
        if not match:
            return None, "invalid_format", "unknown"
        index, response_format = int(match.group(1) or match.group(2)), "labelled"
    if index == 0:
        return None, "model_abstained", response_format
    if not 1 <= index <= option_count:
        return None, "out_of_range", response_format
    return index, "", response_format


def _failure_result(stem: str, options: tuple[str, ...], reason: str,
                    request_id: str | int | None) -> QuizResult:
    labels = {"unreadable_question": "题目未识清", "unreadable_options": "选项未识清",
              "no_search_results": "未搜到有效结果", "model_abstained": "证据不足",
              "invalid_format": "答案解析失败", "out_of_range": "答案序号越界"}
    LOGGER.info("Question unresolved job=%s reason=%s option_count=%d", request_id, reason, len(options))
    return QuizResult(stem, options, labels[reason], failure_reason=reason)


def question_key(question: str, options: tuple[str, ...]) -> str:
    """Normalize OCR whitespace and punctuation to avoid searching one question twice."""
    return re.sub(r"[\W_]+", "", question, flags=re.UNICODE) + "|" + "|".join(options)


def image_data_url(path: str | Path) -> str:
    image_path = Path(path)
    raw = image_path.read_bytes()
    if not raw:
        raise ValueError("截图文件是空的。")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("截图超过 15 MB，请裁剪到当前题目后重试。")
    mime = mimetypes.guess_type(image_path.name)[0]
    if mime not in SUPPORTED_TYPES:
        raise ValueError("只支持 PNG、JPEG、WEBP 或 GIF 截图。")
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def extract_text(response: dict) -> str:
    parts: list[str] = []
    for item in response.get("output", []):
        if item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if content.get("type") == "output_text" and isinstance(content.get("text"), str):
                parts.append(content["text"])
    result = "\n".join(parts).strip()
    if not result:
        raise RuntimeError("模型没有返回可显示的文字，请稍后重试。")
    return result


def _post_json(url: str, payload: dict, api_key: str, deadline: float) -> dict:
    remaining = deadline - time.monotonic()
    if remaining < 0.5:
        raise TimeoutError("本题剩余时间不足，已停止请求。")
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=remaining) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        # The body may echo sensitive request data; retain only the HTTP status.
        exc.close()
        raise ApiRequestError(f"DeepSeek 接口返回 HTTP {exc.code}。", status=exc.code) from exc
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise TimeoutError("DeepSeek 请求超时。") from exc
        raise ApiRequestError("无法连接 DeepSeek 接口。") from exc


def _read_question(image_url: str, api_key: str, model: str, deadline: float) -> dict:
    response = _post_json(API_URL, {
        "model": model,
        "input": [{"role": "user", "content": [
            {"type": "input_text", "text": VISION_PROMPT},
            {"type": "input_image", "image_url": image_url, "detail": "high"},
        ]}],
        "reasoning": {"effort": "none"},
        "text": {"format": {"type": "json_object"}},
        "max_output_tokens": 300,
    }, api_key, deadline)
    try:
        parsed = json.loads(extract_text(response))
    except json.JSONDecodeError as exc:
        raise RuntimeError("DeepSeek 没有返回可解析的题目 JSON。") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("DeepSeek 返回的题目格式不正确。")
    return parsed


def _search_evidence(question: dict, api_key: str, deadline: float) -> list[dict]:
    query = str(question.get("search_query") or question.get("question") or "").strip()[:128]
    if not query:
        return []
    data = _post_json(SEARCH_URL, {"query": query, "count": 3, "need_content": False}, api_key, deadline)
    results = data.get("results", [])
    return [item for item in results if isinstance(item, dict) and item.get("snippet")]


def analyze_image(
    path: str | Path, *, api_key: str, model: str = DEFAULT_MODEL,
    timeout: float = 25, quick: bool = False, seen_questions: set[str] | None = None,
    bypass_duplicate: bool = False, cancel_event: CancellationEvent | None = None,
    request_id: str | int | None = None,
) -> QuizResult:
    if not api_key.strip():
        raise ValueError("请先在程序中保存 DeepSeek API 密钥。")
    if model.strip() != DEFAULT_MODEL:
        raise ValueError("当前识图流程只支持 deepseek-flash，请把模型改回 deepseek-flash。")
    deadline = time.monotonic() + timeout
    image_url = image_data_url(path)
    question = _run_stage("vision", deadline, cancel_event,
                          lambda: _read_question(image_url, api_key, model, deadline), request_id=request_id)
    stem = str(question.get("question") or "").strip()
    options = question.get("options")
    if not stem:
        return _failure_result(stem, (), "unreadable_question", request_id)
    if not isinstance(options, list) or not 2 <= len(options) <= 4:
        return _failure_result(stem, (), "unreadable_options", request_id)
    options = [str(option).strip() for option in options]
    if any(not option for option in options):
        return _failure_result(stem, tuple(options), "unreadable_options", request_id)
    options_tuple = tuple(options)
    key = question_key(stem, options_tuple)
    if seen_questions is not None:
        if not bypass_duplicate and key in seen_questions:
            return QuizResult(stem, options_tuple, "", duplicate=True)

    def complete(result: QuizResult) -> QuizResult:
        _check_active(deadline, cancel_event, "decision")
        if seen_questions is not None and result.failure_reason not in ("invalid_format", "out_of_range"):
            seen_questions.add(key)
        return result

    results = _run_stage("search", deadline, cancel_event,
                         lambda: _search_evidence(question, api_key, deadline), request_id=request_id)
    if not results:
        return complete(_failure_result(stem, options_tuple, "no_search_results", request_id))
    evidence = [{"title": str(item.get("title", ""))[:120],
                 "snippet": str(item.get("snippet", ""))[:350],
                 "url": str(item.get("url", ""))}
                for item in results[:3]]

    def decide() -> str:
        payload = {
            "model": model,
            "input": [{"role": "user", "content": [{"type": "input_text", "text":
                (QUICK_PROMPT if quick else DETAIL_PROMPT) + "\n题目和搜索结果：\n" +
                json.dumps({"question": stem, "options": options, "search_results": evidence}, ensure_ascii=False)
            }]}],
            "reasoning": {"effort": "none"},
            "max_output_tokens": 80 if quick else 350,
        }
        if quick:
            payload["text"] = {"format": {"type": "json_object"}}
        response = _post_json(API_URL, payload, api_key, deadline)
        return extract_text(response)

    answer = _run_stage("decision", deadline, cancel_event, decide, request_id=request_id)
    if quick:
        index, reason, response_format = _parse_quick_answer(answer, len(options))
        # Log only classification and counts, never raw model output or credentials.
        LOGGER.info("Decision parsed job=%s format=%s index=%s reason=%s output_chars=%d option_count=%d",
                    request_id, response_format, index, reason or "answered", len(answer), len(options))
        if reason:
            return complete(_failure_result(stem, options_tuple, reason, request_id))
        return complete(QuizResult(stem, options_tuple, options[index - 1], index))
    sources = [item["url"] for item in evidence if item["url"].startswith(("https://", "http://"))]
    details = answer + ("\n搜索来源：\n" + "\n".join(sources) if sources else "")
    match = re.search(r"建议：第\s*([1-4])\s*个?选项", answer)
    index = int(match.group(1)) if match and int(match.group(1)) <= len(options) else None
    return complete(QuizResult(stem, options_tuple, options[index - 1] if index else "无法判断",
                               index, details))
