"""対局で比べる定跡の取得と抜粋。"""

import hashlib
import os

import pytest

from hmwr import cli, paths, proc
from hmwr.commands import book
from hmwr.tools import book_ref

START = book_ref.START


def after(key, *moves):
    for move in moves:
        key = book_ref.play(key, move)
    return key


def test_play_updates_board_hands_and_side():
    key = after(START, "7g7f", "3c3d", "8h2b+", "3a2b", "B*5e")
    assert key == "lnsgkg1nl/1r5s1/pppppp1pp/6p2/4B4/2P6/PP1PPPPPP/7R1/LNSGKGSNL w b"


def test_play_rejects_a_move_that_does_not_fit_the_board():
    with pytest.raises(ValueError):
        book_ref.play(START, "5e5d")
    with pytest.raises(ValueError):
        book_ref.play(START, "P*5e")


def test_flip_is_an_involution_and_commutes_with_play():
    key = after(START, "7g7f", "3c3d", "8h2b+")
    assert book_ref.flip_key(book_ref.flip_key(key)) == key
    flipped = book_ref.play(book_ref.flip_key(START), book_ref.flip_move("7g7f"))
    assert flipped == book_ref.flip_key(after(START, "7g7f"))


def test_play_agrees_with_cshogi():
    cshogi = pytest.importorskip("cshogi")
    import random

    rng = random.Random(1)
    for _ in range(20):
        board = cshogi.Board()
        for _ in range(80):
            moves = list(board.legal_moves)
            if not moves:
                break
            key = " ".join(board.sfen().split()[:3])
            move = rng.choice(moves)
            board.push(move)
            assert book_ref.play(key, cshogi.move_to_usi(move)) == " ".join(board.sfen().split()[:3])


def test_extract_follows_own_best_and_every_close_reply():
    a, b = after(START, "7g7f"), after(START, "2g2f")
    book = {
        START: [("2g2f", 40), ("7g7f", 50)],
        # 後手の局面は、先後を入れ替えた形でしか持たない
        book_ref.flip_key(a): [("7g7f", -10), ("2g2f", -60), ("1g1f", -200)],
        b: [("8c8d", 0)],
    }
    got = book_ref.extract(book, [(START, 0)])
    assert [m for m, _ in got[START]] == ["7g7f", "2g2f"], "評価値の高い順に並ぶ"
    assert [m for m, _ in got[a]] == ["3c3d", "8c8d"], "差が大きい手を落とし、向きを戻す"
    assert b in got, "自分が後手なら、相手の2番手にも備える"

    only_best = book_ref.extract(book, [(START, 0)], margin=5)
    assert b not in only_best
    assert set(book_ref.extract(book, [(START, 0)], max_ply=0)) == {START}


def test_written_book_reads_back(tmp_path):
    out = tmp_path / "x.db"
    book_ref.write({START: [("7g7f", 50), ("2g2f", -3)]}, out)
    assert out.read_text(encoding="utf-8").startswith("#YANEURAOU-DB2016 1.00\n")
    assert book_ref.read(out) == {START: [("7g7f", 50), ("2g2f", -3)]}


def test_download_rejects_a_wrong_hash(tmp_path):
    src = tmp_path / "src"
    src.write_bytes(b"abc")
    out = tmp_path / "out"
    with pytest.raises(ValueError):
        book_ref.download(src.as_uri(), out, "0" * 64)
    assert list(tmp_path.iterdir()) == [src]
    book_ref.download(src.as_uri(), out, hashlib.sha256(b"abc").hexdigest())
    assert out.read_bytes() == b"abc"


def test_match_passes_the_book_of_each_side(capsys):
    argv = ["--dry-run", "match", "run", "x", "--base-book", "book-v7", "--cand-book", "petabook233"]
    assert cli.main([*argv, "--cand-opt", "BookDepth=80"]) == proc.OK
    out = capsys.readouterr().out
    assert "--bopt BookFile=data/book/book-v7.db" in out
    assert "--copt BookFile=data/book/petabook233.db --copt BookDepth=80" in out


def test_a_missing_book_is_fetched_only_when_its_source_is_known(monkeypatch):
    got = []
    monkeypatch.setattr(book_ref, "fetch", lambda name, out, starts: got.append((name, out)))
    book.require("book-v7")
    assert got == [("book-v7", paths.BOOK / "book-v7.db")]
    with pytest.raises(proc.Fail):
        book.require("no-such-book")
    paths.BOOK.mkdir(parents=True)
    (paths.BOOK / "mine.db").write_text("", encoding="utf-8")
    book.require("mine")
    assert len(got) == 1


def test_a_propagated_book_is_made_from_its_source(monkeypatch):
    ran = []

    def fake(argv, **_):
        ran.append(argv[1:])
        (paths.BOOK / "mine-prop.db").write_text("", encoding="utf-8")
        return proc.OK

    monkeypatch.setattr(book, "_tool", lambda: "book")
    monkeypatch.setattr(book.proc, "run", fake)
    paths.BOOK.mkdir(parents=True)
    source, out = paths.BOOK / "mine.db", paths.BOOK / "mine-prop.db"
    source.write_text("", encoding="utf-8")
    book.require("mine-prop")
    assert ran == [["propagate", "--from", str(source), "--out", str(out)]]
    os.utime(source, (1, 1))
    book.require("mine-prop")
    assert len(ran) == 1, "あるものは作り直さない"

    os.utime(out, (0, 0))
    with pytest.raises(proc.Fail, match="より古い"):
        book.require("mine-prop")


def test_mining_starts_from_a_copy_of_the_base(monkeypatch, tmp_path):
    monkeypatch.setattr(book, "_tool", lambda: "book")
    ran = []
    monkeypatch.setattr(book.proc, "run", lambda argv, **_: ran.append(argv) or proc.OK)
    paths.BOOK.mkdir(parents=True)
    paths.NETS.mkdir(parents=True, exist_ok=True)
    (paths.NETS / "n.hmwr").write_text("", encoding="utf-8")
    (paths.BOOK / "old.db").write_text("old", encoding="utf-8")
    argv = ["book", "mine", "new", "--from", "old", "--eval", "n", "--order", "own-best", "--workers", "6"]
    argv += ["--openings", "fg3500_ply6", "--replies", "old", "--foreground"]
    assert cli.main(argv) == proc.OK
    new = paths.BOOK / "new.db"
    assert new.read_text(encoding="utf-8") == "old"
    assert ran[0][-6:] == [
        "--workers", "6",
        "--openings", str(paths.REPO / "openings" / "fg3500_ply6.txt"),
        "--replies", str(paths.BOOK / "old.db"),
    ]  # fmt: skip
    # 2度目は続きから掘る。土台で上書きしない
    new.write_text("dug", encoding="utf-8")
    assert cli.main(argv) == proc.OK
    assert new.read_text(encoding="utf-8") == "dug"
    assert cli.main(["--dry-run", "book", "mine", "new", "--workers", "2"]) == proc.USAGE
