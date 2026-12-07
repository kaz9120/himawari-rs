#!/usr/bin/env bash
# 開発環境の構築（macOS / Linux / WSL2）。
#
# 新しいマシンでこれを1本流せば、ビルド・SPRT・学習が動く状態になる。
# 現行の評価関数と開始局面集も取る。教師データは取らない
# （docs/DATASETS.md 参照）。
set -euo pipefail

# **このスクリプトは自己完結させる。** パスを通す前に走る唯一のものなので、
# hmwr コマンドにも共通のシェル関数にも依存できない。
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUSTFLAGS_NATIVE="-C target-cpu=native"
SKIP_PYTHON="${SKIP_PYTHON:-0}"

log_step() { printf '\n=== %s ===\n' "$1"; }
log_info() { printf '%s\n' "$1"; }
die() {
	printf 'エラー: %s\n' "$1" >&2
	exit 3
}

usage() {
	cat <<'USAGE'
使い方:
  scripts/setup.sh

開発環境を構築する（macOS / Linux / WSL2）。パッケージ・gh CLI・Rust・
Python仮想環境を入れ、評価関数と開始局面集を取り、ビルドとテストまで通す。
途中で止まったら、同じコマンドでもう一度流せばよい。

環境変数:
  SKIP_PYTHON=1  Python / PyTorch のセットアップを飛ばす
USAGE
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
	usage
	exit 0
fi

OS="$(uname -s)"
case "$OS" in
Linux)
	log_step "APTパッケージ"
	sudo apt-get update -qq
	sudo apt-get install -y --no-install-recommends \
		build-essential curl git pkg-config libssl-dev ca-certificates

	log_step "gh CLI"
	if ! command -v gh >/dev/null 2>&1; then
		curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg |
			sudo dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg
		sudo chmod go+r /usr/share/keyrings/githubcli-archive-keyring.gpg
		echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" |
			sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
		sudo apt-get update -qq
		sudo apt-get install -y gh
	else
		log_info "導入済み: $(gh --version | head -1)"
	fi
	;;
Darwin)
	log_step "Homebrewのパッケージ"
	xcode-select -p >/dev/null 2>&1 || die "Command Line Toolsがない。xcode-select --install を先に実行する"
	command -v brew >/dev/null 2>&1 || die "Homebrewがない。https://brew.sh の手順で先に入れる"
	# コマンド名:パッケージ名。7zzはfloodgateの棋譜の展開に使う
	for pair in gh:gh uv:uv 7zz:sevenzip; do
		if command -v "${pair%%:*}" >/dev/null 2>&1; then
			log_info "導入済み: ${pair%%:*}"
		else
			brew install "${pair##*:}"
		fi
	done
	;;
*)
	die "対応していないOS: $OS（LinuxかmacOSで使う）"
	;;
esac

log_step "Rust"
if ! command -v rustup >/dev/null 2>&1; then
	curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs | sh -s -- -y --no-modify-path
	# shellcheck disable=SC1091
	source "$HOME/.cargo/env"
else
	log_info "導入済み: $(rustup --version)"
fi
# rust-toolchain.toml のチャネルとコンポーネントが自動で入る
(cd "$REPO_ROOT" && rustup show active-toolchain)

if [[ "$SKIP_PYTHON" != "1" ]]; then
	log_step "Python と PyTorch"
	if [[ ! -d "${REPO_ROOT}/.venv" ]]; then
		if [[ "$OS" == "Darwin" ]]; then
			# 版はCI（.github/workflows/ci.yml のruff）と揃える。
			# hmwrがpipでpy拡張を入れるので --seed が要る
			uv venv --python 3.10 --seed "${REPO_ROOT}/.venv"
		else
			sudo apt-get install -y --no-install-recommends python3 python3-pip python3-venv
			python3 -m venv "${REPO_ROOT}/.venv"
		fi
	fi
	# shellcheck disable=SC1091
	source "${REPO_ROOT}/.venv/bin/activate"
	pip install --quiet --upgrade pip
	pip install --quiet -r "${REPO_ROOT}/training/requirements.txt"
	log_info "torch $(python3 -c 'import torch; print(torch.__version__)')"
	python3 -c 'import torch; print("CUDA:", torch.cuda.is_available(), "MPS:", torch.backends.mps.is_available())'
	deactivate
fi

log_step "評価関数と開始局面集"
sha256_of() {
	if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1
}
# fetch <URL> <置き場> [sha256]。既にあるファイルは上書きしない
fetch() {
	local url="$1" out="${REPO_ROOT}/$2" want="${3:-}"
	if [[ ! -f "$out" ]]; then
		mkdir -p "$(dirname "$out")"
		curl -fsSL --retry 3 -o "${out}.part" "$url"
		mv "${out}.part" "$out"
	fi
	if [[ -n "$want" && "$(sha256_of "$out")" != "$want" ]]; then
		die "ハッシュが合わない: $2"
	fi
	log_info "$2"
}
# やねうら王の互角局面集2025（MIT License）
# https://github.com/yaneurao/YaneuraOu/releases/tag/BalancedPositions2025
BALANCED="https://github.com/user-attachments/files"
fetch "${BALANCED}/21482992/start_sfens_ply24.txt" openings/start_sfens_ply24.txt \
	f93098ab6c0cf5eab5f55aaffd48da4421934e08d4c2fcfba68f7b60853ac0a2
fetch "${BALANCED}/21482993/start_sfens_ply32.txt" openings/start_sfens_ply32.txt \
	b54a3f87b14b1b2c5815767d23a47ea7e78a20286f2d78e36bdc44a431db7252
# 現行の評価関数。名前とタグは hmwr/config.py が一次情報
conf() { sed -n "s/^$1 = \"\(.*\)\"\$/\1/p" "${REPO_ROOT}/hmwr/config.py"; }
fetch "https://github.com/kaz9120/himawari-rs/releases/download/$(conf EVAL_TAG)/$(conf NET_ASSET)" "$(conf EVAL_FILE)"

log_step "ビルド"
(cd "$REPO_ROOT" && RUSTFLAGS="$RUSTFLAGS_NATIVE" cargo build --release)

log_step "テスト"
(cd "$REPO_ROOT" && cargo test --release --quiet 2>&1 | tail -5)

log_step "完了"
cat <<NEXT
次の手順:

1. パスを通す（シェルの設定ファイルへ書く）。hmwr は python3 をPATHから
   引くので、仮想環境を先に置く
     export PATH="${REPO_ROOT}/.venv/bin:${REPO_ROOT}/bin:\$HOME/.cargo/bin:\$PATH"
   通したら hmwr status --config で設定を確認する
2. gh auth login          （PRの操作に要る）
3. 学習を回すなら、教師データを用意する（docs/DATASETS.md）

詳細は README.md を参照。
NEXT
