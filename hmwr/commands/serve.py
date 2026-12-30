"""実験の画面。いま走っているものと、過去の結果をブラウザで見せる。

**見るだけで、操作は置かない。** ジョブの追加と停止は `hmwr job` で行う。
手元からしか開けない 127.0.0.1 で待ち、外へはCloudflare Tunnelを通して出す。
誰が見てよいかはCloudflare Accessが決めるので、ここは認証を持たない。
"""

from __future__ import annotations

import argparse
import datetime
import http.server
import threading
import time
from html import escape

from .. import launchd, paths, proc, sprt_log
from . import job, status

AGENT = "com.kaz9120.himawari-serve"
PORT = 8790
REFRESH = 60
SCALE = 40.0  # Eloの棒の片側の幅


def add_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser(
        "serve",
        help="実験の画面を出す",
        description="実行中のコマンド、待ち行列、過去の対局と学習を1画面で見せる。"
        "127.0.0.1 だけで待つ。--install でlaunchdに常駐させる。",
    )
    p.add_argument("--port", type=int, default=PORT, metavar="N", help=f"待ち受けるポート（既定 {PORT}）")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--install", action="store_true", help="launchdに常駐させる")
    g.add_argument("--uninstall", action="store_true", help="常駐を外す")
    p.set_defaults(func=run)


# --- 集める ------------------------------------------------------------


class Queue:
    """待ち行列。画面を開くたびにGitHubを読まないよう、しばらく使い回す。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at = float("-inf")
        self._rows: list[dict] = []
        self._error = ""

    def read(self) -> tuple[list[dict], str]:
        with self._lock:
            if time.monotonic() - self._at >= REFRESH:
                try:
                    self._rows, self._error = job.issues(job.QUEUED), ""
                except proc.Fail as e:
                    self._error = str(e).splitlines()[0]
                self._at = time.monotonic()
            return self._rows, self._error


def matches() -> list[dict[str, str]]:
    """結果の出た対局を、終わった新しい順に全部返す。"""
    found = [{"name": p.stem, **sprt_log.read_result(p)} for p in paths.SPRT.glob("*.result")]
    return sorted(found, key=lambda m: m.get("finished_at", ""), reverse=True)


def nets() -> list[dict[str, str]]:
    """学習の記録を新しい順に全部返す。"""
    file = paths.registry()
    if not file.is_file():
        return []
    head, *lines = file.read_text(encoding="utf-8").splitlines() or [""]
    return [dict(zip(head.split("\t"), line.split("\t"))) for line in reversed(lines)]


# --- 描く --------------------------------------------------------------

CSS = """
:root { color-scheme: light dark; --bg: light-dark(#f6f7f5, #141917); --panel: light-dark(#fff, #1b211e);
  --fg: light-dark(#1d2420, #e3e8e4); --muted: light-dark(#5d6862, #9aa59f); --line: light-dark(#d9ded9, #2e3632);
  --accent: light-dark(#1f6f5c, #5cc3a6); --soft: light-dark(#e2f0eb, #1d3a31); --bad: light-dark(#a33a1f, #ef8a6f);
  --mono: ui-monospace, SFMono-Regular, Menlo, monospace; }
* { box-sizing: border-box; min-width: 0; }
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 15px/1.7 "Hiragino Sans", "Noto Sans JP", system-ui, sans-serif; }
main { max-width: 1040px; margin: 0 auto; padding: 24px 16px 64px; }
h1 { font-size: 1.5rem; margin: 0; } h2 { font-size: 1.15rem; margin: 0 0 8px; }
.sub { color: var(--muted); font-size: .9rem; margin: 0; }
section { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; padding: 16px 18px; margin-top: 18px; }
.scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: .9rem; }
th { text-align: left; color: var(--muted); font-weight: 600; white-space: nowrap; }
th, td { padding: 7px 12px 7px 0; border-top: 1px solid var(--line); vertical-align: middle; }
td.n { font-variant-numeric: tabular-nums; white-space: nowrap; }
.name { font-family: var(--mono); font-size: .86rem; overflow-wrap: anywhere; min-width: 150px; }
.tag { display: inline-block; font-size: .8rem; padding: 0 8px; border-radius: 99px; white-space: nowrap;
  border: 1px solid var(--line); color: var(--muted); }
.good { background: var(--soft); color: var(--accent); border-color: transparent; }
.bad { color: var(--bad); border-color: currentColor; }
.run { padding: 10px 0; border-top: 1px solid var(--line); }
.bar { height: 6px; border-radius: 3px; background: var(--line); margin-top: 6px; overflow: hidden; }
.bar i { display: block; height: 100%; background: var(--accent); }
svg { display: block; width: 160px; height: 16px; }
a { color: var(--accent); }
"""


def _when(text: str) -> str:
    """終わった時刻を手元の時刻で短く出す。読めなければそのまま。"""
    try:
        t = datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return text
    return t.astimezone().strftime("%Y-%m-%d %H:%M")


def _whisker(m: dict) -> str:
    """Eloの点推定と95%の幅の図。中央の線が0。"""
    try:
        elo, low, high = (float(m[k]) for k in ("elo", "ci_low", "ci_high"))
    except (KeyError, ValueError):
        return ""

    def x(v: float) -> float:
        return round(80 + max(-SCALE, min(SCALE, v)) / SCALE * 78, 1)

    color = "var(--accent)" if elo > 0 else "var(--bad)"
    return (
        '<svg viewBox="0 0 160 16" aria-hidden="true">'
        '<path d="M80 0V16" stroke="var(--line)" stroke-width="1.5"/>'
        f'<path d="M{x(low)} 8H{x(high)}" stroke="{color}" stroke-width="2"/>'
        f'<circle cx="{x(elo)}" cy="8" r="3.5" fill="{color}"/></svg>'
    )


def _facts(b: dict) -> list[str]:
    p, d = b.get("progress") or {}, b.get("detail") or {}
    done, total, unit = p.get("done") or 0, p.get("total"), p.get("unit", "")
    facts = []
    if "elo" in d:
        facts.append(f"Elo {d['elo']:+.1f} [{d['ci_low']:+.1f}, {d['ci_high']:+.1f}]")
        facts.append(f"LLR {d['llr']:+.2f}")
    if total or done:
        facts.append(f"{done:,}" + (f" / {total:,}" if total else "") + unit)
    facts += [str(d[k]) for k in ("gpu", "stage", "last") if d.get(k)]
    return facts


def _running(b: dict) -> str:
    facts = _facts(b)
    eta = status._eta(b.get("eta_seconds"))
    if eta:
        facts.append(eta)
    late = b.get("stale")
    tag = f'<span class="tag {"bad" if late else "good"}">{"更新が途絶えている" if late else "実行中"}</span>'
    done, total = (b["progress"].get(k) or 0 for k in ("done", "total"))
    bar = f'<div class="bar"><i style="width:{min(100, done / total * 100):.1f}%"></i></div>' if total else ""
    return (
        f'<div class="run">{tag} <span class="name">{escape(b["kind"])}:{escape(b["name"])}</span>'
        f'<p class="sub">{escape("、".join(facts))}</p>{bar}</div>'
    )


def _table(head: list[str], rows: list[str]) -> str:
    cells = "".join(f"<th>{h}</th>" for h in head)
    return f'<div class="scroll"><table><tr>{cells}</tr>{"".join(rows)}</table></div>'


def _match_row(m: dict) -> str:
    decision = m.get("decision", "")
    kind = {"H1": " good", "H0": " bad"}.get(decision, "")
    elo = f"{m.get('elo', '')} [{m.get('ci_low', '')}, {m.get('ci_high', '')}]" if m.get("elo") else ""
    return (
        f'<tr><td class="name">{escape(m["name"])}</td><td><span class="tag{kind}">{escape(decision)}</span></td>'
        f'<td class="n">{escape(elo)}</td><td>{_whisker(m)}</td><td class="n">{escape(m.get("games", ""))}</td>'
        f'<td class="n">{escape(_when(m.get("finished_at", "")))}</td></tr>'
    )


def _net_row(n: dict) -> str:
    return (
        f'<tr><td class="name">{escape(n.get("name", ""))}</td><td class="n">{escape(n.get("data_n", ""))}</td>'
        f'<td class="n">{escape(n.get("epochs", ""))}</td><td class="n">{escape(n.get("best_valid", ""))}</td>'
        f'<td class="n">{escape(n.get("timestamp", "")[:16].replace("T", " "))}</td></tr>'
    )


def _halted_row(b: dict) -> str:
    how = {"failed": "失敗", "stopped": "停止"}.get(b["state"], "プロセスが消えた")
    error = (b.get("detail") or {}).get("error")
    facts = _facts(b) + ([str(error)] if error else [])
    return (
        f'<tr><td class="name">{escape(b["kind"])}:{escape(b["name"])}</td><td><span class="tag">{how}</span></td>'
        f'<td>{escape("、".join(facts))}</td>'
        f'<td class="n">{escape((b.get("updated") or "")[:16].replace("T", " "))}</td></tr>'
    )


def page(d: dict, queued: list[dict], error: str) -> str:
    beats = d["heartbeats"]
    live = [b for b in beats if b.get("state") == "running" and b.get("alive") is not False]
    # 強制終了や再起動で消えた実行は、状態ファイルが running のまま残る
    halted = [b for b in beats if b not in live and b.get("state") in ("running", "failed", "stopped")]
    r, games, trained = d["resources"], matches(), nets()

    out = [f"<h1>himawari の実験</h1><p class='sub'>{time.strftime('%Y-%m-%d %H:%M')} 時点。{REFRESH}秒ごとに更新。"]
    out.append(f"ディスクの空き {r['disk_free_gb']} GB / {r['disk_total_gb']} GB</p>")
    out.append("<section><h2>実行中</h2>")
    out.append("".join(map(_running, live)) or '<p class="sub">なし</p>')
    out.append("</section><section><h2>待ち</h2>")
    if error:
        out.append(f'<p class="sub">{escape(error)}</p>')
    rows = [f'<tr><td><a href="{escape(i["html_url"])}">#{i["number"]}</a></td><td class="name">{escape(i["title"])}</td></tr>' for i in queued]
    out.append(_table(["Issue", "ジョブ"], rows) if rows else "" if error else '<p class="sub">なし</p>')
    out.append("</section>")
    out.append(f"<section><h2>対局の結果 {len(games)}件</h2><p class='sub'>図は中央が0、両端が±{SCALE:.0f} Elo。</p>")
    out.append(_table(["名前", "判定", "Elo [95%]", "", "局数", "終わった時刻"], list(map(_match_row, games))))
    out.append(f"</section><section><h2>学習の記録 {len(trained)}件</h2>")
    out.append(_table(["名前", "局面数", "周", "検証損失", "時刻"], list(map(_net_row, trained))) + "</section>")
    if halted:
        out.append(f"<section><h2>途中で止まったもの {len(halted)}件</h2>")
        out.append(_table(["名前", "止まり方", "最後の状態", "時刻"], list(map(_halted_row, halted))) + "</section>")
    return (
        '<!DOCTYPE html><html lang="ja"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta http-equiv="refresh" content="{REFRESH}"><title>himawari の実験</title>'
        f"<style>{CSS}</style></head><body><main>{''.join(out)}</main></body></html>"
    )


# --- 出す --------------------------------------------------------------


class Handler(http.server.BaseHTTPRequestHandler):
    queue = Queue()

    def do_GET(self) -> None:
        if self.path not in ("/", "/healthz"):
            self.send_error(404)
            return
        if self.path == "/healthz":
            self._send("ok", "text/plain")
            return
        self._send(page(status.collect(use_github=False), *self.queue.read()), "text/html")

    def _send(self, text: str, kind: str) -> None:
        body = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        """60秒ごとの読み直しでログを膨らませない。"""


def run(args: argparse.Namespace) -> int:
    if args.uninstall:
        launchd.uninstall(AGENT, dry_run=args.dry_run)
        return proc.OK
    if args.install:
        setting = launchd.plist(AGENT, ["serve", "--port", str(args.port)], KeepAlive=True)
        launchd.install(setting, dry_run=args.dry_run)
        return proc.OK
    if args.dry_run:
        print(f"[dry-run] http://127.0.0.1:{args.port} で待つ")
        return proc.OK
    with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print(f"http://127.0.0.1:{args.port}", flush=True)
        server.serve_forever()
    return proc.OK
