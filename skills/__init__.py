# -*- coding: utf-8 -*-
"""LLM Skill 层：配额受控的残差项处理，统一走 llm_client.call_llm。

对齐《审核Agent方案》§十二 12.2：每个 Skill = prompt 模板 + pydantic 输出契约 + 调 call_llm。
LLM 未配置时返回降级（suggested_state 由 scene 决定），不阻塞确定性链路。
"""
