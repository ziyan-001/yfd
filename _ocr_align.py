# -*- coding: utf-8 -*-
"""确认 return_word_box 下 char_boxes 数量与 text 长度（含空格）的对齐关系。"""
from rapidocr_onnxruntime import RapidOCR
from pathlib import Path

p = str(Path(r"d:\Personal\yfd\knowledge\crawler_qa\assets\b558aab5c6ae704f.png"))
ocr = RapidOCR()
result, _ = ocr(p, return_word_box=True)
for item in result:
    line_box, text, score, char_boxes = item[0], item[1], item[2], item[3]
    n_chars = len(text)
    n_boxes = len(char_boxes)
    n_nospace = len(text.replace(" ", ""))
    flag = "OK" if n_boxes == n_nospace else ("BOX==FULL" if n_boxes == n_chars else "MISMATCH")
    print(f"text={text!r} len={n_chars} nospace={n_nospace} boxes={n_boxes} score={score:.3f} [{flag}]")
