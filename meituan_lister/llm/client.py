"""最小依赖的 OpenAI 兼容 Chat Completions 客户端。"""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from meituan_lister.llm.config import LLMConfig


class LLMError(RuntimeError):
    """大模型调用失败。"""


class LLMAuthError(LLMError):
    """API Key/权限错误；本轮不应继续重试。"""


_DIRECT_MODE = False


def _env_proxy_configured() -> bool:
    return any(
        os.environ.get(name)
        for name in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
        )
    )


@dataclass(frozen=True)
class LLMResponse:
    content: str
    request_id: str = ""
    model: str = ""
    latency_ms: int = 0
    usage: dict[str, Any] | None = None


def _chat_url(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise LLMError("未配置大模型 Base URL。")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


class LLMClient:
    """同步 HTTP 请求放到线程池，避免阻塞 Playwright 事件循环。"""

    def __init__(
        self,
        config: LLMConfig,
        *,
        post_json: Callable[[str, dict[str, str], dict[str, Any], float], tuple[dict[str, Any], dict[str, str]]] | None = None,
    ) -> None:
        self.config = config
        self._post_json = post_json or self._default_post_json

    @property
    def configured(self) -> bool:
        return self.config.configured

    async def chat_json(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = 300,
        response_format: bool = True,
    ) -> LLMResponse:
        if not self.configured:
            raise LLMError("大模型未配置：请先设置 Base URL、模型和 API Key。")

        payload: dict[str, Any] = {
            "model": self.config.model,
            "temperature": self.config.temperature,
            "max_tokens": max_tokens,
            "messages": messages,
        }
        if response_format:
            payload["response_format"] = {"type": "json_object"}
        if self.config.reasoning_effort:
            payload["reasoning_effort"] = self.config.reasoning_effort

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.api_key}",
        }
        if self.config.auth_mode == "api-key":
            headers = {
                "Content-Type": "application/json",
                "api-key": self.config.api_key,
            }

        url = _chat_url(self.config.base_url)
        last_error: Exception | None = None
        for attempt in range(self.config.max_retries + 1):
            start = time.monotonic()
            try:
                body, response_headers = await asyncio.to_thread(
                    self._post_json,
                    url,
                    headers,
                    payload,
                    self.config.timeout_seconds,
                )
                latency_ms = int((time.monotonic() - start) * 1000)
                request_id = (
                    response_headers.get("x-request-id")
                    or response_headers.get("request-id")
                    or str(body.get("id", ""))
                )
                content = self._extract_content(body)
                return LLMResponse(
                    content=content,
                    request_id=request_id,
                    model=str(body.get("model", self.config.model)),
                    latency_ms=latency_ms,
                    usage=body.get("usage") if isinstance(body.get("usage"), dict) else None,
                )
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code in (401, 403):
                    raise LLMAuthError(f"大模型鉴权失败（HTTP {exc.code}）。") from exc
                if exc.code == 400 and response_format:
                    # 部分兼容服务不支持 response_format，降级重试一次。
                    payload.pop("response_format", None)
                    response_format = False
                    continue
                if exc.code != 429 and not 500 <= exc.code < 600:
                    raise LLMError(f"大模型请求失败（HTTP {exc.code}）。") from exc
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = exc
            except Exception as exc:  # noqa: BLE001
                last_error = exc

            if attempt < self.config.max_retries:
                await asyncio.sleep(min(4.0, 0.6 * (2**attempt)))

        raise LLMError(f"大模型请求失败：{type(last_error).__name__}: {last_error}")

    @staticmethod
    def _extract_content(body: dict[str, Any]) -> str:
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMError("大模型响应缺少 choices。")
        message = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            raise LLMError("大模型响应缺少文本内容。")
        return content.strip()

    @staticmethod
    def _default_post_json(
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout: float,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        global _DIRECT_MODE
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        def make_request() -> urllib.request.Request:
            # 失败的 Request 不能复用，直连回退时必须重新构造。
            return urllib.request.Request(
                url, data=data, headers=headers, method="POST"
            )

        direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if _DIRECT_MODE:
            body, headers_out = LLMClient._post_once(
                make_request(), timeout, opener=direct_opener
            )
        else:
            try:
                body, headers_out = LLMClient._post_once(
                    make_request(), timeout, opener=None
                )
            except urllib.error.HTTPError:
                raise
            except urllib.error.URLError:
                # Clash/TUN 等场景可能残留失效的 HTTP(S)_PROXY；代理连不上时直连重试。
                if not _env_proxy_configured():
                    raise
                body, headers_out = LLMClient._post_once(
                    make_request(), timeout, opener=direct_opener
                )
                _DIRECT_MODE = True
        if not isinstance(body, dict):
            raise LLMError("大模型响应不是 JSON 对象。")
        return body, headers_out

    @staticmethod
    def _post_once(
        request: urllib.request.Request,
        timeout: float,
        *,
        opener: urllib.request.OpenerDirector | None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        open_fn = opener.open if opener is not None else urllib.request.urlopen
        with open_fn(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
            headers_out = {key.lower(): value for key, value in response.headers.items()}
        return body, headers_out
