# -*- coding: utf-8 -*-
"""capture-mcp：本地触发性采集（截图 / 选中文字 / 剪贴板）+ 多选项交互 + 本地队列。

是《采集处理与日报生产Agent方案》§6.1 定义的本地常驻 MCP 服务，截图/剪贴板能力的唯一出口。
产出 Capture 入本地 SQLite 队列，由 capture-ingest skill 消费后转 RawItem 喂给 knowledge-review MCP。
"""
__version__ = "0.1.0"
