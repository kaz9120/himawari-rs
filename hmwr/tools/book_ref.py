"""対局で比べる定跡を、名前で取ってくる。

- `book-v<番号>`: このリポジトリのReleaseで配った定跡
- `petabook233`: やねうら王が公開した新ペタショック定跡（2025年5月、225万局面）からの抜粋
- `petabook233-full`: その全体。対局には使わず、掘るときに相手の手を見積もるのに使う

公開の定跡は全部を読むと、対局のプロセスごとに1GBを超える。自分の手番は最善手だけ、
相手の手番は最善手との差がMARGIN以内の手をたどり、対局で通りうる局面だけを抜き出す。
平手の初期局面と、測定に使う開始局面集の両方からたどる。

抜粋は元のファイルと開始局面集だけで決まる。cshogiが無い機械でも動くように、
盤の更新はここで行う。元の定跡の手はすべて合法なので、合法性は調べない。
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
import urllib.request
from collections import deque
from collections.abc import Iterable
from pathlib import Path

RELEASE_URL = "https://github.com/kaz9120/himawari-rs/releases/download/{tag}/{asset}"
RELEASE_RE = re.compile(r"^book-v[1-9]\d*$")

PETABOOK = "petabook233"
PETABOOK_FULL = "petabook233-full"
PETABOOK_URL = (
    "https://github.com/yaneurao/YaneuraOu/releases/download/new_petabook233/new_petabook_20250505c.7z"
)
PETABOOK_SHA256 = "158a891fcb685af65a7d633541b5af57eb085422ff26372d53f6d92158031fb3"
# 抜粋の条件。取得済みのファイルは作り直さないので、変えるときは名前も変える。
# 相手の手をたどる幅（最善手との評価値の差）、たどる手数の上限、開始局面集
MARGIN = 100
MAX_PLY = 80
STARTS = "fg3500_ply6.txt"

HEADER = "#YANEURAOU-DB2016 1.00"
START = "lnsgkgsnl/1r5b1/ppppppppp/9/9/9/PPPPPPPPP/1B5R1/LNSGKGSNL b -"
HAND_ORDER = "RBGSNLPrbgsnlp"
PIECE_RE = re.compile(r"\+?[A-Za-z]|\d")
HAND_RE = re.compile(r"(\d*)([A-Za-z])")

Lines = list[tuple[str, int]]


# --- 盤の更新 ----------------------------------------------------------


def _parse(key: str) -> tuple[list[str], str, dict[str, int]]:
    board, side, hands = key.split()
    cells: list[str] = []
    for token in PIECE_RE.findall(board):
        cells += [""] * int(token) if token.isdigit() else [token]
    if len(cells) != 81:
        raise ValueError(f"盤が81マスでない: {key}")
    held = {p: int(n or 1) for n, p in HAND_RE.findall(hands)}
    return cells, side, held


def _format(cells: list[str], side: str, held: dict[str, int]) -> str:
    ranks = []
    for r in range(0, 81, 9):
        out, empty = "", 0
        for cell in cells[r : r + 9]:
            if not cell:
                empty += 1
                continue
            out += (str(empty) if empty else "") + cell
            empty = 0
        ranks.append(out + (str(empty) if empty else ""))
    hands = "".join((str(held[p]) if held[p] > 1 else "") + p for p in HAND_ORDER if held.get(p))
    return f"{'/'.join(ranks)} {side} {hands or '-'}"


def flip_key(key: str) -> str:
    """盤を180度回し、先後を入れ替える。"""
    cells, side, held = _parse(key)
    return _format(
        [c.swapcase() for c in reversed(cells)],
        "w" if side == "b" else "b",
        {p.swapcase(): n for p, n in held.items()},
    )


def _flip_square(sq: str) -> str:
    return f"{10 - int(sq[0])}{chr(ord('a') + ord('i') - ord(sq[1]))}"


def flip_move(move: str) -> str:
    if move[1] == "*":
        return move[:2] + _flip_square(move[2:4])
    return _flip_square(move[:2]) + _flip_square(move[2:4]) + move[4:]


def _index(sq: str) -> int:
    return (ord(sq[1]) - ord("a")) * 9 + 9 - int(sq[0])


def play(key: str, move: str) -> str:
    """1手進めた局面のキーを返す。"""
    cells, side, held = _parse(key)
    own = str.upper if side == "b" else str.lower
    to = _index(move[2:4])
    if move[1] == "*":
        piece = own(move[0])
        held[piece] = held.get(piece, 0) - 1
        if held[piece] < 0 or cells[to]:
            raise ValueError(f"打てない: {move} {key}")
        cells[to] = piece
    else:
        origin = _index(move[:2])
        piece, taken = cells[origin], cells[to]
        if not piece or own(piece) != piece or (taken and own(taken) == taken):
            raise ValueError(f"動かせない: {move} {key}")
        if taken:
            gained = own(taken[-1])
            held[gained] = held.get(gained, 0) + 1
        cells[origin] = ""
        cells[to] = f"+{piece}" if move.endswith("+") else piece
    return _format(cells, "w" if side == "b" else "b", held)


# --- 抜粋 --------------------------------------------------------------


def read(path: Path) -> dict[str, Lines]:
    """やねうら王形式の定跡を、手数を除いた局面から候補手への辞書にする。"""
    book: dict[str, Lines] = {}
    lines: Lines = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("sfen "):
                lines = book.setdefault(" ".join(line.split()[1:4]), [])
            elif line.strip() and not line.startswith("#"):
                f = line.split()
                lines.append((f[0], int(f[2])))
    return book


def find(book: dict[str, Lines], key: str) -> Lines | None:
    """局面の候補手を返す。無ければ先後を入れ替えて引く。エンジンの引き方と同じである。"""
    if book.get(key):
        return book[key]
    flipped = book.get(flip_key(key))
    return [(flip_move(m), v) for m, v in flipped] if flipped else None


def extract(
    book: dict[str, Lines], starts: Iterable[tuple[str, int]], *, margin: int = MARGIN, max_ply: int = MAX_PLY
) -> dict[str, Lines]:
    """自分が先手の場合と後手の場合のそれぞれで、通りうる局面を集める。

    startsは (局面のキー, そこまでの手数) の並びである。候補手は、評価値の高い順に
    最善手との差がmargin以内のものだけを残す。同じ値なら元の並びを保つ。
    """
    starts = list(starts)
    out: dict[str, Lines] = {}
    for own in "bw":
        queue = deque(starts)
        seen = {key for key, _ in starts}
        while queue:
            key, ply = queue.popleft()
            lines = out.get(key) or find(book, key)
            if not lines:
                continue
            ranked = sorted(lines, key=lambda x: -x[1])
            ranked = [x for x in ranked if x[1] >= ranked[0][1] - margin]
            out[key] = ranked
            if ply >= max_ply:
                continue
            for move, _ in ranked[:1] if key.split()[1] == own else ranked:
                child = play(key, move)
                if child not in seen:
                    seen.add(child)
                    queue.append((child, ply + 1))
    return out


def write(book: dict[str, Lines], path: Path) -> None:
    part = path.with_name(path.name + ".part")
    with open(part, "w", encoding="utf-8") as fh:
        fh.write(f"{HEADER}\n")
        for key in sorted(book):
            fh.write(f"sfen {key} 1\n")
            for move, value in book[key]:
                # 深さは元の定跡では末端からの距離で、探索の深さではない。0のまま写す
                fh.write(f"{move} none {value} 0 1\n")
    part.replace(path)


def read_starts(path: Path) -> list[tuple[str, int]]:
    """平手の初期局面と開始局面集を、(キー, 手数) の並びにする。重複は除く。"""
    starts = {START: 0}
    for line in path.read_text(encoding="utf-8").splitlines():
        f = line.removeprefix("sfen ").split()
        if f:
            starts.setdefault(" ".join(f[:3]), int(f[3]) - 1)
    return list(starts.items())


# --- 取得 --------------------------------------------------------------


def download(url: str, path: Path, sha256: str = "") -> None:
    part = path.with_name(path.name + ".part")
    with urllib.request.urlopen(url) as r, open(part, "wb") as fh:
        shutil.copyfileobj(r, fh, length=1 << 20)
    if sha256:
        with open(part, "rb") as fh:
            digest = hashlib.sha256()
            while chunk := fh.read(1 << 20):
                digest.update(chunk)
        if digest.hexdigest() != sha256:
            part.unlink()
            raise ValueError(f"ハッシュが合わない: {url}")
    part.replace(path)


def known(name: str) -> bool:
    return name in (PETABOOK, PETABOOK_FULL) or RELEASE_RE.match(name) is not None


def fetch(name: str, out: Path, starts: Path) -> None:
    """名前の定跡をoutへ置く。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    if name not in (PETABOOK, PETABOOK_FULL):
        download(RELEASE_URL.format(tag=name, asset="book.db"), out)
        return
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        archive = Path(tmp) / "book.7z"
        download(PETABOOK_URL, archive, PETABOOK_SHA256)
        subprocess.run(["7zz", "x", "-y", "-bso0", "-bsp0", f"-o{tmp}", str(archive)], check=True)
        full = Path(tmp) / "user_book1.db"
        if name == PETABOOK_FULL:
            full.replace(out)
        else:
            write(extract(read(full), read_starts(starts)), out)
