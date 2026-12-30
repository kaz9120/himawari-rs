"""実験の画面を検証する。"""

import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from hmwr import heartbeat, launchd, paths, proc
from hmwr.commands import job, serve, status


def _page(queued=(), error=""):
    return serve.page(status.collect(use_github=False), list(queued), error)


def test_an_empty_machine_still_has_a_page():
    assert "対局の結果 0件" in _page()


def test_running_and_finished_work_is_listed():
    b = heartbeat.Heartbeat("match", "now", total=10000, unit="ペア")
    b.update(2500, detail={"elo": 3.2, "ci_low": -1.0, "ci_high": 7.4, "llr": 0.8}, force=True)
    paths.SPRT.mkdir(parents=True, exist_ok=True)
    text = "decision=H1\nelo=+5.8\nci_low=+1.2\nci_high=+10.4\ngames=20496\nfinished_at={}\n"
    (paths.SPRT / "old.result").write_text(text.format("2026-08-22T02:42:34Z"), encoding="utf-8")
    (paths.SPRT / "new.result").write_text(text.format("2026-12-01T00:00:00Z"), encoding="utf-8")
    html = _page()
    assert "match:now" in html and "Elo +3.2 [-1.0, +7.4]" in html and "width:25.0%" in html
    assert html.index(">new<") < html.index(">old<")


def test_a_dead_process_is_not_shown_as_running(monkeypatch):
    heartbeat.Heartbeat("match", "gone")
    monkeypatch.setattr(heartbeat, "_alive", lambda pid: False)
    html = _page()
    assert "プロセスが消えた" in html
    assert html.index("途中で止まったもの") < html.index("match:gone")


def test_text_from_outside_is_escaped():
    issue = {"number": 1, "title": "<script>x</script>", "html_url": 'https://example.invalid/"><b>'}
    html = _page([issue], "<i>")
    assert "<script>" not in html and "<b>" not in html and "<i>" not in html


def test_the_queue_is_read_once_and_survives_an_outage(monkeypatch):
    calls = []
    monkeypatch.setattr(job, "issues", lambda state: calls.append(state) or [{"number": 1}])
    q = serve.Queue()
    assert q.read() == q.read() == ([{"number": 1}], "")
    assert len(calls) == 1

    def down(state):
        raise proc.Fail("GitHubを読めない\n詳細")

    monkeypatch.setattr(job, "issues", down)
    q._at = float("-inf")
    assert q.read() == ([{"number": 1}], "GitHubを読めない")


def test_the_server_answers_only_known_paths(monkeypatch):
    monkeypatch.setattr(job, "issues", lambda state: [])
    with ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        assert "himawari の実験" in urllib.request.urlopen(f"{base}/").read().decode()
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"{base}/data/logs/x.log")
        server.shutdown()


def test_the_agents_log_to_their_own_files():
    assert launchd.plist(serve.AGENT, ["serve"])["StandardOutPath"].endswith("/serve-launchd.log")
    assert job.plist("match")["StandardOutPath"].endswith("/job-launchd.log")
    assert job.plist("colab")["StandardOutPath"].endswith("/colab-launchd.log")
