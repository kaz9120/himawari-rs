//! 定跡を局面の木として見て、評価値を手前へ戻し、次に掘る局面を選ぶ。
//!
//! 定跡のファイルには、局面ごとに探索した評価値がそのまま入っている。先の局面を
//! 掘って評価が変わっても、手前の局面には反映されない。ここでは、1手先が定跡に
//! ある手の値を、その局面の最善値の符号を返した値で置き換える。
//!
//! 掘る順は、自分が最善手だけを指すとみなして決める。自分の次善手の先は対局で
//! 通らないので、最善手の評価が下がって入れ替わるまで掘らない。
//!
//! 相手の手は、別の定跡（`Replies`）があればそこから見積もる。自分の候補手に無い応手の先も
//! 掘り、掘れた応手は候補手に足して、手前の評価値に反映する。
//!
//! 盤を180度回して先後を入れ替えた局面は、エンジンが定跡を引くときと同じく
//! 1つの局面とみなす。

use std::collections::{BinaryHeap, HashMap, HashSet};
use std::io::Write;

use himawari_core::Position;
use himawari_usi::book::{book_key, flip_key, flip_usi_move};

/// 千日手の評価値。
const DRAW: i32 = 0;

/// 候補手の1行。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Line {
    pub mv: String,
    /// 予想応手。無ければ `none`
    pub ponder: String,
    /// 探索で得た評価値。手番から見た値である
    pub value: i32,
    pub depth: u32,
}

struct Edge {
    line: Line,
    /// 1手進めた局面のキー
    key: String,
    /// 向きを揃えたキー。木の中を引くのに使う
    canon: String,
}

struct Node {
    key: String,
    edges: Vec<Edge>,
    /// 別の定跡から見積もった相手の応手。その定跡に無い局面では空
    replies: Vec<Reply>,
}

struct Reply {
    mv: String,
    key: String,
    canon: String,
    prob: f64,
    /// 同じ手が候補手にあるか
    listed: bool,
}

/// 相手の手を見積もるための定跡。局面が数百万あるので、本文を1本の文字列で持ち、
/// 局面ごとの位置だけを引けるようにする。
pub struct Replies {
    text: String,
    /// 向きを揃えたキーから、候補手が始まる位置へ
    at: HashMap<String, usize>,
    /// 評価値から確率を作る温度cp
    temp: f64,
}

impl Replies {
    pub fn load(path: &str, temp: f64) -> std::io::Result<Self> {
        Ok(Self::parse(std::fs::read_to_string(path)?, temp))
    }

    fn parse(text: String, temp: f64) -> Self {
        let mut at = HashMap::new();
        let mut offset = 0;
        for row in text.split_inclusive('\n') {
            offset += row.len();
            if let Some(rest) = row.strip_prefix("sfen ") {
                let key: Vec<&str> = rest.split_whitespace().take(3).collect();
                at.entry(canonical(&key.join(" "))).or_insert(offset);
            }
        }
        Self { text, at, temp }
    }

    /// 局面の応手と確率を、keyの向きで返す。
    fn find(&self, key: &str) -> Vec<(String, f64)> {
        let Some(&at) = self.at.get(&canonical(key)) else {
            return Vec::new();
        };
        let rows: Vec<(&str, i32)> = self.text[at..]
            .lines()
            .take_while(|row| !row.starts_with("sfen "))
            .filter_map(|row| {
                let mut f = row.split_whitespace();
                Some((f.next()?, f.nth(1)?.parse().ok()?))
            })
            .collect();
        // 定跡の側がどちらの向きで持っていたかは、指せるかどうかでは決まらない
        let flipped = self.text[..at]
            .lines()
            .next_back()
            .is_none_or(|row| !row.starts_with(&format!("sfen {key} ")));
        let top = rows.iter().map(|r| r.1).max().unwrap_or(0);
        let w: Vec<f64> = rows
            .iter()
            .map(|r| (f64::from(r.1 - top) / self.temp).exp())
            .collect();
        let sum: f64 = w.iter().sum();
        rows.iter()
            .zip(w)
            .filter_map(|(&(mv, _), w)| {
                let mv = if flipped {
                    flip_usi_move(mv)?
                } else {
                    mv.to_string()
                };
                Some((mv, w / sum))
            })
            .collect()
    }
}

/// 掘り始める局面。`prob` は対局がその局面を通る確率の見積もりである。
#[derive(Clone, Debug)]
pub struct Start {
    pub prob: f64,
    pub ply: u16,
    pub key: String,
}

/// 掘る順を決める条件。
pub struct Order {
    /// 相手の手の分布を評価値から作るときの温度cp
    pub temp: f64,
    /// 掘る手数の上限
    pub max_ply: u16,
    /// 掘る到達確率の下限
    pub min_prob: f64,
}

/// 次に掘る局面。
#[derive(Clone, Debug)]
pub struct Target {
    pub key: String,
    pub canon: String,
    pub prob: f64,
    pub ply: u16,
}

#[derive(Default)]
pub struct Tree {
    nodes: Vec<Node>,
    index: HashMap<String, usize>,
    replies: Option<Replies>,
}

/// 盤の向きを揃えたキー。元と反転のうち、辞書順で小さいほうにする。
pub fn canonical(key: &str) -> String {
    match flip_key(key) {
        Some(f) if f.as_str() < key => f,
        _ => key.to_string(),
    }
}

fn position(key: &str) -> Result<Position, String> {
    Position::from_sfen(&format!("{key} 1")).map_err(|e| format!("局面を読めない: {key}（{e:?}）"))
}

impl Tree {
    pub fn len(&self) -> usize {
        self.nodes.len()
    }

    pub fn is_empty(&self) -> bool {
        self.nodes.is_empty()
    }

    /// 相手の手の見積もりに使う定跡を付ける。すでにある局面にも効く。
    pub fn use_replies(&mut self, replies: Replies) -> Result<(), String> {
        for node in &mut self.nodes {
            node.replies = replies_of(&replies, node)?;
        }
        self.replies = Some(replies);
        Ok(())
    }

    /// 局面を足す。指せない手があればエラーにする。
    pub fn insert(&mut self, key: &str, lines: Vec<Line>) -> Result<(), String> {
        let pos = position(key)?;
        let mut edges = Vec::with_capacity(lines.len());
        for line in lines {
            let m = pos
                .move_from_usi(&line.mv)
                .ok_or_else(|| format!("指せない手: {} {key}", line.mv))?;
            let mut next = pos.clone();
            next.do_move(m);
            let child = book_key(&next);
            edges.push(Edge {
                line,
                canon: canonical(&child),
                key: child,
            });
        }
        // 向き違いの同じ局面が元の定跡に両方あれば、先に来たほうを引く
        self.index.entry(canonical(key)).or_insert(self.nodes.len());
        let mut node = Node {
            key: key.to_string(),
            edges,
            replies: Vec::new(),
        };
        if let Some(r) = &self.replies {
            node.replies = replies_of(r, &node)?;
        }
        self.nodes.push(node);
        Ok(())
    }

    /// 候補手に無かった応手のうち、その先を掘ったもの。
    fn dug<'a>(&'a self, node: &'a Node) -> impl Iterator<Item = (&'a Reply, usize)> {
        node.replies
            .iter()
            .filter(|r| !r.listed)
            .filter_map(|r| Some((r, self.child(&r.canon)?)))
    }

    /// 1手先の局面の番号。候補手を持たない局面は、無いものとして扱う。
    fn child(&self, canon: &str) -> Option<usize> {
        self.index
            .get(canon)
            .copied()
            .filter(|&i| !self.nodes[i].edges.is_empty())
    }

    /// 末端の評価値を手前へ戻した値を、局面と候補手の並びのまま返す。候補手に
    /// 無かった応手は、その先を掘ったものだけを後ろに並べる。
    ///
    /// 定跡の中へ続く手の値を千日手から始め、1手ずつ深く読み直す。n回目の値は
    /// 「n手以内に定跡を抜けない手順を千日手とした値」になる。局面は有限なので、
    /// 繰り返すと動かなくなり、同じ局面へ戻り続ける手順だけが千日手の値を持つ。
    pub fn propagate(&self) -> Vec<Vec<i32>> {
        let children: Vec<Vec<Option<usize>>> = self
            .nodes
            .iter()
            .map(|n| {
                let listed = n.edges.iter().map(|e| self.child(&e.canon));
                listed.chain(self.dug(n).map(|(_, c)| Some(c))).collect()
            })
            .collect();
        let mut parents: Vec<Vec<usize>> = vec![Vec::new(); self.nodes.len()];
        let mut dirty: Vec<usize> = Vec::new();
        for (i, kids) in children.iter().enumerate() {
            for &c in kids.iter().flatten() {
                parents[c].push(i);
            }
            if kids.iter().any(Option::is_some) {
                dirty.push(i);
            }
        }
        let mut values: Vec<Vec<i32>> = self
            .nodes
            .iter()
            .zip(&children)
            .map(|(n, kids)| {
                kids.iter()
                    .enumerate()
                    .map(|(j, c)| {
                        if c.is_some() {
                            DRAW
                        } else {
                            n.edges[j].line.value
                        }
                    })
                    .collect()
            })
            .collect();
        let top = |v: &[i32]| v.iter().copied().max().unwrap_or(DRAW);
        let mut best: Vec<i32> = values.iter().map(|v| top(v)).collect();
        while !dirty.is_empty() {
            // 1回の中では前の回の値だけを読む。混ぜると手数の数え方が崩れる
            let mut moved = Vec::new();
            for &i in &dirty {
                for (v, c) in values[i].iter_mut().zip(&children[i]) {
                    if let Some(c) = c {
                        *v = -best[*c];
                    }
                }
                let now = top(&values[i]);
                if now != best[i] {
                    moved.push((i, now));
                }
            }
            dirty.clear();
            for (i, now) in moved {
                best[i] = now;
                dirty.extend(&parents[i]);
            }
            dirty.sort_unstable();
            dirty.dedup();
        }
        values
    }

    /// 次に掘る局面を、到達確率の大きい順に最大limit個返す。
    ///
    /// 自分の手番では最善手だけを、相手の手番では評価値のsoftmaxで割った確率を
    /// たどる。自分が先手の場合と後手の場合の両方を数える。skipの局面は返さない。
    pub fn targets(
        &self,
        starts: &[Start],
        order: &Order,
        skip: &HashSet<String>,
        limit: usize,
    ) -> Vec<Target> {
        let values = self.propagate();
        let mut heap: BinaryHeap<Visit> = BinaryHeap::new();
        let mut seq = 0usize;
        for s in starts {
            for own in [true, false] {
                heap.push(Visit {
                    prob: s.prob,
                    seq,
                    ply: s.ply,
                    own,
                    canon: canonical(&s.key),
                    key: s.key.clone(),
                });
                seq += 1;
            }
        }
        let mut visited: HashSet<(String, bool)> = HashSet::new();
        let mut chosen: HashSet<String> = HashSet::new();
        let mut out = Vec::new();
        while let Some(v) = heap.pop() {
            if v.prob < order.min_prob || out.len() >= limit {
                break;
            }
            if v.ply > order.max_ply || !visited.insert((v.canon.clone(), v.own)) {
                continue;
            }
            let Some(&i) = self.index.get(&v.canon) else {
                if !skip.contains(&v.canon) && chosen.insert(v.canon.clone()) {
                    out.push(Target {
                        key: v.key,
                        canon: v.canon,
                        prob: v.prob,
                        ply: v.ply,
                    });
                }
                continue;
            };
            let Some(best) = first_best(&values[i]) else {
                continue;
            };
            let node = &self.nodes[i];
            if !v.own && !node.replies.is_empty() {
                for r in &node.replies {
                    heap.push(Visit {
                        prob: v.prob * r.prob,
                        seq,
                        ply: v.ply + 1,
                        own: true,
                        canon: r.canon.clone(),
                        key: r.key.clone(),
                    });
                    seq += 1;
                }
                continue;
            }
            // 自分の手番で選べるのは候補手だけではない。先を掘った応手が最善なら、そちらをたどる
            if v.own && best >= node.edges.len() {
                if let Some((r, _)) = self.dug(node).nth(best - node.edges.len()) {
                    heap.push(Visit {
                        prob: v.prob,
                        seq,
                        ply: v.ply + 1,
                        own: false,
                        canon: r.canon.clone(),
                        key: r.key.clone(),
                    });
                    seq += 1;
                }
                continue;
            }
            let top = values[i][best];
            let weight = |x: i32| (f64::from(x - top) / order.temp).exp();
            let sum: f64 = values[i].iter().map(|&x| weight(x)).sum();
            for (j, e) in node.edges.iter().enumerate() {
                let p = match v.own {
                    true if j == best => 1.0,
                    true => continue,
                    false => weight(values[i][j]) / sum,
                };
                heap.push(Visit {
                    prob: v.prob * p,
                    seq,
                    ply: v.ply + 1,
                    own: !v.own,
                    canon: e.canon.clone(),
                    key: e.key.clone(),
                });
                seq += 1;
            }
        }
        out
    }

    /// やねうら王db形式を読む。ファイルが無ければ空を返す。
    pub fn load(path: &str) -> std::io::Result<Self> {
        let text = match std::fs::read_to_string(path) {
            Ok(t) => t,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(Self::default()),
            Err(e) => return Err(e),
        };
        Self::parse(&text).map_err(|e| std::io::Error::other(format!("{path}: {e}")))
    }

    fn parse(text: &str) -> Result<Self, String> {
        let mut tree = Self::default();
        let mut open: Option<(String, Vec<Line>)> = None;
        for (i, row) in text.lines().enumerate() {
            if row.starts_with('#') || row.trim().is_empty() {
                continue;
            }
            let bad = || format!("{}行目が読めない: {row}", i + 1);
            if let Some(rest) = row.strip_prefix("sfen ") {
                if let Some((key, lines)) = open.take() {
                    tree.insert(&key, lines)?;
                }
                let f: Vec<&str> = rest.split_whitespace().collect();
                if f.len() < 3 {
                    return Err(bad());
                }
                open = Some((f[..3].join(" "), Vec::new()));
                continue;
            }
            let f: Vec<&str> = row.split_whitespace().collect();
            let (Some((_, lines)), [mv, ponder, value, depth, ..]) = (open.as_mut(), &f[..]) else {
                return Err(bad());
            };
            lines.push(Line {
                mv: (*mv).to_string(),
                ponder: (*ponder).to_string(),
                value: value.parse().map_err(|_| bad())?,
                depth: depth.parse().map_err(|_| bad())?,
            });
        }
        if let Some((key, lines)) = open {
            tree.insert(&key, lines)?;
        }
        Ok(tree)
    }

    /// 探索した評価値のまま書き出す。続きを掘るときはこちらを読む。
    pub fn save(&self, path: &str) -> std::io::Result<()> {
        let raw: Vec<Vec<i32>> = self
            .nodes
            .iter()
            .map(|n| {
                let listed = n.edges.iter().map(|e| e.line.value);
                let raw_best = |c: usize| self.nodes[c].edges.iter().map(|e| e.line.value).max();
                let dug = self.dug(n).map(|(_, c)| -raw_best(c).unwrap_or(DRAW));
                listed.chain(dug).collect()
            })
            .collect();
        self.write(path, &raw)
    }

    /// 手前へ戻した評価値で書き出す。エンジンに読ませるのはこちらである。
    pub fn save_propagated(&self, path: &str) -> std::io::Result<()> {
        self.write(path, &self.propagate())
    }

    /// 一時ファイルへ書いてから置き換えるので、途中で落ちても出力が壊れない。
    fn write(&self, path: &str, values: &[Vec<i32>]) -> std::io::Result<()> {
        let tmp = format!("{path}.tmp");
        {
            let mut f = std::io::BufWriter::new(std::fs::File::create(&tmp)?);
            writeln!(f, "#YANEURAOU-DB2016 1.00")?;
            for (node, values) in self.nodes.iter().zip(values) {
                writeln!(f, "sfen {} 1", node.key)?;
                let listed = node.edges.iter().map(|e| {
                    let l = &e.line;
                    (l.mv.as_str(), l.ponder.as_str(), l.depth)
                });
                let dug = self
                    .dug(node)
                    .map(|(r, c)| (r.mv.as_str(), "none", self.nodes[c].edges[0].line.depth));
                let mut rows: Vec<_> = listed.chain(dug).zip(values).collect();
                rows.sort_by_key(|&(_, v)| std::cmp::Reverse(v));
                for ((mv, ponder, depth), v) in rows {
                    writeln!(f, "{mv} {ponder} {v} {depth} 1")?;
                }
            }
            f.flush()?;
        }
        std::fs::rename(&tmp, path)
    }
}

fn replies_of(replies: &Replies, node: &Node) -> Result<Vec<Reply>, String> {
    let pos = position(&node.key)?;
    let mut out = Vec::new();
    for (mv, prob) in replies.find(&node.key) {
        let Some(m) = pos.move_from_usi(&mv) else {
            return Err(format!("相手の手の定跡に指せない手: {mv} {}", node.key));
        };
        let mut next = pos.clone();
        next.do_move(m);
        let key = book_key(&next);
        out.push(Reply {
            listed: node.edges.iter().any(|e| e.line.mv == mv),
            canon: canonical(&key),
            key,
            mv,
            prob,
        });
    }
    Ok(out)
}

/// 値が最大の手のうち最初のもの。書き出しで先頭に来る手、エンジンが指す手と同じである。
fn first_best(values: &[i32]) -> Option<usize> {
    let top = values.iter().max()?;
    values.iter().position(|v| v == top)
}

/// 探索順のために木をたどる途中の状態。
struct Visit {
    prob: f64,
    seq: usize,
    ply: u16,
    /// 自分の手番か
    own: bool,
    key: String,
    canon: String,
}

impl Ord for Visit {
    /// 確率の大きいものから取り出す。同点は先に積んだものを優先する。
    fn cmp(&self, other: &Self) -> std::cmp::Ordering {
        self.prob
            .total_cmp(&other.prob)
            .then_with(|| other.seq.cmp(&self.seq))
    }
}

impl PartialOrd for Visit {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(other))
    }
}

impl PartialEq for Visit {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other).is_eq()
    }
}

impl Eq for Visit {}

/// 開始局面集を、出現した割合を到達確率とする始点にする。1行1局面で重複を許す。
pub fn starts_from_openings(text: &str) -> Result<Vec<Start>, String> {
    let mut count: Vec<(String, u16, usize)> = Vec::new();
    let mut at: HashMap<String, usize> = HashMap::new();
    let mut total = 0usize;
    for (i, row) in text.lines().enumerate() {
        let row = row.trim();
        if row.is_empty() || row.starts_with('#') {
            continue;
        }
        let bad = || format!("開始局面の{}行目が読めない: {row}", i + 1);
        let f: Vec<&str> = row
            .strip_prefix("sfen ")
            .unwrap_or(row)
            .split_whitespace()
            .collect();
        let [board, side, hands, number] = f[..] else {
            return Err(bad());
        };
        let number: u16 = number.parse().map_err(|_| bad())?;
        let key = format!("{board} {side} {hands}");
        position(&key).map_err(|_| bad())?;
        total += 1;
        let slot = *at.entry(key.clone()).or_insert_with(|| {
            count.push((key, number.saturating_sub(1), 0));
            count.len() - 1
        });
        count[slot].2 += 1;
    }
    Ok(count
        .into_iter()
        .map(|(key, ply, n)| Start {
            prob: n as f64 / total as f64,
            ply,
            key,
        })
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    const START: &str = "lnsgkgsnl/1r5b1/ppppppppp/9/9/9/PPPPPPPPP/1B5R1/LNSGKGSNL b -";

    fn after(key: &str, moves: &[&str]) -> String {
        let mut pos = position(key).expect("局面");
        for m in moves {
            let m = pos.move_from_usi(m).expect("合法手");
            pos.do_move(m);
        }
        book_key(&pos)
    }

    fn lines(rows: &[(&str, i32)]) -> Vec<Line> {
        rows.iter()
            .map(|&(mv, value)| Line {
                mv: mv.to_string(),
                ponder: "none".to_string(),
                value,
                depth: 28,
            })
            .collect()
    }

    fn order(min_prob: f64) -> Order {
        Order {
            temp: 40.0,
            max_ply: 40,
            min_prob,
        }
    }

    fn start() -> Vec<Start> {
        vec![Start {
            prob: 1.0,
            ply: 0,
            key: START.to_string(),
        }]
    }

    #[test]
    fn propagation_returns_leaf_values_and_reorders_moves() {
        let mut t = Tree::default();
        t.insert(START, lines(&[("7g7f", 50), ("2g2f", 40)]))
            .unwrap();
        t.insert(
            &after(START, &["7g7f"]),
            lines(&[("3c3d", -20), ("8c8d", -60)]),
        )
        .unwrap();
        assert_eq!(t.propagate(), vec![vec![20, 40], vec![-20, -60]]);
    }

    #[test]
    fn a_line_that_only_repeats_is_a_draw() {
        // 飛車を往復させて戻る手順だけの4局面。抜ける手は先手の-30しかない
        let mut t = Tree::default();
        let m = ["2h3h", "8b7b", "3h2h", "7b8b"];
        t.insert(START, lines(&[("2h3h", 90), ("7g7f", -30)]))
            .unwrap();
        for n in 1..4 {
            t.insert(&after(START, &m[..n]), lines(&[(m[n], 90)]))
                .unwrap();
        }
        let v = t.propagate();
        assert_eq!(v[0], vec![0, -30], "千日手のほうが良ければ選ぶ");
        assert!(v[1..].iter().all(|x| x == &vec![0]));

        // 抜ける手が+30なら、千日手より良いのでそちらへ抜ける
        let mut t = Tree::default();
        t.insert(START, lines(&[("2h3h", 90), ("7g7f", 30)]))
            .unwrap();
        for n in 1..4 {
            t.insert(&after(START, &m[..n]), lines(&[(m[n], 90)]))
                .unwrap();
        }
        let v = t.propagate();
        assert_eq!(v, vec![vec![30, 30], vec![-30], vec![30], vec![-30]]);
    }

    #[test]
    fn a_flipped_child_is_the_same_position() {
        let mut t = Tree::default();
        t.insert(START, lines(&[("7g7f", 50)])).unwrap();
        let child = flip_key(&after(START, &["7g7f"])).unwrap();
        t.insert(&child, lines(&[("7g7f", -10)])).unwrap();
        assert_eq!(t.propagate()[0], vec![10]);
    }

    #[test]
    fn targets_follow_only_the_own_best_move_but_every_reply() {
        let mut t = Tree::default();
        t.insert(START, lines(&[("7g7f", 50), ("2g2f", 49)]))
            .unwrap();
        let a = after(START, &["7g7f"]);
        t.insert(&a, lines(&[("3c3d", -50), ("8c8d", -50)]))
            .unwrap();
        let got = t.targets(&start(), &order(0.3), &HashSet::new(), 10);
        let keys: Vec<&str> = got.iter().map(|x| x.key.as_str()).collect();
        // 自分が先手なら相手の2つの応手（各0.5）、自分が後手なら相手の2g2f（約0.49）と、
        // 7g7fへの自分の最善手（3c3d）である
        let b = after(START, &["2g2f"]);
        assert_eq!(keys.len(), 3);
        assert!(keys.contains(&after(&a, &["3c3d"]).as_str()));
        assert!(keys.contains(&after(&a, &["8c8d"]).as_str()));
        assert!(keys.contains(&b.as_str()));
        assert!(got.windows(2).all(|w| w[0].prob >= w[1].prob));

        // 掘っている途中の局面は返さない。上限も守る
        let skip = HashSet::from([canonical(&b)]);
        let got = t.targets(&start(), &order(0.3), &skip, 10);
        assert!(got.iter().all(|x| x.key != b));
        assert_eq!(t.targets(&start(), &order(0.3), &skip, 1).len(), 1);
    }

    #[test]
    fn a_refuted_best_move_hands_the_turn_to_the_next() {
        let mut t = Tree::default();
        t.insert(START, lines(&[("7g7f", 50), ("2g2f", 40)]))
            .unwrap();
        t.insert(&after(START, &["7g7f"]), lines(&[("3c3d", 100)]))
            .unwrap();
        let got = t.targets(&start(), &order(0.999), &HashSet::new(), 10);
        let keys: Vec<&str> = got.iter().map(|x| x.key.as_str()).collect();
        assert_eq!(keys, vec![after(START, &["2g2f"]).as_str()]);
    }

    #[test]
    fn replies_from_another_book_are_followed_and_folded_back() {
        let first = after(START, &["7g7f"]);
        let mut t = Tree::default();
        t.insert(START, lines(&[("7g7f", 50)])).unwrap();
        t.insert(&first, lines(&[("3c3d", -50)])).unwrap();
        // 別の定跡は、先後を入れ替えた向きで持っている。4a3b は候補手に無い
        let text = format!(
            "#YANEURAOU-DB2016 1.00\nsfen {} 2\n7g7f none 0 0\n6i7h none 0 0\n",
            flip_key(&first).unwrap()
        );
        t.use_replies(Replies::parse(text, 10.0)).unwrap();
        let got = t.targets(&start(), &order(0.4), &HashSet::new(), 10);
        let gold = after(&first, &["4a3b"]);
        let reply = got
            .iter()
            .find(|x| x.key == gold)
            .expect("候補手に無い応手");
        assert!((reply.prob - 0.5).abs() < 1e-9);
        assert_eq!(t.propagate()[1], vec![-50], "掘るまでは評価値に入らない");

        t.insert(&gold, lines(&[("2g2f", 20)])).unwrap();
        assert_eq!(t.propagate(), vec![vec![20], vec![-50, -20], vec![20]]);
    }

    #[test]
    fn save_keeps_searched_values_and_propagated_file_is_sorted() {
        let dir = std::env::temp_dir().join(format!("himawari-booktree-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut t = Tree::default();
        t.insert(START, lines(&[("7g7f", 50), ("2g2f", 40)]))
            .unwrap();
        t.insert(&after(START, &["7g7f"]), lines(&[("3c3d", -20)]))
            .unwrap();
        let raw = dir.join("raw.db").to_string_lossy().into_owned();
        let out = dir.join("out.db").to_string_lossy().into_owned();
        t.save(&raw).unwrap();
        t.save_propagated(&out).unwrap();
        let again = Tree::load(&raw).unwrap();
        assert_eq!(again.propagate(), t.propagate());
        let text = std::fs::read_to_string(&out).unwrap();
        let rows: Vec<&str> = text.lines().collect();
        assert_eq!(rows[2], "2g2f none 40 28 1");
        assert_eq!(rows[3], "7g7f none 20 28 1");
        std::fs::remove_dir_all(&dir).unwrap();
        assert!(Tree::load(&raw).unwrap().is_empty());
    }

    #[test]
    fn openings_become_starts_with_their_share() {
        let text = format!(
            "sfen {START} 1\n{START} 1\nsfen {} 2\n",
            after(START, &["7g7f"])
        );
        let got = starts_from_openings(&text).unwrap();
        assert_eq!(got.len(), 2);
        assert!((got[0].prob - 2.0 / 3.0).abs() < 1e-9);
        assert_eq!((got[0].ply, got[1].ply), (0, 1));
        assert!(starts_from_openings("sfen broken").is_err());
    }
}
