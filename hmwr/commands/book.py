"""定跡の生成・統計・配布。"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .. import config, paths, proc
from .. import release as release_mod
from ..tools import book_ref, floodgate

DB_HEADER = "#YANEURAOU-DB"
# 評価値を手前の局面へ戻した定跡の名前の末尾
PROPAGATED = "-prop"


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("book", help="定跡を作る・配る")
    ss = p.add_subparsers(dest="sub", metavar="<操作>")

    t = ss.add_parser(
        "seed",
        help="実戦の棋譜から定跡へ局面を足す",
        description="1局面あたり深さ28で約34秒かかる。冪等なので、"
        "何度回しても取得済みの局面は増えない。",
    )
    t.add_argument(
        "--games",
        nargs="+",
        metavar="ディレクトリ",
        help=f"棋譜の置き場（既定 data/raw/floodgate/ の{floodgate.FIRST_YEAR}年から今年まで）",
    )
    t.add_argument("--out", metavar="DB", help="定跡ファイル（既定 data/book/main.db）")
    t.add_argument("--depth", type=int, default=28, metavar="N", help="探索の深さ")
    t.add_argument("--max-positions", type=int, default=50, metavar="N", help="追加の上限")
    t.set_defaults(func=seed)

    t = ss.add_parser(
        "seeds",
        help="floodgateの全対局から局面の出現率を数え、mineの種にする",
        description="data/book/<名前>.seeds へ書く。両対局者のレートが下限以上の対局だけを数える。",
    )
    t.add_argument("name", metavar="名前")
    t.add_argument("--years", required=True, metavar="A-B", help="対象の年。例 2025-2026")
    t.add_argument("--min-rate", type=float, default=3500, metavar="R", help="両対局者のレートの下限（既定 3500）")
    t.add_argument("--max-ply", type=int, default=40, metavar="N", help="数える手数の上限（既定 40）")
    t.add_argument("--min-count", type=int, default=2, metavar="N", help="この回数未満の局面は書かない（既定 2）")
    t.add_argument("--min-moves", type=int, default=60, metavar="N", help="これより短い対局は数えない（既定 60）")
    t.add_argument("--tag", default="2026-04-10", metavar="タグ", help="アーカイブのミラーのタグ")
    t.add_argument("--jobs", type=int, default=8, metavar="N", help="並列数")
    t.set_defaults(func=seeds)

    t = ss.add_parser(
        "openings",
        help="種から浅い手数の開始局面集を作る",
        description="種のうち指定の手数の局面を、出現率に比例して重複ありで引き、"
        "openings/<出力名>.txt へ書く。定跡の効果を測る対局に使う。"
        "既定のSPRTは24手目から始まるので、定跡が引かれない。",
    )
    t.add_argument("name", metavar="出力名")
    t.add_argument("--seeds", required=True, metavar="名前", help="data/book/<名前>.seeds")
    t.add_argument("--ply", type=int, default=6, metavar="N", help="開始局面の手数（既定 6）")
    t.add_argument("--count", type=int, default=20000, metavar="N", help="局面数（既定 20000）")
    t.add_argument("--seed", type=int, default=1, metavar="N", help="乱数の種（既定 1）")
    t.set_defaults(func=openings)

    t = ss.add_parser(
        "mine",
        help="到達確率の高い局面から順に定跡を掘る",
        description="data/book/<名前>.db へ書き、切り離して走る。同じコマンドで続きから掘る。"
        "止めるには data/book/<名前>.db.stop を置く。",
    )
    t.add_argument("name", metavar="名前")
    t.add_argument("--seeds", metavar="名前", help="種。data/book/<名前>.seeds（hmwr book seeds の出力）")
    t.add_argument("--eval", metavar="ネット", help="評価関数。data/nets/<名前>.hmwr（既定 現行）")
    t.add_argument("--depth", type=int, default=30, metavar="N", help="探索の深さ（既定 30）")
    t.add_argument(
        "--nodes", type=int, default=300_000_000, metavar="N",
        help="1局面のノード上限（既定 3億、平均の約6倍。0は無制限）",
    )
    t.add_argument("--width", type=int, default=3, metavar="N", help="記録する候補手数（既定 3）")
    t.add_argument("--threads", type=int, default=10, metavar="N", help="探索スレッド数（既定 10）")
    t.add_argument("--hash", type=int, default=4096, metavar="MB", help="置換表（既定 4096）")
    t.add_argument("--max-ply", type=int, default=40, metavar="N", help="掘る手数の上限（既定 40）")
    t.add_argument("--max-positions", type=int, default=10000, metavar="N", help="定跡全体の局面数の上限")
    t.add_argument("--margin", type=int, default=100, metavar="CP", help="最善手との差の上限（既定 100）")
    t.add_argument("--temp", type=float, default=40, metavar="CP", help="手の分布の温度（既定 40）")
    t.add_argument("--min-prob", type=float, default=1e-4, metavar="P", help="到達確率の下限（既定 0.0001）")
    t.add_argument(
        "--order", choices=("reach", "own-best"), default="reach",
        help="掘る順。reachは候補手を全部たどる。own-bestは自分の最善手だけをたどり、"
        "評価値を手前へ戻しながら最善手を見直す（既定 reach）",
    )
    t.add_argument("--openings", metavar="名前", help="own-bestの始点に足す開始局面集。openings/<名前>.txt")
    t.add_argument(
        "--replies", metavar="名前",
        help="own-bestで相手の手を見積もる定跡。自分の候補手に無い応手の先も掘る。"
        f"{book_ref.PETABOOK_FULL}（やねうら王の公開定跡の全体、約500MB）は取ってくる",
    )
    t.add_argument(
        "--workers", type=int, default=1, metavar="N",
        help="own-bestで同時に探索する局面数。それぞれが --threads と --hash を使う（既定 1）",
    )
    t.add_argument("--from", dest="base", metavar="名前", help="新しく掘り始めるときの土台にする定跡。例 book-v7")
    t.add_argument("--foreground", action="store_true", help="切り離さず走らせる")
    t.set_defaults(func=mine)

    t = ss.add_parser(
        "propagate",
        help="末端の評価値を手前の局面へ戻した定跡を作る",
        description=f"data/book/<名前>.db から data/book/<名前>{PROPAGATED}.db を作る。元の定跡には触らない。"
        "mineは探索した評価値をそのまま書くので、対局と配布にはこちらを使う。",
    )
    t.add_argument("name", metavar="名前")
    t.set_defaults(func=propagate)

    t = ss.add_parser("stats", help="定跡の網羅率を出す")
    t.add_argument("--out", metavar="DB", help="定跡ファイル（既定 data/book/main.db）")
    t.set_defaults(func=stats)

    t = ss.add_parser(
        "release",
        help="定跡をGitHub Releaseで配る",
        description="生成は非決定的なので、コマンドを残しても同じものは"
        "再現できない。成果物そのものを保存する。"
        "既定では作らない。実際に作るには --apply を付ける。",
    )
    t.add_argument("file", metavar="DB", help="定跡ファイル。名前だけなら data/book/<名前>.db")
    t.add_argument("version", type=int, metavar="番号")
    t.add_argument("--gen-log", metavar="ログ", help="生成時のログ。条件をノートへ載せる")
    t.add_argument("--notes", metavar="文", help="リリースノートへの追記")
    t.add_argument("--apply", action="store_true", help="実際に作る")
    t.set_defaults(func=release)


def _db_path(args: argparse.Namespace) -> Path:
    return Path(args.out) if args.out else paths.BOOK / "main.db"


def path(name: str) -> Path:
    return paths.BOOK / f"{paths.check_name(name)}.db"


def require(name: str) -> None:
    """定跡のファイルを揃える。名前から取れるものは取ってきて、作れるものは作る。"""
    out = path(name)
    if name.endswith(PROPAGATED):
        source = path(name.removesuffix(PROPAGATED))
        if not out.is_file():
            require(name.removesuffix(PROPAGATED))
            if proc.run(_propagate_argv(source, out)) != proc.OK:
                raise proc.Fail(f"定跡を作れない: {name}")
        elif source.is_file() and source.stat().st_mtime > out.stat().st_mtime:
            # 掘り足す前の定跡で黙って対局しない
            raise proc.Fail(
                f"{paths.rel(out)} が {paths.rel(source)} より古い。"
                f"hmwr book propagate {source.stem} で作り直す"
            )
        return
    if out.is_file():
        return
    if not book_ref.known(name):
        raise proc.Fail(f"定跡がない: {paths.rel(out)}")
    print(f"定跡を取ってくる: {name}", flush=True)
    try:
        book_ref.fetch(name, out, paths.REPO / "openings" / book_ref.STARTS)
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        raise proc.Fail(f"定跡を取れない: {name}（{e}）") from e


def _propagate_argv(source: Path, out: Path, *, dry_run: bool = False) -> list[str]:
    tool = "target/release/book" if dry_run else _tool()
    return [tool, "propagate", "--from", str(source), "--out", str(out)]


def propagate(args: argparse.Namespace) -> int:
    if not args.dry_run:
        require(args.name)
    out = path(args.name + PROPAGATED)
    return proc.run(_propagate_argv(path(args.name), out, dry_run=args.dry_run), dry_run=args.dry_run)


def _tool() -> str:
    binary = paths.release_bin("book")
    if not binary.is_file():
        raise proc.Fail(f"{paths.rel(binary)} がない。先に cargo build --release を実行する")
    return str(binary)


def seed(args: argparse.Namespace) -> int:
    db = _db_path(args)
    games = args.games or [str(d) for d in floodgate.games_dirs(paths.RAW / "floodgate")]
    db.parent.mkdir(parents=True, exist_ok=True)
    argv = [
        _tool() if not args.dry_run else "target/release/book", "seed",
        "--games", *games,
        "--out", str(db),
        "--eval", config.get("EVAL_FILE", "（未設定）"),
        "--depth", str(args.depth),
        "--max-positions", str(args.max_positions),
    ]
    return proc.run(argv, dry_run=args.dry_run, log=paths.log("book", "seed"))


def _years(spec: str) -> list[int]:
    a, _, b = spec.partition("-")
    try:
        lo, hi = int(a), int(b or a)
    except ValueError:
        raise proc.Fail(f"--years は A-B の形で渡す: {spec}") from None
    if lo > hi:
        raise proc.Fail(f"--years の順が逆: {spec}")
    return list(range(lo, hi + 1))


def seeds(args: argparse.Namespace) -> int:
    paths.check_name(args.name)
    out = paths.BOOK / f"{args.name}.seeds"
    years = _years(args.years)
    if args.dry_run:
        print(f"[dry-run] {years} の棋譜から {paths.rel(out)} を書く"
              f"（レート{args.min_rate}以上、{args.max_ply}手まで、{args.min_count}回以上）")
        return proc.OK
    from ..tools import book_seeds

    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        got = book_seeds.count(
            years, paths.RAW / "floodgate_archive", out, tag=args.tag, max_ply=args.max_ply,
            min_rate=args.min_rate, min_moves=args.min_moves, min_count=args.min_count,
            jobs=args.jobs,
        )
    except ValueError as e:
        raise proc.Fail(str(e)) from None
    print(f"{got['games']:,}局から種{got['seeds']:,}局面を {paths.rel(out)} へ書いた")
    return proc.OK


def openings(args: argparse.Namespace) -> int:
    paths.check_name(args.name)
    src = paths.BOOK / f"{args.seeds}.seeds"
    out = paths.REPO / "openings" / f"{args.name}.txt"
    if args.dry_run:
        print(f"[dry-run] {paths.rel(src)} の{args.ply}手目の局面から{args.count}局面を {paths.rel(out)} へ書く")
        return proc.OK
    if not src.is_file():
        raise proc.Fail(f"種がない: {paths.rel(src)}")
    rows = pick_openings(src.read_text(encoding="utf-8"), args.ply, args.count, args.seed)
    if not rows:
        raise proc.Fail(f"{args.ply}手目の局面が種に無い")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(f"{r}\n" for r in rows), encoding="utf-8")
    print(f"{len(rows):,}局面（異なり{len(set(rows)):,}）を {paths.rel(out)} へ書いた")
    return proc.OK


def pick_openings(text: str, ply: int, count: int, seed: int) -> list[str]:
    """種のうち手数plyの局面を、出現率に比例して重複ありでcount個引く。"""
    import random

    cands, weights = [], []
    for line in text.splitlines():
        prob, _, sfen = line.partition(" ")
        f = sfen.split()
        if len(f) == 5 and f[0] == "sfen" and f[4] == str(ply + 1):
            cands.append(sfen)
            weights.append(float(prob))
    if not cands:
        return []
    return random.Random(seed).choices(cands, weights=weights, k=count)


def mine(args: argparse.Namespace) -> int:
    paths.check_name(args.name)
    out = paths.BOOK / f"{args.name}.db"
    net = paths.NETS / f"{args.eval}.hmwr" if args.eval else Path(config.get("EVAL_FILE", ""))
    argv = [
        _tool() if not args.dry_run else "target/release/book", "mine",
        "--out", str(out),
        "--eval", str(net),
        "--depth", str(args.depth),
        "--nodes", str(args.nodes),
        "--width", str(args.width),
        "--threads", str(args.threads),
        "--hash", str(args.hash),
        "--max-ply", str(args.max_ply),
        "--max-positions", str(args.max_positions),
        "--margin", str(args.margin),
        "--temp", str(args.temp),
        "--min-prob", str(args.min_prob),
    ]
    if args.seeds:
        seeds_file = paths.BOOK / f"{args.seeds}.seeds"
        if not seeds_file.is_file() and not args.dry_run:
            raise proc.Fail(f"種がない: {paths.rel(seeds_file)}（先に hmwr book seeds {args.seeds}）")
        argv += ["--seeds", str(seeds_file)]
    if args.order == "own-best":
        argv += ["--order", args.order, "--workers", str(args.workers)]
        if args.openings:
            argv += ["--openings", str(paths.REPO / "openings" / f"{paths.check_name(args.openings)}.txt")]
        if args.replies:
            argv += ["--replies", str(path(args.replies))]
            if not args.dry_run:
                require(args.replies)
    elif args.openings or args.replies or args.workers != 1:
        raise proc.Fail("--openings・--replies・--workers には --order own-best が要る", proc.USAGE)
    if not net.is_file() and not args.dry_run:
        raise proc.Fail(f"評価関数がない: {net}")
    if args.base and args.dry_run:
        print(f"[dry-run] {paths.rel(out)} が無ければ {paths.rel(path(args.base))} を写す")
    elif args.base and not out.is_file():
        require(args.base)
        shutil.copyfile(path(args.base), out)
    log = paths.log("book", args.name)
    if args.foreground or args.dry_run:
        return proc.run(argv, dry_run=args.dry_run, log=log)
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as fh, open(os.devnull, "rb") as devnull:
        child = subprocess.Popen(
            argv, cwd=str(paths.REPO), stdout=fh, stderr=fh, stdin=devnull,
            start_new_session=True,
        )
    print(f"起動した pid={child.pid}（新しいセッション）")
    print(f"経過: tail -f {paths.rel(log)}")
    print(f"停止: touch {paths.rel(out)}.stop")
    return proc.OK


def stats(args: argparse.Namespace) -> int:
    argv = [
        _tool() if not args.dry_run else "target/release/book",
        "stats",
        "--out",
        str(_db_path(args)),
    ]
    return proc.run(argv, dry_run=args.dry_run)


def release(args: argparse.Namespace) -> int:
    db = Path(args.file)
    if db.stem.startswith(book_ref.PETABOOK):
        raise proc.Fail(f"他のプロジェクトの定跡は配らない: {args.file}")
    if "/" not in args.file and not db.suffix:
        require(args.file)
        db = path(args.file)
    if not db.is_file():
        raise proc.Fail(f"定跡ファイルがない: {db}")
    release_mod.check_version(args.version)

    with db.open(encoding="utf-8", errors="replace") as fh:
        if not fh.readline().startswith(DB_HEADER):
            raise proc.Fail(f"定跡の形式が違う: {paths.rel(db)}")

    tag = f"book-v{args.version}"
    release_mod.check_prereqs(tag, dry_run=args.dry_run)

    positions = sum(
        1
        for line in db.open(encoding="utf-8", errors="replace")
        if line.startswith("sfen")
    )
    size = release_mod.file_size(db)
    gen_log = args.gen_log or paths.log("book", db.stem.removesuffix(PROPAGATED))
    gen = _read_gen_log(str(gen_log))
    # アセットは固定名で配る。手元の名前はノートに残す
    asset_name = config.BOOK_ASSET

    notes = [
        "## 定跡", "",
        "| 項目 | 値 |", "|---|---|",
        f"| アセット | `{asset_name}` |",
        f"| 手元の名前 | `{db.name}` |",
        "| 形式 | やねうら王の定跡（`#YANEURAOU-DB2016`） |",
        f"| 局面数 | {positions} |",
        f"| サイズ | {size} |",
    ]
    if gen.get("BookGen"):
        notes += ["", "## 生成条件", "", "```", gen["BookGen"], "```"]
    if gen.get("EvalFile"):
        notes += ["", "## 生成に使った評価関数", "", "```", gen["EvalFile"], "```"]
    if args.notes:
        notes += ["", "## 補足", "", args.notes]
    notes += [
        "", "## 使い方", "", "```",
        f"gh release download {tag} -p '{asset_name}' -D data/book/",
        "```", "",
        "USIオプション `BookFile` にパスを指定する。既定は定跡なし。",
        "実行ファイルの隣に置いただけでは読まない。",
        "`BookDepth` で定跡を引く手数の上限を決める（既定40）。", "",
        "生成は非決定的である。同じコマンドでも内容が変わるため、",
        "再現ではなくこの成果物を使う。",
    ]

    print(f"タグ    : {tag}")
    print(f"アセット: {asset_name}（{positions}局面、{size}、手元の名前 {db.name}）")
    with tempfile.TemporaryDirectory() as tmp:
        asset = Path(tmp) / asset_name
        shutil.copy2(db, asset)
        return release_mod.create(
            tag,
            f"{tag}: {asset_name} ({positions}局面)",
            "\n".join(notes) + "\n",
            [asset],
            apply=args.apply,
            dry_run=args.dry_run,
        )


def _read_gen_log(path: str | None) -> dict[str, str]:
    """生成ログから条件を拾う。無ければ空で返す。"""
    if not path or not Path(path).is_file():
        return {}
    found: dict[str, str] = {}
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        for key in ("BookGen:", "EvalFile:"):
            if line.startswith(key) and key.rstrip(":") not in found:
                # ノートは公開されるので、手元の置き場を外す
                text = line[len(key) :].strip().replace(f"{paths.REPO}/", "")
                found[key.rstrip(":")] = text.replace(str(Path.home()), "~")
    return found
