# 教師データカタログ

学習に使う教師データの所在・形式・前処理手順を持つ。データ本体はリポジトリに
含めない（`data/` はgitignore）。

いまの教師は `pool1`（21.5億局面）である。tanuki- 2024の先頭20億局面と入玉の局面の
評価値をdlshogi 2021版の推論1回で付け直し、重複を除いて混ぜた。

**`pool1` は作り直せないものとして扱う**。材料は混ぜるときに消費し、付け直した
局面の台帳（`data/ledger/`）も残っていない。付け直しは速くても約2,600局面/秒なので、
20億局面に約9日かかる。

## リポジトリにもReleasesにもないもの（2026-12-30）

実験専用機と前の開発機（M4 Pro）の、同じパスに1つずつある。照合用のハッシュは `docs/data.sha256` が持つ。

| ファイル | 中身 | 容量 |
|---|---|---|
| `data/train/pool1.psv` | 現行ネットの学習データ。21.5億局面（下の「現行ネットの学習条件」） | 86GB |
| `data/train/rank_tanuki_210M.rankpsv` | ランキング損失に使う兄弟群 | 24GB |
| `data/train/valid_tanuki_dl430_q1.psv` | 検証集合20万局面。dlshogiで付け直したもの。学習の既定 | 8MB |
| `data/train/valid_tanuki.psv` / `_q1.psv` | 付け直す前の検証集合（非静止・静止化） | 8MB×2 |
| `training/checkpoints/pool1_2ep_minatt256c/` | 現行ネットの量子化前のチェックポイント。継続学習の起点 | 1.2GB |
| `data/nets/pool1_2ep_minatt256c.hmwr`（`.best`） | 現行ネットの、FTを並べ替える前のもの | 70MB×2 |
| `data/profile/perm_pool1_2ep_minatt256c.txt` | FTの並べ替えの順 | 小 |
| `data/models/dlshogi/` | 付け直しに使うdlshogi 2021版のONNX | 105MB |
| `data/models/aobazero/` | 付け直しに使うAobaZero 2025年選手権版のONNX。[配布ページ](https://github.com/yssaya/dlshogi_aoba/releases/tag/v1)から取り直せる。重みはパブリックドメイン | 323MB |
| `data/book/strong.seeds` | 定跡を掘るときの種 | 12MB |
| `training/runs/` | 学習の記録。`hmwr net show` が読む | 4MB |
| `data/spsa/` | SPSAの対象一覧と結果 | 53MB |

評価関数と定跡はReleasesに、開始局面集は `openings/` と `scripts/setup.sh` にある。
`data/raw/floodgate_archive/` は `hmwr data floodgate` が取得し直す。

### 別の機械へ写す

新しい機械で `scripts/setup.sh` を済ませ、SSHで入れるようにしておく
（macOSは「システム設定 > 一般 > 共有 > リモートログイン」）。

1. 写す元のリポジトリのルートで送る。学習しないなら `data/train` を省ける

   ```sh
   rsync -aP --relative \
     data/train data/models data/spsa data/book/strong.seeds \
     data/nets/pool1_2ep_minatt256c.hmwr data/nets/pool1_2ep_minatt256c.hmwr.best \
     data/profile/perm_pool1_2ep_minatt256c.txt \
     training/checkpoints/pool1_2ep_minatt256c training/runs \
     <新しい機械>:<リポジトリのパス>/
   ```

2. 新しい機械のリポジトリのルートで照合する

   ```sh
   shasum -a 256 -c docs/data.sha256
   ```

照合が全部通るまで、写す元の `data/` を消さない。

## 利用中: nodchip/tanuki-.nnue-pytorch-2024-07-30.1

| 項目 | 値 |
|---|---|
| URL | https://huggingface.co/datasets/nodchip/tanuki-.nnue-pytorch-2024-07-30.1 |
| 形式 | PackedSfenValue（40B/局面） |
| 生成 | tanukiエンジン、depth 9 |
| 規模 | 998ファイル・生293GiB・78.54億局面 |
| ライセンス | MIT |

未シャッフルで、qsearch PV葉への局面置換もない。前処理でどちらも手当てする。

### 取得と前処理

`hmwr data fetch --dataset tanuki2024` で取得し、消費型の全体シャッフル→
先頭から兄弟群を導出→分割出力を1本ずつ静止化、の順で加工する。空き
356GBに収まる。生データはシャッフルで消費し、
手元に残っていない。

静止化は1手（`--max-plies 1`）。
`hmwr data quiet` の既定は1手である。既定が16手だった時期に、212GBを誤った条件で
静止化した事故がある。

検証集合は特定の1ファイルを学習から除いて切り出す。学習データと同じ
静止化を当てないと、best checkpointの選択が歪む。

### 現行ネットの学習条件

学習の条件は `hmwr net show` で引く。ネットのファイルが持つ学習来歴、
起動したコマンド、学習の記録の行、現行の評価関数にしたコミットをまとめて出す。
条件をこの文書へ書き写さない。

現行のネットが使ったデータは次のとおりである。

- データ: `pool1.psv`（2,152,947,210局面）。付け直した20億から重複を除いた
  `dl20u`に、dlshogiで付け直した入玉の局面を
  全体シャッフルで混ぜた
- 兄弟群: `rank_tanuki_210M.rankpsv`（ランキング損失）
- 検証集合: `valid_tanuki_dl430_q1.psv`


**valid lossは検証集合を揃えないと比較できない**。静止化した教師で学習した
ネットは、非静止の検証集合では0.0285悪い値を出しながら対局では+20.3 Eloで
勝った。採否は対局で決める。

### 規模の制約

前の開発機（M4 Pro、RAM 48GB）で測った値である。RAM 48GBに対し78.6億のpsvは293GBあり、ページキャッシュに載らない。学習器は
現行の構成（`256x16x32e64-f2_minatt`、ランキング損失あり）で約97kサンプル/秒で、
`pool1` の2エポックに約12時間かかる。

## 前の教師: nodchip/shogi_hao_depth9

| 項目 | 値 |
|---|---|
| URL | https://huggingface.co/datasets/nodchip/shogi_hao_depth9 |
| 形式 | PackedSfenValue（40B/局面） |
| 生成 | Haoエンジン、depth 9 |
| 規模 | 381ファイル・112GB・約30.0億局面 |
| ライセンス | MIT |

3グループすべてを取得して使い切った。
加工済みのデータも含めて手元に残っていない。取得と前処理は `hmwr data fetch --dataset hao` の1本で通る。
19.9億から29.9億への増量で+24.8、静止化で+13.9だった。

## 入玉: nodchip/shogi_suisho5_depth9_entering_king

| 項目 | 値 |
|---|---|
| URL | https://huggingface.co/datasets/nodchip/shogi_suisho5_depth9_entering_king |
| 形式 | PackedSfenValue（40B/局面） |
| 生成 | floodgateの2015〜2024年から入玉局面を集め、Suisho5のdepth 9でラベル |
| 規模 | 127ファイル・19GB・約5億局面 |
| ライセンス | MIT |

`hmwr data fetch --dataset entering-king` で取得する。Suisho5の評価値は使わず、
局面だけを取り出してdlshogiで付け直した。重複を除いた約4.4億局面が `pool1` に
入っている。生データは手元に残っていない。


## 対局の棋譜: `data/sprt/<名前>.jsonl`

`hmwr match run`・`hmwr sprt run` と SPSA（`data/spsa/`）の対局は、selfplayが
1局1行のJSONで棋譜を追記する。`--resume` と
SPSAの集計がこの行を読み直す。行に版のフィールドは無く、いまの形を版1とする。
キーを足すのは版1のままでよい。キーの改名や値の意味を変えるときは、版を表すキーを足してから変える。

1ペア＝2局で、同じ開始局面を先後入れ替えて指す。行の順はペアの終わった順で、
ペアの番号の順ではない。

| キー | 型 | 中身 |
|---|---|---|
| `pair` | 整数 | ペアの番号（1から） |
| `game` | 整数 | ペアの中の局。1は候補が先手、2は候補が後手 |
| `opening` | 文字列 | 開始局面のSFEN（先頭の `sfen ` は付けない）。開始局面集を渡さなければ平手のSFEN |
| `candidate` | 文字列 | 候補の手番。`b`（先手）か `w`（後手） |
| `winner` | 文字列 | `b`・`w`・`draw` のどれか |
| `reason` | 文字列 | 終局の理由（下の表） |
| `plies` | 整数 | 開始局面から指した手数 |
| `moves` | 文字列 | 開始局面からの指し手。USIの表記を空白で区切る |

`reason` の値は `crates/usi/src/game.rs` が決める。

| 値 | 勝敗 |
|---|---|
| `mate` | 手番側に合法手が無く、負け |
| `resign` | 手番側の投了 |
| `timeloss` | 手番側の時間切れ負け。selfplayは指し直すので、指し直しの上限に達した局だけが残る |
| `declaration` | 手番側の入玉宣言勝ち |
| `declaration_invalid` | 条件を満たさない宣言で、手番側の負け |
| `illegal` | 手番側の非合法手で、負け |
| `repetition` | 千日手の引き分け |
| `repetition_foul` | 連続王手の千日手で、王手をかけ続けた側の負け |
| `adjudication` | 評価値による打ち切り（`--adjudicate`） |
| `maxmoves` | 手数の上限による引き分け |
