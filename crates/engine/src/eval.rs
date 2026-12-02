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
    /// 波紋ネット（実験中）。前回評価した局面との差で直す（2値の網）。連続値の網は全計算
    Ripple(RippleEval),
}

pub struct RippleEval {
    net: Arc<RippleNet>,
    st: Option<Box<crate::ripple::incr::IncState>>,
    /// 探索の進め戻しに合わせて直す盤の要約。`new_search` で作る
    tracker: Option<Box<crate::ripple::incr::Tracker>>,
}

impl Evaluator {
    pub fn ripple(net: Arc<RippleNet>) -> Evaluator {
        Evaluator::Ripple(RippleEval {
            net,
            st: None,
            tracker: None,
        })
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
                match &mut r.tracker {
                    Some(t) => {
                        t.cur = b;
                        t.touched = crate::ripple::incr::SqSet::ALL;
                    }
                    t => *t = Some(Box::new(crate::ripple::incr::Tracker::new(b))),
                }
            }
        }
    }

    pub fn push<B: EvalBoard + ?Sized>(&mut self, pos: &B) {
        match self {
            Evaluator::Material(m) => m.depth += 1,
            Evaluator::Nnue(n) => n.state.push(pos),
            Evaluator::Ripple(r) => {
                if let Some(t) = &mut r.tracker {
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
                if let Some(t) = &mut r.tracker {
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
                let tr = r
                    .tracker
                    .get_or_insert_with(|| Box::new(incr::Tracker::new(ripple_board(pos))));
                debug_assert!(tr.cur == ripple_board(pos), "盤の要約が局面とずれた");
                match &mut r.st {
                    Some(st) if !ripple_force_full() => {
                        incr::update_from(qn, net.depth(), st, &tr.cur, tr.touched)
                    }
                    st => *st = Some(Box::new(incr::full(qn, net.depth(), &tr.cur))),
                }
                tr.touched = incr::SqSet::default();
                let v = incr::head(qn, net, r.st.as_ref().unwrap()) * crate::ripple::SIGMOID_SCALE;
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
