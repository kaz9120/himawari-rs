"""リリースのワークフローが、作るzipと確かめるzipを食い違わせないことを固定する。"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")


def built_names():
    build = WORKFLOW.split("\n  release:\n")[0]
    return re.findall(r"^ {12}name: (\S+)$", build, re.M)


def test_expected_zips_match_build_matrix():
    expected = re.search(r"^ +EXPECTED: (.+)$", WORKFLOW, re.M).group(1).split()
    assert built_names()
    assert sorted(expected) == sorted(built_names())


def test_readme_lists_every_zip():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    listed = re.findall(r"^\| `himawari-<版>-(\S+)\.zip`", readme, re.M)
    assert sorted(listed) == sorted(built_names())
