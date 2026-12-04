# -*- coding: utf-8 -*-
"""capture-mcp 数据模型，对齐《采集处理与日报生产Agent方案》§3.1 Capture。"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class CaptureStatus(str, Enum):
    RAW = "raw"              # 未处理
    PROCESSED = "processed"  # 已转碎片入库
    DISCARDED = "discarded"  # 用户丢弃或规则过滤


class SourceType(str, Enum):
    MANUAL = "manual"
    CLIPBOARD_TEXT = "clipboard_text"
    CLIPBOARD_IMAGE = "clipboard_image"
    FEISHU_IM = "feishu_im"
    FEISHU_DOC = "feishu_doc"
    FEISHU_CALENDAR = "feishu_calendar"
    FILE_IMPORT = "file_import"


class UserIntent(str, Enum):
    NONE = "none"          # 未选择
    ADD_KB = "add_kb"      # 加入知识库
    SAVE_IMAGE = "save_image"  # 仅保存图片
    ADD_TODO = "add_todo"  # 加入并标记待办
    RELATE = "relate"      # 加入并关联到…
    DISCARD = "discard"    # 忽略


class ExperienceType(str, Enum):
    DECISION = "decision"
    PITFALL = "pitfall"
    RESULT = "result"
    REFLECTION = "reflection"


def new_capture_id() -> str:
    """capture_id 格式：cap_<毫秒时间戳>_<4位随机>。"""
    return f"cap_{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}"


def now_iso() -> str:
    """本地时区 ISO 8601 字符串（秒精度），便于人读。"""
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class Capture(BaseModel):
    capture_id: str
    source_type: SourceType
    source_ref: str = ""
    captured_at: str = Field(default_factory=now_iso)
    captured_epoch: float = Field(default_factory=time.time)
    raw_content: str = ""          # 文本内容（剪贴板文本 / 选中文字）或图片描述
    ocr_text: str = ""             # 图片 OCR 结果
    image_path: str = ""           # 本地图片绝对路径（截图 / 剪贴板图片）
    source_app: str = ""           # 来源应用（窗口标题 / 进程名）
    raw_meta: dict[str, Any] = Field(default_factory=dict)
    status: CaptureStatus = CaptureStatus.RAW
    user_intent: UserIntent = UserIntent.NONE
    topic: str = ""
    experience_type: str = ""
    contains_sensitive: bool = False  # 采集时预扫（复用 guardrail），最终以 ingest L1③ 为准
    error: str = ""
    updated_at: str = Field(default_factory=now_iso)

    def preview(self, max_len: int = 120) -> str:
        """用于浮窗 / 列表展示的短预览。"""
        text = self.raw_content or self.ocr_text
        text = " ".join(text.split())
        if len(text) > max_len:
            text = text[:max_len] + "…"
        return text or f"[{self.source_type.value}]"
