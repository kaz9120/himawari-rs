"""launchdの常駐の出し入れ。待ち行列と画面が使う。"""

from __future__ import annotations

import os
import plistlib
import sys
from pathlib import Path

from . import paths, proc


def plist_path(label: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def plist(label: str, args: list[str], **extra) -> dict:
    """`hmwr <args>` を常駐させる設定。ログは data/logs/<ラベルの末尾>-launchd.log。"""
    log = str(paths.LOGS / f"{label.rsplit('-', 1)[-1]}-launchd.log")
    return {
        "Label": label,
        # 走っている間はスリープさせない
        "ProgramArguments": ["/usr/bin/caffeinate", "-i", sys.executable, str(paths.REPO / "bin" / "hmwr"), *args],
        "WorkingDirectory": str(paths.REPO),
        "RunAtLoad": True,
        "EnvironmentVariables": {
            "HOME": str(Path.home()),
            "LANG": "ja_JP.UTF-8",
            "PATH": os.environ.get("PATH", ""),
        },
        "StandardOutPath": log,
        "StandardErrorPath": log,
        **extra,
    }


def install(setting: dict, *, dry_run: bool) -> None:
    """常駐を入れる。入っていれば入れ直す。"""
    label = setting["Label"]
    target = plist_path(label)
    if dry_run:
        print(f"[dry-run] {target} を書き、launchctl bootstrap で常駐させる")
        return
    paths.LOGS.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as fh:
        plistlib.dump(setting, fh)
    domain = f"gui/{os.getuid()}"
    proc.succeeds(["launchctl", "bootout", f"{domain}/{label}"])
    proc.run(["launchctl", "bootstrap", domain, str(target)])
    print(f"常駐させた: {label}")


def uninstall(label: str, *, dry_run: bool) -> None:
    if dry_run:
        print(f"[dry-run] launchctl bootout {label} と {plist_path(label)} の削除")
        return
    proc.succeeds(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"])
    plist_path(label).unlink(missing_ok=True)
    print(f"常駐を外した: {label}")
