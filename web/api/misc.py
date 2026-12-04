# -*- coding: utf-8 -*-
"""杂项端点：数据备份导出。"""
from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

router = APIRouter()
_KNOW = Path(__file__).resolve().parent.parent.parent

_BACKUP_FILES = [
    "knowledge_meta.db", "knowledge_personal.db",
    "knowledge_shared.db", "knowledge_team.db", "fragments.db",
    "conversations.db",
]


@router.get("/api/export")
def export_backup():
    """把几个核心 db 打包成 zip 下载（个人数据防丢失）。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in _BACKUP_FILES:
            p = _KNOW / name
            if p.exists():
                zf.write(p, arcname=name)
    buf.seek(0)
    fname = f"knowledge_backup_{time.strftime('%Y%m%d_%H%M%S')}.zip"
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )
