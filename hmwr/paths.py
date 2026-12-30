"""リポジトリの場所と、名前から決まる置き場を集める。

**名前を検証するのはここだけである。** ログ・棋譜・バイナリのファイル名は
すべて実験名から機械的に決まるので、入口で1回検査すれば以後は信用できる。
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

BIN = REPO / "data" / "bin"
LOGS = REPO / "data" / "logs"
NETS = REPO / "data" / "nets"
SPRT = REPO / "data" / "sprt"
SPSA = REPO / "data" / "spsa"
NPS = REPO / "data" / "nps"  # NPSの計測の結果
BOOK = REPO / "data" / "book"
TRAIN = REPO / "data" / "train"
STATUS = REPO / "data" / "status"  # 状態ファイル
PROFILE = REPO / "data" / "profile"
LEDGER = REPO / "data" / "ledger"  # 点数を付けた局面の台帳
RAW = REPO / "data" / "raw"
# DL系モデル。配布元から手で置くもので、hmwrは読むだけ
MODELS = REPO / "data" / "models"

SCRIPTS = REPO / "scripts"
CHECKPOINTS = REPO / "training" / "checkpoints"
# 学習の記録（registry.tsv）と学習曲線のTSV。TensorBoardと同じ置き場にある
RUNS = REPO / "training" / "runs"

# 書き込みのある置き場の名前。テストはこの全部を一時ディレクトリへ移す
# （tests/conftest.py）。置き場を足したらここにも足す
PLACES = (
    "BIN", "LOGS", "NETS", "SPRT", "SPSA", "NPS", "BOOK", "TRAIN", "STATUS",
    "PROFILE", "LEDGER", "RAW", "CHECKPOINTS", "RUNS",
)  # fmt: skip

# 上の置き場の根。本番ではリポジトリそのもので、テストでだけ一時ディレクトリになる。
# 表示（rel）はここからの相対にするので、移しても表示は変わらない
WORK = REPO

# 実験名。ファイル名になるので、パス区切りと空白を弾く。ネット名は
# アンダースコアを含むため（pairprod_2990M_q1）、そこは許す
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# ネットワークの構成。<FT>x<L1>[x<L2>][e<E>[-f2_minatt]] の形だけを通す（512x16x64など）。
# 末尾の e<E> は幅Eの利きのaccumulatorを足す（例 1024x16x32e64）。その後ろの
# -f2_minatt は側の入力をF2と最小の攻め駒の組にする（例 256x16x32e64-f2_minatt）
ARCH_RE = re.compile(r"^\d+x\d+(x\d+)?(e\d+(-f2_minatt)?)?$")


class BadName(ValueError):
    """実験名として使えない文字列。"""


class BadArch(BadName):
    """ネットワークの構成として使えない文字列。

    BadNameを継承するのは、入口の `cli.main` が1か所で拾って終了コード2を
    返すためである。検査を足すたびにcliのexcept節を増やさない。
    """


def check_name(name: str) -> str:
    """実験名を検証する。ここを通った名前だけがファイル名になる。"""
    if not NAME_RE.match(name):
        raise BadName(
            f"実験名に使えない文字がある: {name!r}\n"
            "英数字で始め、英数字・ハイフン・アンダースコア・ドットだけを使う"
        )
    return name


def check_arch(spec: str) -> str:
    """ネットワークの構成を検証する。ビルドと学習で同じ書式を使う。"""
    if not ARCH_RE.match(spec):
        raise BadArch(f"構成の書き方が違う: {spec}（<FT>x<L1>[x<L2>][e<E>[-f2_minatt]]）")
    return spec


def log(area: str, name: str) -> Path:
    """ログの置き場を決める。呼び出し側はリダイレクト先を書かない。

    領域のプレフィックスを機械的に付けることで、`data/logs/` を見たときに
    何の記録かが名前から分かる。
    """
    LOGS.mkdir(parents=True, exist_ok=True)
    return LOGS / f"{area}-{check_name(name)}.log"


def registry() -> Path:
    """学習の記録。学習器が1本ごとに1行を足し、report と status が読む。"""
    return RUNS / "registry.tsv"


def dl_model(labeler: str = "dlshogi") -> Path:
    """DL系モデルによる付け直しの、裏側ごとの既定のモデル。"""
    return {
        "dlshogi": MODELS / "dlshogi" / "model-dr2_exhi.onnx",
        "aobazero": MODELS / "aobazero" / "20250407_235846_model_resnet30x384_relu_060.onnx",
    }[labeler]


def release_bin(name: str) -> Path:
    """`cargo build --release` が置くバイナリの場所を決める。

    呼び出し側が `target/release` を書かないようにする。出力先の命名が
    変わったとき、直す場所をここ1か所にするためである。
    """
    return REPO / "target" / "release" / name


def rel(path: str | Path) -> str:
    """リポジトリの中のパスは相対で見せる。表示が長いと読み飛ばされる。"""
    s = str(path)
    for root in (WORK, REPO):
        prefix = f"{root}/"
        if s.startswith(prefix):
            return s[len(prefix) :]
    return s


def display_width(text: str) -> int:
    """端末での表示幅。全角を2桁と数える。"""
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def pad(text: str, width: int) -> str:
    """表示幅で右を埋める。表の桁を揃えるために使う。"""
    return text + " " * max(width - display_width(text), 1)
