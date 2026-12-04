# -*- coding: utf-8 -*-
"""LLM Skill 基类：统一走 llm_client，统一降级契约透传。

每个具体 Skill = prompt 模板 + pydantic 输出契约 + 调 self._llm。
LLM 未配置 / 不可用时，_llm 返回降级 dict（含 suggested_state），子类直接透传即可，
不阻塞确定性链路（对齐 A.8）。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional, Type

from pydantic import BaseModel

import llm_client


class Skill(ABC):
    name: str = ""
    scene: str = "aux"  # clean / mask / aux → 降级时映射 suggested_state

    @abstractmethod
    def run(self, **kwargs: Any) -> dict[str, Any]:
        """子类实现：拼 prompt → 调 _llm → 返回 {available, card/..., usage} 或降级 dict。"""

    def _llm(
        self,
        prompt: str,
        schema: Optional[Type[BaseModel]] = None,
        system: str = "",
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        return llm_client.call_llm(
            prompt, response_schema=schema, system=system,
            temperature=temperature, scene=self.scene,
        )
