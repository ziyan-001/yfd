# -*- coding: utf-8 -*-
"""图片下载与本地化：下载到本地 assets、过滤装饰图、content_hash 去重。

被 crawler_docs / crawler_qa 爬取器与补图脚本共用。
"""
from __future__ import annotations

import hashlib
import io
import re
from pathlib import Path
from urllib.parse import urljoin

import httpx
from PIL import Image

# alt 或 URL 命中下列关键词即判定为装饰图，不下载
DECOR_KEYWORDS = re.compile(
    r"(avatar|emoji|\bicon\b|logo|badge|spinner|loading|placeholder|"
    r"分隔线|分割线|header-bg|footer|qrcode|二维码|扫码|"
    r"arrow-up|arrow-down|back-to-top|返回顶部|\bgif\b.*表情)",
    re.I,
)
SMALL_DIM = 90    # 宽或高小于此值视为装饰图（像素）
MIN_BYTES = 300   # 文件小于此值视为占位/装饰


def _ext(ctype: str, url: str) -> str:
    ctype = (ctype or "").lower()
    u = url.lower()
    if "svg" in ctype or u.endswith(".svg"):
        return "svg"
    if "png" in ctype or u.endswith(".png"):
        return "png"
    if "jpeg" in ctype or "jpg" in ctype or u.endswith((".jpg", ".jpeg")):
        return "jpg"
    if "gif" in ctype or u.endswith(".gif"):
        return "gif"
    if "webp" in ctype or u.endswith(".webp"):
        return "webp"
    return "bin"


class ImageStore:
    """下载图片到本地 assets 目录，返回相对 BASE_DIR 的路径（如 assets/xxx.png）。"""

    def __init__(self, client: httpx.Client, base_dir: Path):
        self.client = client
        self.assets_dir = base_dir / "assets"
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self._seen: dict[str, str] = {}  # content_hash -> relpath
        self._load_existing()

    def _load_existing(self) -> None:
        for p in self.assets_dir.glob("*"):
            if p.is_file():
                self._seen[p.stem] = f"assets/{p.name}"

    @staticmethod
    def is_decor(url: str, alt: str = "") -> bool:
        return bool(DECOR_KEYWORDS.search(f"{alt} {url}"))

    def fetch(self, url: str, referer: str | None = None,
              base_url: str | None = None, alt: str = "") -> str | None:
        url = (url or "").strip()
        if not url or url.startswith(("data:", "#", "mailto:", "javascript:")):
            return None
        if base_url and not url.startswith("http"):
            url = urljoin(base_url, url)
        if not url.startswith("http"):
            return None
        if self.is_decor(url, alt):
            return None
        headers = {"Referer": referer} if referer else {}
        data = None
        for _ in range(2):
            try:
                resp = self.client.get(url, headers=headers, timeout=20, follow_redirects=True)
                resp.raise_for_status()
                data = resp.content
                ctype = resp.headers.get("content-type", "")
                break
            except Exception:
                data = None
                ctype = ""
                continue
        if not data or len(data) < MIN_BYTES:
            return None
        ext = _ext(ctype, url)
        if ext != "svg":
            try:
                with Image.open(io.BytesIO(data)) as im:
                    w, h = im.size
                # 仅当宽高都小于阈值才判定为装饰小图：
                # 保留宽而矮的内容截图（如执行计划、文本输出），过滤真图标/头像
                if w < SMALL_DIM and h < SMALL_DIM:
                    return None
            except Exception:
                pass
        digest = hashlib.sha256(data).hexdigest()[:16]
        rel = self._seen.get(digest)
        if rel:
            return rel
        rel = f"assets/{digest}.{ext}"
        (self.assets_dir / f"{digest}.{ext}").write_bytes(data)
        self._seen[digest] = rel
        return rel


def relpath_from_card(card_path: Path, base_rel: str) -> str:
    """把基于 BASE_DIR 的路径转成相对于卡片文件的路径，供 markdown 正文引用。"""
    import os
    card_dir = card_path.parent
    target = card_dir.parent.parent / base_rel  # BASE_DIR / base_rel
    return os.path.relpath(target, card_dir).replace("\\", "/")


_IMG_MD = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_IMG_HTML = re.compile(r"<img[^>]+src=['\"]([^'\"]+)['\"][^>]*>", re.I)


def localize_images(text: str, store: "ImageStore", referer: str | None = None,
                    base_url: str | None = None,
                    card_path: Path | None = None) -> tuple[str, list[str]]:
    """把文本中的远程图片下载到本地，替换为卡片相对路径。

    返回 (新文本, assets 列表，assets 为基于 BASE_DIR 的相对路径)。
    装饰图或下载失败的图片保持原样不变。
    """
    assets: list[str] = []

    def repl_md(m):
        alt, url = m.group(1), m.group(2).strip()
        rel = store.fetch(url, referer=referer, base_url=base_url, alt=alt)
        if rel:
            assets.append(rel)
            local = relpath_from_card(card_path, rel) if card_path else rel
            return f"![{alt}]({local})"
        return m.group(0)

    def repl_html(m):
        url = m.group(1).strip()
        rel = store.fetch(url, referer=referer, base_url=base_url)
        if rel:
            assets.append(rel)
            local = relpath_from_card(card_path, rel) if card_path else rel
            return m.group(0).replace(url, local)
        return m.group(0)

    text = _IMG_MD.sub(repl_md, text)
    text = _IMG_HTML.sub(repl_html, text)
    return text, sorted(set(assets))
