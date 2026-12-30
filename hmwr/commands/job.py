"""実験専用機の待ち行列。GitHubのIssueに積み、専用機が1件ずつ走らせる。

クラウドのセッションは対局を走らせられず、専用機へも直接は届かない。両方から
届くGitHubを間に置く。状態はIssueのラベル（`queued`・`running`・`done`・
`failed`）が持ち、止めるときはIssueを閉じる。

専用機には開発の作業を置かない。前の待ち行列（#1038で撤去）は、対話の
セッションと同じ機械を取り合い、調停の手間が利点を上回った。

**Issueは公開の場にあり、中身は専用機で実行される。** 作者がオーナーのものだけを
取り、オーナーのリポジトリのブランチにあるコミットだけを走らせる。
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import plistlib
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from .. import config, github, heartbeat, paths, proc, sprt_log

EXPERIMENT, QUEUED, RUNNING, DONE, FAILED = "experiment", "queued", "running", "done", "failed"
SCHEMA = 1
# 積めるコマンド。どれも途中で落ちても、同じコマンドで続きから走る
ALLOWED = {("sprt", "run"), ("sprt", "net"), ("sprt", "extend"), ("match", "run"), ("spsa", "run"), ("book", "mine")}
# 起動の仕方を変えるフラグ。専用機の側が決めるので、積むときに書かせない
RESERVED = {"--foreground", "--worker", "--dry-run"}
BLOCK_RE = re.compile(r"```json\n(.*?)\n```", re.S)
RESULT_RE = re.compile(r"```result\n(.*?)\n```", re.S)

AGENT = "com.kaz9120.himawari-job"
INTERVAL = 60  # launchdが見に来る間隔
WATCH = 60  # 走っている間に、Issueが閉じられたかを見る間隔
REPORT = 30 * 60  # 途中経過を書き直す間隔
GRACE = 30  # 止めるとき、自分で終わるのを待つ秒数
LOG_TAIL = 30


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("job", help="実験専用機の待ち行列に積む・見る・止める")
    ss = p.add_subparsers(dest="sub", metavar="<操作>")

    t = ss.add_parser(
        "submit",
        help="hmwrのコマンドを待ち行列に積む",
        description="いまのブランチの先端のコミットで、専用機に走らせるコマンドを積む。"
        "先端はpush済みであること。sprt run の比較元は、積んだ時点のmainに固定する。"
        "例: hmwr job submit sprt run check-ext --noninferiority",
    )
    t.add_argument("command", nargs=argparse.REMAINDER, metavar="コマンド", help="hmwr を除いたコマンド")
    t.set_defaults(func=submit)

    t = ss.add_parser("list", help="実行中と待ちのジョブを並べる")
    t.set_defaults(func=show)

    t = ss.add_parser("stop", help="ジョブを止める。待ちなら取り消す（Issueを閉じる）")
    t.add_argument("number", type=int, metavar="Issue番号")
    t.set_defaults(func=stop)

    t = ss.add_parser(
        "tick",
        help="専用機で、先頭のジョブを1件走らせる",
        description="launchdが呼ぶ入口。走りかけのジョブがあれば続きから、無ければ待ちの先頭を取り、"
        "終わるまで戻らない。別の長いコマンドが走っている間と、一時停止中は何もしない。",
    )
    t.set_defaults(func=tick)

    t = ss.add_parser("pause", help="専用機で、次のジョブを始めさせない（計測や放流の前に使う）")
    t.set_defaults(func=pause)
    t = ss.add_parser("resume", help="一時停止を解く")
    t.set_defaults(func=resume)

    t = ss.add_parser(
        "install",
        help="専用機で、ジョブ用の作業ツリーとlaunchdの常駐を用意する",
        description="mainをチェックアウトしたクローンで実行する。もう一度実行すると常駐を入れ直す。",
    )
    t.set_defaults(func=install)
    t = ss.add_parser("uninstall", help="launchdの常駐を外す（作業ツリーは残す）")
    t.set_defaults(func=uninstall)


# --- コマンドの検査 ----------------------------------------------------


def check(argv: list[str]) -> argparse.Namespace:
    """積めるコマンドかを確かめ、解析した引数を返す。積む側と走らせる側の両方で通す。"""
    from .. import cli  # cliがこのモジュールを読み込むので、呼ぶときに取る

    if tuple(argv[:2]) not in ALLOWED:
        kinds = "、".join(" ".join(k) for k in sorted(ALLOWED))
        raise proc.Fail(f"積めないコマンド: {' '.join(argv[:2]) or '（空）'}（積めるもの: {kinds}）", proc.USAGE)
    # argparseは前方一致の省略形も受ける。--for は --foreground になる
    for arg in argv:
        flag = arg.split("=", 1)[0]
        if len(flag) > 2 and any(r.startswith(flag) for r in RESERVED):
            raise proc.Fail(f"専用機の側が決めるので付けられない: {arg}", proc.USAGE)
    try:
        args = cli.build_parser().parse_args(argv)
    except SystemExit as e:
        raise proc.Fail(f"コマンドを解釈できない: {' '.join(argv)}", proc.USAGE) from e
    paths.check_name(args.name)
    if argv[:2] == ["sprt", "extend"] and not args.max_pairs:
        # 途中で落ちたあとに、どこまで延ばすつもりだったかを棋譜からは決められない
        raise proc.Fail("sprt extend を積むときは --max-pairs を付ける", proc.USAGE)
    return args


# --- GitHub ------------------------------------------------------------


def _api(method: str, path: str, payload: dict) -> dict:
    """書き込みを1つ送る。本文に何が入っても解釈されないよう、JSONのファイルで渡す。"""
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json") as fh:
        json.dump(payload, fh, ensure_ascii=False)
        fh.flush()
        argv = ["gh", "api", "-X", method, github.endpoint(path), "--input", fh.name]
        code, out, err = proc.capture_code(argv)
    if code != proc.OK:
        raise proc.Fail(f"GitHubへ書けない: {method} {path}\n{err.strip()}")
    return json.loads(out) if out.strip() else {}


def issues(state: str) -> list[dict]:
    """オーナーが積んだ、この状態の開いたIssueを古い順に返す。"""
    found = github.rows(
        f"issues?state=open&labels={EXPERIMENT},{state}&creator={github.owner()}"
        "&sort=created&direction=asc&per_page=100"
    )
    return [i for i in found if _ours(i)]


def _ours(issue: dict) -> bool:
    return "pull_request" not in issue and issue["user"]["login"] == github.owner()


def _label(number: int, *states: str) -> None:
    _api("PUT", f"issues/{number}/labels", {"labels": [EXPERIMENT, *states]})


def _comment(number: int, body: str) -> int:
    return _api("POST", f"issues/{number}/comments", {"body": _public(body)})["id"]


def _public(text: str) -> str:
    """公開の場へ出す文から、手元の置き場を外す。"""
    for root in (jobs_dir(), paths.REPO):
        text = text.replace(f"{root}/", "")
    return text.replace(str(Path.home()), "~")


def parse(issue: dict) -> dict:
    """Issueの本文から依頼を読む。読めなければ理由を付けてFailを投げる。"""
    m = BLOCK_RE.search((issue["body"] or "").replace("\r\n", "\n"))
    if m is None:
        raise proc.Fail("本文に依頼のJSONがない")
    try:
        job = json.loads(m.group(1))
        if job["schema"] != SCHEMA:
            raise proc.Fail(f"依頼の版を知らない: {job['schema']}")
        argv, sha = job["argv"], job["sha"]
        pull = job.get("pr")
    except (ValueError, KeyError, TypeError) as e:
        raise proc.Fail(f"依頼のJSONを読めない: {e!r}") from e
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise proc.Fail("argv は文字列の並びで書く")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise proc.Fail("sha は40桁で書く")
    if pull is not None and type(pull) is not int:
        raise proc.Fail("pr は番号で書く")
    return {"argv": argv, "sha": sha, "pr": pull}


# --- 積む・見る・止める ------------------------------------------------


def submit(args: argparse.Namespace) -> int:
    argv = [a for i, a in enumerate(args.command) if not (i == 0 and a == "--")]
    parsed = check(argv)
    branch, sha = proc.git("branch", "--show-current"), proc.git("rev-parse", "HEAD")
    if not args.dry_run:
        pushed = proc.git("ls-remote", "origin", f"refs/heads/{branch}").split("\t")[0] if branch else ""
        if pushed != sha:
            raise proc.Fail(f"手元の先端がpushされていない。先に git push -u origin {branch or '<ブランチ>'} を実行する")
    if argv[:2] == ["sprt", "run"] and not parsed.baseline:
        # 待っている間や途中で落ちたあとにmainが進んでも、比較元を変えない
        base = "<積んだ時点のmain>" if args.dry_run else github.rows("commits/main", ".")[0]["sha"]
        argv = [*argv, "--baseline", base]

    job = {"schema": SCHEMA, "argv": argv, "sha": sha, "branch": branch, "pr": None}
    if not args.dry_run:
        pulls = github.rows(f"pulls?state=open&head={github.owner()}:{quote(branch)}")
        job["pr"] = pulls[0]["number"] if pulls else None
    title = f"job: {' '.join(argv[:2])} {parsed.name}"
    body = (
        f"実験専用機で `hmwr {' '.join(argv[:2])} {parsed.name}` を走らせる依頼です。"
        "このIssueを閉じると止まります。\n\n"
        f"```json\n{json.dumps(job, ensure_ascii=False, indent=2)}\n```\n"
    )
    if args.dry_run:
        print(f"[dry-run] Issueを作る: {title}\n{body}")
        return proc.OK
    for issue in issues(RUNNING) + issues(QUEUED):
        if issue["title"] == title:
            raise proc.Fail(f"同じジョブがもう積まれている: {issue['html_url']}")
    made = _api("POST", "issues", {"title": title, "body": body, "labels": [EXPERIMENT, QUEUED]})
    print(f"積んだ: {made['html_url']}")
    return proc.OK


def show(args: argparse.Namespace) -> int:
    rows = [(state, i) for state in (RUNNING, QUEUED) for i in issues(state)]
    if not rows:
        print("ジョブはない")
    for state, i in rows:
        print(f"{paths.pad(state, 9)}#{i['number']} {i['title']}")
    return proc.OK


def stop(args: argparse.Namespace) -> int:
    issue = github.rows(f"issues/{args.number}", ".")[0]
    labels = _labels(issue)
    if EXPERIMENT not in labels or not labels & {QUEUED, RUNNING}:
        raise proc.Fail(f"#{args.number} は待ちでも実行中でもない", proc.USAGE)
    if args.dry_run:
        print(f"[dry-run] #{args.number} を閉じる")
        return proc.OK
    _api("PATCH", f"issues/{args.number}", {"state": "closed", "state_reason": "not_planned"})
    print(f"#{args.number} を閉じた。実行中なら{WATCH}秒ほどで止まる")
    return proc.OK


def result_of(name: str) -> dict[str, str] | None:
    """専用機がIssueへ書いた対局の結果を読む。手元に結果ファイルが無いときに使う。"""
    done = github.rows(f"issues?state=closed&labels={EXPERIMENT},{DONE}&creator={github.owner()}&per_page=100")
    for issue in done:  # 新しい順
        if not _ours(issue) or issue["title"].split(" ")[-1] != name:
            continue
        for c in reversed(github.rows(f"issues/{issue['number']}/comments?per_page=100")):
            m = RESULT_RE.search(c["body"].replace("\r\n", "\n"))
            if m and c["user"]["login"] == github.owner():
                return sprt_log.parse_result(m.group(1))
    return None


# --- 走らせる ----------------------------------------------------------


def jobs_dir() -> Path:
    """ジョブを走らせる作業ツリー。常駐のコードと分け、ジョブごとのコミットへ切り替える。"""
    return paths.REPO.parent / f"{paths.REPO.name}-jobs"


def _pause_file() -> Path:
    return paths.WORK / "data" / "job.pause"


def _say(text: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}", flush=True)


def tick(args: argparse.Namespace) -> int:
    if _pause_file().exists():
        return proc.OK
    lock = paths.WORK / "data" / "job.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            # 前の回の子がまだ走っている。子もロックを持つので、親だけが消えても重ならない
            return proc.OK
        issue = _next()
        if issue is None:
            return proc.OK
        resumed = RUNNING in _labels(issue)
        if args.dry_run:
            print(f"[dry-run] #{issue['number']} {issue['title']}")
            return proc.OK
        # 再起動の後は、古い状態ファイルのpidを別のプロセスが使うことがある。更新の途絶も見る
        # Colabの学習は監視だけが手元で動くので、対局と重なってよい
        busy = [b for b in heartbeat.read_all() if b.get("alive") and not b.get("stale") and b["kind"] != "colab"]
        if busy:
            _say(f"{busy[0]['kind']}:{busy[0]['name']} が走っているので待つ")
            return proc.OK
        if _update():
            _say("常駐のコードを新しいmainへ揃えた。次の回から走らせる")
            return proc.OK
        return _run(issue, resumed=resumed, lock_fd=fh.fileno())


def _labels(issue: dict) -> set[str]:
    return {x["name"] for x in issue["labels"]}


def _next() -> dict | None:
    """走りかけを先に、無ければ待ちの先頭を返す。

    一覧は反映が遅れ、終わったばかりのIssueが running のまま並ぶことがある。
    同じジョブを二度走らせないよう、1件ずつ読み直して確かめる。
    """
    for state in (RUNNING, QUEUED):
        for listed in issues(state):
            issue = github.rows(f"issues/{listed['number']}", ".")[0]
            if issue["state"] == "open" and state in _labels(issue) and _ours(issue):
                return issue
    return None


def _run(issue: dict, *, resumed: bool, lock_fd: int) -> int:
    number = issue["number"]
    _say(f"#{number} {issue['title']}（{'続きから' if resumed else '新規'}）")
    try:
        job = parse(issue)
        parsed = check(job["argv"])
        _checkout(job["sha"])
        if job["argv"][:2] != ["sprt", "run"]:
            # ペアを作らないコマンドは target/ のバイナリで指す。前のジョブのものを使わせない
            _build()
    except (proc.Fail, paths.BadName) as e:
        if isinstance(e, Offline):
            raise
        _close(number, None, FAILED, f"始められなかった。\n\n```\n{e}\n```")
        return proc.RUNTIME

    if not resumed:
        _label(number, RUNNING)
    note = _comment(number, "続きから走らせる。" if resumed else "走らせ始めた。")
    log = paths.log("job", str(number))
    # SIGINTを無視する設定は子へ引き継がれ、止める合図が届かなくなる。既定へ戻しておく
    signal.signal(signal.SIGINT, signal.default_int_handler)
    argv = _command(job["argv"], parsed, resumed=resumed)
    with open(log, "ab") as out:
        child = subprocess.Popen(
            argv, cwd=str(jobs_dir()), stdin=subprocess.DEVNULL, stdout=out, stderr=out,
            start_new_session=True, pass_fds=(lock_fd,),
        )  # fmt: skip
    # launchdに止められたら子も止める。Issueは running のまま残り、次の回が続きから走らせる
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        closed = _watch(child, number, note, job["argv"][0], parsed.name)
    finally:
        _terminate(child)
    if closed:
        _label(number)
        _comment(number, "Issueが閉じられたので止めた。")
        _say(f"#{number} 止めた")
        return proc.OK
    return _finish(number, job, parsed.name, child.returncode, log)


def _interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


class Offline(proc.Fail):
    """GitHubに届かない。ジョブのせいではないので、次の回でやり直す。"""


def _fetch() -> None:
    fetch = ["git", "fetch", "--quiet", "origin", "+refs/heads/*:refs/remotes/origin/*"]
    code, _, err = proc.capture_code(fetch)
    if code != proc.OK:
        raise Offline(f"originを取れない: {err.strip()}")


def _update() -> bool:
    """常駐のコードをmainの先端へ進める。進んだらTrue。"""
    _fetch()
    before = proc.git("rev-parse", "HEAD")
    code, _, err = proc.capture_code(["git", "merge", "--quiet", "--ff-only", "origin/main"])
    if code != proc.OK:
        raise proc.Fail(f"常駐のコードをmainへ揃えられない: {err.strip()}")
    return proc.git("rev-parse", "HEAD") != before


def _build() -> None:
    argv, env = ["cargo", "build", "--release", "--quiet"], {"RUSTFLAGS": config.rustflags()}
    code, _, err = proc.capture_code(argv, cwd=jobs_dir(), env=env)
    if code != proc.OK:
        raise proc.Fail("ビルドに失敗した\n" + "\n".join(err.splitlines()[-LOG_TAIL:]))


def _checkout(sha: str) -> None:
    """ジョブの作業ツリーを、オーナーのブランチにあるコミットへ揃える。"""
    # GitHubはフォークのPRのコミットもSHAで渡す。ブランチから辿れるものに限る
    if not proc.git("branch", "--remotes", "--contains", sha):
        raise proc.Fail(f"originのブランチに無いコミット: {sha}")
    # 前のジョブが途中で止まると、比較元の crates/ が残っている
    argv = ["git", "-C", str(jobs_dir()), "checkout", "--quiet", "--force", "--detach", sha]
    code, _, err = proc.capture_code(argv)
    if code != proc.OK:
        raise proc.Fail(f"コミットへ切り替えられない: {err.strip()}")


def _command(argv: list[str], parsed: argparse.Namespace, *, resumed: bool) -> list[str]:
    mode = "--foreground"
    if resumed and argv[:2] == ["sprt", "extend"] and not (paths.SPRT / f"{parsed.name}.result").is_file():
        # 見送りの結果は退避済みで、もう一度延ばすと「結果がない」で止まる。対局だけを続ける
        mode = "--worker"
    return [sys.executable, str(jobs_dir() / "bin" / "hmwr"), *argv, mode]


def _watch(child: subprocess.Popen, number: int, note: int, area: str, name: str) -> bool:
    """終わるまで待つ。途中でIssueが閉じられたらTrueを返す。"""
    reported = time.monotonic()
    while True:
        try:
            child.wait(timeout=WATCH)
            return False
        except subprocess.TimeoutExpired:
            pass
        # 通信が切れても対局は続ける
        with contextlib.suppress(proc.Fail):
            if github.rows(f"issues/{number}", ".")[0]["state"] == "closed":
                return True
            if time.monotonic() - reported >= REPORT:
                reported = time.monotonic()
                text = progress(area, name)
                if text:
                    _api("PATCH", f"issues/comments/{note}", {"body": text})


def progress(area: str, name: str) -> str:
    """状態ファイルから、途中経過の1行を作る。"""
    kind = {"sprt": "match"}.get(area, area)
    b = next((b for b in heartbeat.read_all() if (b["kind"], b["name"]) == (kind, name)), None)
    if b is None:
        return ""
    p, d = b["progress"], b["detail"]
    text = f"実行中（{b['updated']}）: {p['done']:,}{p['unit']}"
    if "elo" in d:
        text += f"、Elo {d['elo']:+.1f} [{d['ci_low']:+.1f}, {d['ci_high']:+.1f}]、LLR {d['llr']:+.2f}"
    return text


def _terminate(child: subprocess.Popen) -> None:
    """子の一族を止める。SIGINTなら、hmwrが状態ファイルに停止を書いてから終わる。"""
    for sig in (signal.SIGINT, signal.SIGKILL):
        if child.poll() is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=GRACE)


def _finish(number: int, job: dict, name: str, code: int, log: Path) -> int:
    """結果をIssueとPRへ書き、Issueを閉じる。"""
    area = job["argv"][0]
    result = (paths.SPSA if area == "spsa" else paths.SPRT) / f"{name}.result"
    if area != "book" and result.is_file():
        state, body = DONE, f"`{name}` が終わった。\n\n```result\n{result.read_text(encoding='utf-8').strip()}\n```"
    elif area == "book" and code == proc.OK:
        state, body = DONE, f"`{name}` が終わった。"
    else:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-LOG_TAIL:]
        why = "判定の前に止まった" if code == proc.JUDGE else "失敗した"
        state = FAILED
        body = f"`{name}` は{why}（終了コード {code}）。\n\n```\n" + "\n".join(lines) + "\n```"
    _close(number, job["pr"], state, body)
    return proc.OK if state == DONE else proc.RUNTIME


def _close(number: int, pull: int | None, state: str, body: str) -> None:
    # 閉じるのを最後にする。途中で通信が切れても running のまま残り、次の回が書き直す
    _comment(number, body)
    if pull is not None:
        _comment(pull, f"{body}\n\nジョブ: #{number}")
    _api("PATCH", f"issues/{number}", {"state": "closed", "labels": [EXPERIMENT, state]})
    _say(f"#{number} {state}")


# --- 専用機の用意 ------------------------------------------------------


def pause(args: argparse.Namespace) -> int:
    if not args.dry_run:
        _pause_file().parent.mkdir(parents=True, exist_ok=True)
        _pause_file().touch()
    print("一時停止した。走っているジョブは続く")
    return proc.OK


def resume(args: argparse.Namespace) -> int:
    if not args.dry_run:
        _pause_file().unlink(missing_ok=True)
    print("一時停止を解いた")
    return proc.OK


def _plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{AGENT}.plist"


def plist() -> dict:
    log = str(paths.LOGS / "job-launchd.log")
    return {
        "Label": AGENT,
        # 走っている間はスリープさせない
        "ProgramArguments": [
            "/usr/bin/caffeinate", "-i", sys.executable, str(paths.REPO / "bin" / "hmwr"), "job", "tick",
        ],  # fmt: skip
        "WorkingDirectory": str(paths.REPO),
        "StartInterval": INTERVAL,
        "RunAtLoad": True,
        # 対局の持ち時間を乱さないよう、バックグラウンドの絞りを受けない種別にする
        "ProcessType": "Standard",
        # 止めるとき、子が状態を書いて終わるのを待つ
        "ExitTimeOut": GRACE * 2 + 10,
        "EnvironmentVariables": {
            "HOME": str(Path.home()),
            "LANG": "ja_JP.UTF-8",
            "PATH": os.environ.get("PATH", ""),
        },
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def _link(source: Path, link: Path, *, dry_run: bool) -> None:
    if dry_run:
        print(f"[dry-run] ln -s {paths.rel(source)} {link}")
        return
    if link.is_symlink():
        return
    if link.exists():
        raise proc.Fail(f"リンクを張る場所に実体がある: {link}")
    link.symlink_to(source)


def _prepare(*, dry_run: bool) -> None:
    """ジョブ用の作業ツリーを用意する。何度呼んでも、足りないものだけを足す。"""
    dry = dry_run
    if not jobs_dir().is_dir():
        proc.run(["git", "worktree", "add", "--detach", str(jobs_dir()), "HEAD"], dry_run=dry)
    # gitignoreにあって作業ツリーには無いもの。棋譜と結果は常駐の側と共有する
    if not dry:
        (paths.REPO / "data").mkdir(exist_ok=True)
    _link(paths.REPO / "data", jobs_dir() / "data", dry_run=dry)
    for source in sorted((paths.REPO / "openings").glob("*.txt")):
        if not proc.succeeds(["git", "ls-files", "--error-unmatch", str(source)]):
            _link(source, jobs_dir() / "openings" / source.name, dry_run=dry)


def install(args: argparse.Namespace) -> int:
    dry = args.dry_run
    if not dry and proc.git("branch", "--show-current") != "main":
        raise proc.Fail("mainをチェックアウトしたクローンで実行する")
    _prepare(dry_run=dry)
    if dry:
        print(f"[dry-run] {_plist_path()} を書き、launchctl bootstrap で常駐させる")
        return proc.OK
    paths.LOGS.mkdir(parents=True, exist_ok=True)
    _plist_path().parent.mkdir(parents=True, exist_ok=True)
    with open(_plist_path(), "wb") as fh:
        plistlib.dump(plist(), fh)
    domain = f"gui/{os.getuid()}"
    proc.succeeds(["launchctl", "bootout", f"{domain}/{AGENT}"])
    proc.run(["launchctl", "bootstrap", domain, str(_plist_path())])
    print(f"常駐させた: {AGENT}（{INTERVAL}秒おき）")
    return proc.OK


def uninstall(args: argparse.Namespace) -> int:
    if args.dry_run:
        print(f"[dry-run] launchctl bootout {AGENT} と {_plist_path()} の削除")
        return proc.OK
    proc.succeeds(["launchctl", "bootout", f"gui/{os.getuid()}/{AGENT}"])
    _plist_path().unlink(missing_ok=True)
    print(f"常駐を外した: {AGENT}")
    return proc.OK
