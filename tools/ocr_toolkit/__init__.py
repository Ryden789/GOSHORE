"""手写 OCR 评测工具链（OCR-001）。

模块边界：
- evaluate.py  指标口径（CER / 字准确率 / 行准确率 / 需人工修改字符数 / 混淆字对）
- engine.py    RapidOCR / PaddleOCR 统一封装
- make_synth_eval.py  固定种子的合成手写评测集
- run_eval.py  CLI：跑评测集并产出 JSON + Markdown 报告
"""
