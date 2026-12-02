//! 評価関数インターフェース。
//!
//! enumディスパッチ。駒割＋tempoのMaterialと、NNUE。
//! NNUEはHalfKPに、利きを入力にする側のaccumulatorを足した構成である（構成は build.rs）。
//! push/popはdo_move/undo_moveと対で呼ぶ契約。

use std::sync::{Arc, RwLock};

use himawari_core::Color;
#[cfg(test)]
use himawari_core::Position;

use crate::nnue::NnueNetwork;
use crate::nnue_acc::{EvalBoard, NnueState};
use crate::ripple::{RippleBoard, RippleNet};
use crate::value::Value;

const TEMPO: Value = 20;

pub enum Evaluator {
    Material(MaterialEval),
    Nnue(NnueEval),
    /// 波紋ネット（実験中）。2値の網は深さごとに差分で計算する。連続値の網は全計算
    Ripple(RippleEval),
}

pub struct RippleEval {
    net: Arc<RippleNet>,
    /// 深さごとの盤と計算済みの状態。`new_search` で作る
    stack: Option<Box<crate::ripple::incr::RippleStack>>,
}

impl Evaluator {
    pub fn ripple(net: Arc<RippleNet>) -> Evaluator {
        Evaluator::Ripple(RippleEval { net, stack: None })
    }
}

/// 波紋ネットが読む盤の要約を局面から作る。
fn ripple_board<B: EvalBoard + ?Sized>(pos: &B) -> RippleBoard {
    RippleBoard::build(
        |s| pos.piece_on(s),
        |c, pt| pos.hand_count(c, pt),
        |c| pos.king(c),
        pos.side_to_move(),
    )
}

/// 差分計算を使わず毎回全部を計算し直すか（速さの比較用、環境変数 HMWR_RIPPLE_FULL）。
fn ripple_force_full() -> bool {
    static ON: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    *ON.get_or_init(|| std::env::var_os("HMWR_RIPPLE_FULL").is_some())
}

/// 読み込んだ波紋ネット。USIのEvalFileが波紋ネットなら、NNUEの代わりにここへ置く。
/// スレッドの組み立て（`thread.rs`）はNNUEのネットを渡されなかったとき、ここを見る。
static RIPPLE_NET: RwLock<Option<Arc<RippleNet>>> = RwLock::new(None);

pub fn set_ripple_net(net: Option<Arc<RippleNet>>) {
    *RIPPLE_NET.write().unwrap() = net;
}

pub fn ripple_net() -> Option<Arc<RippleNet>> {
    RIPPLE_NET.read().unwrap().clone()
}

/// NNUE評価。ネットは全スレッド共有、
/// accumulatorスタックはスレッドローカル。
pub struct NnueEval {
    net: Arc<NnueNetwork>,
    state: NnueState,
}

#[derive(Default)]
pub struct MaterialEval {
    depth: i32,
}

impl Evaluator {
    pub fn material() -> Evaluator {
        Evaluator::Material(MaterialEval::default())
    }

    pub fn nnue(net: Arc<NnueNetwork>) -> Evaluator {
        Evaluator::Nnue(NnueEval {
            net,
            state: NnueState::new(),
        })
    }

    pub fn new_search<B: EvalBoard + ?Sized>(&mut self, pos: &B) {
        match self {
            Evaluator::Material(m) => m.depth = 0,
            Evaluator::Nnue(n) => n.state.reset(),
            Evaluator::Ripple(r) => {
                let b = ripple_board(pos);
                match &mut r.stack {
                    Some(t) => t.reset(b),
                    t => *t = Some(Box::new(crate::ripple::incr::RippleStack::new(b))),
                }
            }
        }
    }

    pub fn push<B: EvalBoard + ?Sized>(&mut self, pos: &B) {
        match self {
            Evaluator::Material(m) => m.depth += 1,
            Evaluator::Nnue(n) => n.state.push(pos),
            Evaluator::Ripple(r) => {
                if let Some(t) = &mut r.stack {
                    t.push(&pos.dirty());
                }
            }
        }
    }

    pub fn pop(&mut self) {
        match self {
            Evaluator::Material(m) => {
                m.depth -= 1;
                debug_assert!(m.depth >= 0, "push/popの対応が壊れている");
            }
            Evaluator::Nnue(n) => n.state.pop(),
            Evaluator::Ripple(r) => {
                if let Some(t) = &mut r.stack {
                    t.pop();
                }
            }
        }
    }

    /// 手番視点の評価値。盤はcoreの局面でも探索の盤（`SearchBoard`）でもよい。
    pub fn evaluate<B: EvalBoard + ?Sized>(&mut self, pos: &B) -> Value {
        match self {
            Evaluator::Material(_) => {
                let m = pos.material();
                let v = if pos.side_to_move() == Color::Black {
                    m
                } else {
                    -m
                };
                v + TEMPO
            }
            Evaluator::Nnue(n) => n.state.evaluate(&n.net, pos),
            Evaluator::Ripple(r) => {
                let net = &r.net;
                let Some(qn) = net.qnet.as_deref().filter(|_| !net.is_relaxed()) else {
                    return net.evaluate(&ripple_board(pos)).clamp(-20000, 20000);
                };
                use crate::ripple::incr;
                let stack = r
                    .stack
                    .get_or_insert_with(|| Box::new(incr::RippleStack::new(ripple_board(pos))));
                debug_assert!(*stack.board() == ripple_board(pos), "盤が局面とずれた");
                let st = if ripple_force_full() {
                    stack.evaluate_full(qn, net.depth())
                } else {
                    stack.evaluate(qn, net.depth())
                };
                let v = incr::head(qn, net, st) * crate::ripple::SIGMOID_SCALE;
                (v.round() as i32).clamp(-20000, 20000)
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use himawari_core::SFEN_STARTPOS;

    #[test]
    fn material_is_symmetric_at_start() {
        let pos = Position::from_sfen(SFEN_STARTPOS).unwrap();
        let mut ev = Evaluator::material();
        ev.new_search(&pos);
        assert_eq!(ev.evaluate(&pos), TEMPO);
    }

    #[test]
    fn capture_changes_material() {
        // 先手が歩得している局面
        let pos = Position::from_sfen("4k4/9/9/9/9/9/9/9/4K4 b P 1").unwrap();
        let mut ev = Evaluator::material();
        ev.new_search(&pos);
        assert!(ev.evaluate(&pos) > TEMPO);
    }
}

#[cfg(test)]
mod ripple_tests {
    use super::*;
    use crate::board::SearchBoard;
    use crate::ripple::incr;
    use himawari_core::MoveList;

    /// 探索の盤で進め戻ししながら評価器を呼び、評価値が全計算から求めた値と一致する。
    /// 評価を飛ばす深さ、null move、探索の根の作り直しを含む。
    #[test]
    fn ripple_evaluator_matches_full_on_search_board() {
        for bit_rows in [false, true] {
            let mut net = RippleNet::random_symmetric(3, 2);
            if bit_rows {
                // 読み出しをビットごとの行の和にする（`--readout bits` で学習した網の形）
                for sj in 0..81 * crate::ripple::GROUPS {
                    let o = sj * 256 * crate::ripple::GLOBAL;
                    for v in 0..256usize {
                        if v.count_ones() == 1 {
                            continue;
                        }
                        for n in 0..crate::ripple::GLOBAL {
                            net.readout[o + v * crate::ripple::GLOBAL + n] = (0..8)
                                .filter(|i| v >> i & 1 == 1)
                                .map(|i| net.readout[o + (1 << i) * crate::ripple::GLOBAL + n])
                                .sum();
                        }
                    }
                }
            }
            check_evaluator(Arc::new(net.prepare()));
        }
    }

    fn check_evaluator(net: Arc<RippleNet>) {
        let qn = net.qnet.as_deref().unwrap();
        let mut ev = Evaluator::ripple(net.clone());
        let mut seed = 0x5DEECE66Du64;
        let mut rnd = move || {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            seed
        };
        let mut checked = 0;
        for _ in 0..20 {
            let mut sb =
                SearchBoard::new(Position::from_sfen(himawari_core::SFEN_STARTPOS).unwrap());
            ev.new_search(&sb);
            let mut moves: Vec<Option<himawari_core::Move>> = Vec::new();
            for _ in 0..150 {
                let mut list = MoveList::default();
                sb.generate_legal(true, &mut list);
                if list.is_empty() {
                    break;
                }
                if !moves.is_empty() && rnd().is_multiple_of(4) {
                    ev.pop();
                    match moves.pop().unwrap() {
                        Some(m) => sb.undo_move(m),
                        None => sb.undo_null_move(),
                    }
                } else if !sb.in_check() && rnd().is_multiple_of(16) {
                    sb.do_null_move();
                    ev.push(&sb);
                    moves.push(None);
                } else {
                    let m = list.as_slice()[(rnd() % list.len() as u64) as usize];
                    sb.do_move(m);
                    ev.push(&sb);
                    moves.push(Some(m));
                }
                if rnd().is_multiple_of(60) {
                    ev.new_search(&sb);
                    moves.clear();
                }
                if rnd().is_multiple_of(3) {
                    continue;
                }
                let b = ripple_board(&sb);
                let st = incr::full(qn, net.depth(), &b);
                let want = ((incr::head(qn, &net, &st) * crate::ripple::SIGMOID_SCALE).round()
                    as i32)
                    .clamp(-20000, 20000);
                assert_eq!(ev.evaluate(&sb), want);
                checked += 1;
            }
        }
        assert!(checked > 500, "{checked}");
    }
}
