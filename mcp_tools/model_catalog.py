# -*- coding: utf-8 -*-
"""问经验可选模型目录（当前 Key 实测可用、具代表性的少量模型）。

只服务于「问经验」对话生成，不影响日报 / 提炼 / 适配等其他链路。
模型已通过当前网关实测（一次最小对话调用返回正常），避免把只“列出”
但实际不可用的模型暴露给用户。
"""
from __future__ import annotations

# 代表性模型：覆盖国内外主流厂商，兼顾速度、推理与长文分析
MODELS: list[dict] = [
    {"id": "deepseek-v4.1-flash", "label": "DeepSeek V4.1 Flash", "vendor": "DeepSeek",
     "tier": "fast", "note": "低延迟，中文问答与代码兼顾，默认"},
    {"id": "gpt-4.1-mini", "label": "GPT-4.1 mini", "vendor": "OpenAI",
     "tier": "fast", "note": "低延迟，通用问答均衡"},
    {"id": "qwen-plus", "label": "通义千问 Plus", "vendor": "阿里云",
     "tier": "fast", "note": "中文长文本与通用问答"},
    {"id": "deepseek-chat", "label": "DeepSeek Chat", "vendor": "DeepSeek",
     "tier": "fast", "note": "通用问答，复杂问题推理较慢"},
    {"id": "deepseek-v3", "label": "DeepSeek V3", "vendor": "DeepSeek",
     "tier": "reasoning", "note": "推理更强，适合复杂方案对比"},
    {"id": "glm-4", "label": "智谱 GLM-4", "vendor": "智谱",
     "tier": "general", "note": "中文理解与结构化表达"},
    {"id": "claude-3-5-sonnet-20240620", "label": "Claude 3.5 Sonnet",
     "vendor": "Anthropic", "tier": "reasoning", "note": "长文档分析与严谨推理"},
]

_IDS = {m["id"] for m in MODELS}


def is_supported(model_id: str) -> bool:
    return (model_id or "").strip() in _IDS


def default_model() -> str:
    """默认模型：优先当前配置（若在目录内），否则取目录第一个。"""
    try:
        import llm_client

        cfg = (llm_client.model_name() or "").strip()
    except Exception:  # noqa: BLE001
        cfg = ""
    if cfg in _IDS:
        return cfg
    return MODELS[0]["id"]


def list_models() -> dict:
    """返回给前端的目录 + 默认值。"""
    return {"default": default_model(), "models": [dict(m) for m in MODELS]}
