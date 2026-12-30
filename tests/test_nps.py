"""NPSの比較を検証する。ビルドはせず、benchは同じ形の出力を返すPythonで代える。"""

import subprocess
import sys

import pytest

from hmwr import cli, heartbeat, paths, proc
from hmwr.commands import build, nps

# 渡された順に、実物の bench と同じ書式で1行ずつ出す。cand は10%速い
BENCH = """
import sys, pathlib
for a in sys.argv[1:3]:
    name = pathlib.Path(a).name
    speed = "1,100,000" if name.startswith("cand") else "1,000,000"
    print(f"  {name:<28} run1: {speed} nps（5,000 nodes / 5ms）")
"""


@pytest.fixture
def machine(monkeypatch):
    """ビルドを外し、負荷を渡した順に見せる。測った順番を返す。"""
    orders, loads = [], []
    real = nps._round

    def round_(argv):
        orders.append([a.rsplit("/", 1)[-1][:4] for a in argv[1:3]])
        got, _ = real([sys.executable, "-c", BENCH, *argv[1:]])
        return got, loads.pop(0) if loads else 0.0

    monkeypatch.setattr(nps, "_round", round_)
    monkeypatch.setattr(build, "make_pair", lambda *a, **kw: proc.OK)
    monkeypatch.setattr(build, "cargo_build", lambda **kw: None)
    monkeypatch.setattr(nps, "WAIT", 0)
    paths.NETS.mkdir(parents=True)
    (paths.NETS / "n.hmwr").touch()
    return orders, loads


def _run(*extra):
    return cli.main(["nps", "run", "x", "--eval", "n", *extra])


def test_the_result_is_the_median_of_the_ratios(machine):
    orders, _ = machine
    assert _run("--rounds", "4") == proc.OK
    text = nps.result_file("x").read_text(encoding="utf-8")
    assert "**+10.00%**" in text and "4周" in text
    # 慣らしの1周のあと、先に測る側が入れ替わる
    assert orders == [["base", "cand"], ["base", "cand"], ["cand", "base"], ["base", "cand"], ["cand", "base"]]


def test_a_round_beside_other_work_is_measured_again(machine):
    orders, loads = machine
    loads += [0.0, 5.0, 0.1]
    assert _run("--rounds", "2") == proc.OK
    assert len(orders) == 4  # 慣らし、捨てた1周、使った2周
    assert "使った1周は捨てた" in nps.result_file("x").read_text(encoding="utf-8")


def test_a_busy_machine_fails_without_a_result(machine):
    _, loads = machine
    loads += [5.0] * nps.MAX_DISTURBED
    paths.NPS.mkdir(parents=True)
    nps.result_file("x").write_text("前の結果", encoding="utf-8")
    assert _run() == proc.RUNTIME
    assert not nps.result_file("x").exists()


def test_it_does_not_start_beside_a_match(machine):
    orders, _ = machine
    heartbeat.Heartbeat("match", "manual")
    assert _run() == proc.RUNTIME
    assert orders == []


def test_an_identical_pair_is_reported_as_noise(machine, monkeypatch):
    monkeypatch.setattr(build, "make_pair", lambda *a, **kw: proc.JUDGE)
    assert _run("--rounds", "2") == proc.OK
    assert "同一のバイナリ" in nps.result_file("x").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "text, seconds",
    [("0:01.25", 1.25), ("123:45.50", 7425.5), ("01:02:03", 3723), ("2-00:00:01", 172801)],
)
def test_cpu_time_of_both_systems(text, seconds):
    assert nps._seconds(text) == seconds


def test_work_outside_the_measurement_is_seen_and_our_own_is_not():
    """別の親を持つプロセスだけを数える。中間の親を先に終わらせ、子を手元の系統から外す。"""
    burn = "import time\nt = time.process_time()\nwhile time.process_time() - t < 3: pass\nprint('ok', flush=True)\ntime.sleep(60)"
    own = subprocess.Popen([sys.executable, "-c", burn], stdout=subprocess.PIPE, text=True)
    launch = (
        "import subprocess, sys; c = subprocess.Popen([sys.executable, '-c', sys.argv[1]], stdout=subprocess.DEVNULL,"
        "stderr=subprocess.DEVNULL, start_new_session=True); print(c.pid)"
    )
    before = nps._others()
    other = int(subprocess.run([sys.executable, "-c", launch, burn], capture_output=True, text=True).stdout)
    try:
        assert own.stdout.readline() == "ok\n"
        while nps._others().get(other, 0.0) < 2:  # psの刻みは、Linuxでは1秒である
            assert heartbeat._alive(other)
        after = nps._others()
        assert own.pid not in after
        assert nps._spent(before, after) >= 2
    finally:
        own.kill()
        own.wait()
        subprocess.run(["kill", "-9", str(other)], check=False)
