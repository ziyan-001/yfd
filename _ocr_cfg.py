# -*- coding: utf-8 -*-
"""探查 RapidOCR 的默认配置，确认空格相关参数与可用开关。"""
from rapidocr_onnxruntime import RapidOCR
import rapidocr_onnxruntime as pkg
import inspect, os

print("包路径:", os.path.dirname(pkg.__file__))
print("=" * 60)

# 打印 RapidOCR.__init__ 签名
print("RapidOCR.__init__ 签名:")
print(inspect.signature(RapidOCR.__init__))
print("=" * 60)

# 不传 config，看默认配置长什么样
try:
    ocr = RapidOCR()
    print("实例属性:")
    for k, v in vars(ocr).items():
        if isinstance(v, dict):
            print(f"  {k}: <dict {len(v)} keys>")
            for kk, vv in list(v.items())[:30]:
                print(f"      {kk} = {vv!r}")
        else:
            sv = str(v)
            print(f"  {k}: {sv[:120]}")
except Exception as e:
    print("实例化失败:", repr(e))
