//! 波紋ネットの入力。盤から、升ごとに足す行の番号を数え上げる。
//!
//! 行番号の決め方は設計書（波紋ネット 実装設計書）の第4章・第5章に従う。
//! 学習側（crates/py 経由）と推論側が同じ関数を通るので、番号の作り方がずれない。
//!
//! 座標は `Square` の添字（筋×9＋段）。段0が一段目で、先手は段の小さい側へ進む。

use himawari_core::{Color, Piece, PieceType, Square};

/// 駒の番号の数。0が空き、1〜14が先手、15〜28が後手。
pub const PIECE_CODES: usize = 29;
/// 盤の外を表す駒の番号（周りの駒の入力でだけ使う）。
pub const OFF_BOARD: u8 = 29;

/// 周囲8方向（筋の差, 段の差）。添字 i の逆向きは 7−i になるよう並べる。
pub const DIRS: [(i8, i8); 8] = [
    (-1, -1),
    (-1, 0),
    (-1, 1),
    (0, -1),
    (0, 1),
    (1, -1),
    (1, 0),
    (1, 1),
];

/// 利きの枠の数。8方向と、先手の桂の2方向、後手の桂の2方向。
pub const SLOTS: usize = 12;
/// 桂の枠の位置（狙う升から見た桂の位置）。先手の桂は段が2つ大きい側にいる。
/// 枠8,9が先手、10,11が後手。反転で 8↔10、9↔11 になる並び。
const KNIGHT_SLOTS: [(i8, i8, Color); 4] = [
    (-1, 2, Color::Black),
    (1, 2, Color::Black),
    (1, -2, Color::White),
    (-1, -2, Color::White),
];

/// 層1の行の範囲。
pub const L1_NEIGHBOR: usize = 0; // d × 30 + 駒
pub const L1_SELF: usize = 240; // 240 + 升 × 29 + 駒
pub const L1_EFFECT: usize = 2589; // 2589 + 枠 × 29 + 駒
/// 層1の行数（詰め物の行を含まない）。
pub const L1_ROWS: usize = 2937;
/// 詰め物の行。全要素0で、足しても変わらない。
pub const L1_PAD: u16 = L1_ROWS as u16;
/// 1升に足す層1の行の上限（周り8＋自分1＋利き12）。
pub const L1_PER_SQ: usize = 21;

/// 玉との位置関係の区分の数。近く25＋遠く8方向。
pub const KING_REGIONS: usize = 33;
/// 玉の行の数（色 × 駒 × 区分）。
pub const KING_ROWS: usize = 2 * PIECE_CODES * KING_REGIONS;

/// 持ち駒の行。色 × (歩18, 香4, 桂4, 銀4, 金4, 角2, 飛2)。
pub const HAND_KINDS: [PieceType; 7] = [
    PieceType::PAWN,
    PieceType::LANCE,
    PieceType::KNIGHT,
    PieceType::SILVER,
    PieceType::GOLD,
    PieceType::BISHOP,
    PieceType::ROOK,
];
pub const HAND_MAX: [usize; 7] = [18, 4, 4, 4, 4, 2, 2];
pub const HAND_PER_COLOR: usize = 38;
pub const HAND_ROWS: usize = 2 * HAND_PER_COLOR;
/// 詰め物の持ち駒の行。
pub const HAND_PAD: u16 = HAND_ROWS as u16;

/// 玉の升の行（色 × 升）。
pub const KSQ_ROWS: usize = 2 * 81;

/// 駒の番号を返す。空きは0。
#[inline]
pub fn piece_code(pc: Piece) -> u8 {
    if pc.is_empty() {
        return 0;
    }
    // 駒種は2〜15（成駒・玉・金・生駒）。先手は1〜14、後手は15〜28へ詰める
    let pt = pc.piece_type().0 - 1;
    if pc.color() == Color::Black {
        pt
    } else {
        pt + 14
    }
}

/// 駒の番号の先後を入れ替える。空きと盤の外はそのまま。
#[inline]
pub const fn swap_code(code: u8) -> u8 {
    match code {
        1..=14 => code + 14,
        15..=28 => code - 14,
        _ => code,
    }
}

/// 番号から駒種と色を戻す。空きと盤の外は None。
#[inline]
fn code_piece(code: u8) -> Option<(Color, PieceType)> {
    match code {
        1..=14 => Some((Color::Black, PieceType(code + 1))),
        15..=28 => Some((Color::White, PieceType(code - 13))),
        _ => None,
    }
}

/// 色cの駒種ptが、1歩の向き (df, dr) へ距離distで利くか。dist ≥ 1。
/// 桂は枠を別に持つので、ここでは常に偽を返す。
fn attacks_along(c: Color, pt: PieceType, df: i8, dr: i8, dist: u8) -> bool {
    // 先手の前は段の小さい側。後手は段の向きを入れ替えて先手の規則で見る
    let dr = if c == Color::Black { dr } else { -dr };
    let diag = df != 0 && dr != 0;
    let step = dist == 1;
    if pt.is_gold_like() {
        // 前・斜め前・横・後ろ
        return step && !(diag && dr == 1);
    }
    match pt {
        PieceType::PAWN => step && df == 0 && dr == -1,
        PieceType::LANCE => df == 0 && dr == -1,
        PieceType::SILVER => step && (diag || (df == 0 && dr == -1)),
        PieceType::KING => step,
        PieceType::BISHOP => diag,
        PieceType::ROOK => !diag,
        PieceType::HORSE => diag || step,
        PieceType::DRAGON => !diag || step,
        _ => false,
    }
}

/// 盤の中なら升の添字を返す。
#[inline]
fn offset(sq: usize, df: i8, dr: i8) -> Option<usize> {
    let f = (sq / 9) as i8 + df;
    let r = (sq % 9) as i8 + dr;
    ((0..9).contains(&f) && (0..9).contains(&r)).then(|| (f * 9 + r) as usize)
}

/// 波紋ネットが読む局面の要約。81升の駒の番号、持ち駒の枚数、玉の升、手番。
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RippleBoard {
    pub codes: [u8; 81],
    /// [色][HAND_KINDSの順]
    pub hands: [[u8; 7]; 2],
    /// [色]。玉がいなければ 81
    pub kings: [u8; 2],
    pub stm: Color,
}

impl RippleBoard {
    /// 盤の読み出し関数から作る。探索の盤とcoreの局面の両方から呼べる形にする。
    pub fn build(
        piece_on: impl Fn(Square) -> Piece,
        hand_count: impl Fn(Color, PieceType) -> u32,
        king: impl Fn(Color) -> Square,
        stm: Color,
    ) -> RippleBoard {
        let mut codes = [0u8; 81];
        for (i, c) in codes.iter_mut().enumerate() {
            *c = piece_code(piece_on(Square::from_index(i as u8)));
        }
        let mut hands = [[0u8; 7]; 2];
        for c in [Color::Black, Color::White] {
            for (k, &pt) in HAND_KINDS.iter().enumerate() {
                hands[c.index()][k] = hand_count(c, pt) as u8;
            }
        }
        let kings = [
            king(Color::Black).index() as u8,
            king(Color::White).index() as u8,
        ];
        RippleBoard {
            codes,
            hands,
            kings,
            stm,
        }
    }

    pub fn from_position(pos: &himawari_core::Position) -> RippleBoard {
        RippleBoard::build(
            |s| pos.piece_on(s),
            |c, pt| pos.hand(c).count(pt),
            |c| pos.king(c),
            pos.side_to_move(),
        )
    }

    /// 盤を180度回して先後を入れ替えた局面。
    pub fn flipped(&self) -> RippleBoard {
        let mut codes = [0u8; 81];
        for s in 0..81 {
            codes[80 - s] = swap_code(self.codes[s]);
        }
        let flip_k = |k: u8| if k < 81 { 80 - k } else { k };
        RippleBoard {
            codes,
            hands: [self.hands[1], self.hands[0]],
            kings: [flip_k(self.kings[1]), flip_k(self.kings[0])],
            stm: self.stm.flip(),
        }
    }

    /// 升sの利きの枠12個の中身（利かせている駒の番号。0は「なし」）。
    #[inline]
    pub fn effect_slots(&self, s: usize) -> [u8; SLOTS] {
        std::array::from_fn(|k| self.slot_code(s, k))
    }

    /// 升sの利きの枠kの中身。0〜7は方向、8〜11は桂。
    #[inline]
    pub fn slot_code(&self, s: usize, k: usize) -> u8 {
        self.slot_code_in(geo(), s, k)
    }

    /// `slot_code` の、幾何の表を呼び手から受け取る版。
    #[inline(always)]
    pub(crate) fn slot_code_in(&self, g: &Geo, s: usize, k: usize) -> u8 {
        if k < 8 {
            // 方向kに最初に見える駒。その駒から s への向きは k の逆
            let len = g.ray_len[s][k] as usize;
            for (i, &cur) in g.rays[s][k][..len].iter().enumerate() {
                let code = self.codes[cur as usize];
                if code == 0 {
                    continue;
                }
                return if g.attacks[code as usize][k][usize::from(i > 0)] {
                    code
                } else {
                    0
                };
            }
            0
        } else {
            let a = g.knights[s][k - 8];
            if a < 81 && self.codes[a as usize] == g.knight_code[k - 8] {
                g.knight_code[k - 8]
            } else {
                0
            }
        }
    }

    /// 升sに足す層1の行。足りない枠は `L1_PAD` で埋める。
    #[inline]
    #[allow(clippy::needless_range_loop)]
    pub fn l1_rows(&self, s: usize, out: &mut [u16; L1_PER_SQ]) {
        let g = geo();
        out.fill(L1_PAD);
        for d in 0..8 {
            let a = g.neigh[s][d];
            let code = if a < 81 {
                self.codes[a as usize]
            } else {
                OFF_BOARD
            };
            out[d] = (L1_NEIGHBOR + d * 30 + code as usize) as u16;
        }
        out[8] = (L1_SELF + s * PIECE_CODES + self.codes[s] as usize) as u16;
        let slots = self.effect_slots(s);
        let mut n = 9;
        for (k, &code) in slots.iter().enumerate() {
            if code != 0 {
                out[n] = (L1_EFFECT + k * PIECE_CODES + code as usize) as u16;
                n += 1;
            }
        }
    }

    /// 升sに足す玉の行（先手玉、後手玉の順）。玉がいなければ番兵 `KING_ROWS`。
    pub fn king_rows(&self, s: usize) -> [u16; 2] {
        let mut out = [KING_ROWS as u16; 2];
        for (c, (o, &k)) in out.iter_mut().zip(&self.kings).enumerate() {
            if k >= 81 {
                continue;
            }
            let region = king_region(s, k as usize);
            *o = ((c * PIECE_CODES + self.codes[s] as usize) * KING_REGIONS + region) as u16;
        }
        out
    }

    /// 立っている持ち駒の行ごとに `f` を呼ぶ（割り当てなし）。
    #[inline]
    pub fn for_hand_rows(&self, mut f: impl FnMut(usize)) {
        for c in 0..2 {
            let mut base = c * HAND_PER_COLOR;
            for (k, &max) in HAND_MAX.iter().enumerate() {
                let n = (self.hands[c][k] as usize).min(max);
                for i in 0..n {
                    f(base + i);
                }
                base += max;
            }
        }
    }

    /// 立っている持ち駒の行。「何枚目か」の行を、持っている枚数ぶん全部立てる。
    pub fn hand_rows(&self, out: &mut Vec<u16>) {
        for c in 0..2 {
            let mut base = c * HAND_PER_COLOR;
            for (k, &max) in HAND_MAX.iter().enumerate() {
                let n = (self.hands[c][k] as usize).min(max);
                out.extend((0..n).map(|i| (base + i) as u16));
                base += max;
            }
        }
    }

    /// 玉の升の行（先手、後手）。玉がいなければ番兵 `KSQ_ROWS`。
    pub fn ksq_rows(&self) -> [u16; 2] {
        let mut out = [KSQ_ROWS as u16; 2];
        for (c, (o, &k)) in out.iter_mut().zip(&self.kings).enumerate() {
            if k < 81 {
                *o = (c * 81 + k as usize) as u16;
            }
        }
        out
    }
}

/// 盤の形だけで決まる表。最初の呼び出しで作る。
pub(crate) struct Geo {
    /// [升][方向] 隣の升（81は盤の外）
    pub(crate) neigh: [[u8; 8]; 81],
    /// [升][方向] その方向の升を近い順に
    pub(crate) rays: [[[u8; 8]; 8]; 81],
    pub(crate) ray_len: [[u8; 8]; 81],
    /// [升][方向] その方向の升の集合（81ビット）
    pub(crate) ray_bb: [[u128; 8]; 81],
    /// [升][桂の枠] 桂のいる升（81は盤の外）
    knights: [[u8; 4]; 81],
    /// [桂のいる升][桂の枠] その桂が狙う升（81は盤の外）。`knights` の逆引き
    pub(crate) knight_targets: [[u8; 4]; 81],
    knight_code: [u8; 4],
    /// [駒の番号][方向][距離が1か2以上か] 方向dの先にいる駒が、元の升へ利くか
    pub(crate) attacks: [[[bool; 2]; 8]; 30],
    /// [升][玉の升] 区分
    pub(crate) region: [[u8; 81]; 81],
}

pub(crate) fn geo() -> &'static Geo {
    static G: std::sync::OnceLock<Box<Geo>> = std::sync::OnceLock::new();
    G.get_or_init(|| {
        let mut g = Box::new(Geo {
            neigh: [[81; 8]; 81],
            rays: [[[0; 8]; 8]; 81],
            ray_len: [[0; 8]; 81],
            ray_bb: [[0; 8]; 81],
            knights: [[81; 4]; 81],
            knight_targets: [[81; 4]; 81],
            knight_code: [0; 4],
            attacks: [[[false; 2]; 8]; 30],
            region: [[0; 81]; 81],
        });
        for s in 0..81 {
            for (d, &(df, dr)) in DIRS.iter().enumerate() {
                if let Some(a) = offset(s, df, dr) {
                    g.neigh[s][d] = a as u8;
                }
                let mut cur = s;
                let mut n = 0;
                while let Some(next) = offset(cur, df, dr) {
                    g.rays[s][d][n] = next as u8;
                    g.ray_bb[s][d] |= 1u128 << next;
                    n += 1;
                    cur = next;
                }
                g.ray_len[s][d] = n as u8;
            }
            for (k, &(df, dr, _)) in KNIGHT_SLOTS.iter().enumerate() {
                if let Some(a) = offset(s, df, dr) {
                    g.knights[s][k] = a as u8;
                    g.knight_targets[a][k] = s as u8;
                }
            }
            for k in 0..81 {
                g.region[s][k] = king_region_slow(s, k) as u8;
            }
        }
        for (k, &(_, _, c)) in KNIGHT_SLOTS.iter().enumerate() {
            g.knight_code[k] = piece_code(Piece::new(c, PieceType::KNIGHT));
        }
        for code in 1..29u8 {
            let (c, pt) = code_piece(code).unwrap();
            for (d, &(df, dr)) in DIRS.iter().enumerate() {
                g.attacks[code as usize][d][0] = attacks_along(c, pt, -df, -dr, 1);
                g.attacks[code as usize][d][1] = attacks_along(c, pt, -df, -dr, 2);
            }
        }
        g
    })
}

/// 玉kから見た升sの区分（0〜32）。
#[inline]
pub fn king_region(s: usize, k: usize) -> usize {
    geo().region[s][k] as usize
}

fn king_region_slow(s: usize, k: usize) -> usize {
    let dx = (s / 9) as i32 - (k / 9) as i32;
    let dy = (s % 9) as i32 - (k % 9) as i32;
    if dx.abs() <= 2 && dy.abs() <= 2 {
        return ((dy + 2) * 5 + (dx + 2)) as usize;
    }
    let ex = if 2 * dx.abs() > dy.abs() {
        dx.signum()
    } else {
        0
    };
    let ey = if 2 * dy.abs() > dx.abs() {
        dy.signum()
    } else {
        0
    };
    let d = DIRS
        .iter()
        .position(|&(f, r)| i32::from(f) == ex && i32::from(r) == ey)
        .expect("遠くの区分は8方向のどれかになる");
    25 + d
}

/// 反転（升 s → 80−s、駒の先後を入れ替え）で、層1の行が移る先。詰め物は自分へ。
pub fn flip_l1_row(row: usize) -> usize {
    if row >= L1_ROWS {
        return row;
    }
    if row < L1_SELF {
        let (d, code) = (row / 30, row % 30);
        return L1_NEIGHBOR + (7 - d) * 30 + swap_code(code as u8) as usize;
    }
    if row < L1_EFFECT {
        let r = row - L1_SELF;
        let (s, code) = (r / PIECE_CODES, r % PIECE_CODES);
        return L1_SELF + (80 - s) * PIECE_CODES + swap_code(code as u8) as usize;
    }
    let r = row - L1_EFFECT;
    let (k, code) = (r / PIECE_CODES, r % PIECE_CODES);
    let fk = if k < 8 { 7 - k } else { 8 + (k - 8 + 2) % 4 };
    L1_EFFECT + fk * PIECE_CODES + swap_code(code as u8) as usize
}

/// 反転で、玉の行が移る先。番兵は自分へ。
pub fn flip_king_row(row: usize) -> usize {
    if row >= KING_ROWS {
        return row;
    }
    let region = row % KING_REGIONS;
    let code = (row / KING_REGIONS) % PIECE_CODES;
    let c = row / (KING_REGIONS * PIECE_CODES);
    let fr = if region < 25 {
        24 - region
    } else {
        25 + 7 - (region - 25)
    };
    ((1 - c) * PIECE_CODES + swap_code(code as u8) as usize) * KING_REGIONS + fr
}

/// 反転で、持ち駒の行が移る先。
pub fn flip_hand_row(row: usize) -> usize {
    if row >= HAND_ROWS {
        return row;
    }
    (row + HAND_PER_COLOR) % HAND_ROWS
}

/// 反転で、玉の升の行が移る先。
pub fn flip_ksq_row(row: usize) -> usize {
    if row >= KSQ_ROWS {
        return row;
    }
    let (c, s) = (row / 81, row % 81);
    (1 - c) * 81 + 80 - s
}

#[cfg(test)]
mod tests {
    use super::*;
    use himawari_core::Position;
    use himawari_core::attacks::attacks;

    const SFENS: [&str; 4] = [
        himawari_core::SFEN_STARTPOS,
        "ln1g3nl/1r1sg1k2/p1pppsbpp/1p3pp2/7P1/2P1P4/PPSP1PP1P/1B3S1R1/LN1GKG1NL b - 21",
        "l6nl/5+P1gk/2np1S3/p1p4Pp/3P2Sp1/1PPb2P1P/P5GS1/R8/LN4bKL w RGgsn5p 1",
        "8l/1l+R2P3/p2pBG1pp/kps1p4/Nn1P2G2/P1P1P2PP/1PS6/1KSG3+r1/LN2+p3L w Sbgn2p 124",
    ];

    fn occ_of(pos: &Position) -> himawari_core::Bitboard {
        pos.occupied()
    }

    /// 利きの枠の中身を、coreの利きから数え直した値と突き合わせる。
    #[test]
    fn effect_slots_match_core_attacks() {
        for sfen in SFENS {
            let pos = Position::from_sfen(sfen).unwrap();
            let b = RippleBoard::from_position(&pos);
            let occ = occ_of(&pos);
            for s in 0..81 {
                let slots = b.effect_slots(s);
                // 枠に入った駒は、実際にsへ利いている
                let mut seen = 0usize;
                for a in 0..81 {
                    let pc = pos.piece_on(Square::from_index(a as u8));
                    if pc.is_empty() {
                        continue;
                    }
                    if attacks(pc, Square::from_index(a as u8), occ)
                        .test(Square::from_index(s as u8))
                    {
                        seen += 1;
                        // aにいる駒の番号が、どこかの枠に入っている
                        assert!(
                            slots.contains(&piece_code(pc)),
                            "{sfen}: 升{s}へ利く{a}の駒が枠にない"
                        );
                    }
                }
                let filled = slots.iter().filter(|&&c| c != 0).count();
                assert_eq!(filled, seen, "{sfen}: 升{s}の枠の数");
            }
        }
    }

    #[test]
    fn flip_maps_are_involutions() {
        for r in 0..=L1_ROWS {
            assert_eq!(flip_l1_row(flip_l1_row(r)), r);
        }
        for r in 0..=KING_ROWS {
            assert_eq!(flip_king_row(flip_king_row(r)), r);
        }
        for r in 0..=HAND_ROWS {
            assert_eq!(flip_hand_row(flip_hand_row(r)), r);
        }
        for r in 0..=KSQ_ROWS {
            assert_eq!(flip_ksq_row(flip_ksq_row(r)), r);
        }
    }

    /// 反転した局面の入力は、元の局面の入力を反転の対応で移したものと一致する。
    #[test]
    fn flipped_board_gives_flipped_rows() {
        for sfen in SFENS {
            let b = RippleBoard::from_position(&Position::from_sfen(sfen).unwrap());
            let f = b.flipped();
            for s in 0..81 {
                let mut a = [0u16; L1_PER_SQ];
                let mut c = [0u16; L1_PER_SQ];
                b.l1_rows(s, &mut a);
                f.l1_rows(80 - s, &mut c);
                let mut a: Vec<usize> = a.iter().map(|&r| flip_l1_row(r as usize)).collect();
                let mut c: Vec<usize> = c.iter().map(|&r| r as usize).collect();
                a.sort();
                c.sort();
                assert_eq!(a, c, "{sfen}: 升{s}の層1の行");

                let ka = b.king_rows(s).map(|r| flip_king_row(r as usize));
                let kc = f.king_rows(80 - s).map(|r| r as usize);
                assert_eq!([ka[1], ka[0]], kc, "{sfen}: 升{s}の玉の行");
            }
            let mut ha = Vec::new();
            let mut hc = Vec::new();
            b.hand_rows(&mut ha);
            f.hand_rows(&mut hc);
            let mut ha: Vec<usize> = ha.iter().map(|&r| flip_hand_row(r as usize)).collect();
            ha.sort();
            let mut hc: Vec<usize> = hc.iter().map(|&r| r as usize).collect();
            hc.sort();
            assert_eq!(ha, hc);
            let ka = b.ksq_rows().map(|r| flip_ksq_row(r as usize));
            assert_eq!([ka[1], ka[0]], f.ksq_rows().map(|r| r as usize));
        }
    }

    #[test]
    fn row_counts_match_design() {
        assert_eq!(L1_SELF, 8 * 30);
        assert_eq!(L1_EFFECT, L1_SELF + 81 * PIECE_CODES);
        assert_eq!(L1_ROWS, L1_EFFECT + SLOTS * PIECE_CODES);
        assert_eq!(KING_ROWS, 1914);
        assert_eq!(HAND_PER_COLOR, HAND_MAX.iter().sum::<usize>());
    }
}
