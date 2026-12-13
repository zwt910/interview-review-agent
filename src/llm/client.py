"""
大模型调用封装。

配置一律来自 config.llm_config，本模块不硬编码模型名/密钥。
日志只记录长度与耗时，不落盘完整 prompt / Key。

DeepSeek V4：思考模式默认开启；若不关闭，reasoning 易占满 max_tokens，
导致 content 为空。本产品结构化抽取默认关闭 thinking。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from functools import lru_cache
from typing import Any, Optional

from openai import AsyncOpenAI, OpenAI

from config.llm_config import LLMStage, get_llm_config, get_llm_config_for
from src.utils.request_context import with_ctx

logger = logging.getLogger(__name__)


def is_rate_limit_error(error: object) -> bool:
    status_code = getattr(error, "status_code", None)
    if status_code is None:
        status_code = getattr(getattr(error, "response", None), "status_code", None)
    if status_code == 429:
        return True
    text = str(error or "").casefold()
    return any(token in text for token in ("429", "too many requests", "rate limit"))


def _extract_message_text(message: Any) -> tuple[str, str, Optional[str]]:
    """返回 (content, reasoning_content, finish_reason 友好摘要)。"""
    content = (getattr(message, "content", None) or "").strip()
    reasoning = (getattr(message, "reasoning_content", None) or "").strip()
    return content, reasoning, None


class LLMClient:
    """同步 + 异步 chat completion 封装，内置重试。"""

    def __init__(self, config: Any = None):
        self.config = config or get_llm_config()
        if not self.config.api_key:
            logger.warning("API Key 未配置，调用大模型将会失败（请在设置中配置）")
        else:
            logger.info(
                "LLM 客户端就绪 model=%s base_url=%s key_len=%s thinking=%s",
                self.config.model,
                self.config.base_url,
                len(self.config.api_key),
                "enabled" if self.config.thinking_enabled else "disabled",
            )

        self._sync = OpenAI(
            api_key=self.config.api_key or "EMPTY",
            base_url=self.config.base_url,
            timeout=self.config.timeout,
            max_retries=0,
        )
        self._async = AsyncOpenAI(
            api_key=self.config.api_key or "EMPTY",
            base_url=self.config.base_url,
            timeout=self.config.timeout,
            max_retries=0,
        )

    def _build_kwargs(
        self,
        *,
        messages: list[dict],
        temperature: Optional[float],
        max_tokens: Optional[int],
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "max_tokens": max_tokens if max_tokens is not None else self.config.max_tokens,
        }
        # DeepSeek 思考模式：关闭时 temperature 才生效；开启时文档称 temperature 无效
        thinking_type = "enabled" if self.config.thinking_enabled else "disabled"
        kwargs["extra_body"] = {"thinking": {"type": thinking_type}}
        if not self.config.thinking_enabled:
            kwargs["temperature"] = (
                temperature if temperature is not None else self.config.temperature
            )
        elif self.config.reasoning_effort:
            kwargs["reasoning_effort"] = self.config.reasoning_effort
        return kwargs

    def _content_or_raise(self, resp: Any, *, attempt: int, elapsed: float, require_complete: bool = False) -> str:
        choice = resp.choices[0]
        message = choice.message
        content, reasoning, _ = _extract_message_text(message)
        finish = getattr(choice, "finish_reason", None)
        usage = getattr(resp, "usage", None)
        usage_info = ""
        if usage is not None:
            usage_info = (
                f" prompt_tokens={getattr(usage, 'prompt_tokens', '?')}"
                f" completion_tokens={getattr(usage, 'completion_tokens', '?')}"
            )

        if require_complete and finish == "length":
            raise RuntimeError("模型输出达到长度上限，文稿未整理完整")

        if content:
            logger.info(
                with_ctx(
                    "LLM 成功 attempt=%s reply_chars=%s reasoning_chars=%s finish=%s elapsed=%.2fs%s"
                ),
                attempt,
                len(content),
                len(reasoning),
                finish,
                elapsed,
                usage_info,
            )
            return content

        # content 空：常见于思考模式占满 token
        hint = ""
        if reasoning:
            hint = (
                f"；已产生思考链 reasoning_chars={len(reasoning)}，"
                "请增大 LLM_MAX_TOKENS 或设置 LLM_THINKING=false"
            )
        elif finish == "length":
            hint = "；finish_reason=length，输出被截断，请增大 LLM_MAX_TOKENS"
        logger.warning(
            with_ctx(
                "LLM 返回空 content attempt=%s finish=%s reasoning_chars=%s elapsed=%.2fs%s%s"
            ),
            attempt,
            finish,
            len(reasoning),
            elapsed,
            usage_info,
            hint,
        )
        raise RuntimeError(f"模型返回空内容{hint}")

    def _format_call_error(self, last_err: Optional[Exception]) -> str:
        if not (self.config.api_key or "").strip():
            return "请先在设置中配置 API Key（侧边栏底部「设置」）"
        msg = str(last_err or "")
        low = msg.lower()
        if "401" in msg or "unauthorized" in low or "authentication" in low:
            return "API Key 无效或未授权，请到侧边栏底部「设置」检查后重试"
        return f"LLM 调用失败（已重试 {self.config.max_retries} 次）: {last_err}"

    def _ensure_api_key(self) -> None:
        if not (self.config.api_key or "").strip():
            raise RuntimeError("请先在设置中配置 API Key（侧边栏底部「设置」）")

    def chat(
        self,
        prompt: str,
        *,
        system: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        require_complete: bool = False,
    ) -> str:
        self._ensure_api_key()
        last_err: Optional[Exception] = None
        prompt_len = len(prompt or "")
        for attempt in range(1, self.config.max_retries + 1):
            started = time.perf_counter()
            try:
                messages = []
                if system:
                    messages.append({"role": "system", "content": system})
                messages.append({"role": "user", "content": prompt})
                logger.info(
                    with_ctx(
                        "LLM sync 请求 attempt=%s/%s model=%s prompt_chars=%s thinking=%s"
                    ),
                    attempt,
                    self.config.max_retries,
                    self.config.model,
                    prompt_len,
                    self.config.thinking_enabled,
                )
                resp = self._sync.chat.completions.create(
                    **self._build_kwargs(
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                )
                return self._content_or_raise(
                    resp, attempt=attempt, elapsed=time.perf_counter() - started,
                    require_complete=require_complete,
                )
            except Exception as e:
                last_err = e
                elapsed = time.perf_counter() - started
                logger.warning(
                    with_ctx("LLM sync 失败 attempt=%s/%s elapsed=%.2fs err=%s"),
                    attempt,
                    self.config.max_retries,
                    elapsed,
                    e,
                )
                if attempt < self.config.max_retries:
                    time.sleep(min(2 ** attempt, 8))
        raise RuntimeError(self._format_call_error(last_err))

    async def achat(
        self,
        prompt: str,
        *,
        system: Optional[str] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        on_rate_limit: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> str:
        self._ensure_api_key()
        last_err: Optional[Exception] = None
        prompt_len = len(prompt or "")
        rate_limit_notified = False
        for attempt in range(1, self.config.max_retries + 1):
            started = time.perf_counter()
            try:
                messages = []
                if system:
                    messages.append({"role": "system", "content": system})
                messages.append({"role": "user", "content": prompt})
                logger.info(
                    with_ctx(
                        "LLM async 请求 attempt=%s/%s model=%s prompt_chars=%s thinking=%s"
                    ),
                    attempt,
                    self.config.max_retries,
                    self.config.model,
                    prompt_len,
                    self.config.thinking_enabled,
                )
                resp = await self._async.chat.completions.create(
                    **self._build_kwargs(
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                )
                return self._content_or_raise(
                    resp, attempt=attempt, elapsed=time.perf_counter() - started
                )
            except Exception as e:
                last_err = e
                elapsed = time.perf_counter() - started
                logger.warning(
                    with_ctx("LLM async 失败 attempt=%s/%s elapsed=%.2fs err=%s"),
                    attempt,
                    self.config.max_retries,
                    elapsed,
                    e,
                )
                if (
                    on_rate_limit is not None
                    and not rate_limit_notified
                    and is_rate_limit_error(e)
                ):
                    rate_limit_notified = True
                    try:
                        await on_rate_limit()
                    except Exception:
                        logger.exception("立即降低分析并发失败")
                if attempt < self.config.max_retries:
                    await asyncio.sleep(min(2 ** attempt, 8))
        raise RuntimeError(self._format_call_error(last_err))


@lru_cache
def get_llm_client() -> LLMClient:
    return LLMClient()


@lru_cache
def get_llm_client_for(stage: LLMStage) -> LLMClient:
    """按 FR 阶段取独立配置的客户端。"""
    return LLMClient(get_llm_config_for(stage))
