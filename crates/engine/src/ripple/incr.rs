//! 波紋ネットの差分計算（整数）。
//!
//! NNUEの遅延方式と同じく、探索の進め戻しでは深さごとに盤だけを積み、評価のときに計算済みの
//! 深さから1手ずつ差分で進める（`RippleStack`）。手を戻すときは、その手で書き換えた値を
//! 書き戻す（`Journal`）。1手の差分は、駒の変わった升から、変わった行だけを足し引きする。
//!
//! - 層1は、升ごとに利きの枠12個の中身を覚えておき、周り・自分・利きの枠のうち変わった行だけ直す
//! - 反転した層1のビットは、見ている層2の升（多くて9升）の合計へ表2の行を足し引きする
//! - 玉の行は、駒か区分が変わった升だけ直す
//! - 変わった層2の部分状態ごとに、読み出し表の古い行を引き新しい行を足す
//! - 持ち駒・玉の升・駒の点数の近道も、変わった行だけ直す
//!
//! 評価1回あたりに進める手数は平均約1.25手で、前回評価した局面との差で直す方式
//! （駒の変わった升が約3.8升、約2手ぶん）より少ない。
//!
//! 合計は整数で持つ。足し引きの順で結果が変わらないので、全計算（`full`）と1の位まで一致する。

use std::sync::atomic::{AtomicU64, Ordering};

use super::features::*;
use super::{BITS, GLOBAL, GROUP_BITS, GROUPS, H1, H2, RippleBoard, RippleNet};
use himawari_core::{Color, DirtyPiece, Piece, Square};

/// 駒の点数の近道の刻み。
const S_PSQT: f32 = 65536.0;

/// 整数へ丸めた表。
///
/// 升の層の表は i32 で細かく刻む。和が0の近くに集まる網（変化を抑えて学習した網など）では、
/// 1/16384 の刻みでも局面あたり層2で十数ビットが浮動小数の計算と食い違った。
/// 読み出しの表は2値化しないので i16 にして、読み込む量を半分にする。
pub struct QNet {
    /// 読み出し・持ち駒・玉の升の表の刻み。
    s_global: f32,
    t1: Vec<i32>,  // [L1_ROWS][BITS]
    t2: Vec<i32>,  // [BITS][9][BITS]
    t2n: Vec<i32>, // [9][8][16][BITS]（全計算だけで使う）
    c2: Vec<i32>,  // [81][BITS]
    tk: Vec<i32>,  // [KING_ROWS][BITS]
    /// 読み出し表 [81][GROUPS][256][GLOBAL]。`readout_bits` があるときは空
    readout: Vec<i16>,
    /// 読み出しがビットごとの行の和になっている網（`--readout bits` で学習した網）の、
    /// ビットごとの行 [81][BITS][GLOBAL]。層2のビットが1つ反転するたびに1行だけ足し引きする。
    /// 21MB の表を引かずに済み、表はキャッシュに載る
    readout_bits: Option<Vec<i16>>,
    hand: Vec<i32>,
    ksq: Vec<i32>,
    g0: Vec<i32>,
    psqt_board: Vec<i32>,
    psqt_hand: Vec<i32>,
    /// 後段の重みを転置したもの（出力を内側に回してベクトル化する）
    w1t: Vec<[f32; H1]>,
    w2t: Vec<[f32; H2]>,
}

fn q32(v: &[f32], s: f32) -> Vec<i32> {
    v.iter().map(|&x| (x * s).round() as i32).collect()
}

/// i16 に収まらない値があれば None。
fn q16(v: &[f32], s: f32) -> Option<Vec<i16>> {
    v.iter()
        .map(|&x| i16::try_from((x * s).round() as i32).ok())
        .collect()
}

/// 表の値が i16 に収まる最大の2のべき乗の刻み（上限 2^16）。収まらなければ None。
fn i16_scale(tables: &[&[f32]]) -> Option<f32> {
    let m = tables
        .iter()
        .flat_map(|t| t.iter())
        .fold(0f32, |a, &x| a.max(x.abs()));
    let mut s = 65536f32;
    while s >= 1.0 {
        if (m * s).round() <= 32767.0 {
            return Some(s);
        }
        s /= 2.0;
    }
    None
}

/// 読み出し表がビットごとの行の和（`R[s][j][v] = Σ_i bit_i(v) × R[s][j][1<<i]`）なら、
/// ビットごとの行 [81][BITS][GLOBAL] を返す。浮動小数の丸めのぶん（1e-4）までのずれは許す。
fn readout_bit_rows(readout: &[f32]) -> Option<Vec<f32>> {
    let row = |s: usize, j: usize, v: usize| {
        let o = ((s * GROUPS + j) * 256 + v) * GLOBAL;
        &readout[o..o + GLOBAL]
    };
    let mut out = Vec::with_capacity(81 * BITS * GLOBAL);
    for s in 0..81 {
        for j in 0..GROUPS {
            for i in 0..GROUP_BITS {
                out.extend_from_slice(row(s, j, 1 << i));
            }
        }
    }
    for s in 0..81 {
        for j in 0..GROUPS {
            for v in 0..256 {
                let r = row(s, j, v);
                for n in 0..GLOBAL {
                    let mut sum = 0f32;
                    for i in 0..GROUP_BITS {
                        if v >> i & 1 == 1 {
                            sum += out[((s * BITS) + j * GROUP_BITS + i) * GLOBAL + n];
                        }
                    }
                    if (r[n] - sum).abs() > 1e-4 {
                        return None;
                    }
                }
            }
        }
    }
    Some(out)
}

/// 升の層の刻み。層2の和は c2・玉の行2本・表2の行 9×32 本の和なので、行の最大値の
/// 300倍が i32 に収まる最大の2のべき乗（上限 2^24）にする。
fn layer_scale(tables: &[&[f32]]) -> f32 {
    let m = tables
        .iter()
        .flat_map(|t| t.iter())
        .fold(0f32, |a, &x| a.max(x.abs()))
        .max(1e-6);
    let mut s = (1u32 << 24) as f32;
    while s > 1.0 && m * s * 300.0 > i32::MAX as f32 {
        s /= 2.0;
    }
    s
}

impl QNet {
    /// 表が i16 に収まらない網では None（呼び手は浮動小数の全計算へ戻る）。
    pub fn new(net: &RippleNet) -> Option<QNet> {
        let s_layer = layer_scale(&[&net.t1, &net.t2, &net.tk, &net.c2]);
        let bit_rows = readout_bit_rows(&net.readout);
        let s_global = match &bit_rows {
            Some(r) => i16_scale(&[r])?,
            None => i16_scale(&[&net.readout])?,
        };
        let (sl, sg) = (s_layer, s_global);
        let t2 = q32(&net.t2, sl);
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
        Some(QNet {
            s_global,
            t1: q32(&net.t1, sl),
            t2: q32(&net.t2, sl),
            t2n,
            c2: q32(&net.c2, sl),
            tk: q32(&net.tk, sl),
            readout: if bit_rows.is_some() {
                Vec::new()
            } else {
                q16(&net.readout, sg)?
            },
            readout_bits: match &bit_rows {
                Some(r) => Some(q16(r, sg)?),
                None => None,
            },
            hand: q32(&net.hand, sg),
            ksq: q32(&net.ksq, sg),
            g0: q32(&net.g0, sg),
            psqt_board: q32(&net.psqt_board, S_PSQT),
            psqt_hand: q32(&net.psqt_hand, S_PSQT),
            w1t: (0..GLOBAL)
                .map(|i| std::array::from_fn(|o| net.w1[o * GLOBAL + i]))
                .collect(),
            w2t: (0..H1)
                .map(|i| std::array::from_fn(|o| net.w2[o * H1 + i]))
                .collect(),
        })
    }
}

#[inline(always)]
fn add_row<T: Copy + Into<i32>, const N: usize>(acc: &mut [i32; N], w: &[T]) {
    let w: &[T; N] = w.try_into().unwrap();
    for n in 0..N {
        acc[n] += w[n].into();
    }
}

#[inline(always)]
fn sub_row<T: Copy + Into<i32>, const N: usize>(acc: &mut [i32; N], w: &[T]) {
    let w: &[T; N] = w.try_into().unwrap();
    for n in 0..N {
        acc[n] -= w[n].into();
    }
}

/// 古い行を引き、新しい行を足す（1回の読み書きで済ませる）。
#[inline(always)]
fn swap_row<T: Copy + Into<i32>, const N: usize>(acc: &mut [i32; N], old: &[T], new: &[T]) {
    let o: &[T; N] = old.try_into().unwrap();
    let w: &[T; N] = new.try_into().unwrap();
    for n in 0..N {
        acc[n] += w[n].into() - o[n].into();
    }
}

#[inline(always)]
fn add32<const N: usize>(acc: &mut [i32; N], w: &[i32], sign: i32) {
    let w: &[i32; N] = w.try_into().unwrap();
    for n in 0..N {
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
    /// [升][枠] 利きの枠の中身（`RippleBoard::effect_slots`）。変わった枠だけ足し引きするのに使う
    slots: [[u8; SLOTS]; 81],
    z1: [[i32; BITS]; 81],
    pub bits1: [u32; 81],
    z2: [[i32; BITS]; 81],
    pub bits2: [u32; 81],
    pub global: [i32; GLOBAL],
    /// 駒の点数の近道（先手から見た値、刻み `S_PSQT`）
    psq: i32,
    /// 駒のある升（81ビット）
    occ: u128,
    /// 読み出し表の行の付け替えを集める作業場所（中身は評価ごとに捨てる）
    rows: RowList,
}

/// 計測の数（設計書 第11章）。全スレッドの合計。
pub struct Stats {
    pub evals: AtomicU64,
    /// 1手ぶんの差分の回数（以下の数はこの回数あたりで表す）
    pub steps: AtomicU64,
    pub fwd: AtomicU64,
    pub changed: AtomicU64,
    pub l1_squares: AtomicU64,
    pub l1_flips: AtomicU64,
    pub l2_squares: AtomicU64,
    pub l2_groups: AtomicU64,
    pub king_moves: AtomicU64,
}

pub static STATS: Stats = Stats {
    evals: AtomicU64::new(0),
    steps: AtomicU64::new(0),
    fwd: AtomicU64::new(0),
    changed: AtomicU64::new(0),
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

/// 計測の数を1行にまとめる。fwd は評価1回あたり、ほかは1手ぶんの差分1回あたりの平均。
pub fn report() -> String {
    let e = STATS.evals.load(Ordering::Relaxed).max(1) as f64;
    let n = STATS.steps.load(Ordering::Relaxed).max(1) as f64;
    let per = |a: &AtomicU64| a.load(Ordering::Relaxed) as f64 / n;
    format!(
        "ripple evals {} steps {} fwd {:.2} changed {:.2} l1_squares {:.1} l1_flips {:.1} l2_squares {:.1} l2_groups {:.1} king_moves {:.3}",
        e,
        n,
        STATS.fwd.load(Ordering::Relaxed) as f64 / e,
        per(&STATS.changed),
        per(&STATS.l1_squares),
        per(&STATS.l1_flips),
        per(&STATS.l2_squares),
        per(&STATS.l2_groups),
        per(&STATS.king_moves)
    )
}

#[inline(always)]
fn t1_row(qn: &QNet, r: usize) -> &[i32] {
    &qn.t1[r * BITS..(r + 1) * BITS]
}

#[inline(always)]
fn tk_row(qn: &QNet, r: usize) -> &[i32] {
    &qn.tk[r * BITS..(r + 1) * BITS]
}

#[inline(always)]
fn readout_bit_row(rb: &[i16], s: usize, k: usize) -> &[i16] {
    let o = (s * BITS + k) * GLOBAL;
    &rb[o..o + GLOBAL]
}

#[inline(always)]
fn readout_row(qn: &QNet, s: usize, j: usize, v: usize) -> &[i16] {
    let o = ((s * GROUPS + j) * 256 + v) * GLOBAL;
    &qn.readout[o..o + GLOBAL]
}

/// 玉の行の番号。玉がいなければ None。
#[inline(always)]
fn king_row(c: usize, code: u8, s: usize, k: u8) -> Option<usize> {
    (k < 81).then(|| {
        (c * PIECE_CODES + code as usize) * KING_REGIONS + geo().region[s][k as usize] as usize
    })
}

fn l1_sum(qn: &QNet, b: &RippleBoard, s: usize) -> [i32; BITS] {
    let mut rows = [0u16; L1_PER_SQ];
    b.l1_rows(s, &mut rows);
    let mut a = [0i32; BITS];
    for &r in &rows {
        if r != L1_PAD {
            add_row(&mut a, t1_row(qn, r as usize));
        }
    }
    a
}

/// 持ち駒の行。「何枚目か」の行を、持っている枚数ぶん全部立てる。
fn hand_row_range(c: usize, k: usize, n: u8) -> std::ops::Range<usize> {
    let base = c * HAND_PER_COLOR + HAND_MAX[..k].iter().sum::<usize>();
    base..base + (n as usize).min(HAND_MAX[k])
}

fn occupancy(b: &RippleBoard) -> u128 {
    let mut m = 0u128;
    for (s, &c) in b.codes.iter().enumerate() {
        m |= u128::from(c != 0) << s;
    }
    m
}

/// 集合 `bits`（方向dの線の上の升）のうち、線の根元に最も近い升。方向4〜7は升の番号が増える向き。
#[inline(always)]
fn nearest(bits: u128, d: usize) -> usize {
    if d >= 4 {
        bits.trailing_zeros() as usize
    } else {
        127 - bits.leading_zeros() as usize
    }
}

/// 全部を計算し直す（整数）。
pub fn full(qn: &QNet, layers: usize, b: &RippleBoard) -> IncState {
    let mut st = IncState {
        board: b.clone(),
        slots: std::array::from_fn(|s| b.effect_slots(s)),
        z1: [[0; BITS]; 81],
        bits1: [0; 81],
        z2: [[0; BITS]; 81],
        bits2: [0; 81],
        global: [0; GLOBAL],
        psq: 0,
        occ: occupancy(b),
        rows: RowList::default(),
    };
    for s in 0..81 {
        st.z1[s] = l1_sum(qn, b, s);
        st.bits1[s] = binarize(&st.z1[s]);
    }
    if layers >= 2 {
        for s in 0..81 {
            let mut a: [i32; BITS] = qn.c2[s * BITS..(s + 1) * BITS].try_into().unwrap();
            for c in 0..2 {
                if let Some(r) = king_row(c, b.codes[s], s, b.kings[c]) {
                    add_row(&mut a, tk_row(qn, r));
                }
            }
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
                            add32(&mut a, &qn.t2n[o..o + BITS], 1);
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
        if let Some(rb) = &qn.readout_bits {
            let mut m = st.bits2[s];
            while m != 0 {
                let k = m.trailing_zeros() as usize;
                m &= m - 1;
                add_row(&mut st.global, readout_bit_row(rb, s, k));
            }
        } else {
            for j in 0..GROUPS {
                let v = ((st.bits2[s] >> (j * GROUP_BITS)) & 0xff) as usize;
                add_row(&mut st.global, readout_row(qn, s, j, v));
            }
        }
        st.psq += qn.psqt_board[s * PIECE_CODES + b.codes[s] as usize];
    }
    for c in 0..2 {
        for k in 0..7 {
            for r in hand_row_range(c, k, b.hands[c][k]) {
                add32(&mut st.global, &qn.hand[r * GLOBAL..(r + 1) * GLOBAL], 1);
                st.psq += qn.psqt_hand[r];
            }
        }
    }
    for r in b.ksq_rows() {
        if (r as usize) < KSQ_ROWS {
            let r = r as usize;
            add32(&mut st.global, &qn.ksq[r * GLOBAL..(r + 1) * GLOBAL], 1);
        }
    }
    st
}

/// 升の集合（81ビット）。
#[derive(Default, Clone, Copy, PartialEq, Eq, Debug)]
pub struct SqSet(u128);

impl SqSet {
    pub const ALL: SqSet = SqSet((1u128 << 81) - 1);

    #[inline(always)]
    fn add(&mut self, s: usize) {
        self.0 |= 1u128 << s;
    }
    #[inline(always)]
    fn has(self, s: usize) -> bool {
        self.0 >> s & 1 == 1
    }
    #[inline(always)]
    fn is_empty(self) -> bool {
        self.0 == 0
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

/// 層1の合計を、変わった行だけ足し引きして直す。触った升を返す。
///
/// 升cの駒が変わると、変わりうる行は次の3種に限られる。
/// - c自身の「自分」の行
/// - 周り8升それぞれの、cを指す「周り」の行
/// - cを通る8方向の線上の升の、cの側を向いた枠と、cを狙える桂の枠
///
/// 線は両方の盤で駒がある升で止める。その先の升からは、手前の駒しか見えない。
/// 利きの枠を1つ直す。新しい中身が覚えている中身と同じなら何もせず偽を返す。
#[inline(always)]
fn fix_slot(qn: &QNet, st: &mut IncState, jr: &mut Journal, t: usize, k: usize, nc: u8) -> bool {
    let oc = st.slots[t][k];
    if nc == oc {
        return false;
    }
    jr.z1(st, t);
    st.slots[t][k] = nc;
    let row = |code: u8| L1_EFFECT + k * PIECE_CODES + code as usize;
    match (oc, nc) {
        (0, _) => add_row(&mut st.z1[t], t1_row(qn, row(nc))),
        (_, 0) => sub_row(&mut st.z1[t], t1_row(qn, row(oc))),
        _ => swap_row(&mut st.z1[t], t1_row(qn, row(oc)), t1_row(qn, row(nc))),
    }
    true
}

fn l1_delta(
    qn: &QNet,
    st: &mut IncState,
    jr: &mut Journal,
    old: &RippleBoard,
    b: &RippleBoard,
    changed: SqSet,
    occ_new: u128,
) -> SqSet {
    let g = geo();
    let mut touched = SqSet::default();
    let both = st.occ & occ_new;
    for c in changed.iter() {
        let (o, n) = (old.codes[c] as usize, b.codes[c] as usize);
        jr.z1(st, c);
        swap_row(
            &mut st.z1[c],
            t1_row(qn, L1_SELF + c * PIECE_CODES + o),
            t1_row(qn, L1_SELF + c * PIECE_CODES + n),
        );
        touched.add(c);
        for d in 0..8 {
            // 升tから方向dの隣がc。tはcから見て逆向き（7−d）の隣
            let t = g.neigh[c][7 - d] as usize;
            if t < 81 {
                jr.z1(st, t);
                swap_row(
                    &mut st.z1[t],
                    t1_row(qn, L1_NEIGHBOR + d * 30 + o),
                    t1_row(qn, L1_NEIGHBOR + d * 30 + n),
                );
                touched.add(t);
            }
            // 方向dの線上の升は、逆向き（k = 7−d）の枠でcの側を見る。両方の盤で駒がある
            // 最初の升までを直す。その先の升からは、手前の駒しか見えない
            let ray = g.ray_bb[c][d];
            let stop = both & ray;
            let span = if stop == 0 {
                ray
            } else {
                ray & !g.ray_bb[nearest(stop, d)][d]
            };
            let k = 7 - d;
            let mut m = span;
            while m != 0 {
                let t = m.trailing_zeros() as usize;
                m &= m - 1;
                // tから方向kに最初に見える駒（新しい盤）
                let seen = occ_new & g.ray_bb[t][k];
                let nc = if seen == 0 {
                    0
                } else {
                    let p = nearest(seen, k);
                    let code = b.codes[p];
                    let far = p != g.neigh[t][k] as usize;
                    if g.attacks[code as usize][k][usize::from(far)] {
                        code
                    } else {
                        0
                    }
                };
                if fix_slot(qn, st, jr, t, k, nc) {
                    touched.add(t);
                }
            }
        }
        for kk in 0..4 {
            let t = g.knight_targets[c][kk] as usize;
            if t < 81 {
                let nc = b.slot_code_in(g, t, 8 + kk);
                if fix_slot(qn, st, jr, t, 8 + kk, nc) {
                    touched.add(t);
                }
            }
        }
    }
    touched
}

/// 前回評価した状態 `st` を、盤 `b` の状態へ直す。盤の全升を比べる。
pub fn update(qn: &QNet, layers: usize, st: &mut IncState, b: &RippleBoard) {
    update_from(qn, layers, st, b, SqSet::ALL);
}

/// 全体の合計へ足す行と引く行（読み出しの表の中の位置）。評価ごとに使い回す作業場所。
#[derive(Clone, Default)]
struct RowList {
    add: Vec<u32>,
    sub: Vec<u32>,
}

/// 全体の合計へ行をまとめて足し引きする。合計を32本ずつレジスタに置いたまま全部の行を
/// 足し、書き戻すのは1回で済ませる（行ごとに128本の合計を読み書きすると、それが律速になる）。
#[inline(always)]
fn apply_rows(acc: &mut [i32; GLOBAL], table: &[i16], rows: &RowList) {
    const C: usize = 32;
    for c in 0..GLOBAL / C {
        let mut a: [i32; C] = acc[c * C..(c + 1) * C].try_into().unwrap();
        for &o in &rows.add {
            add_row(&mut a, &table[o as usize + c * C..o as usize + (c + 1) * C]);
        }
        for &o in &rows.sub {
            sub_row(&mut a, &table[o as usize + c * C..o as usize + (c + 1) * C]);
        }
        acc[c * C..(c + 1) * C].copy_from_slice(&a);
    }
}

/// 層1の触った升を2値化し直し、反転したビットを見ている層2の升（多くて9升）へ伝える。
/// 層2の合計が変わりうる升を返す。層が1つなら、層1の状態が変わった升を返す。
#[inline]
fn propagate_l1(
    qn: &QNet,
    layers: usize,
    st: &mut IncState,
    jr: &mut Journal,
    l1: SqSet,
    flips: &mut u64,
) -> SqSet {
    let mut l2_mark = SqSet::default();
    for s in l1.iter() {
        let nb = binarize(&st.z1[s]);
        let diff = nb ^ st.bits1[s];
        if diff == 0 {
            continue;
        }
        st.bits1[s] = nb;
        if layers < 2 {
            l2_mark.add(s);
            continue;
        }
        *flips += u64::from(diff.count_ones());
        // 升sは升tから見て位置 d にいる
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
                jr.z2(st, t);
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
    l2_mark
}

/// 層2の玉との位置関係の行。駒の変わった升と、玉が動いた色で区分の変わった升だけ直す。
#[inline]
#[allow(clippy::needless_range_loop)]
#[allow(clippy::too_many_arguments)]
fn king_delta(
    qn: &QNet,
    st: &mut IncState,
    jr: &mut Journal,
    old: &RippleBoard,
    b: &RippleBoard,
    changed: SqSet,
    king_moved: [bool; 2],
    l2_mark: &mut SqSet,
) {
    for s in changed.iter() {
        jr.z2(st, s);
        for c in 0..2 {
            let ro = king_row(c, old.codes[s], s, old.kings[c]);
            let rn = king_row(c, b.codes[s], s, b.kings[c]);
            match (ro, rn) {
                (Some(o), Some(n)) => swap_row(&mut st.z2[s], tk_row(qn, o), tk_row(qn, n)),
                (Some(o), None) => sub_row(&mut st.z2[s], tk_row(qn, o)),
                (None, Some(n)) => add_row(&mut st.z2[s], tk_row(qn, n)),
                (None, None) => {}
            }
        }
        l2_mark.add(s);
    }
    let region = &geo().region;
    for c in 0..2 {
        if !king_moved[c] {
            continue;
        }
        let (k0, k1) = (old.kings[c] as usize, b.kings[c] as usize);
        for s in 0..81 {
            if changed.has(s) {
                continue;
            }
            let code = b.codes[s];
            if k0 < 81 && k1 < 81 {
                if region[s][k0] == region[s][k1] {
                    continue;
                }
                jr.z2(st, s);
                let base = (c * PIECE_CODES + code as usize) * KING_REGIONS;
                swap_row(
                    &mut st.z2[s],
                    tk_row(qn, base + region[s][k0] as usize),
                    tk_row(qn, base + region[s][k1] as usize),
                );
            } else {
                jr.z2(st, s);
                if let Some(o) = king_row(c, code, s, k0 as u8) {
                    sub_row(&mut st.z2[s], tk_row(qn, o));
                }
                if let Some(n) = king_row(c, code, s, k1 as u8) {
                    add_row(&mut st.z2[s], tk_row(qn, n));
                }
            }
            l2_mark.add(s);
        }
    }
}

/// 層2の状態を2値化し直し、全体の合計を直す。読み出しがビットごとの行の和なら反転した
/// ビットごとに1行、そうでなければ変わった部分状態ごとに古い行と新しい行を足し引きする。
/// 2値化し直した升の数と、付け替えた行の組の数を返す。
#[inline]
fn readout_delta(
    qn: &QNet,
    layers: usize,
    st: &mut IncState,
    jr: &mut Journal,
    l2_mark: SqSet,
) -> (u64, u64) {
    let mut rows = std::mem::take(&mut st.rows);
    rows.add.clear();
    rows.sub.clear();
    let mut l2_squares = 0u64;
    let mut changes = 0u64;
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
        if qn.readout_bits.is_some() {
            // ビットごとの行: 反転した層2のビットごとに1行だけ足し引きする
            let mut m = diff;
            while m != 0 {
                let k = m.trailing_zeros() as usize;
                m &= m - 1;
                let o = ((s * BITS + k) * GLOBAL) as u32;
                if nb >> k & 1 == 1 {
                    rows.add.push(o);
                } else {
                    rows.sub.push(o);
                }
                changes += 1;
            }
        } else {
            // 部分状態ごとの表: 古い行を引き新しい行を足す。表は大きいので先読みする
            for j in 0..GROUPS {
                if (diff >> (j * GROUP_BITS)) & 0xff == 0 {
                    continue;
                }
                let old = ((st.bits2[s] >> (j * GROUP_BITS)) & 0xff) as usize;
                let new = ((nb >> (j * GROUP_BITS)) & 0xff) as usize;
                for (v, list) in [(old, &mut rows.sub), (new, &mut rows.add)] {
                    let o = ((s * GROUPS + j) * 256 + v) * GLOBAL;
                    for off in (0..GLOBAL).step_by(64) {
                        crate::prefetch::line(qn.readout[o + off..].as_ptr());
                    }
                    list.push(o as u32);
                }
                changes += 1;
            }
        }
        jr.z2(st, s);
        st.bits2[s] = nb;
    }
    if changes > 0 {
        jr.global(st);
        let table = qn.readout_bits.as_deref().unwrap_or(&qn.readout);
        apply_rows(&mut st.global, table, &rows);
    }
    st.rows = rows;
    (l2_squares, changes)
}

/// 持ち駒と玉の升の行。持ち駒は枚数の変わった駒種の「何枚目か」の行だけ足し引きする。
#[inline]
#[allow(clippy::needless_range_loop)]
fn global_delta(
    qn: &QNet,
    st: &mut IncState,
    jr: &mut Journal,
    old: &RippleBoard,
    b: &RippleBoard,
    king_moved: [bool; 2],
) {
    if old.hands != b.hands || king_moved[0] || king_moved[1] {
        jr.global(st);
    }
    if old.hands != b.hands {
        for c in 0..2 {
            for k in 0..7 {
                let (o, n) = (old.hands[c][k], b.hands[c][k]);
                if o == n {
                    continue;
                }
                let (lo, hi, sign) = if n > o { (o, n, 1) } else { (n, o, -1) };
                let full = hand_row_range(c, k, hi);
                for r in full.start + (lo as usize).min(HAND_MAX[k])..full.end {
                    add32(&mut st.global, &qn.hand[r * GLOBAL..(r + 1) * GLOBAL], sign);
                    st.psq += sign * qn.psqt_hand[r];
                }
            }
        }
    }
    for c in 0..2 {
        if !king_moved[c] {
            continue;
        }
        for (k, sign) in [(old.kings[c], -1), (b.kings[c], 1)] {
            if k < 81 {
                let r = c * 81 + k as usize;
                add32(&mut st.global, &qn.ksq[r * GLOBAL..(r + 1) * GLOBAL], sign);
            }
        }
    }
}

/// 前回評価した状態 `st` を、盤 `b` の状態へ直す。駒が変わりうる升は `cand` に限る。
pub fn update_from(qn: &QNet, layers: usize, st: &mut IncState, b: &RippleBoard, cand: SqSet) {
    update_j(qn, layers, st, &mut Journal::default(), b, cand);
}

/// `update_from` の、書き換える前の値を `jr` に残す版（`jr` が有効なとき）。
fn update_j(
    qn: &QNet,
    layers: usize,
    st: &mut IncState,
    jr: &mut Journal,
    b: &RippleBoard,
    cand: SqSet,
) {
    let stats = stats_enabled();
    let mut changed = SqSet::default();
    for s in cand.iter() {
        if st.board.codes[s] != b.codes[s] {
            changed.add(s);
        }
    }
    let king_moved = [
        st.board.kings[0] != b.kings[0],
        st.board.kings[1] != b.kings[1],
    ];
    if changed.is_empty() && !king_moved[0] && !king_moved[1] && st.board.hands == b.hands {
        st.board.stm = b.stm;
        if stats {
            STATS.steps.fetch_add(1, Ordering::Relaxed);
        }
        return;
    }
    let old = st.board.clone();
    let old = &old;

    let mut occ_new = st.occ;
    for c in changed.iter() {
        st.psq += qn.psqt_board[c * PIECE_CODES + b.codes[c] as usize]
            - qn.psqt_board[c * PIECE_CODES + old.codes[c] as usize];
        occ_new = occ_new & !(1u128 << c) | u128::from(b.codes[c] != 0) << c;
    }
    let l1 = l1_delta(qn, st, jr, old, b, changed, occ_new);
    st.occ = occ_new;
    let mut flips = 0u64;
    let mut l2_mark = propagate_l1(qn, layers, st, jr, l1, &mut flips);
    if layers >= 2 {
        king_delta(qn, st, jr, old, b, changed, king_moved, &mut l2_mark);
    }
    let (l2_squares, groups) = readout_delta(qn, layers, st, jr, l2_mark);
    global_delta(qn, st, jr, old, b, king_moved);
    if stats {
        STATS.steps.fetch_add(1, Ordering::Relaxed);
        STATS
            .changed
            .fetch_add(u64::from(changed.0.count_ones()), Ordering::Relaxed);
        STATS
            .l1_squares
            .fetch_add(u64::from(l1.0.count_ones()), Ordering::Relaxed);
        STATS.l1_flips.fetch_add(flips, Ordering::Relaxed);
        STATS.l2_squares.fetch_add(l2_squares, Ordering::Relaxed);
        STATS.l2_groups.fetch_add(groups, Ordering::Relaxed);
        STATS
            .king_moves
            .fetch_add(u64::from(king_moved[0] || king_moved[1]), Ordering::Relaxed);
    }
    st.board = b.clone();
}

/// 持ち駒の駒種（`PieceType` の番号）から `HAND_KINDS` の添字。
const HAND_INDEX: [u8; 16] = {
    let mut t = [0u8; 16];
    t[10] = 0; // 歩
    t[11] = 1; // 香
    t[12] = 2; // 桂
    t[13] = 3; // 銀
    t[9] = 4; // 金
    t[14] = 5; // 角
    t[15] = 6; // 飛
    t
};

#[inline(always)]
fn hand_index(pc: Piece) -> usize {
    HAND_INDEX[pc.piece_type().0 as usize] as usize
}

/// 1手ぶんの書き換えの記録。手を戻すとき、書き換える前の値を書き戻す。
#[derive(Clone, Copy)]
struct L1Rec {
    s: u8,
    bits: u32,
    slots: [u8; SLOTS],
    z: [i32; BITS],
}

#[derive(Clone, Copy)]
struct L2Rec {
    s: u8,
    bits: u32,
    z: [i32; BITS],
}

/// 1手ぶんの記録の始まりと、升ごとでない値。
#[derive(Clone)]
struct Mark {
    l1: usize,
    l2: usize,
    /// 全体の合計を残したか
    global: bool,
    board: RippleBoard,
    psq: i32,
    occ: u128,
}

/// 書き換えの記録。`on` が偽なら何も残さない（全計算への合わせ込みやテストで使う）。
#[derive(Default)]
pub struct Journal {
    on: bool,
    l1: Vec<L1Rec>,
    l2: Vec<L2Rec>,
    globals: Vec<[i32; GLOBAL]>,
    marks: Vec<Mark>,
    /// この手で既に残した升
    saved1: SqSet,
    saved2: SqSet,
}

impl Journal {
    fn begin(&mut self, st: &IncState) {
        self.on = true;
        self.saved1 = SqSet::default();
        self.saved2 = SqSet::default();
        self.marks.push(Mark {
            l1: self.l1.len(),
            l2: self.l2.len(),
            global: false,
            board: st.board.clone(),
            psq: st.psq,
            occ: st.occ,
        });
    }

    /// 升sの層1を書き換える前に呼ぶ。
    #[inline(always)]
    fn z1(&mut self, st: &IncState, s: usize) {
        if self.on && !self.saved1.has(s) {
            self.saved1.add(s);
            self.l1.push(L1Rec {
                s: s as u8,
                bits: st.bits1[s],
                slots: st.slots[s],
                z: st.z1[s],
            });
        }
    }

    /// 升sの層2を書き換える前に呼ぶ。
    #[inline(always)]
    fn z2(&mut self, st: &IncState, s: usize) {
        if self.on && !self.saved2.has(s) {
            self.saved2.add(s);
            self.l2.push(L2Rec {
                s: s as u8,
                bits: st.bits2[s],
                z: st.z2[s],
            });
        }
    }

    /// 全体の合計を書き換える前に呼ぶ。
    #[inline(always)]
    fn global(&mut self, st: &IncState) {
        if self.on {
            let m = self.marks.last_mut().unwrap();
            if !m.global {
                m.global = true;
                self.globals.push(st.global);
            }
        }
    }

    /// 最後の1手ぶんを書き戻す。
    fn rollback(&mut self, st: &mut IncState) {
        let m = self.marks.pop().unwrap();
        for r in self.l1.drain(m.l1..) {
            let s = r.s as usize;
            st.bits1[s] = r.bits;
            st.slots[s] = r.slots;
            st.z1[s] = r.z;
        }
        for r in self.l2.drain(m.l2..) {
            let s = r.s as usize;
            st.bits2[s] = r.bits;
            st.z2[s] = r.z;
        }
        if m.global {
            st.global = self.globals.pop().unwrap();
        }
        st.board = m.board;
        st.psq = m.psq;
        st.occ = m.occ;
    }

    fn clear(&mut self) {
        self.on = false;
        self.l1.clear();
        self.l2.clear();
        self.globals.clear();
        self.marks.clear();
    }
}

/// 探索の深さごとの盤と、計算済みの状態。NNUEの遅延方式と同じく、進め戻しでは盤だけを
/// 積み、評価のときに計算済みの深さから1手ずつ差分で進める。手を戻すときは、その手で
/// 書き換えた値を書き戻す（表を引き直さない）。
pub struct RippleStack {
    /// [深さ] 盤。0は探索の根
    boards: Vec<RippleBoard>,
    /// [深さ] その手で駒が変わった升
    cands: Vec<SqSet>,
    /// 状態。`sd` の深さの盤を表す。`synced` が偽なら、根より前の局面のまま
    st: Option<Box<IncState>>,
    synced: bool,
    sd: usize,
    jr: Journal,
}

impl RippleStack {
    pub fn new(root: RippleBoard) -> RippleStack {
        RippleStack {
            boards: vec![root],
            cands: vec![SqSet::default()],
            st: None,
            synced: false,
            sd: 0,
            jr: Journal::default(),
        }
    }

    /// 探索の根で作り直す。状態は残し、最初の評価で根の盤へ合わせる。
    pub fn reset(&mut self, root: RippleBoard) {
        self.boards.clear();
        self.boards.push(root);
        self.cands.clear();
        self.cands.push(SqSet::default());
        self.synced = false;
        self.sd = 0;
        self.jr.clear();
    }

    /// 今の深さの盤。
    pub fn board(&self) -> &RippleBoard {
        self.boards.last().unwrap()
    }

    /// 1手進めた。`d` は進めた手の差分の材料。null moveは `count` が0。
    #[inline]
    pub fn push(&mut self, d: &DirtyPiece) {
        let mut c = self.boards.last().unwrap().clone();
        let mut cand = SqSet::default();
        if d.count > 0 {
            let pc = d.piece_new[0];
            let us = pc.color().index();
            if d.from[0] != Square::NONE {
                let f = d.from[0].index();
                c.codes[f] = 0;
                cand.add(f);
            } else {
                c.hands[us][hand_index(pc)] -= 1;
            }
            let to = d.to[0].index();
            c.codes[to] = piece_code(pc);
            cand.add(to);
            if d.count == 2 {
                c.hands[us][hand_index(d.piece_new[1])] += 1;
            }
            if d.king_moved {
                c.kings[us] = to as u8;
            }
        }
        c.stm = c.stm.flip();
        self.boards.push(c);
        self.cands.push(cand);
    }

    /// 1手戻した。その深さまで計算済みなら書き戻す。
    #[inline]
    pub fn pop(&mut self) {
        let top = self.boards.len() - 1;
        if top == 0 {
            return;
        }
        if self.sd == top {
            self.jr.rollback(self.st.as_deref_mut().unwrap());
            self.sd -= 1;
        }
        self.boards.pop();
        self.cands.pop();
    }

    /// 今の深さの状態を計算して返す。
    pub fn evaluate(&mut self, qn: &QNet, layers: usize) -> &IncState {
        let stats = stats_enabled();
        let top = self.boards.len() - 1;
        if stats {
            STATS.evals.fetch_add(1, Ordering::Relaxed);
            STATS
                .fwd
                .fetch_add((top - self.sd) as u64, Ordering::Relaxed);
        }
        match &mut self.st {
            None => {
                // 初めての評価。根から全部を計算する
                self.st = Some(Box::new(full(qn, layers, &self.boards[0])));
                self.synced = true;
                self.sd = 0;
            }
            Some(st) if !self.synced => {
                // 根より前の局面の状態を、根の盤へ合わせる（記録は残さない）
                update_from(qn, layers, st, &self.boards[0], SqSet::ALL);
                self.synced = true;
                self.sd = 0;
            }
            Some(_) => {}
        }
        let st = self.st.as_deref_mut().unwrap();
        while self.sd < top {
            self.sd += 1;
            self.jr.begin(st);
            update_j(
                qn,
                layers,
                st,
                &mut self.jr,
                &self.boards[self.sd],
                self.cands[self.sd],
            );
        }
        st
    }

    /// 毎回全部を計算し直す（速さの比較用）。
    pub fn evaluate_full(&mut self, qn: &QNet, layers: usize) -> &IncState {
        let st = full(qn, layers, self.board());
        self.st = Some(Box::new(st));
        self.synced = false;
        self.st.as_deref().unwrap()
    }
}

/// 行列とベクトルの積。`w[i]` が入力 i の重み（出力 4×V 本）。
///
/// 同じ和を入力ごとに続けて更新すると、積和の待ち時間が直列につながる（128入力で約500周期）。
/// 入力を U 本ずつに分けて独立な和に足し、最後にまとめる。和は U×V 本のレジスタに載る。
#[inline(always)]
fn matvec<const M: usize, const N: usize, const U: usize, const V: usize>(
    w: &[[f32; N]],
    x: &[f32; M],
) -> [f32; N] {
    assert!(w.len() == M && M.is_multiple_of(U) && N == 4 * V);
    #[cfg(target_arch = "aarch64")]
    // SAFETY: w は M 行 × N 列の連続した配列で、読むのはその範囲だけ
    unsafe {
        use std::arch::aarch64::*;
        let p = w.as_ptr() as *const f32;
        let mut acc = [[vdupq_n_f32(0.0); V]; U];
        for i in (0..M).step_by(U) {
            for (u, a) in acc.iter_mut().enumerate() {
                let xi = x[i + u];
                let row = p.add((i + u) * N);
                for (v, av) in a.iter_mut().enumerate() {
                    *av = vfmaq_n_f32(*av, vld1q_f32(row.add(4 * v)), xi);
                }
            }
        }
        let mut out = [0f32; N];
        for v in 0..V {
            let mut s = acc[0][v];
            for a in &acc[1..] {
                s = vaddq_f32(s, a[v]);
            }
            vst1q_f32(out.as_mut_ptr().add(4 * v), s);
        }
        out
    }
    #[cfg(not(target_arch = "aarch64"))]
    {
        let mut acc = [[0f32; N]; U];
        for i in (0..M).step_by(U) {
            for (u, a) in acc.iter_mut().enumerate() {
                for o in 0..N {
                    a[o] += w[i + u][o] * x[i + u];
                }
            }
        }
        std::array::from_fn(|o| acc.iter().map(|a| a[o]).sum())
    }
}

/// 内積。4本の独立な和に分ける。
#[inline(always)]
fn dot<const N: usize>(a: &[f32], b: &[f32; N]) -> f32 {
    let a: &[f32; N] = a.try_into().unwrap();
    let mut acc = [0f32; 4];
    for i in (0..N).step_by(4) {
        for u in 0..4 {
            acc[u] += a[i + u] * b[i + u];
        }
    }
    (acc[0] + acc[1]) + (acc[2] + acc[3])
}

/// 後段と駒の点数の近道。`RippleNet::head` と同じ値を、転置した重みで速く計算する
/// （足す順と駒の点数の丸めが違うので、そのぶんだけずれうる）。
#[allow(clippy::needless_range_loop)]
pub fn head(qn: &QNet, net: &RippleNet, st: &IncState) -> f32 {
    let b = &st.board;
    let half = GLOBAL / 2;
    let (first, second) = if b.stm == Color::Black {
        (0, half)
    } else {
        (half, 0)
    };
    let inv = 1.0 / qn.s_global;
    let mut x = [0f32; GLOBAL];
    for i in 0..half {
        x[i] = (st.global[first + i] as f32 * inv).clamp(0.0, 1.0);
        x[half + i] = (st.global[second + i] as f32 * inv).clamp(0.0, 1.0);
    }
    let mut h1 = matvec::<GLOBAL, H1, 4, 4>(&qn.w1t, &x);
    for o in 0..H1 {
        h1[o] = (h1[o] + net.b1[o]).clamp(0.0, 1.0);
    }
    let mut h2 = matvec::<H1, H2, 2, 8>(&qn.w2t, &h1);
    for o in 0..H2 {
        h2[o] = (h2[o] + net.b2[o]).clamp(0.0, 1.0);
    }
    let out = net.bo + dot(&net.wo[..H2], &h2);
    let p = st.psq as f32 / S_PSQT;
    if b.stm == Color::Black {
        out + p
    } else {
        out - p
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use himawari_core::{MoveList, Position, generate_legal};

    fn eq(a: &IncState, b: &IncState) -> bool {
        a.board == b.board
            && a.occ == b.occ
            && a.z1 == b.z1
            && a.slots == b.slots
            && a.bits1 == b.bits1
            && a.z2 == b.z2
            && a.bits2 == b.bits2
            && a.global == b.global
            && a.psq == b.psq
    }

    struct Rng(u64);
    impl Rng {
        fn next(&mut self) -> u64 {
            self.0 ^= self.0 << 13;
            self.0 ^= self.0 >> 7;
            self.0 ^= self.0 << 17;
            self.0
        }
    }

    /// 乱数の手順で進め戻しながら、深さごとの積み上げで差分を計算し、全計算と一致させる。
    /// 評価を飛ばす深さ、null move・駒打ち・駒取り・成り・玉の移動、根の作り直しを含む。
    /// 読み出し表をビットごとの行の和に作り直す（`--readout bits` で学習した網と同じ形）。
    fn make_bit_additive(net: &mut RippleNet) {
        for s in 0..81 {
            for j in 0..GROUPS {
                let o = (s * GROUPS + j) * 256 * GLOBAL;
                for v in 0..256usize {
                    for n in 0..GLOBAL {
                        let mut sum = 0f32;
                        for i in 0..GROUP_BITS {
                            if v >> i & 1 == 1 {
                                sum += net.readout[o + (1 << i) * GLOBAL + n];
                            }
                        }
                        if v.count_ones() != 1 {
                            net.readout[o + v * GLOBAL + n] = sum;
                        }
                    }
                }
            }
        }
    }

    #[test]
    fn incremental_matches_full() {
        for (layers, bit_rows) in [(1, false), (2, false), (2, true)] {
            let mut net = RippleNet::random_symmetric(11, layers);
            if bit_rows {
                make_bit_additive(&mut net);
            }
            let qn = QNet::new(&net).unwrap();
            assert_eq!(qn.readout_bits.is_some(), bit_rows);
            let mut rng = Rng(0x9E3779B97F4A7C15);
            let mut checked = 0;
            let mut worst = 0f32;
            let (mut drops, mut captures, mut kings, mut nulls, mut resets) = (0, 0, 0, 0, 0);
            let mut pos = Position::from_sfen(himawari_core::SFEN_STARTPOS).unwrap();
            let mut stack = RippleStack::new(RippleBoard::from_position(&pos));
            for _ in 0..30 {
                pos = Position::from_sfen(himawari_core::SFEN_STARTPOS).unwrap();
                stack.reset(RippleBoard::from_position(&pos));
                // None は null move
                let mut moves: Vec<Option<himawari_core::Move>> = Vec::new();
                for _ in 0..200 {
                    let mut list = MoveList::default();
                    generate_legal(&pos, true, &mut list);
                    if list.is_empty() {
                        break;
                    }
                    if !moves.is_empty() && rng.next().is_multiple_of(4) {
                        match moves.pop().unwrap() {
                            Some(m) => pos.undo_move(m),
                            None => pos.undo_null_move(),
                        }
                        stack.pop();
                    } else if !pos.in_check() && rng.next().is_multiple_of(16) {
                        pos.do_null_move();
                        stack.push(&pos.state().dirty);
                        moves.push(None);
                        nulls += 1;
                    } else {
                        let m = list.as_slice()[(rng.next() % list.len() as u64) as usize];
                        pos.do_move(m);
                        let d = pos.state().dirty;
                        drops += usize::from(d.count == 1 && d.from[0] == Square::NONE);
                        captures += usize::from(d.count == 2);
                        kings += usize::from(d.king_moved);
                        stack.push(&d);
                        moves.push(Some(m));
                    }
                    let b = RippleBoard::from_position(&pos);
                    assert_eq!(*stack.board(), b, "盤がずれた");
                    if rng.next().is_multiple_of(50) {
                        // 探索の根を作り直す。状態は前の局面のまま残る
                        stack.reset(b.clone());
                        moves.clear();
                        resets += 1;
                    }
                    // 評価を飛ばす深さも混ぜ、複数手ぶんをまとめて進める
                    if rng.next().is_multiple_of(3) {
                        continue;
                    }
                    let st = stack.evaluate(&qn, layers);
                    let f = full(&qn, layers, &b);
                    assert!(
                        eq(st, &f),
                        "層{layers}: 差分と全計算が一致しない: {}",
                        pos.to_sfen()
                    );
                    worst = worst.max((head(&qn, &net, st) - net.evaluate_logit(&b)).abs());
                    checked += 1;
                }
            }
            assert!(checked > 1000, "{checked}");
            println!("層{layers}: 浮動小数の全計算との差の最大 {worst}");
            assert!(
                drops > 20 && captures > 50 && kings > 50 && nulls > 20 && resets > 5,
                "手の種類が足りない: 打 {drops} 取 {captures} 玉 {kings} null {nulls} 根 {resets}"
            );
        }
    }

    /// 前回評価した盤との全升の比べ合わせで直す経路（根の合わせ込みで使う）も全計算と一致する。
    #[test]
    fn update_from_any_board_matches_full() {
        let net = RippleNet::random_symmetric(5, 2);
        let qn = QNet::new(&net).unwrap();
        let mut rng = Rng(12345);
        let mut pos = Position::from_sfen(himawari_core::SFEN_STARTPOS).unwrap();
        let mut st = full(&qn, 2, &RippleBoard::from_position(&pos));
        for i in 0..400 {
            let mut list = MoveList::default();
            generate_legal(&pos, true, &mut list);
            if list.is_empty() {
                pos = Position::from_sfen(himawari_core::SFEN_STARTPOS).unwrap();
                continue;
            }
            pos.do_move(list.as_slice()[(rng.next() % list.len() as u64) as usize]);
            if i % 3 == 0 {
                let b = RippleBoard::from_position(&pos);
                update(&qn, 2, &mut st, &b);
                assert!(eq(&st, &full(&qn, 2, &b)));
            }
        }
    }
}

#[cfg(test)]
mod range_probe {
    use super::*;

    /// 網の読み出し表をビットごとの行の和に作り直して書き出す（計測用の合成の網を作る）。
    /// HMWR_RIPPLE_NET で入力、HMWR_RIPPLE_OUT で出力を渡す。
    #[test]
    #[ignore]
    fn write_bit_additive() {
        let path = std::env::var("HMWR_RIPPLE_NET").unwrap();
        let out = std::env::var("HMWR_RIPPLE_OUT").unwrap();
        let mut net = RippleNet::load(&mut std::fs::File::open(path).unwrap()).unwrap();
        for sj in 0..81 * GROUPS {
            let o = sj * 256 * GLOBAL;
            for v in 0..256usize {
                if v.count_ones() == 1 {
                    continue;
                }
                for n in 0..GLOBAL {
                    net.readout[o + v * GLOBAL + n] = (0..GROUP_BITS)
                        .filter(|i| v >> i & 1 == 1)
                        .map(|i| net.readout[o + (1 << i) * GLOBAL + n])
                        .sum();
                }
            }
        }
        let mut buf = Vec::new();
        net.save(&mut buf).unwrap();
        std::fs::write(out, buf).unwrap();
    }

    /// 学習済みの網で、差分の評価値と浮動小数の全計算の差を見る。
    #[test]
    #[ignore]
    fn compare_float() {
        use himawari_core::{MoveList, Position, generate_legal};
        let path = std::env::var("HMWR_RIPPLE_NET").unwrap();
        let net = RippleNet::load(&mut std::fs::File::open(path).unwrap())
            .unwrap()
            .prepare();
        let qn = net.qnet.as_deref().unwrap();
        let mut seed = 77u64;
        let mut diffs = Vec::new();
        let mut psq_diffs = Vec::new();
        let (mut h1, mut h2) = ([0u64; 6], [0u64; 6]);
        let (mut b1d, mut b2d, mut gd, mut same2, mut hd_same) = (0u32, 0u32, 0f32, 0, 0f32);
        for _ in 0..200 {
            let mut pos = Position::from_sfen(himawari_core::SFEN_STARTPOS).unwrap();
            for _ in 0..120 {
                let mut list = MoveList::default();
                generate_legal(&pos, true, &mut list);
                if list.is_empty() {
                    break;
                }
                seed ^= seed << 13;
                seed ^= seed >> 7;
                seed ^= seed << 17;
                pos.do_move(list.as_slice()[(seed % list.len() as u64) as usize]);
                let b = RippleBoard::from_position(&pos);
                let st = full(qn, net.depth(), &b);
                let fs = net.compute(&b);
                for (zs, hist) in [(&fs.z1, &mut h1), (&fs.z2, &mut h2)] {
                    for &z in zs.iter() {
                        let a = z.abs();
                        let i = if a < 1e-4 {
                            0
                        } else if a < 1e-3 {
                            1
                        } else if a < 1e-2 {
                            2
                        } else if a < 1e-1 {
                            3
                        } else if a < 1.0 {
                            4
                        } else {
                            5
                        };
                        hist[i] += 1;
                    }
                }
                b1d += fs
                    .bits1
                    .iter()
                    .zip(&st.bits1)
                    .map(|(a, c)| (a ^ c).count_ones())
                    .sum::<u32>();
                b2d += fs
                    .bits2
                    .iter()
                    .zip(&st.bits2)
                    .map(|(a, c)| (a ^ c).count_ones())
                    .sum::<u32>();
                for n in 0..GLOBAL {
                    gd = gd.max((fs.global[n] - st.global[n] as f32 / qn.s_global).abs());
                }
                if fs.bits2 == st.bits2 {
                    same2 += 1;
                    let hd = (head(qn, &net, &st) - net.head(&b, &fs.global)).abs() * 600.0;
                    hd_same = hd_same.max(hd);
                }
                diffs.push((head(qn, &net, &st) - net.evaluate_logit(&b)).abs() * 600.0);
                let mut p = 0f32;
                for s in 0..81 {
                    p += net.psqt_board[s * PIECE_CODES + b.codes[s] as usize];
                }
                b.for_hand_rows(|r| p += net.psqt_hand[r]);
                psq_diffs.push((p - st.psq as f32 / S_PSQT).abs() * 600.0);
            }
        }
        diffs.sort_by(f32::total_cmp);
        psq_diffs.sort_by(f32::total_cmp);
        let q = |v: &[f32], f: f64| v[((v.len() - 1) as f64 * f) as usize];
        println!(
            "n {} 評価の差(cp) 中央 {:.4} 99% {:.4} 最大 {:.4} / 駒の点数の差(cp) 最大 {:.4}",
            diffs.len(),
            q(&diffs, 0.5),
            q(&diffs, 0.99),
            diffs[diffs.len() - 1],
            psq_diffs[psq_diffs.len() - 1]
        );
        println!("|z| の分布 <1e-4,<1e-3,<1e-2,<0.1,<1,>=1 層1 {h1:?} 層2 {h2:?}");
        println!(
            "層1の違うビット {b1d} 層2の違うビット {b2d} 全体の差の最大 {gd} 層2が同じ局面 {same2} そのときの評価の差の最大 {hd_same}"
        );
    }

    /// 表の値の幅を表示する（i16へ詰められるかの下調べ）。HMWR_RIPPLE_NET で網を渡す。
    #[test]
    #[ignore]
    fn print_ranges() {
        let path = std::env::var("HMWR_RIPPLE_NET").unwrap();
        let net = RippleNet::load(&mut std::fs::File::open(path).unwrap())
            .unwrap()
            .prepare();
        let qn = net.qnet.as_deref().unwrap();
        let (sl, sg) = (
            layer_scale(&[&net.t1, &net.t2, &net.tk, &net.c2]),
            qn.s_global,
        );
        println!(
            "刻み 層 {sl} 全体 {sg} ビットごとの読み出し {}",
            qn.readout_bits.is_some()
        );
        let m = |v: &[f32], s: f32| {
            v.iter()
                .map(|x| (x * s).round().abs() as i64)
                .max()
                .unwrap_or(0)
        };
        println!(
            "t1 {} t2 {} c2 {} tk {} readout {} hand {} ksq {} g0 {}",
            m(&net.t1, sl),
            m(&net.t2, sl),
            m(&net.c2, sl),
            m(&net.tk, sl),
            m(&net.readout, sg),
            m(&net.hand, sg),
            m(&net.ksq, sg),
            m(&net.g0, sg)
        );
    }
}
