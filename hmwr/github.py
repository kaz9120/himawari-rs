"""GitHubの読み書きを、REST APIだけで行う。

`gh pr` はGraphQLを使う。Claude Codeのクラウドセッションではプロキシが
GraphQLを403で拒むので、PRの操作は `gh api` のRESTで組む。
**`gh pr` と `gh issue` をここの外で呼ばない。** 手元では通り、クラウドでだけ落ちる。
"""

from __future__ import annotations

import json
import os

from . import proc

# クラウドのoriginはプロキシのURLで、ghが {owner}/{repo} を解決できるとは限らない。
# 名前で持ち、フォークではghと同じ GH_REPO で替える
SLUG = "kaz9120/himawari-rs"
PASS = {"SUCCESS", "SKIPPED", "NEUTRAL"}


def endpoint(path: str) -> str:
    return f"repos/{os.environ.get('GH_REPO') or SLUG}/{path}"


def owner() -> str:
    return endpoint("").split("/")[1]


def rows(path: str, jq: str = ".[]") -> list:
    """一覧を最後のページまで読む。jqは1ページから要素を1つずつ取り出す式。"""
    argv = ["gh", "api", "--paginate", endpoint(path), "-q", f"{jq} | tojson"]
    code, out, err = proc.capture_code(argv)
    if code != proc.OK:
        raise proc.Fail(f"GitHubを読めない: {path}\n{err.strip()}")
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def pull(number: int | str) -> dict:
    return rows(f"pulls/{number}", ".")[0]


def check_states(sha: str) -> list[str]:
    """コミットに付いた検査の結果を大文字で並べる。終わっていないものは空文字。

    Actionsのチェックと、外から付けるコミットステータスの両方を読む。
    """
    runs = rows(f"commits/{sha}/check-runs?per_page=100", ".check_runs[]")
    statuses = rows(f"commits/{sha}/status?per_page=100", ".statuses[]")
    states = [(r["conclusion"] or "") if r["status"] == "completed" else "" for r in runs]
    states += ["" if s["state"] == "pending" else s["state"] for s in statuses]
    return [s.upper() for s in states]


def verdict(states: list[str]) -> bool | None:
    """全部通ればTrue、1つでも落ちればFalse。検査が無いか途中ならNone。"""
    if not states or "" in states:
        return None
    return all(s in PASS for s in states)
