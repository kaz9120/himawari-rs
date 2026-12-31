"""Google ColabのVMで `hmwr` のコマンドを走らせる部品。

VMは使い捨てで、ジョブ1つに1台を割り当てる。VMにしかない状態を作らない
ことが設計の軸である。コードはコミットをbundleで送り、環境は
`scripts/colab/` が毎回作り、途中の成果物は走っている間に手元へ引き取る。
VMが消えても、同じコマンドをもう一度流せば新しいVMで続きから走る。
"""

from __future__ import annotations

import concurrent.futures
import csv
import hashlib
import io
import re
import shlex
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from . import config, paths, proc

CLI = ["uvx", "--from", "google-colab-cli==0.8.1", "colab"]
ROOT = "/content"
REMOTE = f"{ROOT}/himawari-rs"
VENV = f"{ROOT}/venv"
JOB = f"{ROOT}/job"
# 500MBを1回で送ると400が返る。50MBは通る（2026-12-14の実測）
CHUNK = 48 * 1024 * 1024
# 引き取りは1本のSSHで順に行う。これだけずつ取り、メモリに載せる量を抑える
PULL_CHUNK = 256 * 1024 * 1024
UPLOADS = 8
RETRIES = 5
PSV_BYTES = 40
# 接続用のトークンがエラー文のURLに載る。ログへ残さない
# 名前のない（`colab` が控えていない）VMの行
STRAY_RE = re.compile(r"^\[\?\] (\S+) \| Hardware: (\S+)", re.M)
TOKEN_RE = re.compile(r"((?:token|authuser|state|code)=)[^&\s\"']+")


class NoCapacity(proc.Fail):
    """GPUの空きがない。待てば借りられることがある。"""


class Unreachable(proc.Fail):
    """Colabへつながらない。VMがあるかどうかは分からない。"""


class Lost(proc.Fail):
    """VMが消えた。新しいVMでやり直せる。"""


@dataclass(frozen=True)
class Item:
    """手元とVMで同じ相対パスに置くファイル。

    offsetから最大limitバイトだけを送る。VMでも同じ位置に置き、前は穴のままにする。
    """

    path: Path
    limit: int | None = None
    offset: int = 0

    @property
    def size(self) -> int:
        n = max(self.path.stat().st_size - self.offset, 0)
        return n if self.limit is None else min(n, self.limit)


@dataclass
class Job:
    name: str
    argv: list[str]
    inputs: list[Item]
    # 手元にあれば続きとして送り、走っている間と終わりに引き取る
    state: list[Path] = field(default_factory=list)
    # 書きかけの出力 → 完成した出力。末尾に足されるだけなので、増えた分だけを引き取る
    partial: dict[Path, Path] = field(default_factory=dict)
    # 終わってから引き取る
    outputs: list[Path] = field(default_factory=list)
    registry: bool = False
    # scripts/colab/ のうち、このジョブだけが足すライブラリの一覧
    packages: str = ""


def scrub(text: str) -> str:
    return TOKEN_RE.sub(r"\1…", text)


def session_name(name: str) -> str:
    return f"hmwr-{paths.check_name(name)}"


def remote(path: Path) -> str:
    return f"{REMOTE}/{paths.rel(path)}"


class Vm:
    """1台のVM。`colab` コマンドの呼び出しをここへ集める。"""

    def __init__(self, name: str, report: Callable[[str], None] = print):
        self.session = session_name(name)
        self.report = report

    def cli(self, *args: str, stdin: bytes | None = None) -> tuple[int, bytes, str]:
        r = subprocess.run([*CLI, *args], input=stdin if stdin is not None else b"", capture_output=True, check=False)
        return r.returncode, r.stdout, scrub(r.stderr.decode("utf-8", "replace"))

    def sessions(self) -> str:
        code, out, err = self.cli("sessions")
        if code != 0:
            raise Unreachable(f"Colabへつながらない。`{' '.join(CLI)} usage` でログインを確かめる\n{err.strip()}")
        return out.decode("utf-8", "replace") + err

    def exists(self) -> bool:
        return f"[{self.session}]" in self.sessions()

    def _strays(self, gpu: str) -> set[str]:
        return {end for end, hardware in STRAY_RE.findall(self.sessions()) if hardware.upper() == gpu.upper()}

    def create(self, gpu: str) -> None:
        """VMを1台借りる。断られたのに裏で立ち上がったVMは止める。

        確保に30秒以上かかると、Colabは503を返したあとでVMを立ち上げることがある
        （google-colab-cli の #398）。残すとCUが減り続け、次の確保も断られる。
        元からあった名前のないVMは、ブラウザで開いたノートブックかもしれないので触らない。
        """
        before = self._strays(gpu)
        try:
            self._create(gpu)
        except proc.Fail:
            for end in self._strays(gpu) - before:
                self.report(f"断られたあとに立ち上がったVMを止める: {end}")
                self.cli("stop", "-s", end)
            raise

    def _create(self, gpu: str) -> None:
        code, out, err = self.cli("new", "-s", self.session, *(["--gpu", gpu] if gpu != "cpu" else []))
        if code != 0 or not self.exists():
            detail = (scrub(out.decode("utf-8", "replace")) + err).strip()
            # 借りられるVMの数の上限に当たると precondition failed で断られる。前のVMが止まれば借りられる
            kind = NoCapacity if "503" in detail or "precondition failed" in detail else proc.Fail
            raise kind(f"{gpu}のVMを借りられない\n{detail}")

    def stop(self) -> None:
        """VMを止める。残すとCUが減り続けるので、止まったと確かめられるまでやり直す。"""
        why = ""
        for attempt in range(RETRIES):
            if attempt:
                time.sleep(min(10 * attempt, 30))
            self.cli("stop", "-s", self.session)
            try:
                if not self.exists():
                    return
                why = ""
            except Unreachable as e:
                why = f"\n{e}"
        raise proc.Fail(f"VMが止まったと確かめられない: {self.session}。`hmwr colab down` をもう一度流す{why}")

    def usage(self) -> str:
        _, out, _ = self.cli("usage")
        return " / ".join(x.strip() for x in out.decode("utf-8", "replace").splitlines() if x.strip())

    def sh(self, script: str, *, tries: int = RETRIES) -> bytes:
        """VMでシェルを流し、標準出力を返す。つながらないときだけやり直す。

        失敗したのが中身か接続かを分けるために、終了コードを標準エラーの印で返す。
        SSHは1本しか張れないので、並べて呼ばない。
        """
        wrapped = f"( set -e; {script}\n)\necho \"__hmwr_exit=$?\" >&2\n"
        err = ""
        for attempt in range(tries):
            if attempt:
                time.sleep(min(10 * attempt, 30))
                if not self.exists():
                    raise Lost(f"VMが消えた: {self.session}")
            _, out, err = self.cli("ssh", "-s", self.session, "--", "bash", stdin=wrapped.encode())
            m = re.search(r"__hmwr_exit=(\d+)", err)
            if m is None:
                continue
            if m.group(1) == "0":
                return out
            raise proc.Fail(f"VMでの操作に失敗した（終了コード {m.group(1)}）\n{err.strip()[-2000:]}")
        raise proc.Fail(f"VMへつながらない: {self.session}\n{err.strip()[-500:]}")

    # --- 転送 ---

    def push(self, item: Item, dest: str | None = None) -> None:
        """分割して並列に送り、VMでつないで照合する。届いている分は送り直さない。"""
        dest = dest or remote(item.path)
        size = item.size
        digest = _sha256(item.path, size, item.offset)
        q = shlex.quote
        mark = f"{dest}.sha256"
        have = self.sh(f"[ -f {q(dest)} ] && cat {q(mark)} 2>/dev/null || true").decode().strip()
        if have == f"{digest} {item.offset}":
            self.report(f"送信済み: {paths.rel(item.path)}")
            return
        parts = f"{ROOT}/up/{digest[:16]}"
        listed = self.sh(f"mkdir -p {parts}; cd {parts}; stat -c '%n %s' * 2>/dev/null || true").decode()
        done = {n: int(s) for n, s in (x.split() for x in listed.splitlines())}
        count = -(-size // CHUNK)
        want = {f"{i:06d}": min(CHUNK, size - i * CHUNK) for i in range(count)}
        todo = [n for n, s in want.items() if done.get(n) != s]
        self.report(f"送信: {paths.rel(item.path)}（{size / 1e9:.2f}GB、{len(todo)}/{count}個）")
        started = time.time()
        with tempfile.TemporaryDirectory() as tmp, concurrent.futures.ThreadPoolExecutor(UPLOADS) as pool:
            jobs = [pool.submit(self._upload, item, int(n), want[n], Path(tmp) / n, f"{parts}/{n}") for n in todo]
            for i, f in enumerate(concurrent.futures.as_completed(jobs), 1):
                try:
                    f.result()
                except BaseException:
                    pool.shutdown(wait=False, cancel_futures=True)
                    raise
                if i % 100 == 0:
                    rate = i * CHUNK / (time.time() - started)
                    self.report(f"  {i}/{len(todo)}個 {rate / 1e6:.1f}MB/秒 残り{(len(todo) - i) * CHUNK / rate / 60:.0f}分")
        tmp_dest = f"{dest}.up"
        # つないだ分から消し、ディスクを2倍使わない
        self.sh(
            f"mkdir -p {q(str(Path(dest).parent))}; rm -f {q(tmp_dest)}; truncate -s {item.offset} {q(tmp_dest)}; cd {parts}; "
            f"for f in $(ls | sort); do cat $f >> {q(tmp_dest)}; rm $f; done; "
            f"[ \"$(tail -c +{item.offset + 1} {q(tmp_dest)} | sha256sum | cut -d' ' -f1)\" = {digest} ]; "
            f"mv {q(tmp_dest)} {q(dest)}; echo '{digest} {item.offset}' > {q(mark)}"
        )

    def _upload(self, item: Item, index: int, length: int, tmp: Path, dest: str) -> None:
        with open(item.path, "rb") as fh:
            fh.seek(item.offset + index * CHUNK)
            tmp.write_bytes(fh.read(length))
        err = ""
        for attempt in range(RETRIES):
            if attempt:
                time.sleep(5 * attempt)
            code, _, err = self.cli("upload", "-s", self.session, str(tmp), dest)
            if code == 0:
                tmp.unlink()
                return
        raise proc.Fail(f"送れない: {paths.rel(item.path)} の{index}番\n{err.strip()[-500:]}")

    def listing(self, files: list[Path]) -> dict[Path, tuple[int, str]]:
        """VMにあるファイルの大きさと更新時刻。"""
        if not files:
            return {}
        names = " ".join(shlex.quote(remote(f)) for f in files)
        out = self.sh(f"stat -c '%s %y %n' {names} 2>/dev/null || true").decode()
        by_name = {remote(f): f for f in files}
        got = {}
        for line in out.splitlines():
            size, date, clock, zone, name = line.split(" ", 4)
            got[by_name[name]] = (int(size), f"{date}{clock}{zone}")
        return got

    def pull(self, path: Path, size: int, *, into: Path | None = None, append: bool = False) -> None:
        """手元へ引き取る。intoに書き、appendなら手元にある続きだけを足す。

        appendでなければ、書き終えてから名前を付ける。
        """
        target = into or path
        tmp = target if append else target.with_name(target.name + ".pull")
        have = tmp.stat().st_size if append and tmp.is_file() else 0
        if have > size:
            raise proc.Fail(f"手元の方が長い: {paths.rel(tmp)}（手元 {have}、VM {size}）")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "ab" if append else "wb") as fh:
            while have < size:
                n = min(PULL_CHUNK, size - have)
                data = self.sh(f"tail -c +{have + 1} {shlex.quote(remote(path))} | head -c {n}")
                if len(data) != n:
                    raise proc.Fail(f"引き取った大きさが合わない: {paths.rel(path)}（{len(data)} / {n}）")
                fh.write(data)
                fh.flush()
                have += n
        if not append:
            tmp.replace(target)

    def digest(self, path: Path) -> str:
        return self.sh(f"sha256sum {shlex.quote(remote(path))}").decode().split()[0]


def _sha256(path: Path, size: int, offset: int = 0) -> str:
    h = hashlib.sha256()
    left = size
    with open(path, "rb") as fh:
        fh.seek(offset)
        while left > 0 and (chunk := fh.read(min(1 << 24, left))):
            h.update(chunk)
            left -= len(chunk)
    return h.hexdigest()


# --- ジョブ ------------------------------------------------------------


def bootstrap(vm: Vm, packages: str = "") -> str:
    """コミットを送り、環境を作る。送ったコミットを返す。"""
    commit = proc.git("rev-parse", "HEAD")
    with tempfile.TemporaryDirectory() as tmp:
        bundle = Path(tmp) / "himawari.bundle"
        code, _, err = proc.capture_code(["git", "bundle", "create", str(bundle), "HEAD"])
        if code != 0:
            raise proc.Fail(f"コードを固められない: {err.strip()}")
        vm.push(Item(bundle), f"{ROOT}/himawari.bundle")
    script = (paths.SCRIPTS / "colab" / "bootstrap.sh").read_text(encoding="utf-8")
    out = vm.sh(
        f"cat > {ROOT}/bootstrap.sh <<'HMWR_EOF'\n{script}\nHMWR_EOF\n"
        f"bash {ROOT}/bootstrap.sh {ROOT}/himawari.bundle {commit} {packages} 2>&1"
    )
    vm.report(out.decode("utf-8", "replace").strip())
    return commit


def command_line(argv: list[str]) -> str:
    return shlex.join(["python3", "bin/hmwr", *argv])


def launch(vm: Vm, argv: list[str]) -> None:
    """ジョブを切り離して起動する。手元の接続が切れても走り続ける。"""
    line = command_line(argv)
    vm.sh(
        f"mkdir -p {JOB}; rm -f {JOB}/exit; printf '%s' {shlex.quote(line)} > {JOB}/command\n"
        f"cat > {JOB}/run.sh <<'HMWR_EOF'\n"
        f"cd {REMOTE}\nexport PATH={VENV}/bin:$HOME/.cargo/bin:$PATH PYTHONUNBUFFERED=1\n"
        f"export RUSTFLAGS={shlex.quote(config.RUSTFLAGS)}\n"
        f"{line} > {JOB}/log 2>&1\necho $? > {JOB}/exit.part; mv {JOB}/exit.part {JOB}/exit\n"
        f"HMWR_EOF\n"
        f"nohup setsid bash {JOB}/run.sh > /dev/null 2>&1 < /dev/null &"
    )


def current(vm: Vm) -> tuple[str | None, int | None, str]:
    """VMのジョブの (コマンド, 終了コード, ログの末尾)。動いていれば終了コードはNone。"""
    out = vm.sh(
        f"cat {JOB}/command 2>/dev/null || true; printf '\\0'; "
        f"cat {JOB}/exit 2>/dev/null || true; printf '\\0'; tail -c 3000 {JOB}/log 2>/dev/null || true"
    ).decode("utf-8", "replace")
    command, code, tail = out.split("\0", 2)
    return command or None, int(code) if code.strip() else None, tail


def collect(vm: Vm, job: Job, seen: dict[Path, tuple[int, str]]) -> None:
    """走っている間に、変わった途中経過だけを引き取る。"""
    for path, stamp in vm.listing([*job.state, *job.partial]).items():
        if seen.get(path) == stamp:
            continue
        vm.pull(path, stamp[0], append=path in job.partial)
        seen[path] = stamp


def finish(vm: Vm, job: Job) -> None:
    """終わったジョブの成果物をすべて引き取り、中身を照合する。"""
    listed = vm.listing([*job.state, *job.outputs])
    if missing := [p for p in job.outputs if p not in listed]:
        raise proc.Fail("VMに出力がない: " + ", ".join(paths.rel(p) for p in missing))
    partial = {out: part for part, out in job.partial.items()}
    for path, (size, _) in listed.items():
        into = partial.get(path)
        vm.pull(path, size, into=into, append=into is not None)
        got = into or path
        if _sha256(got, size) != vm.digest(path):
            raise proc.Fail(f"引き取った中身がVMと違う: {paths.rel(got)}")
        if into is not None:
            into.replace(path)
    if job.registry:
        merge_registry(vm.sh(f"cat {shlex.quote(remote(paths.registry()))} 2>/dev/null || true").decode())


def merge_registry(text: str) -> None:
    """VMの学習の記録を、手元の表へ足す。同じ行は足さない。"""
    rows = list(csv.reader(io.StringIO(text), delimiter="\t"))
    if len(rows) < 2:
        return
    target = paths.registry()
    target.parent.mkdir(parents=True, exist_ok=True)
    have = []
    if target.is_file():
        with open(target, encoding="utf-8", newline="") as fh:
            have = list(csv.reader(fh, delimiter="\t"))
    if have and have[0] != rows[0]:
        raise proc.Fail("学習の記録の列がVMと手元で違う")
    with open(target, "a", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter="\t")
        if not have:
            w.writerow(rows[0])
        w.writerows(r for r in rows[1:] if r not in have)
