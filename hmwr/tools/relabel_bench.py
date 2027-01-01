"""AobaZeroの推論の速さとずれを、実行の仕方ごとに測る（使い捨ての計測）。"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from . import dl_relabel as dl

B = dl.TRT_INFER_BATCH
CALIB = 2048


def say(text: str) -> None:
    print(f"[bench] {text}", flush=True)


class Gpu:
    """測っている間のGPUの使用率・電力・クロックの平均。"""

    def __enter__(self):
        self.rows: list[list[float]] = []
        self.p = subprocess.Popen(
            ["nvidia-smi", "--query-gpu=utilization.gpu,power.draw,clocks.sm,temperature.gpu",
             "--format=csv,noheader,nounits", "-lms", "250"], stdout=subprocess.PIPE, text=True)  # fmt: skip

        def read():
            for line in self.p.stdout:
                try:
                    self.rows.append([float(x) for x in line.split(",")])
                except ValueError:
                    pass

        threading.Thread(target=read, daemon=True).start()
        return self

    def __exit__(self, *_):
        self.p.terminate()

    def __str__(self):
        if not self.rows:
            return "GPU ?"
        u, w, c, t = np.mean(self.rows, axis=0)
        return f"GPU {u:.0f}% {w:.0f}W {c:.0f}MHz {t:.0f}℃"


# --- int8 のモデルを作る ---------------------------------------------------


def trunk_convs(graph, width: int | None = None) -> list:
    """幹の3x3の畳み込み。入力の層と出力の頭は触らない。"""
    init = {i.name: i for i in graph.initializer}
    out = []
    for n in graph.node:
        if n.op_type == "Conv" and n.input[1] in init:
            d = list(init[n.input[1]].dims)
            if len(d) == 4 and d[2:] == [3, 3] and d[0] == d[1]:
                out.append(n)
    return out


def best_scale(v: np.ndarray) -> float:
    """量子化の2乗誤差が最小になる刻み。"""
    v = np.abs(v)
    top = float(v.max()) or 1.0
    best = (np.inf, top / 127)
    for f in np.linspace(0.1, 1.0, 46):
        s = top * f / 127
        e = float(np.mean((np.clip(np.rint(v / s), 0, 127) * s - v) ** 2))
        best = min(best, (e, s))
    return best[1]


def calibrate(model: bytes, x: dict, providers: list) -> dict[str, float]:
    import onnx
    import onnxruntime as ort

    m = onnx.load_from_string(model)
    names = sorted({n.input[0] for n in trunk_convs(m.graph)} | skip_inputs(m.graph))
    del m.graph.output[:]
    for name in names:
        m.graph.output.append(onnx.helper.make_tensor_value_info(name, onnx.TensorProto.FLOAT, None))
    opt = ort.SessionOptions()
    opt.log_severity_level = 3
    s = ort.InferenceSession(m.SerializeToString(), opt, providers=providers)
    rng = np.random.default_rng(1)
    kept: dict[str, list] = {n: [] for n in names}
    total = len(x["input1"])
    for i in range(0, total, 64):
        for name, v in zip(names, s.run(names, {k: a[i : i + 64] for k, a in x.items()})):
            v = v.ravel()
            kept[name].append(np.append(v[rng.integers(0, v.size, 20000)], np.abs(v).max()))
    return {n: best_scale(np.concatenate(v)) for n, v in kept.items()}


def skip_inputs(graph) -> set[str]:
    """残差の足し算へ、畳み込みを通らずに入る側。"""
    made = {o: n for n in graph.node for o in n.output}
    convs = {n.output[0] for n in trunk_convs(graph)}
    out = set()
    for n in graph.node:
        if n.op_type == "Add" and sum(i in convs or behind(i, made, convs) for i in n.input) == 1:
            out |= {i for i in n.input if not (i in convs or behind(i, made, convs))}
    return out


def behind(name: str, made: dict, convs: set[str]) -> bool:
    n = made.get(name)
    return n is not None and n.op_type == "BatchNormalization" and n.input[0] in convs


def quantized(model: bytes, scales: dict[str, float], *, add: bool) -> bytes:
    import onnx
    from onnx import helper, numpy_helper

    m = onnx.load_from_string(model)
    g = m.graph
    for o in m.opset_import:
        if o.domain in ("", "ai.onnx"):
            o.version = max(o.version, 13)
    init = {i.name: i for i in g.initializer}
    convs = {n.output[0] for n in trunk_convs(g)}
    skips = skip_inputs(g) if add else set()
    done: dict[str, str] = {}

    def const(name, value):
        g.initializer.append(numpy_helper.from_array(value, name))
        return name

    def act(name: str, nodes: list) -> str:
        if name not in done:
            s = const(f"{name}/qs", np.float32(scales[name]))
            z = const(f"{name}/qz", np.int8(0))
            nodes.append(helper.make_node("QuantizeLinear", [name, s, z], [f"{name}/q"]))
            nodes.append(helper.make_node("DequantizeLinear", [f"{name}/q", s, z], [f"{name}/dq"]))
            done[name] = f"{name}/dq"
        return done[name]

    nodes = []
    for old in g.node:
        n = onnx.NodeProto()
        n.CopyFrom(old)
        extra = []
        if n.output[0] in convs:
            w = numpy_helper.to_array(init[n.input[1]])
            s = np.maximum(np.abs(w).reshape(len(w), -1).max(1), 1e-8).astype(np.float32) / 127
            q = np.clip(np.rint(w / s[:, None, None, None]), -127, 127).astype(np.int8)
            base = n.input[1]
            names = [const(f"{base}/w8", q), const(f"{base}/ws", s), const(f"{base}/wz", np.zeros(len(s), np.int8))]
            if f"{base}/wdq" not in done:
                extra.append(helper.make_node("DequantizeLinear", names, [f"{base}/wdq"], axis=0))
            new_in = act(n.input[0], extra)
            n.input[0], n.input[1] = new_in, f"{base}/wdq"
        elif n.op_type == "Add":
            for k, i in enumerate(n.input):
                if i in skips:
                    n.input[k] = act(i, extra)
        nodes += [*extra, n]
    del g.node[:]
    g.node.extend(nodes)
    used = {i for n in g.node for i in n.input}
    keep = [i for i in g.initializer if i.name in used]
    del g.initializer[:]
    g.initializer.extend(keep)
    return m.SerializeToString()


# --- 測る -----------------------------------------------------------------


def infer(s, x: dict, n: int) -> np.ndarray:
    return np.concatenate(
        [s.run(None, {k: v[i : i + B] for k, v in x.items()})[0].reshape(-1) for i in range(0, n, B)]
    ).astype(np.float64)


_lab = None


def _init_features() -> None:
    global _lab
    import cshogi
    from cshogi import dlshogi

    _lab = object.__new__(dl.AobaZeroLabeler)
    _lab.board, _lab.dlshogi = cshogi.Board(), dlshogi
    _lab.f1, _lab.f2 = dlshogi.FEATURES1_NUM, dlshogi.FEATURES2_NUM


def _packed(rows: np.ndarray) -> tuple:
    x = _lab._features(rows)
    return tuple(np.packbits(v.astype(np.uint8)) for v in x.values())


def run(src: Path, model: Path, *, cuda: bool = True, count: int = 16384) -> None:
    import onnxruntime as ort

    c = "CUDAExecutionProvider" if cuda else "CPUExecutionProvider"
    if cuda:
        ort.preload_dlls()
        import tensorrt  # noqa: F401

        r = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,power.limit", "--format=csv,noheader"],
                           capture_output=True, text=True, check=False)  # fmt: skip
        say(f"{r.stdout.strip()} / CPU {os.cpu_count()}")
    rows = np.fromfile(src, dtype=np.uint8, count=(count + CALIB) * dl.PSV_BYTES).reshape(-1, dl.PSV_BYTES)
    _init_features()
    t = time.time()
    x = _lab._features(rows)
    say(f"特徴 1スレッド {len(rows) / (time.time() - t):,.0f} 局面/秒")
    workers = max(os.cpu_count() - 1, 1)
    with ProcessPoolExecutor(workers, initializer=_init_features) as pool:
        list(pool.map(_packed, [rows[:64]] * workers))
        t = time.time()
        parts = [rows[i : i + B] for i in range(0, len(rows), B)] * 4
        sum(1 for _ in pool.map(_packed, parts))
        say(f"特徴 {workers}プロセス {sum(map(len, parts)) / (time.time() - t):,.0f} 局面/秒（詰めて受け取るまで）")
    calib = {k: v[count:] for k, v in x.items()}
    x = {k: v[:count] for k, v in x.items()}

    def session(blob: bytes, providers: list, level=None):
        opt = ort.SessionOptions()
        opt.log_severity_level = 3
        if level is not None:
            opt.graph_optimization_level = level
        return ort.InferenceSession(blob, opt, providers=providers)

    fp32 = dl.logit_model(model, "fp32")
    n = count // B * B
    ref = infer(session(dl.fixed_batch(fp32, B), [c]), x, n)
    p_ref = 1 / (1 + np.exp(-ref))

    trt = dl.providers_for("tensorrt") if cuda else [c]
    off = ort.GraphOptimizationLevel.ORT_DISABLE_ALL
    plans = [("fp16", lambda: dl.fixed_batch(dl.logit_model(model, "fp16"), B), None)] if cuda else []
    t = time.time()
    scales = calibrate(fp32, calib, [c])
    say(f"較正 {len(scales)}か所 {time.time() - t:.0f}秒")
    plans += [
        ("int8 conv", lambda: dl.fixed_batch(quantized(fp32, scales, add=False), B), off),
        ("int8 conv+add", lambda: dl.fixed_batch(quantized(fp32, scales, add=True), B), off),
    ]
    for name, make, level in plans:
        try:
            t = time.time()
            s = session(make(), trt, level)
            infer(s, x, 2 * B)
            built = time.time() - t
            out = infer(s, x, n)
            with Gpu() if cuda else open(os.devnull) as g:
                t, k = time.time(), 0
                while time.time() - t < (20 if cuda else 1):
                    infer(s, x, n)
                    k += n
                rate = k / (time.time() - t)
            gap = 360 * np.abs(out - ref)
            dp = 1 / (1 + np.exp(-out)) - p_ref
            say(f"{name}: {rate:,.0f} 局面/秒 {g if cuda else ''} 準備{built:.0f}秒 cpのずれ 平均{gap.mean():.1f} "
                f"95%点{np.percentile(gap, 95):.0f} 最大{gap.max():.0f} 勝率のずれ RMS {np.sqrt((dp**2).mean()):.4f} "
                f"偏り{dp.mean():+.4f} 相関{np.corrcoef(out, ref)[0, 1]:.5f} {s.get_providers()[0][:6]}")  # fmt: skip
            del s
        except Exception as e:  # noqa: BLE001
            say(f"{name}: 失敗 {str(e)[:400]}")
    if not cuda:
        return
    lab = dl.AobaZeroLabeler(model, "tensorrt", "fp16")
    lab(rows[: 2 * B])
    for name, step in (("いまの流れ（4096ごと）", 4096), ("切れ目なし", count)):
        with Gpu() as g:
            t, k = time.time(), 0
            while time.time() - t < 20:
                for i in range(0, count, step):
                    lab(rows[i : i + step])
                k += count
            say(f"通し {name}: {k / (time.time() - t):,.0f} 局面/秒 {g}")
