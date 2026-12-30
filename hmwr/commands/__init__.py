"""領域ごとのコマンド。

各モジュールが `add_parser(sub)` を持ち、自分のサブコマンドを登録する。
`cli.py` はそれを並べるだけで、領域ごとの事情を知らない。
"""

from . import (
    analyze,
    book,
    build,
    ci,
    clean,
    colab,
    data,
    diag,
    doc,
    job,
    kifu,
    match,
    measure,
    net,
    nps,
    pr,
    report,
    serve,
    sprt,
    spsa,
    status,
)

MODULES = (status, build, match, sprt, spsa, job, serve, measure, nps, net, data, colab, book, kifu, analyze, diag, ci, pr, doc, report, clean)

__all__ = [
    "MODULES",
    "analyze",
    "book",
    "build",
    "ci",
    "clean",
    "colab",
    "data",
    "diag",
    "doc",
    "job",
    "kifu",
    "match",
    "measure",
    "net",
    "nps",
    "pr",
    "report",
    "serve",
    "sprt",
    "spsa",
    "status",
]
