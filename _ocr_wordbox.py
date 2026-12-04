# -*- coding: utf-8 -*-
from rapidocr_onnxruntime import RapidOCR
from pathlib import Path

p = str(Path(r"d:\Personal\yfd\knowledge\crawler_qa\assets\b558aab5c6ae704f.png"))
ocr = RapidOCR()
result, elapse = ocr(p, return_word_box=True)
print(f"条目数={len(result)}")
for i, item in enumerate(result[:3]):
    print(f"--- 条目 {i}: type={type(item).__name__} len={len(item)} ---")
    print(repr(item)[:600])
