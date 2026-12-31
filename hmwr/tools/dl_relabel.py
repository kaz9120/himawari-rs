"""DL系モデルの推論1回の評価値で、psvのscoreを付け直す。

局面・指し手・勝敗・手数はそのまま残し、scoreの2バイトだけを書き換える。
モデルは勝率pを返すので、学習器の勝率変換 `sigmoid(cp / 600)` の逆で
`cp = scale × logit(p)` へ戻す。scaleを600から下げることは、推論側の
`FV_SCALE` を上げることと、λの評価値部分では等価になる。

推論の裏側は差し替えられる。dlshogiとAobaZeroのONNXがあり、どちらもcshogiで
入力特徴を作り、onnxruntimeで推論する。cshogiとonnxruntimeは学習の依存には
入れず、使うときだけ読み込む。
"""

from __future__ import annotations

import json
import math
import os
import queue
import threading
import time
from pathlib import Path
from typing import Callable, Protocol

import numpy as np

PSV_BYTES = 40
SCORE_OFFSET = 32  # i16、リトルエンディアン
PLY_OFFSET = 36  # game_ply（u16、リトルエンディアン）
SCORE_LIMIT = 30000  # mateの飽和。旧psv relabelと揃えた値
DEFAULT_SCALE = 600.0  # training/model.py の SIGMOID_SCALE
EPS = 1e-6


class Labeler(Protocol):
    def __call__(self, records: np.ndarray) -> np.ndarray:
        """psvのレコード（N×40のuint8）に、手番側の勝率（N、float）を返す。"""


def to_score(p: np.ndarray, scale: float) -> np.ndarray:
    """勝率をscoreへ戻す。0と1は飽和させ、±SCORE_LIMITで止める。"""
    q = np.clip(p.astype(np.float64), EPS, 1.0 - EPS)
    cp = scale * np.log(q / (1.0 - q))
    return np.clip(np.rint(cp), -SCORE_LIMIT, SCORE_LIMIT).astype(np.int16)


def relabel(
    src: Path,
    dst: Path,
    labeler: Labeler,
    *,
    scale: float = DEFAULT_SCALE,
    batch: int = 4096,
    start: int = 0,
    limit: int | None = None,
    resume: bool = False,
    report: Callable[[str], None] = print,
    progress: Callable[[int], None] | None = None,
) -> dict:
    """srcのstart件目からlimit件のscoreを付け直してdstへ書く。元と新しいscoreの相関と規模を返す。

    progressを渡すと、バッチごとに処理済みの件数で呼ぶ（状態ファイル用）。
    resumeなら、dstに書けている分を残して続きから書く。相関には残した分も数える。
    """
    total = max(src.stat().st_size // PSV_BYTES - start, 0)
    if limit is not None:
        total = min(total, limit)
    started = time.time()
    done = 0
    last = started
    # 元のscoreと新しいscoreの相関を、1パスで積む
    n = 0.0
    sx = sy = sxx = syy = sxy = 0.0
    abs_x = abs_y = 0.0
    # 書けている件数。レコードの途中で切れた端数は書き直す
    kept = min(dst.stat().st_size // PSV_BYTES, total) if resume and dst.is_file() else 0
    if kept:
        report(f"再開: {kept:,}/{total:,} から")
    with open(src, "rb") as fin, open(dst, "r+b" if kept else "w+b") as fout:
        fin.seek(start * PSV_BYTES)
        while done < total:
            reuse = done < kept
            want = min(batch, (kept if reuse else total) - done)
            chunk = np.frombuffer(fin.read(want * PSV_BYTES), dtype=np.uint8)
            if chunk.size == 0:
                break
            rows = chunk.reshape(-1, PSV_BYTES).copy()
            old = rows[:, SCORE_OFFSET : SCORE_OFFSET + 2].copy().view("<i2").ravel()
            if reuse:
                wrote = np.frombuffer(fout.read(want * PSV_BYTES), dtype=np.uint8).reshape(-1, PSV_BYTES)
                new = wrote[:, SCORE_OFFSET : SCORE_OFFSET + 2].copy().view("<i2").ravel()
                rows[:, SCORE_OFFSET : SCORE_OFFSET + 2] = wrote[:, SCORE_OFFSET : SCORE_OFFSET + 2]
                if not np.array_equal(rows, wrote):
                    raise ValueError(f"書きかけの局面が入力と違う: {dst} の {done:,}件目から")
            else:
                new = to_score(labeler(rows), scale)
                rows[:, SCORE_OFFSET : SCORE_OFFSET + 2] = new.astype("<i2").view(np.uint8).reshape(-1, 2)
                fout.seek(done * PSV_BYTES)
                fout.write(rows.tobytes())
                fout.flush()
            x = old.astype(np.float64)
            y = new.astype(np.float64)
            n += len(x)
            sx += x.sum()
            sy += y.sum()
            sxx += (x * x).sum()
            syy += (y * y).sum()
            sxy += (x * y).sum()
            abs_x += np.abs(x).sum()
            abs_y += np.abs(y).sum()
            done += len(rows)
            if progress:
                progress(done)
            now = time.time()
            if now - last >= 60:
                rate = max(done - kept, 0) / (now - started)
                eta = (total - done) / rate if rate > 0 else float("inf")
                report(f"{done:,}/{total:,} 局面 {rate:,.0f} 局面/秒 残り {eta / 3600:.1f} 時間")
                last = now
    elapsed = time.time() - started
    cov = sxy / n - (sx / n) * (sy / n) if n else 0.0
    vx = sxx / n - (sx / n) ** 2 if n else 0.0
    vy = syy / n - (sy / n) ** 2 if n else 0.0
    corr = cov / math.sqrt(vx * vy) if vx > 0 and vy > 0 else float("nan")
    return {
        "positions": done,
        "seconds": round(elapsed, 1),
        "positions_per_second": round((done - kept) / elapsed) if elapsed > 0 else 0,
        "scale": scale,
        "corr_old_new": round(corr, 4),
        "mean_abs_old": round(abs_x / n, 1) if n else 0.0,
        "mean_abs_new": round(abs_y / n, 1) if n else 0.0,
    }


class RescaleLabeler:
    """既存のscoreを勝率へ戻すだけのラベラー。推論はしない。

    `to_score(p, S)` と組むと、scoreが `S / 600` 倍になる。スケールの水準を
    振るとき、推論を1回で済ませるために使う。飽和（±8289）はそのまま比率で縮む。
    """

    device = "none"

    def __init__(self, scale: float = DEFAULT_SCALE):
        self.scale = scale

    def __call__(self, records: np.ndarray) -> np.ndarray:
        old = records[:, SCORE_OFFSET : SCORE_OFFSET + 2].copy().view("<i2").ravel()
        return 1.0 / (1.0 + np.exp(-old.astype(np.float64) / self.scale))


# --- その場で書き換える ----------------------------------------------------


def progress_path(path: Path) -> Path:
    return path.with_name(path.name + ".relabel.json")


def sidecar_path(path: Path) -> Path:
    """書き換える前のscoreを控える場所。レコードの通し番号×2バイトの位置に置く。"""
    return path.with_name(path.name + ".scores-before.i16")


def _fsync(fh) -> None:
    fh.flush()
    os.fsync(fh.fileno())


def relabel_in_place(
    path: Path,
    labeler: Labeler,
    *,
    scale: float,
    start: int,
    count: int,
    record: dict,
    batch: int = 4096,
    report: Callable[[str], None] = print,
    progress: Callable[[int], None] | None = None,
) -> dict:
    """pathのscoreを、レコード[start, start+count)の範囲でその場で書き換える。

    出力を別に作らないので、314GBのpsvでも空きが要らない。書き換える前の
    scoreはsidecarへ控え、進み具合はprogressへ書く。順序は、sidecar→psvの
    順で書き、それぞれfsyncしてからprogressを進める。途中で落ちても、
    sidecarに控えた後のレコードしか書き換えていない。

    recordには条件（labeler、model、scale）を入れる。progressがあれば条件を
    照合し、同じなら続きから、違えば止める。
    """
    total = path.stat().st_size // PSV_BYTES
    if start < 0 or count <= 0 or start + count > total:
        raise ValueError(f"範囲が外れている: [{start}, {start + count}) / {total}")
    prog = progress_path(path)
    state = {
        **record,
        "start": start,
        "count": count,
        "done": 0,
        "sidecar_done": 0,
        "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "finished": None,
    }
    if prog.is_file():
        before = json.loads(prog.read_text(encoding="utf-8"))
        keys = ("labeler", "model", "precision", "scale", "start", "count")
        if any(before.get(k) != state.get(k) for k in keys):
            raise ValueError(
                f"進み具合の記録と条件が違う: {prog}\n前回: "
                + ", ".join(f"{k}={before.get(k)}" for k in keys)
            )
        if before.get("finished"):
            report(f"済み: {path}（{before['done']:,}局面を書き換え済み）")
            return before
        state.update(done=before["done"], sidecar_done=before["sidecar_done"], started=before["started"])
        report(f"再開: {state['done']:,}/{count:,} から")

    def save() -> None:
        state["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        tmp = prog.with_name(prog.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(prog)

    began = time.time()
    began_done = state["done"]
    last = began
    with open(path, "r+b") as psv, open(sidecar_path(path), "r+b" if sidecar_path(path).exists() else "w+b") as side:
        while state["done"] < count:
            i = start + state["done"]
            want = min(batch, count - state["done"])
            psv.seek(i * PSV_BYTES)
            rows = np.frombuffer(psv.read(want * PSV_BYTES), dtype=np.uint8).reshape(-1, PSV_BYTES).copy()
            if state["sidecar_done"] <= state["done"]:
                old = rows[:, SCORE_OFFSET : SCORE_OFFSET + 2].copy()
                side.seek(i * 2)
                side.write(old.tobytes())
                _fsync(side)
                state["sidecar_done"] = state["done"] + want
                save()
            new = to_score(labeler(rows), scale)
            rows[:, SCORE_OFFSET : SCORE_OFFSET + 2] = new.astype("<i2").view(np.uint8).reshape(-1, 2)
            psv.seek(i * PSV_BYTES)
            psv.write(rows.tobytes())
            _fsync(psv)
            state["done"] += want
            save()
            if progress:
                progress(state["done"])
            now = time.time()
            if now - last >= 60:
                rate = (state["done"] - began_done) / (now - began)
                eta = (count - state["done"]) / rate if rate > 0 else float("inf")
                report(f"{state['done']:,}/{count:,} 局面 {rate:,.0f} 局面/秒 残り {eta / 3600:.1f} 時間")
                last = now
    state["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    state["seconds"] = round(time.time() - began, 1)
    save()
    return state


# --- dlshogi --------------------------------------------------------------


def providers_for(device: str) -> list:
    """onnxruntimeのプロバイダ。CoreMLはMLProgram形式でfp32の値がCPUと一致する。

    既定のNeuralNetwork形式はfp16で、勝率が0.005ほどずれた（2026-09-18の実測）。
    """
    if device == "cpu":
        return ["CPUExecutionProvider"]
    if device == "coreml":
        return [("CoreMLExecutionProvider", {"ModelFormat": "MLProgram"}), "CPUExecutionProvider"]
    if device == "cuda":
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    if device == "tensorrt":
        options = {"trt_fp16_enable": "True", "trt_max_workspace_size": str(8 << 30)}
        return [("TensorrtExecutionProvider", options), "CUDAExecutionProvider"]
    raise ValueError(f"知らないデバイス: {device}（cpu / coreml / cuda / tensorrt）")


def auto_device() -> str:
    import onnxruntime as ort

    have = ort.get_available_providers()
    if "CUDAExecutionProvider" in have:
        return "cuda"
    if "CoreMLExecutionProvider" in have:
        return "coreml"
    return "cpu"


# CUDAでの推論のバッチ。L4の実測で256が1024より2割速かった（2026-12-14）
CUDA_INFER_BATCH = 256
# TensorRTのバッチ。形が変わるたびに作り直すので固定する。T4の実測で256より4%速く、
# 1024とは差がなかった（2026-12-31）
TRT_INFER_BATCH = 512


def logit_model(model: Path, precision: str) -> bytes:
    """勝率の出力を、最後のsigmoidの手前の値に付け替えたONNXを返す。

    fp16のままsigmoidを通すと、勝率が1に近い局面が1へ張り付き、評価値が
    最大2,360ずれた。手前の値をfp32で受け取れば、平均2.8、最大24に収まる。
    """
    import onnx

    m = onnx.load(str(model))
    last = next(n for n in m.graph.node if "output_value" in n.output)
    if last.op_type != "Sigmoid":
        raise RuntimeError(f"output_value の手前がSigmoidではない: {last.op_type}")
    logit = last.input[0]
    m.graph.node.remove(last)
    del m.graph.output[:]
    m.graph.output.append(onnx.helper.make_tensor_value_info(logit, onnx.TensorProto.FLOAT, [None, 1]))
    if precision == "fp16":
        import warnings

        from onnxconverter_common import float16

        with warnings.catch_warnings():
            # 1e-7未満の重みを丸めるたびに警告が出る
            warnings.simplefilter("ignore")
            m = float16.convert_float_to_float16(m, keep_io_types=True)
    return m.SerializeToString()


def fixed_batch(model: bytes, batch: int) -> bytes:
    """入力の1次元目をbatchに固めたONNXを返す。TensorRTは形ごとに最適化するので要る。"""
    import onnx

    m = onnx.load_from_string(model)
    for x in m.graph.input:
        x.type.tensor_type.shape.dim[0].Clear()
        x.type.tensor_type.shape.dim[0].dim_value = batch
    del m.graph.value_info[:]
    return m.SerializeToString()


def padded(x: dict, batch: int) -> dict:
    """端数のバッチを0で埋めて、固めた形に合わせる。"""
    return {
        k: v if len(v) == batch else np.concatenate([v, np.zeros((batch - len(v), *v.shape[1:]), v.dtype)])
        for k, v in x.items()
    }


def prefetched(make: Callable[[int], object], count: int, ahead: int = 8):
    """make(0)…make(count-1) を別スレッドで先に作り、順に返す。作る側の例外は受け取る側で投げる。"""
    q: queue.Queue = queue.Queue(maxsize=ahead)
    stop = threading.Event()

    def put(item) -> None:
        while not stop.is_set():
            try:
                return q.put(item, timeout=0.5)
            except queue.Full:
                continue

    def produce() -> None:
        try:
            for i in range(count):
                if stop.is_set():
                    return
                put((make(i), None))
        except BaseException as e:
            put((None, e))

    threading.Thread(target=produce, daemon=True).start()
    try:
        for _ in range(count):
            item, error = q.get()
            if error is not None:
                raise error
            yield item
    finally:
        stop.set()


class DlshogiLabeler:
    """dlshogiのONNXで、手番側の勝率を返す。

    入力特徴はcshogiの `dlshogi.make_input_features` で作る（62+57面）。
    勝率は手番側から見た値になる。psvのscoreも手番側から見た値なので、
    向きの変換は要らない。

    GPUでは小さいバッチに割って推論し、その間に次の入力特徴を先読みする。
    """

    def __init__(self, model: Path, device: str | None = None, precision: str = "fp32"):
        try:
            import cshogi
            import onnxruntime as ort
            from cshogi import dlshogi
        except ImportError as e:  # pragma: no cover - 環境依存
            raise RuntimeError(
                "cshogi と onnxruntime が要る（pip install cshogi onnxruntime）。"
                "cshogiがclangで通らないときは、square.hppの列挙子の初期化を"
                "整数へキャストする（Issue #556）"
            ) from e
        self.device = device or auto_device()
        gpu = self.device in ("cuda", "tensorrt")
        if precision == "fp16" and not gpu:
            raise ValueError(f"fp16はcudaとtensorrtでだけ使える（いまは {self.device}）")
        if precision != "fp16" and self.device == "tensorrt":
            raise ValueError("tensorrtは --precision fp16 でだけ使える")
        self.logit = precision == "fp16"
        options = ort.SessionOptions()
        options.log_severity_level = 3  # CoreMLの分割の警告を黙らせる。値には影響しない
        if gpu and hasattr(ort, "preload_dlls"):
            ort.preload_dlls()
        if self.device == "tensorrt":
            import tensorrt  # noqa: F401 - onnxruntimeが使うライブラリを先に読み込む
        providers = providers_for(self.device)
        self.fixed = self.device == "tensorrt"
        source = logit_model(model, precision) if self.logit else str(model)
        self.session = ort.InferenceSession(
            fixed_batch(source, TRT_INFER_BATCH) if self.fixed else source,
            sess_options=options, providers=providers,
        )  # fmt: skip
        want = providers[0] if isinstance(providers[0], str) else providers[0][0]
        if self.session.get_providers()[0] != want:
            # onnxruntimeは使えないプロバイダを黙って外し、CPUで走る
            raise RuntimeError(f"{want} で動いていない: {self.session.get_providers()}")
        self.infer_batch = {"cuda": CUDA_INFER_BATCH, "tensorrt": TRT_INFER_BATCH}.get(self.device)
        self.board = cshogi.Board()
        self.dlshogi = dlshogi
        self.f1 = dlshogi.FEATURES1_NUM
        self.f2 = dlshogi.FEATURES2_NUM
        self._check_inputs()

    def _check_inputs(self) -> None:
        """モデルの入力の面数を、作る特徴と照合する。取り違えたモデルを推論の前に止める。"""
        got = {i.name: i.shape[1] for i in self.session.get_inputs()}
        want = {k: v.shape[1] for k, v in self._features(np.zeros((0, PSV_BYTES), dtype=np.uint8)).items()}
        if got != want:
            raise ValueError(f"モデルの入力の面数が合わない: モデル {got}、{type(self).__name__} {want}")

    def _features(self, records: np.ndarray) -> dict:
        n = len(records)
        x1 = np.zeros((n, self.f1, 9, 9), dtype=np.float32)
        x2 = np.zeros((n, self.f2, 9, 9), dtype=np.float32)
        for k in range(n):
            self.board.set_psfen(records[k, :32])
            self.dlshogi.make_input_features(self.board, x1[k], x2[k])
        return {"input1": x1, "input2": x2}

    def __call__(self, records: np.ndarray) -> np.ndarray:
        size = self.infer_batch or max(len(records), 1)
        count = math.ceil(len(records) / size)

        def make(i: int) -> dict:
            x = self._features(records[i * size : (i + 1) * size])
            return padded(x, size) if self.fixed else x

        out = [
            self.session.run(None if self.logit else ["output_value"], x)[0].reshape(-1)
            for x in prefetched(make, count)
        ]
        values = (np.concatenate(out) if out else np.zeros(0, dtype=np.float32))[: len(records)]
        return 1.0 / (1.0 + np.exp(-values.astype(np.float64))) if self.logit else values


# AobaZeroの2つ目の入力の並び。持ち駒（歩18、他20）×2、王手、後手番、手数8段
AOBA_HAND = 38
AOBA_FEATURES2 = AOBA_HAND * 2 + 1 + 1 + 8
AOBA_CHECK = AOBA_HAND * 2
AOBA_WHITE = AOBA_CHECK + 1
AOBA_PLY = AOBA_WHITE + 1
DL_PAWN, AOBA_PAWN = 8, 18
DL_HAND = DL_PAWN + 20


def aoba_ply_plane(ply: int) -> int | None:
    """手数の段（0〜7）。190手まではどの面も立てない。

    配布元のエンジンは引き分けの手数に合わせて手数を引き伸ばすが、教師の局面には
    引き分けの手数がないので、そのままの手数を使う。
    """
    return min((ply - 190) // 40, 7) if ply > 190 else None


def aoba_features2(base: np.ndarray, pawns: tuple[int, int], white: bool, ply: int, out: np.ndarray) -> None:
    """dlshogiの2つ目の入力baseから、AobaZeroの2つ目の入力をoutへ書く。outは0で渡す。

    pawnsは持ち駒の歩の枚数で、(手番側, 相手側) の順。dlshogiの面は歩を8枚で打ち切る。
    """
    for side, n in enumerate(pawns):
        src, dst = DL_HAND * side, AOBA_HAND * side
        out[dst : dst + n] = 1
        out[dst + AOBA_PAWN : dst + AOBA_HAND] = base[src + DL_PAWN : src + DL_HAND]
    out[AOBA_CHECK] = base[DL_HAND * 2]
    out[AOBA_WHITE] = white
    plane = aoba_ply_plane(ply)
    if plane is not None:
        out[AOBA_PLY + plane] = 1


class AobaZeroLabeler(DlshogiLabeler):
    """AobaZero（2025年の選手権版）のONNXで、手番側の勝率を返す。

    dlshogiを元にしたモデルで、1つ目の入力は同じ、2つ目の入力だけが違う。
    """

    def _features(self, records: np.ndarray) -> dict:
        n = len(records)
        x1 = np.zeros((n, self.f1, 9, 9), dtype=np.float32)
        x2 = np.zeros((n, AOBA_FEATURES2, 9, 9), dtype=np.float32)
        base = np.empty((self.f2, 9, 9), dtype=np.float32)
        plies = records[:, PLY_OFFSET : PLY_OFFSET + 2].copy().view("<u2").ravel()
        for k in range(n):
            self.board.set_psfen(records[k, :32])
            base.fill(0)
            self.dlshogi.make_input_features(self.board, x1[k], base)
            turn = self.board.turn
            hands = self.board.pieces_in_hand
            aoba_features2(base, (hands[turn][0], hands[1 - turn][0]), turn == 1, int(plies[k]), x2[k])
        return {"input1": x1, "input2": x2}
