"""Google ColabのGPUで、学習と教師の付け直しを走らせる。

`hmwr colab run net train <名前> …` のように、手元で打つコマンドの前に
`hmwr colab run` を付ける。VMの起動、環境作り、入力の送信、ジョブの起動、
成果物の引き取り、VMの停止までを1つのコマンドが受け持つ。

**ジョブ1つにVMを1台使い、終われば止める。** 起動している間はGPUを
使っていなくてもコンピューティングユニット（CU）が減る。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time

from .. import colab, config, dataops, heartbeat, paths, proc
from ..colab import Item, Job, Lost, NoCapacity, Unreachable, Vm
from . import net

GPUS = ("T4", "L4", "G4", "A100", "H100", "cpu")
POLL = 60
CAPACITY_POLL = 300
# 空きがない以外の理由で続けて断られたら、待っても借りられないとみなす回数
REFUSALS = 3
# 手元がスリープや圏外のあいだも、ジョブはVMで走り続ける。つながるまで待つ上限
OFFLINE_LIMIT = 6 * 3600
# 終わったジョブのログから写す行数。付け直しの速さと元のscoreとの相関が、最後の行の前に出る
SUMMARY = 3


def gpus(text: str) -> list[str]:
    names = text.split(",")
    if bad := [x for x in names if x not in GPUS]:
        raise argparse.ArgumentTypeError(f"知らないGPU: {'、'.join(bad)}（使えるもの: {'、'.join(GPUS)}）")
    return names


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("colab", help="Google ColabのGPUで学習と付け直しを走らせる")
    ss = p.add_subparsers(dest="sub", metavar="<操作>")

    t = ss.add_parser(
        "run",
        help="hmwrのコマンドをColabのVMで走らせる",
        description="net train と data relabel を走らせる。例: hmwr colab run net train <名前> --data <名前>。"
        "切り離して走り、進み具合は hmwr status に出る。途中で止まったら、同じコマンドをもう一度流すと続きから走る。"
        "コードは最後のコミットを送るので、変更は先にコミットする（pushは要らない）。",
    )
    t.add_argument("--gpu", type=gpus, default=["L4"], metavar="GPU[,GPU…]",
                   help=f"VMのGPU（{'・'.join(GPUS)}。既定 L4）。L4,T4 のように並べると、空いている最初のものを借りる")  # fmt: skip
    t.add_argument("--pull-every", type=int, default=30, metavar="分", help="途中の成果物を引き取る間隔（既定 30）")
    t.add_argument("--restarts", type=int, default=3, metavar="N", help="VMが消えたとき借り直す回数（既定 3）")
    t.add_argument("--wait-gpu", type=int, default=180, metavar="分", help="GPUの空きを待つ上限（既定 180）。待つ間はCUが減らない")
    t.add_argument("--keep", action="store_true", help="終わってもVMを止めない。止めるまでCUが減り続ける")
    t.add_argument("--foreground", action="store_true", help="切り離さず走らせる")
    t.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    t.add_argument("inner", nargs=argparse.REMAINDER, metavar="コマンド", help="VMで走らせるhmwrのコマンド")
    t.set_defaults(func=run)

    t = ss.add_parser("show", help="借りているVMとCUの残高を出す。名前を渡すとジョブのログの末尾も出す")
    t.add_argument("name", nargs="?", metavar="名前")
    t.set_defaults(func=show)

    t = ss.add_parser("down", help="VMを止める。引き取っていない成果物は消える")
    t.add_argument("name", metavar="名前")
    t.set_defaults(func=down)


# --- ジョブの組み立て --------------------------------------------------


def plan(inner: list[str]) -> Job:
    """内側のコマンドから、送るファイルと引き取るファイルを決める。"""
    from ..cli import build_parser

    args = build_parser().parse_args(inner)
    func = getattr(args, "func", None)
    if func is net.train:
        return _plan_train(inner, args)
    if func is dataops.relabel:
        return _plan_relabel(inner, args)
    raise proc.Fail("Colabで走らせるのは net train と data relabel だけである", proc.USAGE)


def _with_default(argv: list[str], flag: str, value: str) -> list[str]:
    return argv if any(a == flag or a.startswith(f"{flag}=") for a in argv) else [*argv, flag, value]


def _plan_train(inner: list[str], args: argparse.Namespace) -> Job:
    name = paths.check_name(args.name)
    data = net._train_file(args.data, ".psv")
    inputs = [
        Item(data, args.positions * colab.PSV_BYTES if args.positions else None),
        Item(net._train_file(args.valid, ".psv") if args.valid else config.train_valid()),
    ]
    if args.rank:
        inputs.append(Item(net._train_file(args.rank, ".rankpsv")))
    if args.init_ckpt:
        inputs.append(Item(paths.REPO / args.init_ckpt))
    ckpt = paths.CHECKPOINTS / name
    return Job(
        name=name,
        argv=_with_default(inner, "--device", "cuda"),
        inputs=inputs,
        state=[ckpt / "train.cond", ckpt / "latest.ckpt", ckpt / "best.ckpt",
               paths.RUNS / net.CURVES / f"{name}.tsv", paths.NETS / f"{name}.hmwr.best"],
        outputs=[paths.NETS / f"{name}.hmwr"],
        registry=True,
    )  # fmt: skip


def _plan_relabel(inner: list[str], args: argparse.Namespace) -> Job:
    if args.in_place or args.labeler == "rescale":
        raise proc.Fail("Colabでの付け直しに --labeler rescale と --in-place は使えない", proc.USAGE)
    out = paths.TRAIN / f"{paths.check_name(args.name)}.psv"
    start, count = dataops.relabel_range(args)
    part = dataops._part(out)
    cond = dataops.part_record(part)
    argv = _with_default(_with_default(inner, "--precision", "fp16"), "--device", "tensorrt")
    return Job(
        name=args.name,
        argv=argv,
        inputs=[
            Item(dataops._single_input(args), count * colab.PSV_BYTES if count else None, start * colab.PSV_BYTES),
            Item(paths.REPO / dataops.relabel_model(args)),
        ],
        state=[cond],
        partial={part: out},
        outputs=[out, out.with_name(out.name + ".done")],
        packages="requirements-relabel.txt",
    )


# --- 実行 --------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    job = plan(args.inner)
    if args.dry_run:
        print(f"[dry-run] VM: {colab.session_name(job.name)}（{'か'.join(args.gpu)}）")
        for item in job.inputs:
            where = f" の {item.offset:,}バイト目から" if item.offset else " の先頭" if item.limit else ""
            print(f"[dry-run] 送る: {paths.rel(item.path)}{where}" + (f" {item.limit:,}バイト" if item.limit else ""))
        print(f"[dry-run] VMで: {colab.command_line(job.argv)}")
        for path in [*job.state, *job.partial, *job.outputs]:
            print(f"[dry-run] 引き取る: {paths.rel(path)}")
        print("[dry-run] VMを" + ("残す" if args.keep else "止める"))
        return proc.OK
    for item in job.inputs:
        if not item.path.is_file():
            raise proc.Fail(f"入力がない: {paths.rel(item.path)}")
        if item.offset and not item.size:
            raise proc.Fail(f"範囲が入力の外にある: {paths.rel(item.path)}")
    done = job.outputs[0]
    if done.is_file() and "--force" not in job.argv:
        raise proc.Fail(f"出力が既にある: {paths.rel(done)}\n名前を変えるか、--force を付ける")
    if dirty := proc.git("status", "--porcelain", "--untracked-files=no"):
        raise proc.Fail(f"コミットしていない変更がある。VMへは最後のコミットを送る\n{dirty}")

    log = paths.log("colab", job.name)
    if not (args.worker or args.foreground):
        # ログインの切れは、切り離す前に分かるようにする
        Vm(job.name).exists()
        argv = list(args.argv)
        argv.insert(argv.index("run") + 1, "--worker")
        with open(log, "ab") as fh:
            child = subprocess.Popen(
                [sys.executable, str(paths.REPO / "bin" / "hmwr"), *argv],
                cwd=str(paths.REPO), stdout=fh, stderr=fh, stdin=subprocess.DEVNULL, start_new_session=True,
            )  # fmt: skip
        print(f"起動した pid={child.pid}（新しいセッション）")
        print(f"経過: hmwr status / {paths.rel(log)}")
        print(f"完了: {paths.rel(heartbeat.path_of('colab', job.name))} の state が running でなくなる")
        return proc.OK

    def report(line: str) -> None:
        print(f"{time.strftime('%m-%d %H:%M:%S')} {line}", flush=True)

    vm = Vm(job.name, report)
    with heartbeat.running("colab", job.name, log=log, detail={"gpu": ",".join(args.gpu)}) as beat, beat.keepalive():
        for attempt in range(args.restarts + 1):
            try:
                code = _attempt(vm, job, args, beat)
                break
            except Lost as e:
                report(f"{e}（{attempt + 1}回目）")
                if attempt == args.restarts:
                    raise
        report(vm.usage())
        if code != 0:
            raise proc.Fail(f"VMのジョブが失敗した（終了コード {code}）。ログ: {paths.rel(_job_log(job))}")
    report("完了")
    return proc.OK


def _job_log(job: Job):
    return paths.log("colab-job", job.name)


def _rent(vm: Vm, args: argparse.Namespace, beat) -> None:
    """VMを借りる。空きがない間と通信が切れている間は、上限まで待つ。

    借りる要求が通ったのに返事だけを失うことがある。諦めるときは、残ったVMを止める。
    """
    try:
        _wait_for_vm(vm, args, beat)
    except proc.Fail as e:
        try:
            vm.stop()
        except proc.Fail as left:
            raise proc.Fail(f"{e}\n{left}") from e
        raise


def _wait_for_vm(vm: Vm, args: argparse.Namespace, beat) -> None:
    started = time.time()
    refused = 0
    beat.update(detail={"stage": "GPU待ち"}, force=True)
    while True:
        try:
            # 前の回の要求が通っていれば、それを使う
            if not vm.exists():
                _create_any(vm, args.gpu)
            return
        except proc.Fail as e:
            waitable = isinstance(e, (NoCapacity, Unreachable))
            refused = 0 if waitable else refused + 1
            if refused >= REFUSALS or time.time() - started >= args.wait_gpu * 60:
                raise
            lines = str(e).splitlines()
            why = "空きなし" if isinstance(e, NoCapacity) else lines[-1]
            vm.report(f"{lines[0]}（{why}）。{CAPACITY_POLL // 60}分後に試す")
            time.sleep(CAPACITY_POLL)


def _create_any(vm: Vm, names: list[str]) -> None:
    """並べた順に借りてみる。空きのないGPUは飛ばし、どれも無ければ最後の理由を投げる。"""
    for i, gpu in enumerate(names):
        try:
            vm.create(gpu)
        except NoCapacity:
            if i == len(names) - 1:
                raise
            vm.report(f"{gpu}は空きなし。{names[i + 1]}を試す")
            continue
        if len(names) > 1:
            vm.report(f"借りた: {gpu}")
        return


def _attempt(vm: Vm, job: Job, args: argparse.Namespace, beat) -> int:
    """VMを1台借りて、ジョブの終わりまで面倒を見る。ジョブの終了コードを返す。"""
    if not vm.exists():
        vm.report(vm.usage())
        vm.report(f"VMを借りる: {'か'.join(args.gpu)}")
        _rent(vm, args, beat)
    keep = args.keep
    try:
        command, code, _ = colab.current(vm)
        mine = command == colab.command_line(job.argv)
        if command and code is None and not mine:
            raise proc.Fail(f"VMで別のジョブが走っている: {command}")
        if mine and code is None:
            vm.report("走っているジョブにつなぎ直した")
        elif not (mine and code == 0):
            beat.update(detail={"stage": "準備"}, force=True)
            colab.bootstrap(vm, job.packages)
            for item in job.inputs:
                vm.push(item)
            # 残したVMには手元より新しい途中経過がある。無いものだけを送る
            held = [p for p in (*job.state, *job.partial) if p.is_file()]
            there = vm.listing(held)
            for path in held:
                if path not in there:
                    vm.push(Item(path))
            colab.launch(vm, job.argv)
            vm.report(f"起動した: {colab.command_line(job.argv)}")
        code = _follow(vm, job, args, beat)
        return code
    except Lost:
        keep = True  # 消えたVMは止めようがない
        raise
    except KeyboardInterrupt:
        keep = True
        vm.report(f"VMは動いたまま。止めるには hmwr colab down {job.name}")
        raise
    finally:
        if not keep:
            vm.stop()
            vm.report("VMを止めた")


def _follow(vm: Vm, job: Job, args: argparse.Namespace, beat) -> int:
    beat.update(detail={"stage": "実行"}, force=True)
    seen: dict = {}
    pulled = time.time()
    reached = time.time()
    last = ""
    while True:
        try:
            _, code, tail = colab.current(vm)
            lines = [x for x in tail.replace("\r", "\n").splitlines() if x.strip()]
            if lines and lines[-1] != last:
                # 終わりの1行だけでは、直前に出る集計が消える
                for line in lines[-SUMMARY:-1] if code == 0 else []:
                    if line != last:
                        vm.report(line)
                last = lines[-1]
                vm.report(last)
                beat.update(detail={"last": last})
            if code is not None:
                _job_log(job).write_bytes(vm.sh(f"cat {colab.JOB}/log"))
                if code == 0:
                    colab.finish(vm, job)
                else:
                    colab.collect(vm, job, seen)
                return code
            if time.time() - pulled >= args.pull_every * 60:
                colab.collect(vm, job, seen)
                pulled = time.time()
            reached = time.time()
        except Lost:
            raise
        except proc.Fail as e:
            vm.report(f"つながらない。待って試す: {str(e).splitlines()[0]}")
            if time.time() - reached > OFFLINE_LIMIT:
                raise
        time.sleep(POLL)


def show(args: argparse.Namespace) -> int:
    if args.dry_run:
        print("[dry-run] colab sessions と colab usage を読む")
        return proc.OK
    vm = Vm(args.name or "show")
    _, out, err = vm.cli("sessions")
    print((out.decode("utf-8", "replace") + err).strip())
    print(vm.usage())
    if args.name and vm.exists():
        command, code, tail = colab.current(vm)
        print(f"コマンド: {command}\n状態: {'実行中' if code is None else f'終了コード {code}'}\n{tail}")
    return proc.OK


def down(args: argparse.Namespace) -> int:
    vm = Vm(args.name)
    if args.dry_run:
        print(f"[dry-run] VMを止める: {vm.session}")
        return proc.OK
    vm.stop()
    print(f"VMを止めた: {vm.session}\n{vm.usage()}")
    return proc.OK
