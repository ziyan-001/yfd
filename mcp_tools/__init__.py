# -*- coding: utf-8 -*-
"""MCP 确定性工具包：零配额、纯函数、可复现，结果不被提示词绕过。

每个工具是一个纯函数（输入 pydantic / 基础类型，输出 pydantic），
再由 mcp_server.py 用 FastMCP 注册为 MCP 工具。orchestrator 同进程直调这些函数，
同时 FastMCP 暴露满足「知识能力以 MCP / Skill 工具暴露」的验收口径（A.10 第 2 条）。
"""
