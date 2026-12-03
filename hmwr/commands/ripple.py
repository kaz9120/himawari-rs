"""波紋ネット（実験中の評価関数）の学習を切り離して走らせる。

`hmwr net ripple <名前>` で data/nets/<名前>.ripl へ書き出す。学習器は
training/train_ripple.py で、NNUEの学習（`hmwr net train`）と同じ教師・同じ
バッチの並びで学習する。状態は data/logs と状態ファイルにあるので、切り離してよい。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

from .. import heartbeat, paths, proc
from . import net

TRAINER = "training/train_ripple.py"


def add_arguments(t: argparse.ArgumentParser) -> None:
    t.add_argument("name", help="ネット名。data/nets/<名前>.ripl に書き出す")
    t.add_argument("--data", default="pool1", metavar="名前", help="学習データ（既定 pool1）")
    t.add_argument("--positions", type=int, default=100_000_000, metavar="N",
                   help="学習データの先頭のこの件数だけを使う（既定 1億）")
    t.add_argument("--layers", type=int, default=2, choices=(1, 2, 3), help="升の層の数。3は検証損失の足切り用で推論側に書き出せない")
    t.add_argument("--act", default="binary", choices=("binary", "relaxed", "anneal"),
                   help="状態の作り方。relaxedは2値化しない統制")
    t.add_argument("--extra", metavar="引数",
                   help="学習器へ素通しする追加引数。ハイフンで始まる値は --extra=--flag と書く")
    t.add_argument("--foreground", action="store_true", help="切り離さず走らせる")
    t.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    t.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    name = paths.check_name(args.name)
    data = net._train_file(args.data, ".psv")
    out = paths.NETS / f"{name}.ripl"
    ckpt_dir = paths.CHECKPOINTS / name
    argv = [
        "python3", TRAINER,
        "--data", paths.rel(data),
        "--valid", paths.rel(net.config.train_valid()),
        "--out", str(out),
        "--name", name,
        "--positions", str(args.positions),
        "--layers", str(args.layers),
        "--act", args.act,
        "--log-file", net._curve(name),
        "--checkpoint", str(ckpt_dir / "best.ckpt"),
    ]
    if args.extra:
        argv += args.extra.split()
    if out.is_file() and not args.dry_run:
        raise proc.Fail(f"同じ名前のネットが既にある: {paths.rel(out)}")

    if not (args.foreground or args.worker):
        rest = [a for a in sys.argv[1:] if a != "--foreground"]
        child_argv = [sys.executable, str(paths.REPO / "bin" / "hmwr"), *rest, "--worker"]
        if args.dry_run:
            print(f"[dry-run] （新しいセッションで）{proc.show(child_argv)}")
            print(f"[dry-run] {proc.show(argv)}")
            return proc.OK
        with open(os.devnull, "wb") as devnull:
            child = subprocess.Popen(child_argv, cwd=str(paths.REPO), stdout=devnull,
                                     stderr=devnull, stdin=devnull, start_new_session=True)
        print(f"起動した pid={child.pid}（新しいセッション）")
        print(f"ログ: {paths.rel(paths.log('train', name))}")
        print(f"完了: {paths.rel(out)} の出現を見る")
        return proc.OK

    # py拡張は作り直さない。学習の列の途中で crates/ を書き換えても、走っている列が
    # 書きかけのコードで拡張を作り直さないようにする。拡張は `hmwr net train` か
    # 手で作り直す
    if not args.dry_run and not proc.capture(
        ["python3", "-c", "import himawari; print(hasattr(himawari, 'ripple_extract_batch'))"]
    ).strip() == "True":
        raise proc.Fail("py拡張に波紋ネットの抽出がない。拡張を作り直す")
    if not args.dry_run:
        for directory in (paths.NETS, paths.RUNS / net.CURVES, ckpt_dir):
            directory.mkdir(parents=True, exist_ok=True)
    log = paths.log("train", name)
    with heartbeat.running(
        "train", name, dry_run=args.dry_run, unit="step", log=log,
        detail={"data": paths.rel(data), "kind": "ripple"},
    ) as beat:  # fmt: skip
        return proc.run(argv, dry_run=args.dry_run, log=log, on_line=net.train_progress(beat))
