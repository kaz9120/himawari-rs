"""AobaZeroの推論を、実行の仕方ごとに同じ局面で測る（使い捨ての計測）。"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import numpy as np

from . import dl_relabel as dl

TRT = "tensorrt-cu13==10.16.1.11"


def fixed_batch(model: bytes, batch: int) -> bytes:
    import onnx

    m = onnx.load_from_string(model)
    for x in m.graph.input:
        x.type.tensor_type.shape.dim[0].Clear()
        x.type.tensor_type.shape.dim[0].dim_value = batch
    del m.graph.value_info[:]
    return m.SerializeToString()


def variants(cuda: bool) -> list[tuple[str, str, int, list]]:
    if not cuda:
        return [("cpu", "fp32", b, ["CPUExecutionProvider"]) for b in (64, 128)]
    c = "CUDAExecutionProvider"
    trt = lambda b: [("TensorrtExecutionProvider", {"trt_fp16_enable": "1", "trt_max_workspace_size": str(8 << 30)}), c]  # noqa: E731
    return [
        ("cuda fp32", "fp32", 256, [c]),
        ("cuda", "fp16", 256, [c]),
        ("cuda", "fp16", 1024, [c]),
        ("cuda nhwc", "fp16", 256, [(c, {"prefer_nhwc": "1"})]),
        ("cuda nhwc", "fp16", 1024, [(c, {"prefer_nhwc": "1"})]),
        ("trt", "fp16", 256, trt(256)),
        ("trt", "fp16", 512, trt(512)),
        ("trt", "fp16", 1024, trt(1024)),
        ("trt fp32の元", "fp32", 256, trt(256)),
    ]


def run(src: Path, model: Path, *, cuda: bool, count: int = 16384) -> None:
    def say(text: str) -> None:
        print(f"[bench] {text}", flush=True)

    if cuda:
        r = subprocess.run(["uv", "pip", "install", "--quiet", "--python", sys.executable, TRT],
                           capture_output=True, text=True, check=False)  # fmt: skip
        say(f"TensorRTの導入 {r.returncode} {r.stderr.strip()[-200:]}")
        smi = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"],
                             capture_output=True, text=True, check=False)  # fmt: skip
        say(smi.stdout.strip())
    import onnxruntime as ort

    if cuda:
        ort.preload_dlls()
        try:
            import tensorrt

            say(f"tensorrt {tensorrt.__version__}")
        except Exception as e:  # noqa: BLE001
            say(f"tensorrtを読めない: {str(e)[:200]}")
    rows = np.fromfile(src, dtype=np.uint8, count=count * dl.PSV_BYTES).reshape(-1, dl.PSV_BYTES)
    lab = dl.AobaZeroLabeler(model, "cuda" if cuda else "cpu")
    t = time.time()
    x = lab._features(rows)
    say(f"特徴 {len(rows) / (time.time() - t):,.0f} 局面/秒（1スレッド）")
    del lab
    ref = None
    for name, precision, batch, providers in variants(cuda):
        label = f"{name} {precision} b{batch}"
        try:
            opt = ort.SessionOptions()
            opt.log_severity_level = 3
            t = time.time()
            s = ort.InferenceSession(fixed_batch(dl.logit_model(model, precision), batch), opt, providers=providers)
            first = {k: v[:batch] for k, v in x.items()}
            s.run(None, first)
            s.run(None, first)
            built = time.time() - t
            n = len(rows) // batch * batch
            t = time.time()
            out = np.concatenate(
                [s.run(None, {k: v[i : i + batch] for k, v in x.items()})[0].reshape(-1) for i in range(0, n, batch)]
            ).astype(np.float64)
            rate = n / (time.time() - t)
            ref = out if ref is None else ref
            gap = 360 * np.abs(out - ref[:n])
            say(f"{label}: {rate:,.0f} 局面/秒 準備{built:.0f}秒 cpのずれ 平均{gap.mean():.2f} 最大{gap.max():.0f} "
                f"{s.get_providers()[0].replace('ExecutionProvider', '')}")
            del s
        except Exception as e:  # noqa: BLE001
            say(f"{label}: 失敗 {str(e)[:300]}")
