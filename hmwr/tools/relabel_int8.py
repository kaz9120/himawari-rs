"""int8の推論のずれを減らす方法を比べる（使い捨ての計測）。"""

from __future__ import annotations

import time
from collections import Counter
from pathlib import Path

import numpy as np
import onnx
import onnxruntime as ort
from onnx import helper, numpy_helper

from . import dl_relabel as dl
from . import relabel_bench as rb
from .relabel_bench import B, CALIB, say


def session(blob, providers, level=None):
    opt = ort.SessionOptions()
    opt.log_severity_level = 3
    if level is not None:
        opt.graph_optimization_level = level
    return ort.InferenceSession(blob, opt, providers=providers)


def fused(model: bytes, tmp: Path) -> bytes:
    """BatchNormalizationを畳み込みへ溶かしたモデル。"""
    opt = ort.SessionOptions()
    opt.log_severity_level = 3
    opt.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
    opt.optimized_model_filepath = str(tmp)
    ort.InferenceSession(model, opt, providers=["CPUExecutionProvider"])
    m = onnx.load(str(tmp))
    init = {i.name: i for i in m.graph.initializer}
    for n in m.graph.node:
        if n.op_type == "Conv" and len(n.input) == 2:
            zero = np.zeros(init[n.input[1]].dims[0], np.float32)
            m.graph.initializer.append(numpy_helper.from_array(zero, f"{n.output[0]}/b"))
            n.input.append(f"{n.output[0]}/b")
    return m.SerializeToString()


def groups(g) -> dict[str, str]:
    """チャネルごとの倍率を共有する値の組。Relu と Add をまたいでつながる。"""
    up: dict[str, str] = {}

    def find(x):
        while up.setdefault(x, x) != x:
            x = up[x]
        return x

    for n in g.node:
        if n.op_type in ("Relu", "Add"):
            for i in n.input:
                up[find(i)] = find(n.output[0])
    init = {i.name for i in g.initializer}
    frozen = {find(x.name) for x in [*g.input, *g.output]} | {find(x) for x in init}
    for n in g.node:
        if n.op_type not in ("Conv", "Relu", "Add"):
            frozen |= {find(x) for x in [*n.input, *n.output]}
        if n.op_type == "Conv" and (len(n.input) > 2 and n.input[2] not in init or n.input[1] not in init):
            frozen |= {find(n.input[0]), find(n.output[0])}
    return {x: find(x) for x in list(up) if find(x) not in frozen}


def outputs_of(model: bytes, names: list[str], x: dict, providers, fold) -> dict:
    """途中の値をfoldで畳んで返す。foldは (名前, 値) を受け取る。"""
    m = onnx.load_from_string(model)
    del m.graph.output[:]
    for name in names:
        m.graph.output.append(helper.make_tensor_value_info(name, onnx.TensorProto.FLOAT, None))
    s = session(m.SerializeToString(), providers)
    acc: dict = {}
    for i in range(0, len(x["input1"]), 64):
        for name, v in zip(names, s.run(names, {k: a[i : i + 64] for k, a in x.items()})):
            acc.setdefault(name, []).append(fold(v))
    return {k: np.stack(v) for k, v in acc.items()}


def equalized(model: bytes, calib: dict, providers, power: float) -> bytes:
    """チャネルの大きさを揃える。Reluは正の倍率を素通しするので、fp32の値は変わらない。"""
    m = onnx.load_from_string(model)
    g = m.graph
    grp = groups(g)
    convs = rb.trunk_convs(g)
    names = sorted({n.input[0] for n in convs if n.input[0] in grp})
    few = {k: v[:512] for k, v in calib.items()}
    top = outputs_of(model, names, few, providers, lambda v: np.percentile(np.abs(v), 99.9, axis=(0, 2, 3)))
    size: dict[str, np.ndarray] = {}
    for name in names:
        r = top[name].max(0)
        size[grp[name]] = np.maximum(size.get(grp[name], 0), r)
    scale = {k: np.maximum(v / v.max(), 1e-3) ** power for k, v in size.items()}
    init = {i.name: i for i in g.initializer}
    say(f"揃える組 {len(scale)}、小さい側の倍率の中央値 {np.median(np.concatenate(list(scale.values()))):.3f}")

    def put(name, v):
        init[name].CopyFrom(numpy_helper.from_array(v.astype(np.float32), name))

    for n in g.node:
        if n.op_type != "Conv":
            continue
        w = numpy_helper.to_array(init[n.input[1]]).copy()
        a, b = scale.get(grp.get(n.input[0], "")), scale.get(grp.get(n.output[0], ""))
        if a is not None:
            w *= a[None, :, None, None]
        if b is not None:
            w /= b[:, None, None, None]
            if len(n.input) > 2:
                put(n.input[2], numpy_helper.to_array(init[n.input[2]]) / b)
        put(n.input[1], w)
    return m.SerializeToString()


def scales_of(model: bytes, calib: dict, providers, how: str) -> dict[str, float]:
    if how == "mse":
        return rb.calibrate(model, calib, providers)
    names = sorted({n.input[0] for n in rb.trunk_convs(onnx.load_from_string(model).graph)})
    top = outputs_of(model, names, calib, providers, lambda v: np.abs(v).max())
    return {k: float(v.max()) / 127 for k, v in top.items()}


def pretend(model: bytes, scales: dict, only: set[str] | None = None, shift: dict | None = None) -> bytes:
    """量子化を真似たモデル。重みは丸めた実数で、入力の丸めだけをQ/DQで挟む。"""
    m = onnx.load_from_string(model)
    g = m.graph
    init = {i.name: i for i in g.initializer}
    convs = {n.output[0] for n in rb.trunk_convs(g)}
    nodes, done = [], {}
    for old in g.node:
        n = onnx.NodeProto()
        n.CopyFrom(old)
        out = n.output[0]
        if out in convs and (only is None or out in only):
            w = numpy_helper.to_array(init[n.input[1]])
            s = np.maximum(np.abs(w).reshape(len(w), -1).max(1), 1e-8)[:, None, None, None] / 127
            init[n.input[1]].CopyFrom(numpy_helper.from_array((np.rint(w / s) * s).astype(np.float32), n.input[1]))
            if shift and out in shift:
                b = numpy_helper.to_array(init[n.input[2]])
                init[n.input[2]].CopyFrom(numpy_helper.from_array((b + shift[out]).astype(np.float32), n.input[2]))
            name = n.input[0]
            if name not in done:
                g.initializer.append(numpy_helper.from_array(np.float32(scales[name]), f"{name}/qs"))
                g.initializer.append(numpy_helper.from_array(np.int8(0), f"{name}/qz"))
                args = [f"{name}/qs", f"{name}/qz"]
                nodes.append(helper.make_node("QuantizeLinear", [name, *args], [f"{name}/q"]))
                nodes.append(helper.make_node("DequantizeLinear", [f"{name}/q", *args], [f"{name}/dq"]))
                done[name] = f"{name}/dq"
            n.input[0] = done[name]
        nodes.append(n)
    del g.node[:]
    g.node.extend(nodes)
    return m.SerializeToString()


def corrected(model: bytes, scales: dict, calib: dict, providers, rounds: int, only=None) -> dict:
    """量子化でずれた出力の平均を、畳み込みの定数項で戻す量。"""
    g = onnx.load_from_string(model).graph
    names = [n.output[0] for n in rb.trunk_convs(g) if len(n.input) > 2 and (only is None or n.output[0] in only)]
    mean = lambda blob: {k: v.mean(0) for k, v in outputs_of(blob, names, calib, providers, lambda v: v.mean((0, 2, 3))).items()}  # noqa: E731,E501
    want = mean(model)
    shift = {k: np.zeros_like(v) for k, v in want.items()}
    for _ in range(rounds):
        got = mean(pretend(model, scales, only, shift))
        for k in shift:
            shift[k] += want[k] - got[k]
    return shift


def with_shift(model: bytes, shift: dict) -> bytes:
    m = onnx.load_from_string(model)
    init = {i.name: i for i in m.graph.initializer}
    for n in m.graph.node:
        if n.output[0] in shift:
            b = numpy_helper.to_array(init[n.input[2]]) + shift[n.output[0]]
            init[n.input[2]].CopyFrom(numpy_helper.from_array(b.astype(np.float32), n.input[2]))
    return m.SerializeToString()


def real(model: bytes, scales: dict, only: set[str] | None) -> bytes:
    """TensorRTへ渡す形。onlyに無い畳み込みはfp16のまま走る。"""
    if only is None:
        return rb.quantized(model, scales, add=False)
    keep = rb.trunk_convs
    try:
        rb.trunk_convs = lambda g, width=None: [n for n in keep(g) if n.output[0] in only]
        return rb.quantized(model, scales, add=False)
    finally:
        rb.trunk_convs = keep


def run(src: Path, model: Path, *, cuda: bool = True, count: int = 16384) -> None:
    c = ["CUDAExecutionProvider" if cuda else "CPUExecutionProvider"]
    if cuda:
        ort.preload_dlls()
        import tensorrt  # noqa: F401
    rows = np.fromfile(src, dtype=np.uint8, count=(count + CALIB) * dl.PSV_BYTES).reshape(-1, dl.PSV_BYTES)
    rb._init_features()
    x = rb._lab._features(rows)
    calib = {k: v[count:] for k, v in x.items()}
    small = {k: v[: count // 4] for k, v in x.items()}
    x = {k: v[:count] for k, v in x.items()}
    raw = dl.logit_model(model, "fp32")
    base = fused(raw, Path("/tmp/fused.onnx"))
    g = onnx.load_from_string(base).graph
    say(f"層 {dict(Counter(n.op_type for n in g.node))}")
    order = [n.output[0] for n in rb.trunk_convs(g)]

    def values(blob, x=small):
        s = session(blob, c)
        n = len(x["input1"])
        return np.concatenate([s.run(None, {k: v[i : i + 128] for k, v in x.items()})[0].ravel() for i in range(0, n, 128)]).astype(np.float64)  # noqa: E501

    ref = values(base)
    win = lambda v: 1 / (1 + np.exp(-v))  # noqa: E731

    def score(name, out, ref=ref):
        gap, dp = 360 * np.abs(out - ref), win(out) - win(ref)
        say(f"{name}: cpのずれ 平均{gap.mean():.1f} 中央値{np.median(gap):.1f} 95%点{np.percentile(gap, 95):.0f} "
            f"勝率のずれ RMS {np.sqrt((dp**2).mean()):.4f} 偏り{dp.mean():+.4f}")  # fmt: skip
        return float(np.sqrt((dp**2).mean()))

    found = []
    for eq in (0.0, 0.5, 1.0):
        m = equalized(base, calib, c, eq) if eq else base
        if eq:
            score(f"揃え{eq:g} だけ（0のはず）", values(m))
        for how in ("mse", "max"):
            s = scales_of(m, calib, c, how)
            found.append((score(f"揃え{eq:g} {how}", values(pretend(m, s))), f"揃え{eq:g} {how}", m, s))
    found.sort(key=lambda t: t[0])
    _, name, m, s = found[0]
    t = time.time()
    shift = corrected(m, s, calib, c, 4)
    score(f"{name} +平均の補正（{time.time() - t:.0f}秒）", values(pretend(m, s, None, shift)))
    # どの深さの層が効くか。1組だけを量子化してずれを見る
    k = max(len(order) // 10, 1)
    parts = [set(order[i : i + k]) for i in range(0, len(order), k)]
    loss = [score(f"  {i * k}〜{i * k + len(p) - 1}層だけ", values(pretend(m, s, p))) for i, p in enumerate(parts)]
    plans = [("全部", None)]
    for drop in (1, 2, 4):
        bad = set(np.argsort(loss)[::-1][:drop])
        plans.append((f"悪い{drop}組を除く", set().union(*(p for i, p in enumerate(parts) if i not in bad))))
    full = values(base, x)
    for label, only in plans:
        shift = corrected(m, s, calib, c, 4, only)
        final = with_shift(m, shift)
        score(f"{name} {label} +補正", values(pretend(m, s, only, shift)))
        if not cuda:
            score(f"実物 {label}", values(real(final, s, only), x), full)
            continue
        try:
            trt = session(dl.fixed_batch(real(final, s, only), B), dl.providers_for("tensorrt"),
                          ort.GraphOptimizationLevel.ORT_DISABLE_ALL)  # fmt: skip
            rb.infer(trt, x, 2 * B)
            t = time.time()
            out = rb.infer(trt, x, count)
            score(f"TensorRT {label} {count / (time.time() - t):,.0f} 局面/秒", out, full)
            del trt
        except Exception as e:  # noqa: BLE001
            say(f"TensorRT {label}: 失敗 {str(e)[:300]}")
