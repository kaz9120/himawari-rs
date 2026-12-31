"""Google Colabで走らせる部品を検証する。

本物のVMは借りない。`colab` コマンドを、一時ディレクトリの中で動く
偽物に差し替え、送る・走らせる・引き取る・止めるの順を通す。
"""

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from hmwr import cli, colab, paths, proc
from hmwr.commands import colab as cmd

# macOSには sha256sum と GNU の stat がないので、VMで使う形だけを用意する
SHIMS = {
    "sha256sum": """
import hashlib, sys
h = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()
if len(sys.argv) == 1:
    print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest(), "-")
else:
    print(h(sys.argv[1]), sys.argv[1])
""",
    "stat": """
import os, sys
for p in sys.argv[3:]:
    if os.path.exists(p):
        st = os.stat(p)
        print(sys.argv[2].replace("%s", str(st.st_size)).replace("%y", f"d {st.st_mtime_ns} z").replace("%n", p))
""",
    "setsid": "import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])",
}


class FakeColab:
    """一時ディレクトリを /content に見立てる。"""

    def __init__(self, root: Path):
        self.root = root
        self.alive: set[str] = set()
        self.calls: list[tuple[str, ...]] = []
        self.full = 0  # この回数だけ、空きがないと断る
        self.refusal = "Backend returned HTTP 503 while allocating L4"
        self.busy: set[str] = set()  # 空きのないGPU
        self.strays: dict[str, str] = {}  # 名前のないVMの接続先 → GPU
        self.late = False  # 断ったあとで、VMが裏で立ち上がる
        self.bin = root.parent / "shims"
        self.bin.mkdir()
        for name, body in SHIMS.items():
            f = self.bin / name
            f.write_text(f"#!/usr/bin/env python3\n{body}")
            f.chmod(0o755)

    def __call__(self, vm, *args, stdin=None):
        self.calls.append(args)
        op = args[0]
        if op == "sessions":
            lines = [f"[{s}] {s}-end | Hardware: T4 | Shape: Standard\n" for s in self.alive]
            lines += [f"[?] {end} | Hardware: {gpu} | Shape: Standard\n" for end, gpu in self.strays.items()]
            return 0, "".join(lines).encode(), ""
        if op == "usage":
            return 0, b"Current balance: 1.00 compute units\n", ""
        if op == "new" and args[-1] in self.busy:
            if self.late:
                self.strays[f"late-{len(self.calls)}"] = args[-1]
            return 1, b"", self.refusal
        if op == "new" and self.full > 0:
            self.full -= 1
            return 1, b"", self.refusal
        if op == "new":
            self.alive.add(args[2])
            return 0, b"", ""
        if op == "stop" and args[2] in self.strays:
            del self.strays[args[2]]
            return 0, b"", ""
        if op == "stop":
            self.alive.discard(args[2])
            return 0, b"", ""
        assert args[2] in self.alive
        if op == "upload":
            Path(args[4]).write_bytes(Path(args[3]).read_bytes())
            return 0, b"", ""
        assert op == "ssh"
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}"}
        r = subprocess.run(["bash"], input=stdin, capture_output=True, env=env, cwd=self.root, check=False)
        return r.returncode, r.stdout, r.stderr.decode()


@pytest.fixture
def fake(tmp_path, monkeypatch):
    root = tmp_path / "content"
    root.mkdir()
    f = FakeColab(root)
    monkeypatch.setattr(colab, "ROOT", str(root))
    monkeypatch.setattr(colab, "REMOTE", f"{root}/himawari-rs")
    monkeypatch.setattr(colab, "JOB", f"{root}/job")
    monkeypatch.setattr(colab, "CHUNK", 100)
    monkeypatch.setattr(colab, "PULL_CHUNK", 64)
    monkeypatch.setattr(colab.Vm, "cli", lambda self, *a, stdin=None: f(self, *a, stdin=stdin))
    monkeypatch.setattr(colab, "bootstrap", lambda vm, packages="": (root / "himawari-rs").mkdir(exist_ok=True))
    monkeypatch.setattr(cmd, "POLL", 0.05)
    monkeypatch.setattr(cmd, "CAPACITY_POLL", 0.01)
    monkeypatch.setattr(proc, "git", lambda *a: "")
    return f


def put(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_push_splits_verifies_and_skips_what_arrived(fake):
    src = put(paths.TRAIN / "a.psv", os.urandom(950))
    vm = colab.Vm("t")
    vm.create("cpu")
    vm.push(colab.Item(src))
    assert Path(colab.remote(src)).read_bytes() == src.read_bytes()
    uploads = [c for c in fake.calls if c[0] == "upload"]
    assert len(uploads) == 10
    vm.push(colab.Item(src))
    assert len([c for c in fake.calls if c[0] == "upload"]) == 10
    # 先頭だけを送る指定は、中身が違うので送り直す
    vm.push(colab.Item(src, limit=240))
    assert Path(colab.remote(src)).read_bytes() == src.read_bytes()[:240]


def test_pull_appends_only_the_new_tail(fake):
    path = paths.TRAIN / "o.psv.part"
    far = put(Path(colab.remote(path)), os.urandom(300))
    vm = colab.Vm("t")
    vm.create("cpu")
    put(path, far.read_bytes()[:120])
    vm.pull(path, 300, append=True)
    assert path.read_bytes() == far.read_bytes()
    with pytest.raises(proc.Fail, match="手元の方が長い"):
        vm.pull(path, 200, append=True)


def run_args(*inner):
    return cli.build_parser().parse_args(["colab", "run", "--foreground", *inner])


@pytest.fixture
def model():
    return str(put(paths.WORK / "data" / "models" / "m.onnx", b"model"))


def fake_job(monkeypatch, script: str):
    monkeypatch.setattr(colab, "command_line", lambda argv: script)


def test_run_sends_runs_collects_and_stops(fake, model, monkeypatch, capsys):
    put(paths.TRAIN / "s.psv", os.urandom(400))
    out = paths.TRAIN / "o.psv"
    far = colab.remote(out)
    fake_job(monkeypatch, f"sh -c 'cp {colab.remote(paths.TRAIN / 's.psv')} {far}; echo done > {far}.done; echo 相関 0.9; echo 完成'")
    # 前のVMから引き取った書きかけがあれば、その続きから足す
    put(paths.TRAIN / "o.psv.part", (paths.TRAIN / "s.psv").read_bytes()[:80])
    assert cmd.run(run_args("data", "relabel", "o", "--in", "s", "--model", model)) == proc.OK
    assert out.read_bytes() == (paths.TRAIN / "s.psv").read_bytes()
    assert not (paths.TRAIN / "o.psv.part").exists()
    assert fake.alive == set()
    # 最後の1行だけでなく、その前に出る集計も残る
    shown = capsys.readouterr().out
    assert "相関 0.9" in shown and "完成" in shown


def test_failed_job_reports_and_stops(fake, model, monkeypatch):
    put(paths.TRAIN / "s.psv", os.urandom(400))
    fake_job(monkeypatch, "sh -c 'echo boom; exit 3'")
    with pytest.raises(proc.Fail, match="終了コード 3"):
        cmd.run(run_args("data", "relabel", "o", "--in", "s", "--model", model))
    assert fake.alive == set()
    assert "boom" in paths.log("colab-job", "o").read_text()


def test_lost_vm_is_rented_again(fake, model, monkeypatch):
    """VMが消えたら、引き取った途中経過を送り直して続きから走る。"""
    put(paths.TRAIN / "s.psv", os.urandom(400))
    out = paths.TRAIN / "o.psv"
    far = colab.remote(out)
    fake_job(monkeypatch, f"sh -c 'cp {colab.remote(paths.TRAIN / 's.psv')} {far}; echo x > {far}.done'")
    real, hits = cmd._follow, []

    def follow(vm, job, args, beat):
        hits.append(1)
        if len(hits) == 1:
            fake.alive.clear()
            raise colab.Lost("VMが消えた")
        return real(vm, job, args, beat)

    monkeypatch.setattr(cmd, "_follow", follow)
    assert cmd.run(run_args("data", "relabel", "o", "--in", "s", "--model", model)) == proc.OK
    assert len([c for c in fake.calls if c[0] == "new"]) == 2
    assert fake.alive == set()


def test_run_refuses_uncommitted_changes(fake, model, monkeypatch):
    put(paths.TRAIN / "s.psv", b"x" * 40)
    monkeypatch.setattr(proc, "git", lambda *a: " M hmwr/colab.py")
    with pytest.raises(proc.Fail, match="コミットしていない"):
        cmd.run(run_args("data", "relabel", "o", "--in", "s", "--model", model))
    assert not [c for c in fake.calls if c[0] == "new"]


def test_plan_train_sends_only_the_positions_it_uses():
    job = cmd.plan(["net", "train", "n", "--data", "d", "--rank", "r", "--positions", "1000"])
    assert [paths.rel(i.path) for i in job.inputs][0] == "data/train/d.psv"
    assert job.inputs[0].limit == 40_000
    assert job.argv[-2:] == ["--device", "cuda"]
    assert paths.CHECKPOINTS / "n" / "latest.ckpt" in job.state


def test_plan_rejects_other_commands():
    with pytest.raises(proc.Fail, match="net train と data relabel"):
        cmd.plan(["status"])


def test_registry_rows_are_merged_once():
    head = "timestamp\tname\n"
    put(paths.registry(), (head + "t0\ta\n").encode())
    colab.merge_registry(head + "t1\tb\n")
    colab.merge_registry(head + "t1\tb\n")
    assert paths.registry().read_text().splitlines() == ["timestamp\tname", "t0\ta", "t1\tb"]


def test_tokens_do_not_reach_the_log():
    text = colab.scrub("https://x/api?authuser=0&colab-runtime-proxy-token=eyJhbGci.abc failed")
    assert "eyJ" not in text and text.endswith("failed")


def test_sha256_reads_only_the_limit(tmp_path):
    f = put(tmp_path / "x", b"abcdef")
    assert colab._sha256(f, 3) == hashlib.sha256(b"abc").hexdigest()


@pytest.mark.parametrize(
    "refusal",
    [
        "Backend returned HTTP 503 while allocating L4",
        "Allocation refused (precondition failed). This can mean too many active sessions",
    ],
)
def test_waits_for_a_free_gpu(fake, model, monkeypatch, refusal):
    put(paths.TRAIN / "s.psv", os.urandom(400))
    far = colab.remote(paths.TRAIN / "o.psv")
    fake_job(monkeypatch, f"sh -c 'cp {colab.remote(paths.TRAIN / 's.psv')} {far}; echo x > {far}.done'")
    fake.full, fake.refusal = 2, refusal
    assert cmd.run(run_args("data", "relabel", "o", "--in", "s", "--model", model)) == proc.OK
    assert len([c for c in fake.calls if c[0] == "new"]) == 3


def _relabel(fake, model, monkeypatch) -> int:
    put(paths.TRAIN / "s.psv", os.urandom(400))
    far = colab.remote(paths.TRAIN / "o.psv")
    fake_job(monkeypatch, f"sh -c 'cp {colab.remote(paths.TRAIN / 's.psv')} {far}; echo x > {far}.done'")
    return cmd.run(run_args("data", "relabel", "o", "--in", "s", "--model", model))


def _break(fake, monkeypatch, reply):
    """replyが値を返した呼び出しだけ、その値に差し替える。"""
    monkeypatch.setattr(colab.time, "sleep", lambda s: None)
    monkeypatch.setattr(colab.Vm, "cli", lambda self, *a, stdin=None: reply(a) or fake(self, *a, stdin=stdin))


def test_waiting_survives_a_dropped_connection(fake, model, monkeypatch):
    fake.full, drops = 1, iter([True])

    def reply(a):
        if a[0] == "new" and fake.full == 0 and next(drops, False):
            return 1, b"", "Connection reset by peer"
        return None

    _break(fake, monkeypatch, reply)
    assert _relabel(fake, model, monkeypatch) == proc.OK
    assert not fake.alive


def test_vm_rented_just_before_a_drop_is_used(fake, model, monkeypatch):
    """借りられた直後に通信が切れても、2台目を借りず、終われば止める。"""
    drops = iter([True, True])

    def reply(a):
        return (1, b"", "timeout") if a[0] == "sessions" and fake.alive and next(drops, False) else None

    _break(fake, monkeypatch, reply)
    assert _relabel(fake, model, monkeypatch) == proc.OK
    assert len([c for c in fake.calls if c[0] == "new"]) == 1
    assert not fake.alive


def test_gives_up_on_other_refusals_and_leaves_no_vm(fake, model, monkeypatch):
    """借りたのに失敗と返り続けても、VMを残さない。"""
    tried = []

    def reply(a):
        if a[0] == "new":
            tried.append(a)
            if len(tried) == cmd.REFUSALS:
                fake.alive.add(a[2])
            return 1, b"", "invalid accelerator"
        return None

    _break(fake, monkeypatch, reply)
    with pytest.raises(proc.Fail, match="invalid accelerator"):
        _relabel(fake, model, monkeypatch)
    assert len(tried) == cmd.REFUSALS
    assert not fake.alive


def test_stop_retries_until_confirmed(fake, monkeypatch):
    vm = colab.Vm("t")
    vm.create("cpu")
    drops = iter([True, True])
    _break(fake, monkeypatch, lambda a: (1, b"", "timeout") if a[0] in ("stop", "sessions") and next(drops, False) else None)
    vm.stop()
    assert not fake.alive


def test_push_places_a_slice_at_the_same_offset(fake):
    """範囲だけを送っても、VMでは元のファイルと同じ位置で読める。"""
    data = os.urandom(1000)
    src = put(paths.TRAIN / "big.psv", data)
    vm = colab.Vm("t")
    vm.create("cpu")
    item = colab.Item(src, limit=250, offset=400)
    vm.push(item)
    far = Path(colab.remote(src)).read_bytes()
    assert far == bytes(400) + data[400:650]
    before = len(fake.calls)
    vm.push(item)
    assert not [c for c in fake.calls[before:] if c[0] == "upload"]
    vm.push(colab.Item(src, limit=250, offset=0))
    assert Path(colab.remote(src)).read_bytes() == data[:250]


def test_plan_relabel_sends_only_the_range(model):
    job = cmd.plan(["data", "relabel", "o", "--in", "s", "--model", model, "--start", "30", "--count", "20"])
    assert job.inputs[0] == colab.Item(paths.TRAIN / "s.psv", 800, 1200)


def test_next_gpu_is_rented_when_the_first_is_full(fake, model, monkeypatch):
    fake.busy = {"L4"}
    put(paths.TRAIN / "s.psv", os.urandom(400))
    far = colab.remote(paths.TRAIN / "o.psv")
    fake_job(monkeypatch, f"sh -c 'cp {colab.remote(paths.TRAIN / 's.psv')} {far}; echo x > {far}.done'")
    assert cmd.run(run_args("--gpu", "L4,T4", "data", "relabel", "o", "--in", "s", "--model", model)) == proc.OK
    assert [c[-1] for c in fake.calls if c[0] == "new"] == ["L4", "T4"]
    assert not fake.alive


def test_vm_started_after_a_refusal_is_stopped(fake):
    """断られたあとに立ち上がったVMだけを止め、元からあったものは残す。"""
    fake.busy, fake.late = {"L4"}, True
    fake.strays = {"notebook": "L4", "cpu-notebook": "NONE"}
    with pytest.raises(colab.NoCapacity):
        colab.Vm("t").create("L4")
    assert fake.strays == {"notebook": "L4", "cpu-notebook": "NONE"}


def test_unknown_gpu_is_refused():
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["colab", "run", "--gpu", "L4,V100", "data", "relabel", "o"])
