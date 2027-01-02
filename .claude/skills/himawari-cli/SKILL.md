---
name: himawari-cli
description: himawari-rsの開発コマンドhmwrを使う。ビルド・機能検証・NPS計測・学習・教師データの前処理・実戦の棋譜の回収と分析（kifu）・単発の診断（diag）・成果物の掃除（clean）・PRの作成を実行するとき必ず使う。SPRTの運用手順はrunning-sprtスキルが持つ。
---

# hmwr: 開発コマンド

`hmwr` が開発操作の入口である。
ビルドも測定も学習もここから行う。**個別のスクリプトを直接叩く前に
`hmwr --help` を見る。**

```
hmwr --help              全体
hmwr <領域>              その領域のヘルプ
hmwr status              実行中の長いコマンド・直近の結果・資源・設定を1画面で出す
hmwr status --json       同じ内容を機械向けに出す
hmwr status --config     設定だけ
hmwr --dry-run <...>     走るはずのコマンドを表示して終わる
```

パスが通っていなければ `./bin/hmwr` で呼ぶ。通し方は `scripts/setup.sh` が
案内する（`export PATH="<リポジトリ>/bin:$PATH"`）。

## 覚えることは3つ

1. **オプションはフラグで渡す**。環境変数を組み立てない
2. **ログの置き場は書かない**。`data/logs/<領域>-<名前>.log` へ決まる
3. **終了コードは4つ**。0=成功、1=判定結果、2=引数エラー、3=実行時エラー。
   `verify` の1は「全局面で一致した」を意味する

`--dry-run` はすべてのコマンドで効く。**時間のかかる操作や外から見える操作は、
先にdry-runで確かめる**。

## 領域ごとの使い方

### 棋力を測る

```
hmwr sprt run <名前>                  ペア作成→機能検証→起動
hmwr sprt run <名前> --noninferiority 非劣性で測る
hmwr sprt net <名前>                  ビルドを固定し、評価関数だけ差し替える
hmwr sprt show <名前>                 途中経過・結果
hmwr sprt show                        新しい順に10件
hmwr sprt wait <名前>                 判定が出るまで待つ
hmwr sprt extend <名前>               上限で見送りの実行を同じ条件で延ばす
```

**SPRTの運用（条件の意味、判定の読み方、H1/H0後の後処理）はrunning-sprt
スキルを正とする。** ここには書かない。

対局の実体は `hmwr match run` にある。`sprt run` と `sprt net` はその別名で、
対局者の組み立て方だけが違う。SPRTの判定で止めない対局や、片側だけ条件を
変える対局は `match run` で書く。`selfplay` を直接叩かない。

```
hmwr match run <名前> --build <ビルド名> --base-net <ネット名> --cand-net <ネット名> \
  --stop pairs:1000                   固定ペア数を指し切り、Eloを推定する
hmwr match run <名前> --cand-opt Threads=8 --cand-odds 0.5   片側だけ条件を変える
hmwr match run <名前> --opt Threads=4 --concurrency 2        並列度を下げる
hmwr match run <名前> --nodes 300000                        1手のノード数を固定する
hmwr match show <名前>                途中経過・結果（sprt show と同じ）
```

`--nodes N` はノード数固定で指し、`--tc` と時間オッズとは併用できない。
評価関数の質を速度と切り分けて測るときに使う。

対局者はビルド・評価関数・USIオプション・時間オッズの組で表す。ビルドは
`data/bin/<名前>`、評価関数は `data/nets/<名前>.hmwr`、開始局面集は
`openings/<名前>.txt` に決まる。`/` を含む値はパスとして通る（リポジトリの
外にある参照エンジン用）。ビルドを省くと `build pair` の出力を使う。

最初の起動で対局の条件を `data/sprt/<名前>.cond` に控える。同じ名前で
条件の違う対局を始めると止まる。ペア数の上限だけは条件に数えないので、
`--stop pairs:500` の実行を `pairs:1000` で続きから積める。記録のない
古い棋譜を続けるときは、ログの起動行で条件を確かめてから `--adopt` を付ける。

### 実験専用機に走らせる

```
hmwr job submit sprt run <名前> --noninferiority   いまのブランチの先端で積む
hmwr job list                         実行中と待ち
hmwr job stop <Issue番号>             止める。待ちなら取り消す
```

クラウドのセッションのように、手元で対局できない場所から使う。積めるのは `sprt run`・`sprt net`・
`sprt extend`・`match run`・`spsa run`・`book mine`・`nps run`・`colab run` である。先端をpushしてから積む。
`sprt run` と `nps run` の比較元は積んだ時点のmainに固定される。

`colab run` は別の列に並び、対局と同時に走る。専用機が教師データを送り、Colabの学習を見守る。
データ、ネット、チェックポイントは専用機の `data/` と `training/checkpoints/` のものを使い、成果物もそこへ入る。
Issueを閉じるとColabのVMも止まり、引き取っていない成果物は消える。

```
hmwr job submit colab run net train <名前> --data <名前>
```

依頼はIssueになり、専用機が古い順に1件ずつ走らせる。途中経過は、走らせ始めたときのコメントを
30分ごとに書き直して伝える。終わると、結果をIssueと、そのブランチの開いているPRへコメントして
Issueを閉じる。`hmwr pr merge --sprt <名前>` は、手元に結果ファイルが無ければこのコメントを読む。

ネットや定跡の種のようにリポジトリに無いファイルは送られない。専用機の `data/` に先に置く。

専用機の側では `hmwr job install` で常駐を入れ、手でNPSを測る前に `hmwr job pause`、終わったら
`hmwr job resume` を打つ。

```
hmwr serve                            実験の画面を http://127.0.0.1:8790 に出す
hmwr serve --install                  常駐させる
```

画面は見るだけで、実行中・待ち・過去の対局・学習の記録が並ぶ。認証を持たないので、
外へ出すときはCloudflare Accessを前に置く。

### 探索定数をSPSAで回す

```
hmwr spsa init <名前>                 tuneビルドと対象一覧の雛形を作る
hmwr spsa run <名前> --pairs 15000    切り離して走る。判定はなくペア数で止まる
hmwr spsa show <名前>                 途中経過（θの現在値）
hmwr spsa stop <名前>                 次のバッチの前で止める。runで再開
```

対象・可動域・摂動幅は `data/spsa/<名前>.params.json` を編集して絞る。
完了後は結果の定数を `crates/engine/src/tunables.rs` へ反映し、
SPRT既定条件で検収する。**SPSAは1サイクル数万局を使うので、SPRTと
時期を分けて回す。**

### 挙動が変わったかを確かめる

```
hmwr verify <名前>                    base-<名前> と cand-<名前> を比べる
hmwr verify <base> <cand> --depth 15  バイナリを直接指定する
```

**全局面でノード数が一致したら終了コード1になる**。その変更は探索に影響して
おらず、対局にかけても中立にしかならない。ただし4局面は序盤に
偏っているので、終盤にしか出ない機能は別に測る。

### 速度を測る

```
hmwr bench <base> <cand> --log <名前>     交互に測る
hmwr bench <bin> --nodes 5000000           ノード数で打ち切る
```

**2本以上を並べて交互に測る**。1本ずつ別々に測った値を比べない。マシンの温度や
背景の負荷でNPSは数%動く。評価関数をまたいで比べるときは `--nodes` を使う
。同じ深さでも探索木の大きさが変わるためである。

```
hmwr bench board <名前> --runs 7 --log <名前>-board   盤面操作だけを測る
```

`bench board` は探索を通さず、進め戻し・`mate_1ply`・`see_ge`・`is_legal` の
1回あたりのnsを出す。測るのは `hmwr build pair` が隣に置く
`<バイナリ>.boardbench` である。返り値の検査値が2本で食い違うと終了コード1になる。
評価関数の推論が混ざらないので、利きの表の維持費のような小さな差を先に見られる。

### 専用機でNPSを比べる

```
hmwr job submit nps run <名前>                   mainといまのブランチの先端を比べる
hmwr job submit nps run <名前> --nodes 5000000   探索が変わる変更は、ノード数で打ち切る
```

ペアを作り、順番を入れ替えながら10周測り、周ごとの比の中央値を返す。対局の列に並ぶので、
ほかのジョブとは重ならない。列の外の仕事（手で始めたビルド、floodgateの対局、教師データの送信）が
0.5コアを超えて動いた周は捨てて測り直す。捨てた周が30回に達すると失敗で終わる。
既定の深さで結果に「探索が変わっている」と出たら、`--nodes` を付けて積み直す。

### スレッド数を決める

```
hmwr threadtune --current 6 --hours 8       いまの設定を起点に一晩測る
hmwr threadtune --build himawari-pgo        配布用のビルドで測る
hmwr threadtune --nps-only                  NPSの表だけ出す
```

持続NPSで候補を絞ってから自己対局で隣と比べ、`推奨: Threads=N` を出す
。評価関数を省くと現行のネットで測る。**放流と同じ電源モードと
AC接続で測る**。混成コアの機械では、電源の設定のほうがスレッド数より効く
ことがある。

### ビルドする

```
hmwr build pair <名前>              比較用の2本を同条件で作る
hmwr build pair <名前> --baseline v0.12.0
hmwr build pair <名前> --candidate <SHA>   候補をrefから作る
hmwr build pgo                      配布・対局用の単体ビルド
hmwr build engine --arch 512x16x64  構成を変えてビルドする
```

**比較用のペアにPGOを使わない**。両側を同条件（PGOなし）で作るほうが公平で、
`build pair` の既定手順がそのまま使える。

### 評価関数を扱う

```
hmwr net train <名前> --data <名前> --valid valid_tanuki_dl430_q1 \
                      --rank rank_tanuki_210M     dlshogiのラベルで学習するレシピ
hmwr net train <名前> --data <名前> --init-ckpt <ckpt> --lr 1e-4
hmwr net train <名前> --data <名前> --arch 512x16x64  既定以外の構成で学習する
hmwr net show [<名前>]                 ネットの学習来歴・起動コマンド・採用したコミット（省くと現行）
hmwr net eval data/nets/*.hmwr.best
hmwr net release data/nets/x.hmwr.best 5 --apply
hmwr net actdump <名前> --eval-file data/nets/<ネット>.hmwr   並べ替えの材料を取る
hmwr net reorder data/profile/act-<名前>.bin 512 --apply data/nets/<ネット>.hmwr
```

同じ名前・同じ条件で学習済みなら、何もせず成功で終わる。途中で止まった学習は、
同じコマンドで `latest.ckpt` から再開する。同じ名前で条件が違うと止まるので、
名前を変えるか `--force` で最初から学習し直す。

py拡張は学習する構成で入れ直す。`--arch` を省くと `crates/engine/build.rs` の
既定の構成になる。入っている拡張の構成が違えば、その構成で作り直してから学習する。
別の構成で作った拡張のまま、黙って学習しないためである。

**検証集合は学習データと同じ条件に揃える**。静止化した教師で
学習するなら検証集合も静止化する。条件がずれると最良チェックポイントの選択が
歪む。

**検証損失を足切りに使わない**。初期値の系列が違うだけで0.00136
動く。**採否は対局で決める。**

配布は既定でdry-runになる。`--apply` を付けたときだけ作る。

並べ替えは、新しい候補のネットを作るたびに当てる。`actdump` と
`reorder --apply` には、**ダンプを取ったのと同じ並べ替え前の書き出し**を渡す。
`--apply` は `<ネット名>_reorder.hmwr` を書き、固定深さのノード数と評価値が
並べ替えの前後で一致することを確かめてから終わる。一致しなければ、渡した
書き出しを取り違えている。

`--extra` にハイフンで始まる値を渡すときは `--extra=--mirror-factor` のように
= でつなぐ。

### 結果を表にする

```
hmwr report --match <対局名> --net <ネット名> --data <データ名>
```

**結果を書くときはこの表を貼る**。ログを目で読んで数値を書き写さない。
対局は結果ファイル、学習は学習の記録、データは完了マーカーから読む。

### 実行中のものを見る

```
hmwr status            状態ファイル・直近の結果・資源を1画面で
```

### 単発の診断

```
hmwr diag replay <CSA> --initial 300 --inc 10   棋譜を実戦の持ち時間のまま指し直す
hmwr diag reach <名前> --engine <バイナリ> --eval-file <ネット>   深さ16が20秒で終わるかを局面ごとに測る
```

`diag replay` は、置換表・時間管理・ponderの状態を前の手から持ち越して指し直す。
局面だけを渡す検討では出ない、対局の流れの中の問題を再現する。時間制の対局と
重ねて走らせない。
`diag reach` も時間で打ち切るので、対局やビルドと重ねると終わらない局面が増える。
局面の番号はコメント行を数えない1始まりで、Issue #653の「71番目」と同じ数え方である。

`diag` は1つの実験のために作った測定の置き場で、互換を保証するインターフェースではない。
引数の互換は保たず、使わなくなったら消してよい。
**診断を足すときは `diag` に置く**。2つ目の実験で使われたら、正規の領域への
昇格を検討する。

### 教師データを扱う

```
hmwr data fetch all                                  取得→検査（既定 tanuki2024。haoはpsv作成まで）
hmwr data shuffle <出力名> --raw <データセット>      生データを全体シャッフルする
hmwr data split <出力名> --in <入力名> --count N     先頭から区間を切り出す
hmwr data mix <出力名> --in <入力名> --in <入力名>   複数の教師を混ぜる
hmwr data quiet <出力名> --in <入力名>               静止局面へ置き換える
hmwr data rank <出力名> --in <入力名> --limit N --jobs 4   兄弟局面の群を作る
hmwr data dedup <出力名> --in <入力名> --count N     同じ盤面の2回目以降を捨てる
hmwr data ledger filter <出力名> --in <入力名>   点数を付けた局面の台帳に無い局面だけを残す
hmwr data ledger add --in <入力名>              点数を付けた局面を台帳へ足す
hmwr data mix <出力名> --in <入力名> --in <入力名> --consume   読み終えた入力を消しながら混ぜる
hmwr data merge <出力名> --in <入力名> --in <入力名> --consume   シャッフル済みの入力を織り交ぜる。空きは出力1本ぶん
hmwr data floodgate <出力名> --years 2011-2026   floodgateの全対局の棋譜から局面を取り出す（評価値は0）
hmwr data openings <出力名> --in <入力名> --min-ply 40 --count 2000   開始局面集を作る
hmwr data relabel <出力名> --in <入力名> --scale 600    DL系モデルの推論1回でscoreを付け直す
hmwr data stats <名前>                               局面数・評価値の分布を見る
hmwr data rm <名前>...                               中間ファイルを消す
```

**引数は名前で渡す**。`<名前>` は `data/train/<名前>.psv` に決まる（rankの出力は
`.rankpsv`）。`psv` を直接叩かない。既定値（シャッフルのseed 1、静止化の
1手・並列8）がここに集まっているためである。足りない操作は
`hmwr/dataops.py` の対応表へ1行足す。

出力は `.part` へ書いてから改名し、`<出力>.done` に走らせたコマンドを控える。
同じ条件の再実行は何もせず成功で終わる。同じ名前で条件が違うと止まるので、
名前を変えるか `--force` で作り直す。完了マーカーのない古い出力も同じ扱いになる。

`data rm` が消すのは完了マーカーのある出力だけである。完了マーカーに作り方が残っているので、
消しても同じコマンドで作り直せる。由来の記録がないファイルには触らない。
**学習が読んでいる最中のpsvを消さない**。

`data quiet` は並列8で6,000万局面に2〜12分かかる。取り合いの多い局面ほど遅い。停止ファイルを持たないので、途中で止めたら最初からやり直す。`--limit` で先頭だけ試せる。並列数を変えると出力が変わる。

`data relabel` はdlshogiのONNXで勝率を取り、`cp = scale × logit(p)` をscoreへ書く。
モデルは配布元のライセンスに同意して `data/models/dlshogi/` へ置く。
`--labeler aobazero` でAobaZeroのONNX（`data/models/aobazero/`）に替わる。M4 Proで約460局面/秒と、dlshogiの約5分の1の速さである。cshogiと
onnxruntimeが要る。MacのCoreMLで約2,600局面/秒、1億局面に約11時間かかる。
進み具合は `data/logs/relabel-<名前>.log` へ1分ごとに出る。

`data dedup` は `--count` で書く件数を打ち切るので、20億の先頭から1億だけを選べる。
盤面を64ビットのハッシュで比べ、出力1億件で約1.5GBのメモリを使う。

**dlshogiで点数を付ける前に、必ず `data ledger filter` を通す**。台帳は
点数を付けた全局面と検証集合の盤面ハッシュを持ち、同じ局面に二度点数を付けることと、
検証用の局面が学習へ混ざることを防ぐ。付け直しが終わったら `data ledger add` で足す。
重複の判定は点数を付ける局面そのもので行うので、静止化の後に通す。
`data shuffle` の `--limit` は入力の先頭だけを読む。生データの先頭から
決まった件数を切り出すときに使う。

### Google ColabのGPUで走らせる

学習と教師の付け直しは、手元で打つコマンドの前に `hmwr colab run` を付けると、
ColabのVMで走る。

```
hmwr colab run net train <名前> --data <名前> --rank <名前>
hmwr colab run data relabel <名前> --in <名前> --scale 430
hmwr colab run --gpu <GPU> net train …   GPUを選ぶ（既定 L4）。L4,T4 と並べると、空いている最初のものを借りる
hmwr colab run data relabel <名前> --in <名前> --start <N> --count <M>   範囲だけを送って付け直す
hmwr colab show [<名前>]                 借りているVM、CUの残高、ジョブのログの末尾
hmwr colab down <名前>                   VMを止める。引き取っていない成果物は消える
```

1. 変更をコミットする。VMへは最後のコミットを送る（pushは要らない）
2. `hmwr --dry-run colab run …` で、送るファイルと引き取るファイルを確かめる
3. `hmwr colab run …` で起動する。切り離して走り、`hmwr status` に出る
4. `data/status/colab-<名前>.json` の `state` が `running` でなくなるのを待つ

VMを借りてから止めるまでは `hmwr` が受け持つ。VMはジョブごとの使い捨てで、
Colabには自分で作ったVMを保存する機能がない。環境は `scripts/colab/bootstrap.sh` と
`scripts/colab/requirements.txt` が毎回同じ手順で作る。ライブラリの版を変えるときは
`requirements.in` を直し、`requirements.txt` を作り直す。

同時に借りられるVMは1台である（2026-12-30の実測）。先のVMが動いている間、GPUに空きがない間、
通信が切れている間は、`--wait-gpu` の分だけ待つ。L4は空くまで20分〜16時間かかり、T4はすぐ借りられた
（2026-12-29〜31の実測）。急ぐときや長い仕事は `--gpu L4,T4` にする。

億単位の付け直しは `--start` と `--count` で5,000万局面ほどに分け、1件ずつ積む。VMは6時間ほどで
消えることがあり、分けておくと送り直しが2GBで済む。出力は、範囲の順につなぐと全体を付け直したものと同じになる。

途中経過は30分ごとに手元へ引き取る。VMが消えたら借り直し、続きから走る。
手元の実行が止まったときは、同じコマンドをもう一度流すとVMのジョブにつなぎ直す。

- **借りている間は、GPUを使っていなくてもCUが減る。** 手元の実行が落ちるとVMが残ることが
  ある。`hmwr colab show` で残っていないかを確かめる
- MacからVMへの送信は約12MB/秒である（2026-12-14の実測）。100GBで約2.3時間かかる
- `data relabel` は、省くと `--device tensorrt --precision fp16` で走る。AobaZeroの推論はT4で約2,300局面/秒で、
  `--device cuda` の約1.5倍だった。評価値の差は平均2.4、最大34である（2026-12-31の実測、`--scale 360`）。
  `--device cuda` では、Macで付けた値との差は
  平均2.4、最大31だった（20万局面、`--scale 430`）
- L4は約2.6 CU/時で、学習は約14.6万局面/秒、付け直しは約1.3万局面/秒だった
  （2026-12-15の実測、付け直しはdlshogi）。AobaZeroの付け直しはL4で約3,500局面/秒、T4で約1,400局面/秒、
  T4は約1.3 CU/時である（2026-12-30の実測）。同じ構成のM4 Proの学習は約9.7万局面/秒である
- 初めて使うときは `uvx --from google-colab-cli==0.8.1 colab usage` でログインする

### 掃除する

```
hmwr clean            消せるものの一覧と合計を出す（dry-run）
hmwr clean --apply    30日を過ぎた成果物を消す
```

現行の評価関数の系列と `.result` は残る。教師データ（data/train）は
対象外で、消すなら個別判断になる。月1回を目安に回す。

### PRを出す

```
hmwr pr template chore > <スクラッチ>/body.md     本文のひな形（chore か strength）
hmwr pr create --kind chore --title "chore: …" --body-file <スクラッチ>/body.md
hmwr ci wait <PR番号>                CIが確定するまで待つ
hmwr pr merge <PR番号> --kind chore  検査してからsquashでマージする
hmwr pr merge <PR番号> --kind strength --sprt <名前>
```

`pr merge` はsquashで入る件名と本文を組み立て、入れ子の半角括弧を検査する。
strengthでは `data/sprt/<名前>.result` がH1であることと、本文の最後の段落に
結果と一致する `SPRT:` トレーラがあることも確かめる。CIが緑でなければ止める。
通ったらsquashでマージし、GitHubのブランチを消す。手元のブランチは残る。`--dry-run` は検査だけ行う。
`hmwr` はPRをREST APIで操作する。クラウドのセッションでは `gh pr` が403になるので使わない。

本文にテンプレートの見出しが揃っていなければ、PRは作られない。本文のファイルは
スクラッチパッドに置く。リポジトリの中に置くとコミットへ紛れる。

### 文書を書いたら

```
hmwr doc check         相対リンクの行き先を見る
```

PRを出す前に通す。CIが落ちてから直すより速い。

### 実戦を観測する

```
hmwr kifu cycle                回収→分析→定跡追加→網羅率
hmwr kifu fetch                棋譜だけ回収する
hmwr kifu report               評価値の系列から、崩壊のきっかけの局面を拾う
hmwr kifu rate                 レートの推移（日毎と2週間）を出す
hmwr kifu usilog <ログ>...     放流機のUSIログを1局ごとに区切る
hmwr book seed --max-positions 100
hmwr book stats
hmwr book release <DB> <番号> --apply
```

定跡どうしは `hmwr match run <名前> --base-book book-v7 --cand-book petabook233` で比べる。
`data/book/` に無ければ、配布した定跡（`book-v<番号>`）と、やねうら王の公開定跡の抜粋（`petabook233`）は
取ってくる。既定の開始局面集では定跡が引かれないので、`--openings fg3500_ply6` を付ける。

`book mine` は探索した評価値をそのまま書く。対局と配布には、評価値を手前の局面へ戻した
`<名前>-prop` を使う。対局の `--cand-book` に渡せば作られ、`hmwr book propagate <名前>` でも作れる。
新しく掘るときは、自分の最善手と相手の実際に指しそうな手だけをたどる次の形を使う。

```
hmwr job submit book mine <名前> --from book-v7 --order own-best --openings fg3500_ply6 \
  --replies petabook233-full --depth 28 --threads 1 --workers 6 --hash 512 --max-positions <局面数>
```

専用機ではこの条件で1局面1.27秒かかった（2027-01-01、1万局面の平均）。1日で約6.8万局面である。

`kifu rate` は対局者ページのグラフの元データを読む。初日からの全履歴が入って
いるので、いつ取っても同じ系列になる。`--csv` で全履歴、`--days N` で直近の
日数を変えられる。強さの指標はこの値である。CSVは年ごとに分かれており、
2026年から今年までを読んで連結する。`--max-age N` を付けると、最新の日付が
N日以上古いときに終了コード1で止まる。`--svg <ファイル>` で推移のグラフを書く。
READMEの画像はこれで、ワークフロー `rate-graph.yml` が毎日作り直す。

`kifu usilog` は `DebugLogFile` のログを読み、1局1行の表を出す。`--out <置き場>` で
1局1ファイルのJSONも書く。形は `himawari-usilog-game/1` である。bestmoveの出なかった手（固まり）と待ちの行の数が表に並ぶ。

`kifu report` は再解析より安い診断材料で、`kifu cycle` の分析の段もこれを使う。

定跡追加は1局面あたり深さ28で約34秒かかる。1回の追加数を絞り、残りは次回が
続きから足す（冪等なので何度回しても増えない）。

### 速度の内訳

```
hmwr profile record <バイナリ> --threads 8 --positions <局面リスト>   プロファイルを取る
hmwr profile report <プロファイル> <バイナリ> --categories   処理の種類ごとの割合も出す
```

`--categories` は、インライン展開まで遡った呼び出し連鎖で探索時間を分ける
。盤面操作・NNUE・指し手の順序付けの割合が出る。バイナリは
`CARGO_PROFILE_RELEASE_DEBUG=1` でビルドしたものを渡す。表の後に、分類の規則に
当たらない関数のうち探索時間の1%以上を占めるものが出る。関数が増えたときは、
そこを見て `CATEGORIES` へ足す。

### CIを待つ

```
hmwr ci wait <PR番号>
```

読むだけの操作なので、マージはしない。

## 名前の付け方

実験名は内容が分かる短い名前にする（例: `check-ext-limit`）。ネットの名前は構成を
含める（例: `pairprod_2990M_q1`）。CLIが検証するので、空白やパス区切りを
含む名前は実行前に落ちる。

この名前から置き場が決まる。

| 置き場 | パス |
|---|---|
| ログ | `data/logs/<領域>-<名前>.log` |
| 棋譜 | `data/sprt/<名前>.jsonl` |
| 完了マーカー | `data/sprt/<名前>.result` |
| バイナリ | `data/bin/base-<名前>` / `data/bin/cand-<名前>` |
| ネット | `data/nets/<名前>.hmwr` |
