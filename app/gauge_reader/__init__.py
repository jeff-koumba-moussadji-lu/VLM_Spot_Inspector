"""Analog gauge reading from one photograph, on the CPU.

Dial rim -> graduation marks (scale centre, viewing distortion, graduated arc)
-> printed numbers (bundled ONNX text recognition) -> scale -> pointer -> value.
No network access, no GPU and no language model are used.
"""
__all__ = ['reader', 'calibration', 'annotate', 'scale', 'ticks', 'needle', 'dial', 'ocr']
__version__ = '1.0.0'
