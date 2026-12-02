//! 波紋ネット（実験中の評価関数）。
//!
//! 升の層を2つ重ね、層2の状態で升ごとの読み出し表を引いて全体の合計を作り、
//! NNUEと同じ後段に通す。設計は「波紋ネット 実装設計書」（2026-12-02）に従う。
//!
//! いまは全部を計算し直す推論だけを持つ（設計書 第12章の手順1〜3）。
//! 固定ノード数で評価の質を測るための経路で、速さは問わない。
//! 計算は浮動小数で行い、学習側の順方向と小数点以下まで一致させる。

pub mod features;
pub mod incr;

use std::io::{Read, Write};

use himawari_core::Color;

pub use features::RippleBoard;
use features::*;

/// 升の層の幅（ビット数）。
pub const BITS: usize = 32;
/// 全体の合計の幅。前半が先手視点、後半が後手視点。
pub const GLOBAL: usize = 128;
/// 部分状態の組の数と、1組のビット数。
pub const GROUPS: usize = 4;
pub const GROUP_BITS: usize = 8;
/// 後段の幅。
pub const H1: usize = 16;
pub const H2: usize = 32;

/// 評価値のスケール（学習の sigmoid(評価値 / 600)）。
pub const SIGMOID_SCALE: f32 = 600.0;

const MAGIC: &[u8; 8] = b"HMWRRIP1";

/// `layers` にこの値を足したネットは、状態を2値化せず clamp(z, 0, 1) にする（学習側の
/// relaxed）。差分更新できない統制で、網の形の上限をノード数固定の対局で測るためだけに使う
pub const RELAXED_FLAG: usize = 16;

/// 波紋ネットの重み。対称性の結び方は学習側で展開済みで、ここでは全行を持つ。
pub struct RippleNet {
    pub layers: usize,
    /// 層1の表 [L1_ROWS][BITS]
    pub t1: Vec<f32>,
    /// 層2の表 [BITS（入力のビット）][9（位置）][BITS]。位置は (df+1)*3+(dr+1)
    pub t2: Vec<f32>,
    /// 層2の升ごとの定数 [81][BITS]
    pub c2: Vec<f32>,
    /// 玉の行 [KING_ROWS][BITS]
    pub tk: Vec<f32>,
    /// 読み出し表 [81][GROUPS][256][GLOBAL]
    pub readout: Vec<f32>,
    /// 持ち駒の行 [HAND_ROWS][GLOBAL]
    pub hand: Vec<f32>,
    /// 玉の升の行 [KSQ_ROWS][GLOBAL]
    pub ksq: Vec<f32>,
    /// 全体の定数 [GLOBAL]
    pub g0: Vec<f32>,
    /// 後段
    pub w1: Vec<f32>, // [H1][GLOBAL]
    pub b1: Vec<f32>,
    pub w2: Vec<f32>, // [H2][H1]
    pub b2: Vec<f32>,
    pub wo: Vec<f32>, // [H2]
    pub bo: f32,
    /// 駒の点数の近道。升と駒 [81][29]、持ち駒 [HAND_ROWS]。先手から見た値（ロジット）
    pub psqt_board: Vec<f32>,
    pub psqt_hand: Vec<f32>,
    pub lineage: String,
    /// 層2の表を4ビットずつ前もって足したもの [9][8][16][BITS]。`prepare` で作る。
    /// 空なら1ビットずつ足す
    pub t2n: Vec<f32>,
    /// 整数へ丸めた表（差分計算用）。`prepare` で作る
    pub qnet: Option<Box<incr::QNet>>,
}

/// 評価1回の内訳。計測用。
#[derive(Default, Clone, Copy, Debug)]
pub struct RippleTrace {
    pub l1_on: u32,
    pub l2_on: u32,
}

/// 1局面ぶんの状態。全計算で作る。
pub struct RippleState {
    pub z1: Vec<f32>, // [81][BITS]
    pub bits1: [u32; 81],
    pub z2: Vec<f32>, // [81][BITS]
    pub bits2: [u32; 81],
    pub global: [f32; GLOBAL],
}

impl RippleNet {
    fn sizes(layers: usize) -> [usize; 15] {
        let _ = layers;
        [
            L1_ROWS * BITS,
            BITS * 9 * BITS,
            81 * BITS,
            KING_ROWS * BITS,
            81 * GROUPS * 256 * GLOBAL,
            HAND_ROWS * GLOBAL,
            KSQ_ROWS * GLOBAL,
            GLOBAL,
            H1 * GLOBAL,
            H1,
            H2 * H1,
            H2,
            H2,
            81 * PIECE_CODES,
            HAND_ROWS,
        ]
    }

    /// 計算を速くする前処理の表を作る。読み込みの後に呼ぶ。
    pub fn prepare(mut self) -> RippleNet {
        let mut t = vec![0f32; 9 * 8 * 16 * BITS];
        for d in 0..9 {
            for g in 0..8 {
                for v in 1..16usize {
                    let o = ((d * 8 + g) * 16 + v) * BITS;
                    for i in 0..4 {
                        if v >> i & 1 == 1 {
                            let k = 4 * g + i;
                            for n in 0..BITS {
                                t[o + n] += self.t2[(k * 9 + d) * BITS + n];
                            }
                        }
                    }
                }
            }
        }
        self.t2n = t;
        self.qnet = Some(Box::new(incr::QNet::new(&self)));
        self
    }

    /// 層の数（2値か連続値かの印を除く）。
    pub fn depth(&self) -> usize {
        self.layers % RELAXED_FLAG
    }

    pub fn is_relaxed(&self) -> bool {
        self.layers >= RELAXED_FLAG
    }

    /// 連続値の網の全体の合計。読み出しはビットごとの行 U[s][k] = R[s][j][1<<i] で引く
    /// （段階1の表は R[s][j][0] = 0）。遅い。
    #[allow(clippy::needless_range_loop)]
    pub fn compute_relaxed(&self, b: &RippleBoard) -> [f32; GLOBAL] {
        let mut x1 = vec![0f32; 81 * BITS];
        let mut rows = [0u16; L1_PER_SQ];
        for s in 0..81 {
            b.l1_rows(s, &mut rows);
            let mut a = [0f32; BITS];
            for &r in &rows {
                if r == L1_PAD {
                    continue;
                }
                let o = r as usize * BITS;
                for n in 0..BITS {
                    a[n] += self.t1[o + n];
                }
            }
            for n in 0..BITS {
                x1[s * BITS + n] = a[n].clamp(0.0, 1.0);
            }
        }
        let x2 = if self.depth() >= 2 {
            let mut x2 = vec![0f32; 81 * BITS];
            for s in 0..81 {
                let mut a = [0f32; BITS];
                a.copy_from_slice(&self.c2[s * BITS..(s + 1) * BITS]);
                for kr in b.king_rows(s) {
                    if (kr as usize) < KING_ROWS {
                        for n in 0..BITS {
                            a[n] += self.tk[kr as usize * BITS + n];
                        }
                    }
                }
                let (f, r) = ((s / 9) as i32, (s % 9) as i32);
                for df in -1..=1 {
                    for dr in -1..=1 {
                        let (nf, nr) = (f + df, r + dr);
                        if !(0..9).contains(&nf) || !(0..9).contains(&nr) {
                            continue;
                        }
                        let src = (nf * 9 + nr) as usize;
                        let d = ((df + 1) * 3 + (dr + 1)) as usize;
                        for k in 0..BITS {
                            let x = x1[src * BITS + k];
                            if x == 0.0 {
                                continue;
                            }
                            let w: &[f32; BITS] = self.t2
                                [(k * 9 + d) * BITS..(k * 9 + d + 1) * BITS]
                                .try_into()
                                .unwrap();
                            for n in 0..BITS {
                                a[n] += x * w[n];
                            }
                        }
                    }
                }
                for n in 0..BITS {
                    x2[s * BITS + n] = a[n].clamp(0.0, 1.0);
                }
            }
            x2
        } else {
            x1
        };
        let mut global = [0f32; GLOBAL];
        global.copy_from_slice(&self.g0);
        for s in 0..81 {
            for k in 0..BITS {
                let x = x2[s * BITS + k];
                if x == 0.0 {
                    continue;
                }
                let (j, i) = (k / GROUP_BITS, k % GROUP_BITS);
                let off = ((s * GROUPS + j) * 256 + (1 << i)) * GLOBAL;
                let w: &[f32; GLOBAL] = self.readout[off..off + GLOBAL].try_into().unwrap();
                for n in 0..GLOBAL {
                    global[n] += x * w[n];
                }
            }
        }
        let mut hrows = Vec::with_capacity(40);
        b.hand_rows(&mut hrows);
        for &r in &hrows {
            for n in 0..GLOBAL {
                global[n] += self.hand[r as usize * GLOBAL + n];
            }
        }
        for r in b.ksq_rows() {
            if (r as usize) < KSQ_ROWS {
                for n in 0..GLOBAL {
                    global[n] += self.ksq[r as usize * GLOBAL + n];
                }
            }
        }
        global
    }

    /// 全部を計算し直して状態を作る。
    pub fn compute(&self, b: &RippleBoard) -> RippleState {
        let mut z1 = vec![0f32; 81 * BITS];
        let mut bits1 = [0u32; 81];
        let mut rows = [0u16; L1_PER_SQ];
        for s in 0..81 {
            b.l1_rows(s, &mut rows);
            let acc = &mut z1[s * BITS..(s + 1) * BITS];
            let mut a = [0f32; BITS];
            for &r in &rows {
                if r == L1_PAD {
                    continue;
                }
                let o = r as usize * BITS;
                let w: &[f32; BITS] = self.t1[o..o + BITS].try_into().unwrap();
                for n in 0..BITS {
                    a[n] += w[n];
                }
            }
            acc.copy_from_slice(&a);
            bits1[s] = binarize(acc);
        }

        let mut z2 = vec![0f32; 81 * BITS];
        let mut bits2 = [0u32; 81];
        if self.depth() >= 2 {
            for s in 0..81 {
                let acc = &mut z2[s * BITS..(s + 1) * BITS];
                acc.copy_from_slice(&self.c2[s * BITS..(s + 1) * BITS]);
                for kr in b.king_rows(s) {
                    if (kr as usize) < KING_ROWS {
                        let w = &self.tk[kr as usize * BITS..(kr as usize + 1) * BITS];
                        for (a, x) in acc.iter_mut().zip(w) {
                            *a += x;
                        }
                    }
                }
                let (f, r) = ((s / 9) as i32, (s % 9) as i32);
                for df in -1..=1 {
                    for dr in -1..=1 {
                        let (nf, nr) = (f + df, r + dr);
                        if !(0..9).contains(&nf) || !(0..9).contains(&nr) {
                            continue;
                        }
                        let src = bits1[(nf * 9 + nr) as usize];
                        // 升 s から見た位置は、入力の升が s のどちら側にあるか
                        let d = ((df + 1) * 3 + (dr + 1)) as usize;
                        if !self.t2n.is_empty() {
                            let mut a: [f32; BITS] = acc.try_into().unwrap();
                            for g in 0..8 {
                                let v = ((src >> (4 * g)) & 15) as usize;
                                if v == 0 {
                                    continue;
                                }
                                let o = ((d * 8 + g) * 16 + v) * BITS;
                                let w: &[f32; BITS] = self.t2n[o..o + BITS].try_into().unwrap();
                                for n in 0..BITS {
                                    a[n] += w[n];
                                }
                            }
                            acc.copy_from_slice(&a);
                            continue;
                        }
                        let mut m = src;
                        while m != 0 {
                            let k = m.trailing_zeros() as usize;
                            m &= m - 1;
                            let w = &self.t2[(k * 9 + d) * BITS..(k * 9 + d + 1) * BITS];
                            for (a, x) in acc.iter_mut().zip(w) {
                                *a += x;
                            }
                        }
                    }
                }
                bits2[s] = binarize(acc);
            }
        } else {
            bits2 = bits1;
        }

        let mut global = [0f32; GLOBAL];
        global.copy_from_slice(&self.g0);
        for (s, &st) in bits2.iter().enumerate() {
            for j in 0..GROUPS {
                let v = ((st >> (j * GROUP_BITS)) & 0xff) as usize;
                let off = ((s * GROUPS + j) * 256 + v) * GLOBAL;
                let w: &[f32; GLOBAL] = self.readout[off..off + GLOBAL].try_into().unwrap();
                for n in 0..GLOBAL {
                    global[n] += w[n];
                }
            }
        }
        let mut hrows = Vec::with_capacity(40);
        b.hand_rows(&mut hrows);
        for &r in &hrows {
            let off = r as usize * GLOBAL;
            for (a, x) in global.iter_mut().zip(&self.hand[off..off + GLOBAL]) {
                *a += x;
            }
        }
        for r in b.ksq_rows() {
            if (r as usize) < KSQ_ROWS {
                let off = r as usize * GLOBAL;
                for (a, x) in global.iter_mut().zip(&self.ksq[off..off + GLOBAL]) {
                    *a += x;
                }
            }
        }
        RippleState {
            z1,
            bits1,
            z2,
            bits2,
            global,
        }
    }

    /// 後段と駒の点数の近道。手番から見たロジットを返す。
    pub fn head(&self, b: &RippleBoard, global: &[f32; GLOBAL]) -> f32 {
        let half = GLOBAL / 2;
        let mut x = [0f32; GLOBAL];
        let (first, second) = if b.stm == Color::Black {
            (0, half)
        } else {
            (half, 0)
        };
        for i in 0..half {
            x[i] = global[first + i].clamp(0.0, 1.0);
            x[half + i] = global[second + i].clamp(0.0, 1.0);
        }
        let mut h1 = [0f32; H1];
        for (o, h) in h1.iter_mut().enumerate() {
            let w = &self.w1[o * GLOBAL..(o + 1) * GLOBAL];
            let s: f32 = w.iter().zip(&x).map(|(a, b)| a * b).sum();
            *h = (s + self.b1[o]).clamp(0.0, 1.0);
        }
        let mut h2 = [0f32; H2];
        for (o, h) in h2.iter_mut().enumerate() {
            let w = &self.w2[o * H1..(o + 1) * H1];
            let s: f32 = w.iter().zip(&h1).map(|(a, b)| a * b).sum();
            *h = (s + self.b2[o]).clamp(0.0, 1.0);
        }
        let out: f32 = self.wo.iter().zip(&h2).map(|(a, b)| a * b).sum::<f32>() + self.bo;

        let mut p = 0f32;
        for s in 0..81 {
            p += self.psqt_board[s * PIECE_CODES + b.codes[s] as usize];
        }
        let mut hrows = Vec::with_capacity(40);
        b.hand_rows(&mut hrows);
        for &r in &hrows {
            p += self.psqt_hand[r as usize];
        }
        let p = if b.stm == Color::Black { p } else { -p };
        out + p
    }

    /// 手番から見た評価値（ロジット×600）。
    pub fn evaluate_logit(&self, b: &RippleBoard) -> f32 {
        if self.is_relaxed() {
            let g = self.compute_relaxed(b);
            return self.head(b, &g);
        }
        let st = self.compute(b);
        self.head(b, &st.global)
    }

    pub fn evaluate(&self, b: &RippleBoard) -> i32 {
        let v = self.evaluate_logit(b) * SIGMOID_SCALE;
        v.round().clamp(-30000.0, 30000.0) as i32
    }

    /// 書き出し。ヘッダは魔法の語、層の数、系譜の長さと本文。続けて表をf32の小端で並べる。
    pub fn save(&self, w: &mut impl Write) -> std::io::Result<()> {
        w.write_all(MAGIC)?;
        w.write_all(&(self.layers as u32).to_le_bytes())?;
        let lb = self.lineage.as_bytes();
        w.write_all(&(lb.len() as u32).to_le_bytes())?;
        w.write_all(lb)?;
        let mut bo = vec![self.bo];
        let parts: [&Vec<f32>; 15] = [
            &self.t1,
            &self.t2,
            &self.c2,
            &self.tk,
            &self.readout,
            &self.hand,
            &self.ksq,
            &self.g0,
            &self.w1,
            &self.b1,
            &self.w2,
            &self.b2,
            &self.wo,
            &self.psqt_board,
            &self.psqt_hand,
        ];
        for p in parts {
            for x in p.iter() {
                w.write_all(&x.to_le_bytes())?;
            }
        }
        for x in bo.drain(..) {
            w.write_all(&x.to_le_bytes())?;
        }
        Ok(())
    }

    /// ファイルの先頭が波紋ネットか。
    pub fn is_ripple(head: &[u8]) -> bool {
        head.len() >= MAGIC.len() && &head[..MAGIC.len()] == MAGIC
    }

    pub fn load(r: &mut impl Read) -> Result<RippleNet, String> {
        let mut m = [0u8; 8];
        r.read_exact(&mut m).map_err(|e| e.to_string())?;
        if &m != MAGIC {
            return Err("波紋ネットのファイルではない".into());
        }
        let mut u = [0u8; 4];
        r.read_exact(&mut u).map_err(|e| e.to_string())?;
        let layers = u32::from_le_bytes(u) as usize;
        r.read_exact(&mut u).map_err(|e| e.to_string())?;
        let ll = u32::from_le_bytes(u) as usize;
        let mut lb = vec![0u8; ll];
        r.read_exact(&mut lb).map_err(|e| e.to_string())?;
        let lineage = String::from_utf8_lossy(&lb).into_owned();
        let sizes = Self::sizes(layers);
        let mut parts: Vec<Vec<f32>> = Vec::with_capacity(sizes.len());
        for n in sizes {
            let mut buf = vec![0u8; n * 4];
            r.read_exact(&mut buf).map_err(|e| e.to_string())?;
            parts.push(
                buf.as_chunks::<4>()
                    .0
                    .iter()
                    .map(|c| f32::from_le_bytes(*c))
                    .collect(),
            );
        }
        let mut f = [0u8; 4];
        r.read_exact(&mut f).map_err(|e| e.to_string())?;
        let bo = f32::from_le_bytes(f);
        let mut it = parts.into_iter();
        let mut next = || it.next().unwrap();
        Ok(RippleNet {
            layers,
            t1: next(),
            t2: next(),
            c2: next(),
            tk: next(),
            readout: next(),
            hand: next(),
            ksq: next(),
            g0: next(),
            w1: next(),
            b1: next(),
            w2: next(),
            b2: next(),
            wo: next(),
            bo,
            psqt_board: next(),
            psqt_hand: next(),
            lineage,
            t2n: Vec::new(),
            qnet: None,
        }
        .prepare())
    }

    /// 乱数で埋めたネット（テスト用）。対称性の結び方を守って作る。
    pub fn random_symmetric(seed: u64, layers: usize) -> RippleNet {
        let mut st = seed.wrapping_mul(0x9E3779B97F4A7C15) | 1;
        let mut rnd = move |scale: f32| {
            st ^= st << 13;
            st ^= st >> 7;
            st ^= st << 17;
            ((st >> 40) as f32 / (1u64 << 24) as f32 * 2.0 - 1.0) * scale
        };
        let h = BITS / 2;
        // 結び方: 行 r の後半 = 反転した行の前半
        let tie = |rows: usize,
                   width: usize,
                   flip: &dyn Fn(usize) -> usize,
                   rnd: &mut dyn FnMut(f32) -> f32,
                   scale: f32| {
            let half = width / 2;
            let free: Vec<f32> = (0..rows * half).map(|_| rnd(scale)).collect();
            let mut out = vec![0f32; rows * width];
            for r in 0..rows {
                for n in 0..half {
                    out[r * width + n] = free[r * half + n];
                    out[r * width + half + n] = free[flip(r) * half + n];
                }
            }
            out
        };
        let t1 = tie(L1_ROWS, BITS, &flip_l1_row, &mut rnd, 0.5);
        let tk = tie(KING_ROWS, BITS, &flip_king_row, &mut rnd, 0.5);
        let c2 = tie(81, BITS, &|s| 80 - s, &mut rnd, 0.5);
        // 層2: t2[k][d][n] の後半 n+16 = t2[(k+16)%32][逆向きのd][n]
        let free2: Vec<f32> = (0..BITS * 9 * h).map(|_| rnd(0.3)).collect();
        let mut t2 = vec![0f32; BITS * 9 * BITS];
        for k in 0..BITS {
            for d in 0..9 {
                for n in 0..h {
                    t2[(k * 9 + d) * BITS + n] = free2[(k * 9 + d) * h + n];
                    t2[(k * 9 + d) * BITS + h + n] =
                        free2[(((k + h) % BITS) * 9 + (8 - d)) * h + n];
                }
            }
        }
        // 読み出し: [s][j][v][n+64] = [80−s][(j+2)%4][v][n]
        let gh = GLOBAL / 2;
        let freer: Vec<f32> = (0..81 * GROUPS * 256 * gh).map(|_| rnd(0.05)).collect();
        let mut readout = vec![0f32; 81 * GROUPS * 256 * GLOBAL];
        for s in 0..81 {
            for j in 0..GROUPS {
                for v in 0..256 {
                    let o = ((s * GROUPS + j) * 256 + v) * GLOBAL;
                    let a = ((s * GROUPS + j) * 256 + v) * gh;
                    let b = (((80 - s) * GROUPS + (j + 2) % GROUPS) * 256 + v) * gh;
                    readout[o..o + gh].copy_from_slice(&freer[a..a + gh]);
                    readout[o + gh..o + GLOBAL].copy_from_slice(&freer[b..b + gh]);
                }
            }
        }
        let hand = tie(HAND_ROWS, GLOBAL, &flip_hand_row, &mut rnd, 0.05);
        let ksq = tie(KSQ_ROWS, GLOBAL, &flip_ksq_row, &mut rnd, 0.05);
        let g0h: Vec<f32> = (0..gh).map(|_| rnd(0.5)).collect();
        let g0 = [g0h.clone(), g0h].concat();
        let pb: Vec<f32> = (0..81 * PIECE_CODES).map(|_| rnd(0.3)).collect();
        let psqt_board = (0..81 * PIECE_CODES)
            .map(|i| {
                let (s, c) = (i / PIECE_CODES, i % PIECE_CODES);
                pb[i] - pb[(80 - s) * PIECE_CODES + swap_code(c as u8) as usize]
            })
            .collect();
        let ph: Vec<f32> = (0..HAND_ROWS).map(|_| rnd(0.3)).collect();
        let psqt_hand = (0..HAND_ROWS)
            .map(|i| ph[i] - ph[flip_hand_row(i)])
            .collect();
        RippleNet {
            layers,
            t1,
            t2,
            c2,
            tk,
            readout,
            hand,
            ksq,
            g0,
            w1: (0..H1 * GLOBAL).map(|_| rnd(0.2)).collect(),
            b1: (0..H1).map(|_| rnd(0.2)).collect(),
            w2: (0..H2 * H1).map(|_| rnd(0.3)).collect(),
            b2: (0..H2).map(|_| rnd(0.2)).collect(),
            wo: (0..H2).map(|_| rnd(0.5)).collect(),
            bo: 0.0,
            psqt_board,
            psqt_hand,
            lineage: "random".into(),
            t2n: Vec::new(),
            qnet: None,
        }
    }
}

#[inline]
fn binarize(acc: &[f32]) -> u32 {
    let mut m = 0u32;
    for (k, &x) in acc.iter().enumerate() {
        if x > 0.0 {
            m |= 1 << k;
        }
    }
    m
}

#[cfg(test)]
mod tests {
    use super::*;
    use himawari_core::Position;

    const SFENS: [&str; 3] = [
        himawari_core::SFEN_STARTPOS,
        "l6nl/5+P1gk/2np1S3/p1p4Pp/3P2Sp1/1PPb2P1P/P5GS1/R8/LN4bKL w RGgsn5p 1",
        "8l/1l+R2P3/p2pBG1pp/kps1p4/Nn1P2G2/P1P1P2PP/1PS6/1KSG3+r1/LN2+p3L w Sbgn2p 124",
    ];

    /// 反転した局面の評価値は元の局面と一致する（設計書 第9章）。
    #[test]
    fn flipped_position_evaluates_the_same() {
        for layers in [1, 2] {
            let net = RippleNet::random_symmetric(7, layers);
            for sfen in SFENS {
                let b = RippleBoard::from_position(&Position::from_sfen(sfen).unwrap());
                let f = b.flipped();
                let sb = net.compute(&b);
                let sf = net.compute(&f);
                for s in 0..81 {
                    let rot = sb.bits2[s].rotate_left(16);
                    assert_eq!(rot, sf.bits2[80 - s], "{sfen}: 升{s}の層2の状態");
                }
                let (a, c) = (net.evaluate_logit(&b), net.evaluate_logit(&f));
                assert!((a - c).abs() < 1e-4, "{sfen}: {a} vs {c}");
            }
        }
    }

    #[test]
    fn save_and_load_roundtrip() {
        let net = RippleNet::random_symmetric(3, 2);
        let mut buf = Vec::new();
        net.save(&mut buf).unwrap();
        let back = RippleNet::load(&mut buf.as_slice()).unwrap();
        let b = RippleBoard::from_position(&Position::from_sfen(SFENS[1]).unwrap());
        assert_eq!(net.evaluate(&b), back.evaluate(&b));
    }
}

#[cfg(test)]
mod bench {
    use super::*;
    use himawari_core::Position;

    /// 全計算の内訳を測る（`cargo test --release -- --ignored ripple_bench --nocapture`）。
    #[test]
    #[ignore]
    fn ripple_bench() {
        let net = RippleNet::random_symmetric(7, 2).prepare();
        let pos = Position::from_sfen(
            "l6nl/5+P1gk/2np1S3/p1p4Pp/3P2Sp1/1PPb2P1P/P5GS1/R8/LN4bKL w RGgsn5p 1",
        )
        .unwrap();
        let b = RippleBoard::from_position(&pos);
        let n = 20000;
        let t = std::time::Instant::now();
        let mut rows = [0u16; L1_PER_SQ];
        let mut x = 0u32;
        for _ in 0..n {
            for s in 0..81 {
                b.l1_rows(s, &mut rows);
                x = x.wrapping_add(u32::from(rows[20]));
            }
        }
        let rows_us = t.elapsed().as_secs_f64() * 1e6 / n as f64;
        let t = std::time::Instant::now();
        let mut y = 0f32;
        for _ in 0..n {
            y += net.evaluate_logit(&b);
        }
        let all_us = t.elapsed().as_secs_f64() * 1e6 / n as f64;
        let net1 = RippleNet::random_symmetric(7, 1).prepare();
        let t = std::time::Instant::now();
        for _ in 0..n {
            y += net1.evaluate_logit(&b);
        }
        let l1_us = t.elapsed().as_secs_f64() * 1e6 / n as f64;
        let st = net.compute(&b);
        let t = std::time::Instant::now();
        for _ in 0..n {
            y += net.head(&b, &st.global);
        }
        let head_us = t.elapsed().as_secs_f64() * 1e6 / n as f64;
        let on2: u32 = st.bits2.iter().map(|v| v.count_ones()).sum();
        println!(
            "rows {rows_us:.2}us  eval {all_us:.2}us  layers=1 {l1_us:.2}us  head {head_us:.2}us  on2 {on2} ({x} {y})"
        );
    }
}

#[cfg(test)]
mod search_board_tests {
    use super::*;
    use crate::nnue_acc::EvalBoard;
    use himawari_core::{MoveList, Position, generate_legal};

    fn board_of<B: EvalBoard + ?Sized>(pos: &B) -> RippleBoard {
        RippleBoard::build(
            |s| pos.piece_on(s),
            |c, pt| pos.hand_count(c, pt),
            |c| pos.king(c),
            pos.side_to_move(),
        )
    }

    /// 探索の盤から作る入力が、coreの局面から作る入力と一致する（乱数の手順で進め戻す）。
    #[test]
    fn search_board_matches_core_position() {
        let mut st = 0x2545F4914F6CDD1Du64;
        let mut rnd = move || {
            st ^= st << 13;
            st ^= st >> 7;
            st ^= st << 17;
            st
        };
        let mut checked = 0;
        for _ in 0..40 {
            let mut pos = Position::from_sfen(himawari_core::SFEN_STARTPOS).unwrap();
            let mut sb = crate::board::SearchBoard::new(pos.clone());
            let mut stack = Vec::new();
            for _ in 0..120 {
                assert_eq!(
                    board_of(&sb),
                    RippleBoard::from_position(&pos),
                    "{}",
                    pos.to_sfen()
                );
                checked += 1;
                let mut list = MoveList::default();
                generate_legal(&pos, true, &mut list);
                if list.is_empty() {
                    break;
                }
                // ときどき1手戻す
                if !stack.is_empty() && rnd() % 5 == 0 {
                    let m = stack.pop().unwrap();
                    pos.undo_move(m);
                    sb.undo_move(m);
                    continue;
                }
                let m = list.as_slice()[(rnd() % list.len() as u64) as usize];
                pos.do_move(m);
                sb.do_move(m);
                stack.push(m);
            }
        }
        assert!(checked > 1000);
    }
}

#[cfg(test)]
mod sparse_net {
    use super::*;

    /// 立つビットをまばらにした乱数の網を書き出す（速さの見積もり用）。
    /// `HMWR_RIPPLE_SPARSE_OUT=<パス> HMWR_RIPPLE_SPARSE_SHIFT=<ずらす量>` で走らせる。
    #[test]
    #[ignore]
    fn write_sparse_random_net() {
        let path = std::env::var("HMWR_RIPPLE_SPARSE_OUT").unwrap();
        let shift: f32 = std::env::var("HMWR_RIPPLE_SPARSE_SHIFT")
            .unwrap()
            .parse()
            .unwrap();
        let mut net = RippleNet::random_symmetric(5, 2);
        // 自分の升の行は1升に必ず1行足されるので、そこから引くと層1のしきい値が上がる
        for s in 0..81 {
            for c in 0..PIECE_CODES {
                let o = (L1_SELF + s * PIECE_CODES + c) * BITS;
                for n in 0..BITS {
                    net.t1[o + n] -= shift;
                }
            }
        }
        for x in net.c2.iter_mut() {
            *x -= shift;
        }
        let mut f = std::fs::File::create(path).unwrap();
        net.save(&mut f).unwrap();
    }
}
