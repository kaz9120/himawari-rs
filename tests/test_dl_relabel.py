"""DL系モデルによる付け直しを検証する。

モデルは走らせない。勝率→評価値の変換、scoreの2バイト以外を触らないこと、
完了マーカーの扱いを、偽のラベラーで確かめる。
"""

import json
import struct
from pathlib import Path

import numpy as np
import pytest

from hmwr import cli, dataops, paths, proc
from hmwr.tools import dl_relabel


def test_to_score_is_the_inverse_of_the_trainer_sigmoid():
    p = np.array([0.5, 1 / (1 + np.exp(-1.0)), 1 / (1 + np.exp(1.0))])
    assert dl_relabel.to_score(p, 600.0).tolist() == [0, 600, -600]
    assert dl_relabel.to_score(p, 300.0).tolist() == [0, 300, -300]


def test_to_score_saturates_at_zero_and_one():
    """0と1はEPSで飽和させ、±30000を超えない。"""
    p = np.array([0.0, 1.0, 1e-9, 1 - 1e-9, dl_relabel.EPS])
    got = dl_relabel.to_score(p, 600.0)
    assert got.dtype == np.int16
    assert got[0] == got[2] == got[4] < 0
    assert got[1] == got[3] == -got[0]
    assert dl_relabel.to_score(p, 5000.0).tolist()[:2] == [-30000, 30000]


def records(scores):
    return b"".join(
        bytes([i % 251] * 32) + struct.pack("<h", s) + struct.pack("<HHbB", 7, 40 + i, 1, 0)
        for i, s in enumerate(scores)
    )


def test_relabel_rewrites_only_the_score(tmp_path):
    src = tmp_path / "s.psv"
    dst = tmp_path / "t.psv"
    src.write_bytes(records([100, -200, 30000]))

    values = iter([np.array([0.5, 0.25]), np.array([0.75])])

    def labeler(rows):
        assert rows.shape[1] == 40
        return next(values)

    stats = dl_relabel.relabel(src, dst, labeler, scale=600.0, batch=2, report=lambda _: None)
    out = dst.read_bytes()
    assert len(out) == 120
    for i, want in enumerate([0, -659, 659]):
        row = out[i * 40 : (i + 1) * 40]
        assert row[:32] == bytes([i % 251] * 32)
        assert struct.unpack_from("<h", row, 32)[0] == want
        assert struct.unpack_from("<HHbB", row, 34) == (7, 40 + i, 1, 0)
    assert stats["positions"] == 3
    assert stats["scale"] == 600.0
    assert stats["mean_abs_new"] == pytest.approx((0 + 659 + 659) / 3, abs=0.1)


def test_relabel_limit_stops_early(tmp_path):
    src = tmp_path / "s.psv"
    dst = tmp_path / "t.psv"
    src.write_bytes(records([1, 2, 3, 4]))
    stats = dl_relabel.relabel(
        src, dst, lambda rows: np.full(len(rows), 0.5), limit=3, report=lambda _: None
    )
    assert stats["positions"] == 3
    assert dst.stat().st_size == 120


def test_ranges_joined_equal_the_whole(train):
    """範囲に分けて付け直した出力を順につなぐと、全体を1回で付け直した出力になる。"""
    (train / "s.psv").write_bytes(records([10, -20, 30, -40, 50]))
    argv = ["--in", "s", "--labeler", "rescale", "--scale", "300"]
    assert cli.main(["data", "relabel", "all", *argv]) == proc.OK
    assert cli.main(["data", "relabel", "a", *argv, "--count", "2"]) == proc.OK
    assert cli.main(["data", "relabel", "b", *argv, "--start", "2"]) == proc.OK
    assert (train / "a.psv").stat().st_size == 80
    joined = (train / "a.psv").read_bytes() + (train / "b.psv").read_bytes()
    assert joined == (train / "all.psv").read_bytes()
    done = json.loads((train / "b.psv.done").read_text())
    assert done["commands"][0].endswith(" --start 2")


@pytest.mark.parametrize("extra", [["--start", "5"], ["--limit", "1", "--start", "1"], ["--count", "0"]])
def test_ranges_outside_the_input_are_refused(train, extra):
    argv = ["data", "relabel", "t", "--in", "s", "--labeler", "rescale", *extra]
    assert cli.main(argv) != proc.OK
    assert not (train / "t.psv").exists()


@pytest.fixture
def train(tmp_path, monkeypatch):
    train = tmp_path / "train"
    train.mkdir()
    (train / "s.psv").write_bytes(records([100, -100]))
    monkeypatch.setattr(paths, "TRAIN", train)
    monkeypatch.setattr(paths, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(paths, "STATUS", tmp_path / "status")
    monkeypatch.setattr(
        dataops, "make_labeler", lambda args: (lambda rows: np.full(len(rows), 0.5))
    )
    return train


def test_cli_relabel_writes_output_and_done_mark(train):
    argv = ["data", "relabel", "t", "--in", "s", "--scale", "430"]
    assert cli.main(argv) == proc.OK
    out = (train / "t.psv").read_bytes()
    assert struct.unpack_from("<h", out, 32)[0] == 0
    done = json.loads((train / "t.psv.done").read_text())
    assert done["commands"] == [
        "relabel --labeler dlshogi --model data/models/dlshogi/model-dr2_exhi.onnx"
        f" --scale 430 --in {paths.rel(train / 's.psv')}"
    ]
    assert done["stats"]["positions"] == 2
    # 同じ条件なら済み、違う条件なら止める
    assert cli.main(argv) == proc.OK
    assert cli.main(["data", "relabel", "t", "--in", "s", "--scale", "600"]) == proc.RUNTIME


def test_cli_relabel_dry_run(capsys):
    assert cli.main(["--dry-run", "data", "relabel", "t", "--in", "s"]) == proc.OK
    lines = [x for x in capsys.readouterr().out.splitlines() if x.startswith("[dry-run]")]
    assert lines[0].startswith("[dry-run] relabel --labeler dlshogi")
    assert lines[1] == "[dry-run] mv data/train/t.psv.part data/train/t.psv"
    assert lines[2] == "[dry-run] ログ: data/logs/relabel-t.log"


def test_rescale_labeler_shrinks_scores_by_the_ratio(tmp_path):
    src = tmp_path / "s.psv"
    dst = tmp_path / "t.psv"
    src.write_bytes(records([600, -1200, 8289, 0]))
    dl_relabel.relabel(src, dst, dl_relabel.RescaleLabeler(), scale=300.0, report=lambda _: None)
    out = dst.read_bytes()
    got = [struct.unpack_from("<h", out, i * 40 + 32)[0] for i in range(4)]
    assert got == [300, -600, 4144, 0]


def test_cli_rescale_runs_without_a_model(tmp_path, monkeypatch):
    """rescale はモデルを読まないので、モデルの無い環境でも通る。"""
    train = tmp_path / "train"
    train.mkdir()
    (train / "s.psv").write_bytes(records([600, -600]))
    monkeypatch.setattr(paths, "TRAIN", train)
    monkeypatch.setattr(paths, "LOGS", tmp_path / "logs")
    monkeypatch.setattr(paths, "STATUS", tmp_path / "status")
    monkeypatch.setattr(paths, "REPO", tmp_path)  # モデルの既定パスが存在しない
    argv = ["data", "relabel", "t", "--in", "s", "--labeler", "rescale", "--scale", "300"]
    assert cli.main(argv) == proc.OK
    out = (train / "t.psv").read_bytes()
    assert [struct.unpack_from("<h", out, i * 40 + 32)[0] for i in range(2)] == [300, -300]
    done = json.loads((train / "t.psv.done").read_text())
    assert done["commands"][0].startswith("relabel --labeler rescale --scale 300 --in ")


def test_in_place_rewrites_scores_keeps_a_sidecar_and_resumes(tmp_path):
    """その場の書き換えは、元のscoreをsidecarへ控え、進み具合から続けられる。"""
    src = tmp_path / "s.psv"
    src.write_bytes(records([100, -200, 300, -400, 500]))
    rec = {"labeler": "rescale", "model": None, "scale": 300.0}
    # 先に2件だけ書き換えたところで止まった状態を作る
    state = dl_relabel.relabel_in_place(
        src, dl_relabel.RescaleLabeler(), scale=300.0, start=1, count=2, record=rec,
        batch=1, report=lambda _: None,
    )
    assert state["done"] == 2 and state["finished"]
    out = src.read_bytes()
    got = [struct.unpack_from("<h", out, i * 40 + 32)[0] for i in range(5)]
    assert got == [100, -100, 150, -400, 500]
    side = dl_relabel.sidecar_path(src).read_bytes()
    assert struct.unpack_from("<hh", side, 2) == (-200, 300)
    # 同じ条件で呼び直すと済みで何もしない
    again = dl_relabel.relabel_in_place(
        src, dl_relabel.RescaleLabeler(), scale=300.0, start=1, count=2, record=rec,
        report=lambda _: None,
    )
    assert again["done"] == 2
    assert src.read_bytes() == out
    # 条件が違えば止まる
    with pytest.raises(ValueError):
        dl_relabel.relabel_in_place(
            src, dl_relabel.RescaleLabeler(), scale=600.0, start=1, count=2, record={**rec, "scale": 600.0},
            report=lambda _: None,
        )


def test_in_place_resumes_from_progress(tmp_path, monkeypatch):
    src = tmp_path / "s.psv"
    src.write_bytes(records([600, 600, 600, 600]))
    rec = {"labeler": "rescale", "model": None, "scale": 300.0}
    calls = []

    def labeler(rows):
        calls.append(len(rows))
        if len(calls) == 2:
            raise RuntimeError("落ちた")
        return dl_relabel.RescaleLabeler()(rows)

    with pytest.raises(RuntimeError):
        dl_relabel.relabel_in_place(src, labeler, scale=300.0, start=0, count=4, record=rec,
                                    batch=2, report=lambda _: None)
    prog = json.loads(dl_relabel.progress_path(src).read_text())
    assert prog["done"] == 2 and prog["sidecar_done"] == 4
    state = dl_relabel.relabel_in_place(src, dl_relabel.RescaleLabeler(), scale=300.0, start=0, count=4,
                                        record=rec, batch=2, report=lambda _: None)
    assert state["done"] == 4
    out = src.read_bytes()
    assert [struct.unpack_from("<h", out, i * 40 + 32)[0] for i in range(4)] == [300] * 4
    side = dl_relabel.sidecar_path(src).read_bytes()
    assert struct.unpack_from("<hhhh", side, 0) == (600, 600, 600, 600)


def test_cli_in_place_dry_run(capsys):
    assert cli.main(["--dry-run", "data", "relabel", "t", "--in-place", "--start", "0", "--count", "10"]) == proc.OK
    out = capsys.readouterr().out
    assert "その場で書き換える" in out and "scores-before.i16" in out


def test_relabel_resumes_from_what_was_written(tmp_path):
    """書きかけの続きから書き、相関には残した分も数える。"""
    src, dst = tmp_path / "s.psv", tmp_path / "t.psv"
    src.write_bytes(records([600, -1200, 300, 900]))
    whole = dl_relabel.relabel(src, dst, dl_relabel.RescaleLabeler(), scale=300.0, batch=1, report=lambda _: None)
    want = dst.read_bytes()
    dst.write_bytes(want[: 2 * 40 + 7])  # 3件目の途中で切れた
    seen = []

    def labeler(rows):
        seen.append(len(rows))
        return dl_relabel.RescaleLabeler()(rows)

    got = dl_relabel.relabel(src, dst, labeler, scale=300.0, batch=1, resume=True, report=lambda _: None)
    assert dst.read_bytes() == want
    assert sum(seen) == 2
    assert got["corr_old_new"] == whole["corr_old_new"] and got["mean_abs_new"] == whole["mean_abs_new"]


def test_relabel_resume_rejects_another_input(tmp_path):
    src, dst = tmp_path / "s.psv", tmp_path / "t.psv"
    src.write_bytes(records([600, -1200]))
    dst.write_bytes(bytes(40))
    with pytest.raises(ValueError, match="入力と違う"):
        dl_relabel.relabel(src, dst, dl_relabel.RescaleLabeler(), resume=True, report=lambda _: None)


def test_prefetched_keeps_order_and_raises():
    assert list(dl_relabel.prefetched(lambda i: i * i, 20, ahead=2)) == [i * i for i in range(20)]

    def broken(i):
        if i == 3:
            raise RuntimeError("落ちた")
        return i

    with pytest.raises(RuntimeError, match="落ちた"):
        list(dl_relabel.prefetched(broken, 5))


def test_aoba_ply_plane_follows_the_40_ply_steps():
    """190手まで0、230手まで1段目、470手まで7段目、それより後は8段目。"""
    got = [dl_relabel.aoba_ply_plane(p) for p in (0, 190, 191, 229, 230, 469, 470, 600)]
    assert got == [None, None, 0, 0, 1, 6, 7, 7]


def test_aoba_features2_moves_the_dlshogi_planes():
    base = np.zeros((57, 9, 9), dtype=np.float32)
    base[0:8] = 1  # 手番側の歩（8枚で打ち切り）
    base[8] = 1  # 手番側の香1枚
    base[28:30] = 1  # 相手側の歩2枚
    base[55] = 1  # 相手側の飛の2枚目
    base[56] = 1  # 王手
    out = np.zeros((dl_relabel.AOBA_FEATURES2, 9, 9), dtype=np.float32)
    dl_relabel.aoba_features2(base, (11, 2), True, 200, out)
    on = [i for i in range(len(out)) if out[i].all()]
    assert on == [*range(11), 18, 38, 39, 75, 76, 77, 78]
    assert out.sum() == len(on) * 81


def test_cli_aobazero_uses_its_own_model(capsys):
    argv = ["--dry-run", "data", "relabel", "t", "--in", "s", "--labeler", "aobazero"]
    assert cli.main(argv) == proc.OK
    assert "--labeler aobazero --model data/models/aobazero/20250407" in capsys.readouterr().out


def test_short_batch_is_padded_to_the_fixed_shape():
    x = {"a": np.ones((2, 3), dtype=np.float32)}
    got = dl_relabel.padded(x, 4)["a"]
    assert got.shape == (4, 3)
    assert got.dtype == np.float32
    assert got.sum() == 6
    assert dl_relabel.padded(x, 2)["a"] is x["a"]


def test_fixed_batch_drops_the_padding_and_keeps_the_order():
    """固めた形で推論しても、端数の局面が抜けたり、埋めた分が混ざったりしない。"""

    class Echo:
        def run(self, _, x):
            assert len(x["v"]) == 4
            return [x["v"]]

    lab = object.__new__(dl_relabel.DlshogiLabeler)
    lab.infer_batch, lab.fixed, lab.logit, lab.session = 4, True, True, Echo()
    lab._features = lambda rows: {"v": rows[:, :1].astype(np.float32)}
    rows = np.arange(10, dtype=np.uint8).reshape(-1, 1)
    want = 1 / (1 + np.exp(-np.arange(10.0)))
    assert lab(rows) == pytest.approx(want)


def test_fixed_batch_rewrites_only_the_first_dimension():
    onnx = pytest.importorskip("onnx")
    value = onnx.helper.make_tensor_value_info
    graph = onnx.helper.make_graph(
        [onnx.helper.make_node("Relu", ["x"], ["y"])], "g",
        [value("x", onnx.TensorProto.FLOAT, ["n", 62, 9, 9])], [value("y", onnx.TensorProto.FLOAT, None)],
    )  # fmt: skip
    m = onnx.load_from_string(dl_relabel.fixed_batch(onnx.helper.make_model(graph).SerializeToString(), 512))
    assert [d.dim_value for d in m.graph.input[0].type.tensor_type.shape.dim] == [512, 62, 9, 9]


@pytest.mark.parametrize(("device", "precision"), [("cpu", "fp16"), ("tensorrt", "fp32")])
def test_unsupported_precision_is_refused(device, precision):
    pytest.importorskip("cshogi")
    pytest.importorskip("onnxruntime")
    with pytest.raises(ValueError, match="fp16"):
        dl_relabel.DlshogiLabeler(Path("none.onnx"), device, precision)
