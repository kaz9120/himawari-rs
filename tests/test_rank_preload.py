"""ランキング群を先にメモリへ集めても、引く群と順序が変わらない。"""

import sys

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("torch")
pytest.importorskip("himawari")

from hmwr import paths  # noqa: E402

sys.path.insert(0, str(paths.REPO / "training"))
import dataset  # noqa: E402


def test_先に集めても同じ群を同じ順に引く(tmp_path, monkeypatch):
    n, batch, steps = 1000, 64, 7
    path = tmp_path / "rank.rankpsv"
    np.random.default_rng(1).integers(0, 256, size=(n, 120), dtype=np.uint8).tofile(path)
    # 読む単位の境目をまたぐ大きさにする
    preload = dataset.RankLoader._preload
    monkeypatch.setattr(dataset.RankLoader, "_preload", lambda self, p, s: preload(self, p, s, block=333))

    plain = dataset.RankLoader(path, batch, seed=3)
    ahead = dataset.RankLoader(path, batch, seed=3, preload_steps=steps)
    for _ in range(steps):
        assert np.array_equal(plain._read(), ahead._read())
    with pytest.raises(IndexError):
        ahead._read()
