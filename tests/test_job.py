"""実験専用機の待ち行列を検証する。GitHubとlaunchdには触らない。"""

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from hmwr import cli, github, heartbeat, paths, proc
from hmwr.commands import job, nps

SHA = "a" * 40
RESULT = "name=x\ndecision=H1\nelo=+5.8\ngames=20496\n"


def _issue(argv, *, number=7, login=None, title="job: sprt run x", state="open", label="queued", **extra):
    body = f"依頼\n\n```json\n{json.dumps({'schema': 1, 'argv': argv, 'sha': SHA, 'pr': 9, **extra})}\n```\n"
    return {
        "number": number, "title": title, "body": body, "state": state,
        "labels": [{"name": "experiment"}, {"name": label}], "user": {"login": login or github.owner()},
    }  # fmt: skip


@pytest.fixture
def api(monkeypatch):
    """書き込みを控え、読み出しは答えの表から返す。"""
    calls, answers = [], {}

    def write(method, path, payload):
        calls.append((method, path, payload))
        return {"id": 1, "html_url": "https://example.invalid/7"}

    def rows(path, jq=".[]"):
        return next((v for k, v in answers.items() if path.startswith(k)), [])

    monkeypatch.setattr(job, "_api", write)
    monkeypatch.setattr(github, "rows", rows)
    return calls, answers


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """専用機のgitとビルドを外し、子はその場のPythonにする。"""
    monkeypatch.setattr(job, "jobs_dir", lambda lane: tmp_path)
    monkeypatch.setattr(job, "_update", lambda: False)
    monkeypatch.setattr(job, "_checkout", lambda sha, lane: None)
    monkeypatch.setattr(job, "_build", lambda: None)
    monkeypatch.setattr(job, "WATCH", 0.05)
    handlers = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    yield lambda code: monkeypatch.setattr(job, "_command", lambda *a, **kw: [sys.executable, "-c", code])
    for s, handler in handlers.items():
        signal.signal(s, handler)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["clean", "--apply"],
        ["sprt", "show", "x"],
        ["sprt", "run", "x", "--foreground"],
        ["sprt", "run", "x", "--for"],  # argparseが受ける省略形
        ["sprt", "run", "x", "--no-such-flag"],
        ["sprt", "extend", "x"],  # 上限の無い延長
        ["colab", "down", "x"],
        ["colab", "run", "--keep", "net", "train", "x", "--data", "d"],  # VMが残る
        ["colab", "run", "sprt", "run", "x"],
    ],
)
def test_commands_that_cannot_be_queued(argv):
    with pytest.raises(proc.Fail) as e:
        job.check(argv)
    assert e.value.code == proc.USAGE


def test_bad_names_are_refused():
    with pytest.raises(paths.BadName):
        job.check(["sprt", "run", "../x"])


def test_submit_pins_the_commit_and_the_baseline(api, monkeypatch):
    calls, answers = api
    answers["commits/main"] = [{"sha": "b" * 40}]
    answers["pulls"] = [{"number": 9}]
    git = {"branch": "fix/x", "rev-parse": SHA, "ls-remote": f"{SHA}\trefs/heads/fix/x"}
    monkeypatch.setattr(proc, "git", lambda *a: git[a[0]])
    assert cli.main(["job", "submit", "sprt", "run", "x", "--noninferiority"]) == proc.OK
    (_, path, payload), = calls
    assert path == "issues" and payload["labels"] == ["experiment", "queued"]
    made = job.parse({"body": payload["body"]})
    assert made == {"argv": ["sprt", "run", "x", "--noninferiority", "--baseline", "b" * 40], "sha": SHA, "pr": 9}


def test_submit_refuses_an_unpushed_commit(api, monkeypatch):
    monkeypatch.setattr(proc, "git", lambda *a: {"branch": "fix/x", "rev-parse": SHA, "ls-remote": ""}[a[0]])
    assert cli.main(["job", "submit", "sprt", "run", "x"]) == proc.RUNTIME
    assert api[0] == []


def test_the_same_job_is_not_queued_twice(api, monkeypatch):
    calls, answers = api
    answers["commits/main"] = [{"sha": "b" * 40}]
    answers["issues?"] = [{**_issue(["sprt", "run", "x"]), "html_url": "u"}]
    git = {"branch": "fix/x", "rev-parse": SHA, "ls-remote": f"{SHA}\tr"}
    monkeypatch.setattr(proc, "git", lambda *a: git[a[0]])
    assert cli.main(["job", "submit", "sprt", "run", "x"]) == proc.RUNTIME
    assert calls == []


def test_only_issues_by_the_owner_are_taken(api):
    _, answers = api
    pull = {**_issue(["sprt", "run", "x"]), "pull_request": {}}
    answers["issues?"] = [_issue(["sprt", "run", "x"], login="someone"), pull]
    assert job.issues(job.QUEUED) == []


@pytest.mark.parametrize("body", [None, "", "```json\n{}\n```", "```json\n[1]\n```"])
def test_unreadable_requests_fail_instead_of_running(body):
    with pytest.raises(proc.Fail):
        job.parse({"body": body})


def test_a_sha_must_be_a_full_hash():
    issue = _issue(["sprt", "run", "x"])
    issue["body"] = issue["body"].replace(SHA, "main; rm")
    with pytest.raises(proc.Fail):
        job.parse(issue)


def test_a_finished_job_reports_the_result_and_closes(api, machine):
    calls, _ = api
    file = paths.SPRT / "x.result"
    machine(f"import pathlib; p = pathlib.Path({str(file)!r}); p.parent.mkdir(parents=True); p.write_text({RESULT!r})")
    with open(paths.WORK / "lock", "w") as fh:
        assert job._run(_issue(["sprt", "run", "x"]), resumed=False, lock_fd=fh.fileno()) == proc.OK
    comments = [c for c in calls if c[1].endswith("/comments")]
    assert [c[1] for c in comments] == ["issues/7/comments", "issues/7/comments", "issues/9/comments"]
    assert "```result\nname=x\ndecision=H1" in comments[-1][2]["body"]
    assert calls[-1] == ("PATCH", "issues/7", {"state": "closed", "labels": ["experiment", "done"]})


def test_a_failed_job_shows_the_tail_without_local_paths(api, machine):
    calls, _ = api
    machine("import pathlib, sys; print(pathlib.Path.home() / 'secret-place'); sys.exit(3)")
    with open(paths.WORK / "lock", "w") as fh:
        assert job._run(_issue(["sprt", "run", "x"]), resumed=False, lock_fd=fh.fileno()) == proc.RUNTIME
    assert calls[-1][2]["labels"] == ["experiment", "failed"]
    body = next(c[2]["body"] for c in reversed(calls) if c[1] == "issues/7/comments")
    assert "~/secret-place" in body and "終了コード 3" in body


def test_closing_the_issue_stops_the_children(api, machine, tmp_path):
    calls, answers = api
    started = time.monotonic()
    answers["issues/7"] = [{"state": "closed"}]
    pid = tmp_path / "pid"
    machine(
        "import subprocess, sys, time, pathlib;"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
        f"pathlib.Path({str(pid)!r}).write_text(str(c.pid)); time.sleep(60)"
    )
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # シェルの & で起動したときの状態
    # 孫ができる前に閉じたと見えると、止まることを確かめられない
    real = github.rows
    github.rows = lambda path, jq=".[]": real(path, jq) if pid.is_file() and pid.read_text() else [{"state": "open"}]
    try:
        with open(paths.WORK / "lock", "w") as fh:
            assert job._run(_issue(["sprt", "run", "x"]), resumed=False, lock_fd=fh.fileno()) == proc.OK
    finally:
        github.rows = real
    deadline = time.monotonic() + 30
    while heartbeat._alive(int(pid.read_text())) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not heartbeat._alive(int(pid.read_text()))
    assert ("PUT", "issues/7/labels", {"labels": ["experiment"]}) in calls
    assert time.monotonic() - started < job.GRACE  # 強制終了を待たずに止まった


def test_a_surviving_child_keeps_the_lock(tmp_path):
    """親だけが消えても、次の回が2本目を走らせない。"""
    lock = paths.WORK / "data" / "job.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    code = (
        "import fcntl, subprocess, sys; fh = open(sys.argv[1], 'w'); fcntl.flock(fh, fcntl.LOCK_EX);"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], pass_fds=(fh.fileno(),),"
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(c.pid)"
    )
    child = int(subprocess.run([sys.executable, "-c", code, str(lock)], capture_output=True, text=True).stdout)
    try:
        with pytest.MonkeyPatch.context() as m:
            m.setattr(github, "rows", lambda *a, **kw: pytest.fail("待ち行列を見に行った"))
            assert cli.main(["job", "tick"]) == proc.OK
    finally:
        os.kill(child, signal.SIGKILL)


def test_a_job_that_just_finished_is_not_taken_again(api):
    """一覧の反映は遅れる。終わったIssueがまだ running で並ぶ。"""
    _, answers = api
    answers["issues?"] = [_issue(["sprt", "run", "x"], label="running")]
    answers["issues/7"] = [_issue(["sprt", "run", "x"], label="done", state="closed")]
    assert job._next("match") is None


def test_tick_waits_for_a_manual_run(api, monkeypatch, capsys):
    _, answers = api
    answers["issues?"] = answers["issues/7"] = [_issue(["sprt", "run", "x"])]
    monkeypatch.setattr(job, "_run", lambda *a, **kw: pytest.fail("重ねて走らせた"))
    heartbeat.Heartbeat("match", "manual")
    assert cli.main(["job", "tick"]) == proc.OK
    assert "match:manual" in capsys.readouterr().out


def test_tick_does_not_wait_for_colab(api, monkeypatch):
    _, answers = api
    answers["issues?"] = answers["issues/7"] = [_issue(["sprt", "run", "x"])]
    monkeypatch.setattr(job, "_update", lambda: False)
    monkeypatch.setattr(job, "_run", lambda *a, **kw: 42)
    heartbeat.Heartbeat("colab", "train")
    assert cli.main(["job", "tick"]) == 42


NPS = ["nps", "run", "x"]


def test_submit_pins_the_baseline_of_a_speed_test(api, monkeypatch):
    calls, answers = api
    answers["commits/main"] = [{"sha": "b" * 40}]
    git = {"branch": "fix/x", "rev-parse": SHA, "ls-remote": f"{SHA}\tr"}
    monkeypatch.setattr(proc, "git", lambda *a: git[a[0]])
    assert cli.main(["job", "submit", *NPS]) == proc.OK
    assert job.parse({"body": calls[0][2]["body"]})["argv"] == [*NPS, "--baseline", "b" * 40]


def test_training_does_not_start_during_a_speed_test(api, monkeypatch):
    """教師データの送信がCPUを使う。"""
    _, answers = api
    answers["issues?"] = answers["issues/7"] = [_issue(TRAIN)]
    monkeypatch.setattr(job, "_run", lambda *a, **kw: pytest.fail("重ねて走らせた"))
    heartbeat.Heartbeat("nps", "x")
    assert cli.main(["job", "tick", "--lane", "colab"]) == proc.OK


def test_a_finished_speed_test_reports_the_table(api, machine):
    calls, answers = api
    file = nps.result_file("x")
    machine(f"import pathlib; p = pathlib.Path({str(file)!r}); p.parent.mkdir(parents=True); p.write_text('**+1.00%**')")
    assert job._run(_issue(NPS), resumed=False, lock_fd=0) == proc.OK
    comments = [c for c in calls if c[1].endswith("/comments")]
    assert comments[-1][1] == "issues/9/comments" and "**+1.00%**" in comments[-1][2]["body"]
    assert calls[-1][2]["labels"] == ["experiment", "done"]
    # 同じ名前のSPRTの結果として読まれない
    answers["issues?"] = [_issue(NPS, title="job: nps run x", state="closed")]
    answers["issues/7/comments"] = [{"body": comments[1][2]["body"], "user": {"login": github.owner()}}]
    assert job.result_of("x") is None


def test_a_failed_speed_test_does_not_report_an_old_result(api, machine):
    calls, _ = api
    nps.result_file("x").parent.mkdir(parents=True)
    nps.result_file("x").write_text("前の結果", encoding="utf-8")
    machine("import sys; sys.exit(3)")
    assert job._run(_issue(NPS), resumed=False, lock_fd=0) == proc.RUNTIME
    assert "前の結果" not in "".join(str(c) for c in calls)


def test_a_finished_mining_reports_how_long_it_took(api, machine):
    calls, _ = api
    dug = f"{paths.REPO}/data/book/x.db に 12局面を書き出しました（90秒）"
    machine("print('古い行'); " + f"[print('[{{}}局面 7s]'.format(i)) for i in range(5)]; print({dug!r})")
    assert job._run(_issue(["book", "mine", "x"]), resumed=False, lock_fd=0) == proc.OK
    body = [c for c in calls if c[1].endswith("/comments")][-1][2]["body"]
    assert "[4局面 7s]\ndata/book/x.db に 12局面を書き出しました（90秒）" in body
    assert "古い行" not in body
    assert "12局面" in job._digging(paths.log("job", "7"))


def test_a_book_is_released_by_name_only():
    argv = ["book", "release", "own-prop", "8", "--apply"]
    parsed = job.check(argv)
    assert parsed.name == "own-prop"
    assert job._command(argv, parsed, resumed=True)[2:] == argv
    with pytest.raises((proc.Fail, paths.BadName)):
        job.check(["book", "release", "data/nets/x.hmwr", "8", "--apply"])


def test_a_speed_test_takes_no_launch_mode():
    assert job._command(NPS, job.check(NPS), resumed=True)[2:] == NPS


def test_an_interrupted_extension_is_not_extended_again():
    argv = ["sprt", "extend", "x", "--max-pairs", "20000"]
    parsed = job.check(argv)
    assert job._command(argv, parsed, resumed=True)[-1] == "--worker"
    paths.SPRT.mkdir(parents=True, exist_ok=True)
    (paths.SPRT / "x.result").write_text(RESULT, encoding="utf-8")
    assert job._command(argv, parsed, resumed=True)[-1] == "--foreground"


def test_the_result_can_be_read_back_from_the_issue(api):
    _, answers = api
    answers["issues?"] = [_issue(["sprt", "run", "x"], state="closed")]
    answers["issues/7/comments"] = [
        {"body": f"`x` が終わった。\n\n```result\n{RESULT.strip()}\n```", "user": {"login": github.owner()}},
        {"body": "```result\ndecision=H1\nelo=+99\n```", "user": {"login": "someone"}},
    ]
    assert job.result_of("x")["elo"] == "+5.8"
    assert job.result_of("y") is None


# --- Colabの学習の列 ---------------------------------------------------

TRAIN = ["colab", "run", "--gpu", "L4", "net", "train", "t1", "--data", "d"]


def test_each_lane_takes_only_its_own_jobs(api):
    _, answers = api
    match, train = _issue(["sprt", "run", "x"]), _issue(TRAIN, number=8)
    answers["issues?"] = [train, match]
    answers["issues/7"], answers["issues/8"] = [match], [train]
    assert job._next("match")["number"] == 7
    assert job._next("colab")["number"] == 8


def test_training_runs_beside_a_match(api, monkeypatch):
    _, answers = api
    answers["issues?"] = answers["issues/7"] = [_issue(TRAIN)]
    monkeypatch.setattr(job, "_update", lambda: False)
    monkeypatch.setattr(job, "_run", lambda *a, **kw: 42)
    heartbeat.Heartbeat("match", "manual")
    assert cli.main(["job", "tick", "--lane", "colab"]) == 42


def test_the_mode_goes_before_the_command_for_the_vm():
    parsed = job.check(TRAIN)
    assert parsed.name == "t1"
    argv = job._command(TRAIN, parsed, resumed=False)
    assert argv[2:6] == ["colab", "run", "--foreground", "--gpu"]


def test_a_finished_training_does_not_show_the_balance(api, machine):
    calls, _ = api
    machine("print('Current balance: 12.3 compute units / Usage rate: 2/hr'); print('valid 0.1')")
    assert job._run(_issue(TRAIN), resumed=False, lock_fd=0) == proc.OK
    text = "".join(str(p) for _, _, p in calls)
    assert "valid 0.1" in text and "12.3" not in text
    assert calls[-1][2] == {"state": "closed", "labels": ["experiment", "done"]}


def test_closing_a_training_releases_the_vm(api, machine, monkeypatch):
    calls, answers = api
    released = []
    monkeypatch.setattr(job.colab.Vm, "stop", lambda self: released.append(self.session))
    answers["issues/7"] = [_issue(TRAIN, state="closed")]
    machine("import time; time.sleep(60)")
    assert job._run(_issue(TRAIN), resumed=False, lock_fd=0) == proc.OK
    assert released == ["hmwr-t1"]
