//! 波紋ネットの差分計算（整数）。
//!
//! 設計書 第14章の「前回評価した局面との差で直す」方式で持つ。評価のたびに、前回評価した盤と
//! 今の盤を比べ、入力が変わりうる升だけ層1の合計を作り直す。反転した層1のビットは、見ている
//! 層2の升（多くて9升）の合計へ表2の行を足し引きする。変わった層2の部分状態ごとに、読み出し表の
//! 古い行を引き新しい行を足す。親子でも兄弟でも同じ手順で動くので、深さごとの複写は要らない。
//!
//! 合計は整数で持つ。足し引きの順で結果が変わらないので、全計算（`full`）と1の位まで一致する。

use std::sync::atomic::{AtomicU64, Ordering};

use super::features::*;
use super::{BITS, GLOBAL, GROUP_BITS, GROUPS, H1, H2, RippleBoard, RippleNet};
use himawari_core::Color;

/// 升の層の表の刻み（1.0 を何にするか）。
const S_LAYER: f32 = 1024.0;
/// 読み出し・持ち駒・玉の升の表の刻み。
const S_GLOBAL: f32 = 8192.0;

/// 整数へ丸めた表。
pub struct QNet {
    t1: Vec<i32>,  // [L1_ROWS][BITS]
    t2: Vec<i32>,  // [BITS][9][BITS]
    t2n: Vec<i32>, // [9][8][16][BITS]
    c2: Vec<i32>,  // [81][BITS]
    tk: Vec<i32>,  // [KING_ROWS][BITS]
    readout: Vec<i32>,
    hand: Vec<i32>,
    ksq: Vec<i32>,
    g0: Vec<i32>,
    /// 後段の重みを転置したもの（出力を内側に回してベクトル化する）
    w1t: Vec<[f32; H1]>,
    w2t: Vec<[f32; H2]>,
}

fn q(v: &[f32], s: f32) -> Vec<i32> {
    v.iter().map(|&x| (x * s).round() as i32).collect()
}

impl QNet {
    pub fn new(net: &RippleNet) -> QNet {
        let t2 = q(&net.t2, S_LAYER);
        let mut t2n = vec![0i32; 9 * 8 * 16 * BITS];
        for d in 0..9 {
            for g in 0..8 {
                for v in 1..16usize {
                    let o = ((d * 8 + g) * 16 + v) * BITS;
                    for i in 0..4 {
                        if v >> i & 1 == 1 {
                            let k = 4 * g + i;
                            for n in 0..BITS {
                                t2n[o + n] += t2[(k * 9 + d) * BITS + n];
                            }
                        }
                    }
                }
            }
        }
        QNet {
            t1: q(&net.t1, S_LAYER),
            t2,
            t2n,
            c2: q(&net.c2, S_LAYER),
            tk: q(&net.tk, S_LAYER),
            readout: q(&net.readout, S_GLOBAL),
            hand: q(&net.hand, S_GLOBAL),
            ksq: q(&net.ksq, S_GLOBAL),
            g0: q(&net.g0, S_GLOBAL),
            w1t: (0..GLOBAL)
                .map(|i| std::array::from_fn(|o| net.w1[o * GLOBAL + i]))
                .collect(),
            w2t: (0..H1)
                .map(|i| std::array::from_fn(|o| net.w2[o * H1 + i]))
                .collect(),
        }
    }
}

#[inline(always)]
fn add_row(acc: &mut [i32; BITS], w: &[i32]) {
    let w: &[i32; BITS] = w.try_into().unwrap();
    for n in 0..BITS {
        acc[n] += w[n];
    }
}

#[inline(always)]
fn sub_row(acc: &mut [i32; BITS], w: &[i32]) {
    let w: &[i32; BITS] = w.try_into().unwrap();
    for n in 0..BITS {
        acc[n] -= w[n];
    }
}

#[inline(always)]
fn add_g(acc: &mut [i32; GLOBAL], w: &[i32], sign: i32) {
    let w: &[i32; GLOBAL] = w.try_into().unwrap();
    for n in 0..GLOBAL {
        acc[n] += sign * w[n];
    }
}

#[inline(always)]
fn binarize(acc: &[i32; BITS]) -> u32 {
    let mut m = 0u32;
    for (k, &x) in acc.iter().enumerate() {
        m |= u32::from(x > 0) << k;
    }
    m
}

/// 1局面ぶんの状態。
#[derive(Clone)]
pub struct IncState {
    pub board: RippleBoard,
    z1: [[i32; BITS]; 81],
    pub bits1: [u32; 81],
    z2: [[i32; BITS]; 81],
    pub bits2: [u32; 81],
    pub global: [i32; GLOBAL],
}

/// 計測の数（設計書 第11章）。全スレッドの合計。
pub struct Stats {
    pub evals: AtomicU64,
    pub l1_squares: AtomicU64,
    pub l1_flips: AtomicU64,
    pub l2_squares: AtomicU64,
    pub l2_groups: AtomicU64,
    pub king_moves: AtomicU64,
}

pub static STATS: Stats = Stats {
    evals: AtomicU64::new(0),
    l1_squares: AtomicU64::new(0),
    l1_flips: AtomicU64::new(0),
    l2_squares: AtomicU64::new(0),
    l2_groups: AtomicU64::new(0),
    king_moves: AtomicU64::new(0),
};

/// 計測を数えるか。数えると原子的な加算のぶん遅くなるので、環境変数で選ぶ。
pub fn stats_enabled() -> bool {
    static ON: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *ON.get_or_init(|| std::env::var_os("HMWR_RIPPLE_STATS").is_some())
}

/// 計測の数を1行にまとめる（評価1回あたりの平均）。
pub fn report() -> String {
    let e = STATS.evals.load(Ordering::Relaxed).max(1) as f64;
    let per = |a: &AtomicU64| a.load(Ordering::Relaxed) as f64 / e;
    format!(
        "ripple evals {} l1_squares {:.1} l1_flips {:.1} l2_squares {:.1} l2_groups {:.1} king_moves {:.3}",
        e,
        per(&STATS.l1_squares),
        per(&STATS.l1_flips),
        per(&STATS.l2_squares),
        per(&STATS.l2_groups),
        per(&STATS.king_moves)
    )
}

fn l1_sum(qn: &QNet, b: &RippleBoard, s: usize) -> [i32; BITS] {
    let mut rows = [0u16; L1_PER_SQ];
    b.l1_rows(s, &mut rows);
    let mut a = [0i32; BITS];
    for &r in &rows {
        if r != L1_PAD {
            let o = r as usize * BITS;
            add_row(&mut a, &qn.t1[o..o + BITS]);
        }
    }
    a
}

fn king_part(qn: &QNet, b: &RippleBoard, s: usize, acc: &mut [i32; BITS], sign: i32) {
    for kr in b.king_rows(s) {
        if (kr as usize) < KING_ROWS {
            let o = kr as usize * BITS;
            if sign > 0 {
                add_row(acc, &qn.tk[o..o + BITS]);
            } else {
                sub_row(acc, &qn.tk[o..o + BITS]);
            }
        }
    }
}

fn global_rows(qn: &QNet, b: &RippleBoard, g: &mut [i32; GLOBAL], sign: i32) {
    let mut hrows = Vec::with_capacity(40);
    b.hand_rows(&mut hrows);
    for &r in &hrows {
        add_g(
            g,
            &qn.hand[r as usize * GLOBAL..(r as usize + 1) * GLOBAL],
            sign,
        );
    }
    for r in b.ksq_rows() {
        if (r as usize) < KSQ_ROWS {
            add_g(
                g,
                &qn.ksq[r as usize * GLOBAL..(r as usize + 1) * GLOBAL],
                sign,
            );
        }
    }
}

#[inline(always)]
fn readout_row(qn: &QNet, s: usize, j: usize, v: usize) -> &[i32] {
    let o = ((s * GROUPS + j) * 256 + v) * GLOBAL;
    &qn.readout[o..o + GLOBAL]
}

/// 全部を計算し直す（整数）。
pub fn full(qn: &QNet, layers: usize, b: &RippleBoard) -> IncState {
    let mut st = IncState {
        board: b.clone(),
        z1: [[0; BITS]; 81],
        bits1: [0; 81],
        z2: [[0; BITS]; 81],
        bits2: [0; 81],
        global: [0; GLOBAL],
    };
    for s in 0..81 {
        st.z1[s] = l1_sum(qn, b, s);
        st.bits1[s] = binarize(&st.z1[s]);
    }
    if layers >= 2 {
        for s in 0..81 {
            let mut a: [i32; BITS] = qn.c2[s * BITS..(s + 1) * BITS].try_into().unwrap();
            king_part(qn, b, s, &mut a, 1);
            let (f, r) = ((s / 9) as i32, (s % 9) as i32);
            for df in -1..=1 {
                for dr in -1..=1 {
                    let (nf, nr) = (f + df, r + dr);
                    if !(0..9).contains(&nf) || !(0..9).contains(&nr) {
                        continue;
                    }
                    let src = st.bits1[(nf * 9 + nr) as usize];
                    let d = ((df + 1) * 3 + (dr + 1)) as usize;
                    for g in 0..8 {
                        let v = ((src >> (4 * g)) & 15) as usize;
                        if v != 0 {
                            let o = ((d * 8 + g) * 16 + v) * BITS;
                            add_row(&mut a, &qn.t2n[o..o + BITS]);
                        }
                    }
                }
            }
            st.z2[s] = a;
            st.bits2[s] = binarize(&a);
        }
    } else {
        st.bits2 = st.bits1;
    }
    st.global.copy_from_slice(&qn.g0);
    for s in 0..81 {
        for j in 0..GROUPS {
            let v = ((st.bits2[s] >> (j * GROUP_BITS)) & 0xff) as usize;
            add_g(&mut st.global, readout_row(qn, s, j, v), 1);
        }
    }
    global_rows(qn, b, &mut st.global, 1);
    st
}

/// 升の集合（81ビット）。
#[derive(Default, Clone, Copy)]
struct SqSet(u128);

impl SqSet {
    #[inline(always)]
    fn add(&mut self, s: usize) {
        self.0 |= 1u128 << s;
    }
    fn iter(self) -> impl Iterator<Item = usize> {
        let mut m = self.0;
        std::iter::from_fn(move || {
            if m == 0 {
                return None;
            }
            let s = m.trailing_zeros() as usize;
            m &= m - 1;
            Some(s)
        })
    }
}

#[inline(always)]
fn off(sq: usize, df: i32, dr: i32) -> Option<usize> {
    let f = (sq / 9) as i32 + df;
    let r = (sq % 9) as i32 + dr;
    ((0..9).contains(&f) && (0..9).contains(&r)).then_some((f * 9 + r) as usize)
}

/// 升cの駒が変わったとき、層1の入力が変わりうる升を足す。
/// 周囲8升と自分、桂の位置、8方向の線上（両方の盤で駒がある升まで）。
fn affected(c: usize, old: &RippleBoard, new: &RippleBoard, out: &mut SqSet) {
    out.add(c);
    for &(df, dr) in &DIRS {
        let (df, dr) = (i32::from(df), i32::from(dr));
        let mut cur = c;
        while let Some(n) = off(cur, df, dr) {
            out.add(n);
            if old.codes[n] != 0 && new.codes[n] != 0 {
                break;
            }
            cur = n;
        }
    }
    for (df, dr) in [(-1, 2), (1, 2), (1, -2), (-1, -2)] {
        if let Some(n) = off(c, df, dr) {
            out.add(n);
        }
    }
}

/// 前回評価した状態 `st` を、盤 `b` の状態へ直す。
pub fn update(qn: &QNet, layers: usize, st: &mut IncState, b: &RippleBoard) {
    let stats = stats_enabled();
    let old = &st.board;
    let mut changed = SqSet::default();
    for s in 0..81 {
        if old.codes[s] != b.codes[s] {
            changed.add(s);
        }
    }
    let king_moved = old.kings != b.kings;

    // 層1: 入力が変わりうる升を作り直す
    let mut l1 = SqSet::default();
    for c in changed.iter() {
        affected(c, old, b, &mut l1);
    }
    let mut l2_mark = SqSet::default();
    let mut flips = 0u64;
    for s in l1.iter() {
        let z = l1_sum(qn, b, s);
        st.z1[s] = z;
        let nb = binarize(&z);
        let diff = nb ^ st.bits1[s];
        if diff == 0 {
            continue;
        }
        st.bits1[s] = nb;
        if layers < 2 {
            l2_mark.add(s);
            continue;
        }
        flips += u64::from(diff.count_ones());
        // 反転したビットを、見ている層2の升へ伝える。升sは升tから見て位置 d にいる
        let (f, r) = ((s / 9) as i32, (s % 9) as i32);
        for df in -1..=1 {
            for dr in -1..=1 {
                // t = s − (df, dr)。t から見た s の位置は (df, dr)
                let (tf, tr) = (f - df, r - dr);
                if !(0..9).contains(&tf) || !(0..9).contains(&tr) {
                    continue;
                }
                let t = (tf * 9 + tr) as usize;
                let d = ((df + 1) * 3 + (dr + 1)) as usize;
                let mut m = diff;
                while m != 0 {
                    let k = m.trailing_zeros() as usize;
                    m &= m - 1;
                    let o = (k * 9 + d) * BITS;
                    if nb >> k & 1 == 1 {
                        add_row(&mut st.z2[t], &qn.t2[o..o + BITS]);
                    } else {
                        sub_row(&mut st.z2[t], &qn.t2[o..o + BITS]);
                    }
                }
                l2_mark.add(t);
            }
        }
    }

    // 層2: 玉との位置関係の行
    if layers >= 2 {
        if king_moved {
            for s in 0..81 {
                king_part(qn, old, s, &mut st.z2[s], -1);
                king_part(qn, b, s, &mut st.z2[s], 1);
                l2_mark.add(s);
            }
        } else {
            for s in changed.iter() {
                king_part(qn, old, s, &mut st.z2[s], -1);
                king_part(qn, b, s, &mut st.z2[s], 1);
                l2_mark.add(s);
            }
        }
    }

    // 層2の状態と読み出し
    let mut groups = 0u64;
    let mut l2_squares = 0u64;
    for s in l2_mark.iter() {
        l2_squares += 1;
        let nb = if layers >= 2 {
            binarize(&st.z2[s])
        } else {
            st.bits1[s]
        };
        let diff = nb ^ st.bits2[s];
        if diff == 0 {
            continue;
        }
        for j in 0..GROUPS {
            if (diff >> (j * GROUP_BITS)) & 0xff == 0 {
                continue;
            }
            groups += 1;
            let ov = ((st.bits2[s] >> (j * GROUP_BITS)) & 0xff) as usize;
            let nv = ((nb >> (j * GROUP_BITS)) & 0xff) as usize;
            add_g(&mut st.global, readout_row(qn, s, j, ov), -1);
            add_g(&mut st.global, readout_row(qn, s, j, nv), 1);
        }
        st.bits2[s] = nb;
    }

    // 持ち駒と玉の升
    if old.hands != b.hands || king_moved {
        let old = old.clone();
        global_rows(qn, &old, &mut st.global, -1);
        global_rows(qn, b, &mut st.global, 1);
    }
    if stats {
        STATS.evals.fetch_add(1, Ordering::Relaxed);
        STATS
            .l1_squares
            .fetch_add(u64::from(l1.0.count_ones()), Ordering::Relaxed);
        STATS.l1_flips.fetch_add(flips, Ordering::Relaxed);
        STATS.l2_squares.fetch_add(l2_squares, Ordering::Relaxed);
        STATS.l2_groups.fetch_add(groups, Ordering::Relaxed);
        STATS
            .king_moves
            .fetch_add(u64::from(king_moved), Ordering::Relaxed);
    }
    st.board = b.clone();
}

/// 後段と駒の点数の近道。`RippleNet::head` と同じ値を、転置した重みで速く計算する
/// （足す順が違うので、浮動小数の丸めのぶんだけずれうる）。
#[allow(clippy::needless_range_loop)]
pub fn head(qn: &QNet, net: &RippleNet, st: &IncState) -> f32 {
    let b = &st.board;
    let half = GLOBAL / 2;
    let (first, second) = if b.stm == Color::Black {
        (0, half)
    } else {
        (half, 0)
    };
    let mut h1: [f32; H1] = net.b1[..H1].try_into().unwrap();
    for i in 0..GLOBAL {
        let src = if i < half {
            first + i
        } else {
            second + i - half
        };
        let x = (st.global[src] as f32 / S_GLOBAL).clamp(0.0, 1.0);
        if x == 0.0 {
            continue;
        }
        let w = &qn.w1t[i];
        for o in 0..H1 {
            h1[o] += w[o] * x;
        }
    }
    let mut h2: [f32; H2] = net.b2[..H2].try_into().unwrap();
    for i in 0..H1 {
        let x = h1[i].clamp(0.0, 1.0);
        let w = &qn.w2t[i];
        for o in 0..H2 {
            h2[o] += w[o] * x;
        }
    }
    let mut out = net.bo;
    for o in 0..H2 {
        out += net.wo[o] * h2[o].clamp(0.0, 1.0);
    }
    let mut p = 0f32;
    for s in 0..81 {
        p += net.psqt_board[s * PIECE_CODES + b.codes[s] as usize];
    }
    b.for_hand_rows(|r| p += net.psqt_hand[r]);
    if b.stm == Color::Black {
        out + p
    } else {
        out - p
    }
}

/// 全体の合計を浮動小数へ戻す（後段へ渡す）。
pub fn global_f32(st: &IncState) -> [f32; GLOBAL] {
    st.global.map(|x| x as f32 / S_GLOBAL)
}

#[cfg(test)]
mod tests {
    use super::*;
    use himawari_core::{MoveList, Position, generate_legal};

    fn eq(a: &IncState, b: &IncState) -> bool {
        a.z1 == b.z1
            && a.bits1 == b.bits1
            && a.z2 == b.z2
            && a.bits2 == b.bits2
            && a.global == b.global
    }

    /// 乱数の手順で進め戻しながら、ときどき兄弟や遠い局面へ飛んで差分で直し、全計算と一致させる。
    #[test]
    fn incremental_matches_full() {
        for layers in [1, 2] {
            let net = RippleNet::random_symmetric(11, layers);
            let qn = QNet::new(&net);
            let mut seed = 0x9E3779B97F4A7C15u64;
            let mut rnd = move || {
                seed ^= seed << 13;
                seed ^= seed >> 7;
                seed ^= seed << 17;
                seed
            };
            let mut checked = 0;
            for _ in 0..20 {
                let mut pos = Position::from_sfen(himawari_core::SFEN_STARTPOS).unwrap();
                let mut st = full(&qn, layers, &RippleBoard::from_position(&pos));
                let mut stack = Vec::new();
                for _ in 0..150 {
                    let mut list = MoveList::default();
                    generate_legal(&pos, true, &mut list);
                    if list.is_empty() {
                        break;
                    }
                    if !stack.is_empty() && rnd() % 4 == 0 {
                        let m = stack.pop().unwrap();
                        pos.undo_move(m);
                    } else {
                        let m = list.as_slice()[(rnd() % list.len() as u64) as usize];
                        pos.do_move(m);
                        stack.push(m);
                    }
                    // 評価を飛ばす局面も混ぜ、複数手ぶんの差をまとめて直す
                    if rnd() % 3 == 0 {
                        continue;
                    }
                    let b = RippleBoard::from_position(&pos);
                    update(&qn, layers, &mut st, &b);
                    let f = full(&qn, layers, &b);
                    assert!(
                        eq(&st, &f),
                        "層{layers}: 差分と全計算が一致しない: {}",
                        pos.to_sfen()
                    );
                    checked += 1;
                }
            }
            assert!(checked > 500);
        }
    }
}
