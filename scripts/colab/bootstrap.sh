#!/usr/bin/env bash
# Google ColabのVMを、hmwr が動く状態にする。`hmwr colab run` がVMの中で流す。
#
# ColabにはVMのイメージを保存する機能がない。毎回まっさらなVMから、
# このスクリプトと requirements.txt で同じ環境を作る。
# 引数: <gitのbundle> <コミット> [足すライブラリの一覧]
set -euo pipefail
BUNDLE="$1"
COMMIT="$2"
PACKAGES="${3:-}"
REPO=/content/himawari-rs
VENV=/content/venv

# 残したVMで流し直すときは、data/ と途中経過を消さずにコードだけ替える
if [[ -d "$REPO/.git" ]]; then
	git -C "$REPO" fetch --quiet "$BUNDLE" HEAD
else
	git clone --quiet --no-checkout "$BUNDLE" "$REPO"
fi
git -C "$REPO" -c advice.detachedHead=false checkout --quiet "$COMMIT"

command -v uv >/dev/null || pip install -q uv
[[ -d "$VENV" ]] || uv venv --quiet --python 3.12 "$VENV"
uv pip install --quiet --python "$VENV/bin/python" -r "$REPO/scripts/colab/requirements.txt" \
	${PACKAGES:+-r "$REPO/scripts/colab/$PACKAGES"}

if [[ ! -x "$HOME/.cargo/bin/rustup" ]]; then
	curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs |
		sh -s -- -y --no-modify-path --profile minimal --default-toolchain none >/dev/null 2>&1
fi
(cd "$REPO" && "$HOME/.cargo/bin/rustup" toolchain install >/dev/null 2>&1)

"$VENV/bin/python" - <<'PY'
import torch
print("torch", torch.__version__, "CUDA", torch.cuda.is_available(),
      torch.cuda.get_device_name(0) if torch.cuda.is_available() else "")
PY
echo "準備完了 $(git -C "$REPO" rev-parse --short HEAD)"
