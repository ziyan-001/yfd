# -*- coding: utf-8 -*-
"""图片 OCR 服务：基于 RapidOCR 的像素→文字识别。

本模块只做 **Layer A 版式重建**（像素→字符 + 几何空格恢复），不做任何语义理解。
语义精炼、内容去重、装饰图过滤分别由审核 Agent、image_utils 与解析阶段负责。

核心能力：
  - 单例懒加载 RapidOCR，避免模型重复初始化
  - recognize(img) -> OcrResult：返回 ocr_text、avg/min 置信度、行数、字符数、尺寸、kind
  - 基于字符 bbox 水平间距的英文空格重建（见 _reconstruct_spaces）
  - 低置信行过滤 + 整体门槛判定：avg_confidence < 0.6 或有效字符过少 → ocr_text 置空，不进主检索
  - 规则推断图片 kind（报错截图 / 架构图 / 界面截图 / 代码截图 / 数据图表）——启发式首判

空格丢失的根因：PaddleOCR 中文识别模型默认 use_space_char=False，极少预测空格 token，
rapidocr_onnxruntime 又未在 config 暴露该开关，故空格必须在应用层按 bbox 间距重建，
不能用短语级正则补丁（会过拟合、跨领域误伤）。详见 Experience 217337。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 可调参数（集中管理，便于在不改动逻辑的情况下调阈值）
# ---------------------------------------------------------------------------
GAP_RATIO = 0.6
"""相邻非空格字符的水平间距 > GAP_RATIO × 该行中位字符宽度 时，插入一个空格。

经验证（3 张样本图、4 档阈值 0.4/0.5/0.55/0.6 对比）：
  - 0.4/0.5 会把单词内部打断（Application→A p plication、fireWith→fire With、
    jquery-1.8.2.js 被打碎），破坏代码 token 检索；
  - 0.6 在全部 11 处分歧行中赢下 8 处，仅漏分 1 处（Debugger paused），
    精确率优先，适合搜索场景。
"""

LINE_CONF_MIN = 0.5
"""单行置信度低于此值则丢弃该行（不写入 ocr_text），但仍计入整体置信度统计。"""

OCR_CONF_THRESHOLD = 0.6
"""整体 avg_confidence 低于此值 → ocr_text 置空、low_confidence=True，不进主检索。"""

MIN_CHARS = 8
"""去空白后的有效字符数少于此值 → ocr_text 置空（图中文字过少，无检索价值）。"""

# kind 枚举值（与《数据模型与字段定义》§五 保持一致）
KIND_ERROR = "报错截图"
KIND_ARCH = "架构图"
KIND_UI = "界面截图"
KIND_CODE = "代码截图"
KIND_CHART = "数据图表"

# ---------------------------------------------------------------------------
# kind 启发式规则（预编译，仅文本特征；架构图/数据图表需图像特征，此处无法可靠判定）
# ---------------------------------------------------------------------------
_ERROR_PAT = re.compile(
    r"(error|exception|traceback|stacktrace|stack trace|fatal|failed?|failure|"
    r"panic|crash|bug|debugger paused|breakpoint|"
    r"错误|异常|失败|崩溃|报错|堆栈|未捕获|trace)",
    re.I,
)
_CODE_PAT = re.compile(
    r"(function\b|\bdef\b|\bclass\b|\bimport\b|\bfrom\b|\bvar\b|\bconst\b|\blet\b|"
    r"\bpublic\b|\bprivate\b|\bprotected\b|\breturn\b|\bif\b|\belse\b|\bfor\b|"
    r"\bwhile\b|\bnew\b|\bthis\.|\$\(|=>|==|!=|<=|>=|\.js\b|\.py\b|\.java\b|\.ts\b|"
    r"console\.|datagrid|selector|getelement|addEventListener|//|/\*|\*/)",
    re.I,
)


@dataclass
class OcrResult:
    """recognize 的返回值，字段对齐资产表契约 + 诊断信息。"""

    ocr_text: str = ""                  # markdown 纯文本，行内空格已重建
    avg_confidence: float = 0.0         # 所有识别行的平均置信度
    min_confidence: float = 0.0         # 所有识别行的最低置信度
    line_count: int = 0                 # 实际写入 ocr_text 的行数
    char_count: int = 0                 # ocr_text 去空白后的有效字符数
    width: int = 0
    height: int = 0
    kind: str = KIND_UI                 # 启发式首判，最终以审核 Agent 为准
    low_confidence: bool = False        # True = 未达主检索门槛，仅保留原图


# ---------------------------------------------------------------------------
# 引擎单例
# ---------------------------------------------------------------------------
_ENGINE = None


def get_engine():
    """懒加载 RapidOCR 单例（首次调用约 0.6s 初始化模型，之后复用）。"""
    global _ENGINE
    if _ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        logger.info("initializing RapidOCR engine (lazy, singleton)")
        _ENGINE = RapidOCR()
    return _ENGINE


def reset_engine() -> None:
    """释放单例（主要供测试 / 内存敏感场景调用）。"""
    global _ENGINE
    _ENGINE = None


# ---------------------------------------------------------------------------
# Layer A：基于 bbox 的空格重建
# ---------------------------------------------------------------------------
def _char_geometry(text: str, char_boxes: list) -> List[Tuple[str, float, float]]:
    """从 (text, char_boxes) 提取非空格字符的 [(ch, left, right)]，按 left 升序。

    char_boxes 与 text 逐字符对齐（含模型预测的空格槽位，见 _ocr_align 验证：
    len(char_boxes) == len(text)）。这里跳过空格槽位，纯几何重建，避免与模型预测空格叠加。
    对齐不一致时返回空列表，交由调用方回退到原文。
    """
    if not char_boxes or len(char_boxes) != len(text):
        return []
    chars: List[Tuple[str, float, float]] = []
    for ch, box in zip(text, char_boxes):
        if ch == " ":
            continue
        try:
            xs = [pt[0] for pt in box]
        except (TypeError, IndexError):
            return []
        if not xs:
            return []
        chars.append((ch, min(xs), max(xs)))
    chars.sort(key=lambda c: c[1])
    return chars


def _median(values: List[float]) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2:
        return float(s[mid])
    return (s[mid - 1] + s[mid]) / 2.0


def _reconstruct_spaces(text: str, char_boxes: list, gap_ratio: float = GAP_RATIO) -> str:
    """Layer A：按相邻非空格字符的水平间距重建空格。只加空格，不做任何语义变换。"""
    chars = _char_geometry(text, char_boxes)
    if len(chars) < 2:
        return text.strip()
    median_width = _median([r - l for _, l, r in chars])
    if median_width <= 0:
        return text.strip()
    threshold = gap_ratio * median_width
    out = [chars[0][0]]
    prev_right = chars[0][2]
    for ch, left, right in chars[1:]:
        if left - prev_right > threshold:
            out.append(" ")
        out.append(ch)
        prev_right = right
    return "".join(out).strip()


# ---------------------------------------------------------------------------
# kind 推断（启发式首判）
# ---------------------------------------------------------------------------
def infer_kind(ocr_text: str, img_path: Optional[str] = None) -> str:
    """根据 OCR 文本推断图片类型。仅文本特征，架构图/数据图表无法可靠判定，兜底界面截图。"""
    txt = ocr_text or ""
    # 报错特征优先：同时命中错误关键词 + 代码特征时，仍判报错截图更贴近用户检索意图
    if _ERROR_PAT.search(txt):
        return KIND_ERROR
    # 代码特征
    code_hits = len(_CODE_PAT.findall(txt))
    if code_hits >= 2:
        return KIND_CODE
    # 单条强代码信号（如 console.WriteLine）也判代码
    if code_hits == 1 and len(txt) < 60:
        return KIND_CODE
    return KIND_UI


# ---------------------------------------------------------------------------
# 图片尺寸（轻量，供资产表填充 width/height）
# ---------------------------------------------------------------------------
def _image_size(img_path: str) -> Tuple[int, int]:
    try:
        from PIL import Image

        with Image.open(img_path) as im:
            return im.size  # (width, height)
    except Exception:
        return (0, 0)


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def recognize(img_path: str | Path) -> OcrResult:
    """对单张本地图片做 OCR，返回 OcrResult。

    失败 / 无文字 / 低于门槛时 ocr_text 为空但仍返回对象（含置信度统计），
    便于调用方决定是否仅保留原图。
    """
    p = str(img_path)
    result = OcrResult()
    w, h = _image_size(p)
    result.width, result.height = w, h

    try:
        engine = get_engine()
        raw, _elapse = engine(p, return_word_box=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("RapidOCR failed on %s: %s", p, exc)
        result.low_confidence = True
        return result

    if not raw:
        result.low_confidence = True
        return result

    # raw: [[line_box, text, score, char_boxes], ...]
    all_scores = [float(item[2]) for item in raw if len(item) >= 3]
    result.avg_confidence = round(sum(all_scores) / len(all_scores), 4) if all_scores else 0.0
    result.min_confidence = round(min(all_scores), 4) if all_scores else 0.0

    lines_out: List[str] = []
    for item in raw:
        if len(item) < 4:
            continue
        _line_box, text, score, char_boxes = item[0], item[1], float(item[2]), item[3]
        if text is None:
            continue
        text = text.strip()
        if not text:
            continue
        if score < LINE_CONF_MIN:
            continue  # 丢弃低置信行
        lines_out.append(_reconstruct_spaces(text, char_boxes))

    result.ocr_text = "\n".join(l for l in lines_out if l)
    result.line_count = len([l for l in lines_out if l])
    result.char_count = len(re.sub(r"\s+", "", result.ocr_text))
    result.kind = infer_kind(result.ocr_text, p)

    # 整体门槛：低于阈值或有效字符过少 → 不进主检索
    if result.avg_confidence < OCR_CONF_THRESHOLD or result.char_count < MIN_CHARS:
        result.low_confidence = True
        result.ocr_text = ""
        result.line_count = 0
        result.char_count = 0

    return result


if __name__ == "__main__":
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else None
    if not target:
        print("usage: python ocr_service.py <image_path>")
        sys.exit(1)
    r = recognize(target)
    print(f"avg_conf={r.avg_confidence} min_conf={r.min_confidence} "
          f"lines={r.line_count} chars={r.char_count} size={r.width}x{r.height} "
          f"kind={r.kind} low_conf={r.low_confidence}")
    print("----- ocr_text -----")
    print(r.ocr_text)
