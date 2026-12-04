# -*- coding: utf-8 -*-
"""OCR 选型实测：在真实爬取样本上验证 RapidOCR 的耗时、文本质量与置信度。"""
import time
from pathlib import Path
from rapidocr_onnxruntime import RapidOCR

BASE = Path(r"d:\Personal\yfd\knowledge")
SAMPLES = [
    ("VS调试效果截图", BASE / "crawler_qa/assets/06e82e99d695af32.png"),
    ("设置界面截图",   BASE / "crawler_qa/assets/41381ec977d9a3da.png"),
    ("GitLab设置页",   BASE / "crawler_qa/assets/b558aab5c6ae704f.png"),
]

print("初始化 RapidOCR（首次会下载 onnx 模型）...")
t0 = time.time()
ocr = RapidOCR()
print(f"初始化耗时: {time.time()-t0:.2f}s\n")

for name, p in SAMPLES:
    if not p.exists():
        print(f"[{name}] 文件不存在: {p}")
        continue
    t0 = time.time()
    result, elapse = ocr(str(p))
    dt = time.time() - t0
    print(f"=== {name} ({p.name}) 调用耗时 {dt:.2f}s 内部elapse {elapse} ===")
    if not result:
        print("  (未识别到文本)")
        continue
    texts, scores = [], []
    for box, text, score in result:
        texts.append(text)
        scores.append(score)
    avg = sum(scores) / len(scores) if scores else 0
    print(f"  识别行数={len(texts)} 平均置信={avg:.3f} 最低置信={min(scores):.3f}")
    print("  --- 文本 ---")
    for t in texts[:25]:
        print(f"    {t}")
    if len(texts) > 25:
        print(f"    ...（共 {len(texts)} 行，省略 {len(texts)-25} 行）")
    print()
