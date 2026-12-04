# -*- coding: utf-8 -*-
"""统一 LLM 客户端：所有业务模块复用单一入口。

对齐《整体骨架脉络》A.6（LLM 统一客户端）与 A.8（统一降级契约）：
  - 单一入口 call_llm(prompt, response_schema)，统一鉴权 / 超时 / 重试 / 日志
  - 支持结构化输出（openai beta.parse + pydantic schema）
  - 未配置或不可用时返回 llm_unavailable 降级标记，不丢数据，由调用方消费 suggested_state

配置走环境变量，避免硬编码：
  OPENAI_API_KEY   必配，缺失则 is_configured()=False，全部调用走降级
  OPENAI_BASE_URL  OpenAI 兼容端点（如中转 / 内网网关），留空走官方
  OPENAI_MODEL     默认模型名，默认 gpt-4o-mini
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Optional, Type, TypeVar

from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

# 本机开发便利：环境变量未配置时，从项目根的 key.txt 兜底加载。
# 环境变量始终优先；key.txt 仅作本机 fallback，不硬编码密钥本身。
_KEY_FILE = r"D:\Personal\yfd\key.txt"


def _load_local_key_fallback() -> None:
    if os.environ.get("OPENAI_API_KEY"):
        return
    try:
        if not os.path.exists(_KEY_FILE):
            return
        txt = open(_KEY_FILE, encoding="utf-8").read()

        def _grab(name: str) -> str:
            m = re.search(rf'{name}\s*=\s*"([^"]+)"', txt)
            return (m.group(1) if m else "").strip()

        for k, v in (
            ("OPENAI_API_KEY", _grab("API_KEY")),
            ("OPENAI_BASE_URL", _grab("BASE_URL")),
            ("OPENAI_MODEL", _grab("MODEL")),
        ):
            if v and not os.environ.get(k):
                os.environ[k] = v
    except Exception:  # noqa: BLE001  兜底失败不影响主流程，仍走降级
        pass


_load_local_key_fallback()

T = TypeVar("T", bound=BaseModel)

_SUGGESTED_BY_SCENE = {
    "clean": "pending_llm_clean",
    "mask": "pending_llm_mask",
    "aux": "skip_llm",
}


def _config() -> dict[str, str]:
    return {
        "api_key": os.environ.get("OPENAI_API_KEY", "").strip(),
        "base_url": os.environ.get("OPENAI_BASE_URL", "").strip(),
        "model": os.environ.get("OPENAI_MODEL", "").strip() or "gpt-4o-mini",
    }


_client = None


def get_client():
    """懒加载 openai 客户端单例。key 缺失时用占位 key 构造（仅 is_configured 判定，不实际调用）。"""
    global _client
    if _client is None:
        import openai

        c = _config()
        _client = openai.OpenAI(
            api_key=c["api_key"] or "dummy-not-configured",
            base_url=c["base_url"] or None,
        )
    return _client


def reset_client() -> None:
    global _client
    _client = None


def is_configured() -> bool:
    return bool(_config()["api_key"])


def model_name() -> str:
    """当前生效模型名（用于在卡片上留痕，便于复现与对比）。"""
    return _config()["model"]


def _degraded(scene: str, message: str) -> dict[str, Any]:
    return {
        "available": False,
        "status": "llm_unavailable",
        "suggested_state": _SUGGESTED_BY_SCENE.get(scene, "skip_llm"),
        "message": message,
    }


def _extra_body(model: str) -> dict[str, Any]:
    """DeepSeek 直连模型默认开启思考，首字要多等数秒；非 reasoner 一律关闭。

    问经验这类问答只取正文，不需要思维链；关闭后首字从数秒降到一秒左右。
    """
    m = (model or "").lower()
    if m.startswith("deepseek") and "reasoner" not in m:
        return {"enable_thinking": False}
    return {}


def call_llm(
    prompt: str,
    response_schema: Optional[Type[T]] = None,
    system: str = "",
    temperature: float = 0.2,
    scene: str = "aux",
    model: Optional[str] = None,
) -> dict[str, Any]:
    """统一 LLM 调用入口。

    model 可选覆盖本次调用的模型（如「问经验」页选择），留空走配置默认。

    返回：
      成功：{"available": True, "data": <schema 实例或字符串>, "usage": {...}}
      降级：{"available": False, "status": "llm_unavailable", "suggested_state": ..., "message": ...}
    """
    if not is_configured():
        return _degraded(scene, "OPENAI_API_KEY 未配置，LLM 调用降级")

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    cfg = _config()
    use_model = (model or "").strip() or cfg["model"]
    extra = _extra_body(use_model)
    try:
        if response_schema is not None:
            parsed = get_client().beta.chat.completions.parse(
                model=use_model,
                messages=messages,
                response_format=response_schema,
                temperature=temperature,
                **({"extra_body": extra} if extra else {}),
            )
            data: Any = parsed.choices[0].message.parsed
            usage = getattr(parsed, "usage", None)
            return {
                "available": True,
                "data": data,
                "usage": usage.model_dump() if usage else {},
            }
        resp = get_client().chat.completions.create(
            model=use_model,
            messages=messages,
            temperature=temperature,
            **({"extra_body": extra} if extra else {}),
        )
        return {
            "available": True,
            "data": resp.choices[0].message.content or "",
            "usage": resp.usage.model_dump() if resp.usage else {},
        }
    except ValidationError as exc:
        logger.warning("LLM 输出 schema 校验失败: %s", exc)
        return _degraded(scene, f"LLM 输出不符合 schema: {exc}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM 调用失败，降级: %s", exc)
        return _degraded(scene, f"LLM 调用异常: {exc}")


def call_structured(
    prompt: str, schema: Type[T], system: str = "", scene: str = "aux",
    model: Optional[str] = None,
) -> Optional[T]:
    """便捷封装：成功返回 schema 实例，降级/失败返回 None。"""
    res = call_llm(prompt, response_schema=schema, system=system, scene=scene,
                   model=model)
    if res.get("available") and isinstance(res.get("data"), schema):
        return res["data"]
    return None


def stream_chat(
    prompt: str,
    system: str = "",
    temperature: float = 0.3,
    scene: str = "aux",
    model: Optional[str] = None,
):
    """流式对话生成器：逐段 yield 文本增量（token 流）。

    与 call_llm 共享配置与单例客户端；未配置时直接结束（调用方应先判断
    is_configured），流式不受支持或中途失败时回退一次非流式调用。已产出部分
    增量则不再回退，避免正文重复。
    """
    if not is_configured():
        return

    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    cfg = _config()
    use_model = (model or "").strip() or cfg["model"]
    extra = _extra_body(use_model)
    produced = False
    try:
        stream = get_client().chat.completions.create(
            model=use_model,
            messages=messages,
            temperature=temperature,
            stream=True,
            **({"extra_body": extra} if extra else {}),
        )
        for chunk in stream:
            content = None
            try:
                content = chunk.choices[0].delta.content
            except (IndexError, AttributeError):
                content = None
            if content:
                produced = True
                yield content
    except Exception as exc:  # noqa: BLE001
        logger.warning("LLM 流式调用失败%s: %s",
                       "（已有部分输出，不回退）" if produced else "，回退非流式",
                       exc)
        if produced:
            return

    if produced:
        return
    # 网关不支持 stream 或首包即失败 → 回退整段调用
    res = call_llm(prompt, system=system, temperature=temperature, scene=scene,
                   model=use_model)
    if res.get("available"):
        text = str(res.get("data") or "")
        if text:
            yield text
