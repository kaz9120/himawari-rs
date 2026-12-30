"""2つのコミットの速さを、専用機で無人のまま比べる。

`bench` は測るだけで、ペアの作成と、測っている間に機械が空いていることの確認は
人が受け持つ。待ち行列から走らせるときは人がいないので、ここが両方を受け持つ。

ほかの仕事との重なりは、周ごとにほかのプロセスが使ったCPU時間を測って見分ける。
待ち行列のロックと状態ファイルは `hmwr` が始めた仕事にしか効かず、手で始めた
ビルドやfloodgateの対局を止められない。重なった周は捨てて測り直すので、
結果に入るのは機械が空いていた周だけになる。
"""

from __future__ import annotations

import argparse
import os
import re
import statistics
import subprocess
import time
from pathlib import Path

from .. import config, heartbeat, paths, proc
from . import build

ROUNDS = 10
SAMPLE = 5.0  # ほかのプロセスのCPU時間を見る間隔（秒）
# ほかのプロセスが使ってよいCPU（コア数）。1局の対局や1本のビルドは1コア以上を使う
LIMIT = 0.5
WAIT = 60.0  # 重なった周のあと、測り直すまで待つ秒数
MAX_DISTURBED = 30  # 重なった周がこの数に達したら諦める

RUN_RE = re.compile(r"^\s+(\S+)\s+run1: ([\d,]+) nps（([\d,]+) nodes", re.M)


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("nps", help="2つのコミットのNPSを、空いた機械で比べる")
    ss = p.add_subparsers(dest="sub", metavar="<操作>")
    t = ss.add_parser(
        "run",
        help="ペアを作り、交互に測って中央値を出す",
        description="比較元と現在のHEADを同じ条件でビルドし、順番を入れ替えながら交互に測る。"
        "ほかのプロセスがCPUを使った周は捨てて測り直す。"
        "hmwr job submit nps run <名前> で、実験専用機に走らせる。",
    )
    t.add_argument("name", help="実験名")
    t.add_argument("--baseline", metavar="REF", help="比較元のref（既定 origin/main）")
    t.add_argument("--rounds", type=int, default=ROUNDS, metavar="N", help=f"何周測るか（既定 {ROUNDS}）")
    t.add_argument("--eval", metavar="名前", help="評価関数（既定は現行のネット）")
    how = t.add_mutually_exclusive_group()
    how.add_argument("--depth", type=int, metavar="N", help="探索の深さ（既定は bench と同じ）")
    how.add_argument("--nodes", type=int, metavar="N", help="深さの代わりにノード数で打ち切る。探索が変わる変更で使う")
    t.set_defaults(func=run)


def result_file(name: str) -> Path:
    return paths.NPS / f"{paths.check_name(name)}.md"


def run(args: argparse.Namespace) -> int:
    result, log = result_file(args.name), paths.log("nps", args.name)
    if args.rounds < 2:
        raise proc.Fail("--rounds は2以上にする", proc.USAGE)
    base, cand = paths.BIN / f"base-{args.name}", paths.BIN / f"cand-{args.name}"
    net = paths.NETS / f"{paths.check_name(args.eval)}.hmwr" if args.eval else Path(config.get("EVAL_FILE"))
    options = ["--runs", "1", "--eval-file", str(net)]
    for flag, value in (("--depth", args.depth), ("--nodes", args.nodes)):
        if value is not None:
            options += [flag, str(value)]
    bench = str(paths.release_bin("bench"))

    if not args.dry_run:
        # 前の結果が残っていると、失敗したときに今回の結果と取り違える
        result.unlink(missing_ok=True)
        if not net.is_file():
            raise proc.Fail(f"評価関数がない: {paths.rel(net)}")
        for b in heartbeat.read_all():
            if b.get("alive") and not b.get("stale") and b["kind"] != "colab":
                raise proc.Fail(f"{b['kind']}:{b['name']} が走っている。終わってから測る")

    with heartbeat.running(
        "nps", args.name, dry_run=args.dry_run, total=args.rounds, unit="周", log=log
    ) as beat, beat.keepalive():
        same = build.make_pair(args.name, baseline=args.baseline or "origin/main", dry_run=args.dry_run) == proc.JUDGE
        build.cargo_build(dry_run=args.dry_run, args=["-p", "himawari-tools", "--bin", "bench"])
        if args.dry_run:
            print(f"[dry-run] {proc.show([bench, str(base), str(cand), *options])}（順番を入れ替えて{args.rounds}周）")
            return proc.OK
        rounds, disturbed = _measure([bench], base, cand, options, args.rounds, beat)

    text = report(args, rounds, disturbed, same=same, net=net)
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text(text, encoding="utf-8")
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(text)
    print(text)
    return proc.OK


# --- 測る --------------------------------------------------------------

Round = dict[str, tuple[int, int]]  # バイナリの名前から、(NPS, ノード数)


def _measure(
    bench: list[str], base: Path, cand: Path, options: list[str], rounds: int, beat
) -> tuple[list[Round], int]:
    """必要な周が揃うまで測り、(使う周, 捨てた周の数) を返す。"""
    kept: list[Round] = []
    disturbed = 0
    warm = False
    while len(kept) < rounds:
        # 先に測る側が得か損をするので、周ごとに順番を入れ替える
        order = [base, cand] if len(kept) % 2 == 0 else [cand, base]
        got, load = _round([*bench, *map(str, order), *options])
        missing = {base.name, cand.name} - got.keys()
        if missing:
            raise proc.Fail(f"bench の出力を読めない: {'、'.join(sorted(missing))} の行がない")
        cells = " / ".join(f"{p.name} {got[p.name][0]:,}" for p in (base, cand))
        if load > LIMIT:
            disturbed += 1
            print(f"  捨てた: ほかのプロセスが {load:.2f} コアを使った（{cells}）", flush=True)
            if disturbed >= MAX_DISTURBED:
                raise proc.Fail(f"機械が空かない。ほかのプロセスと重なった周が{disturbed}回あった")
            time.sleep(WAIT)
        elif not warm:
            # ビルドの直後は機械が熱く、ファイルのキャッシュも冷えている
            warm = True
            print(f"  慣らし: {cells}", flush=True)
        else:
            kept.append(got)
            print(f"  {len(kept)}周目: {cells}（ほかの負荷 {load:.2f} コア）", flush=True)
            beat.update(len(kept), force=True)
    return kept, disturbed


def _round(argv: list[str]) -> tuple[Round, float]:
    """1周測り、結果と、その間にほかのプロセスが使ったCPU（コア数）を返す。"""
    started, used = time.monotonic(), 0.0
    before = _others()
    child = subprocess.Popen(argv, cwd=paths.REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        while True:
            try:
                out, err = child.communicate(timeout=SAMPLE)
                done = True
            except subprocess.TimeoutExpired:
                done = False
            now = _others()
            used += _spent(before, now)
            before = now
            if done:
                break
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
    if child.returncode != proc.OK:
        raise proc.Fail(f"bench が失敗した: {err.strip()}")
    found = {m[0]: (int(m[1].replace(",", "")), int(m[2].replace(",", ""))) for m in RUN_RE.findall(out)}
    return found, used / max(time.monotonic() - started, 1e-9)


# --- ほかのプロセスの負荷 ----------------------------------------------


def _seconds(text: str) -> float:
    """psのCPU時間を秒にする。macOSは 分:秒.小数、Linuxは [日-]時:分:秒 で書く。"""
    days, _, clock = text.rpartition("-")
    total = 0.0
    for part in clock.split(":"):
        total = total * 60 + float(part)
    return total + int(days or 0) * 86400


def _others() -> dict[int, float]:
    """自分とその子孫を除いた、プロセスごとの累計のCPU時間。"""
    code, out, err = proc.capture_code(["ps", "-A", "-o", "pid=,ppid=,time="])
    if code != proc.OK or not out.strip():
        # 測れないまま続けると、重なりを見落とした値が結果になる
        raise proc.Fail(f"ほかのプロセスの負荷を測れない: {err.strip()}")
    rows = [line.split() for line in out.splitlines() if line.strip()]
    parents = {int(r[0]): int(r[1]) for r in rows}
    mine = {os.getpid()}
    grew = True
    while grew:
        more = {pid for pid, parent in parents.items() if parent in mine} - mine
        mine |= more
        grew = bool(more)
    return {int(r[0]): _seconds(r[2]) for r in rows if int(r[0]) not in mine}


def _spent(before: dict[int, float], after: dict[int, float]) -> float:
    """2回の間に使われたCPU時間。間に始まったプロセスは全部を数える。"""
    return sum(max(t - before.get(pid, 0.0), 0.0) for pid, t in after.items())


# --- 結果 --------------------------------------------------------------


def report(args: argparse.Namespace, rounds: list[Round], disturbed: int, *, same: bool, net: Path) -> str:
    """PRへ貼れるmarkdownにする。"""
    base, cand = f"base-{args.name}", f"cand-{args.name}"
    ratios = [100.0 * (r[cand][0] / r[base][0] - 1) for r in rounds]
    low, _, high = statistics.quantiles(ratios, n=4, method="inclusive")
    how = f"{args.nodes:,}ノード" if args.nodes else f"深さ{args.depth or '既定'}"
    lines = [
        f"NPSの差（周ごとの比の中央値）: **{statistics.median(ratios):+.2f}%**（四分位 {low:+.2f}% 〜 {high:+.2f}%）",
        "",
        "| 対象 | NPSの中央値 | ノード数 |",
        "|---|---|---|",
    ]
    nodes = {}
    for name, ref in ((base, proc.git("rev-parse", "--short", args.baseline or "origin/main")),
                      (cand, proc.git("rev-parse", "--short", "HEAD"))):  # fmt: skip
        nodes[name] = int(statistics.median(r[name][1] for r in rounds))
        lines.append(f"| {name}（{ref}） | {int(statistics.median(r[name][0] for r in rounds)):,} | {nodes[name]:,} |")
    lines += [
        "",
        f"条件: {how}、{len(rounds)}周、1スレッド、評価関数 {net.name}。"
        f"ほかのプロセスが{LIMIT}コアを超えて使った{disturbed}周は捨てた。",
    ]
    if same:
        lines.append("2本は同一のバイナリである。差は測定の誤差を表す。")
    elif not args.nodes and nodes[base] != nodes[cand]:
        lines.append("ノード数が違い、探索が変わっている。速さだけの差として読まない。")
    return "\n".join(lines) + "\n"
