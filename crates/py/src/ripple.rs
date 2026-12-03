//! 波紋ネットの学習側への入力の受け渡し。
//!
//! 行番号は推論と同じ `himawari_engine::ripple::features` で作る。

use numpy::{IntoPyArray, PyArray1};
use pyo3::prelude::*;
use pyo3::types::PyDict;
use rayon::prelude::*;

use himawari_core::packed_sfen::{PSV_BYTES, PackedSfenValue, unpack};
use himawari_core::{MoveList, Position, generate_legal};
use himawari_engine::ripple::features::*;
use himawari_engine::ripple::{RippleBoard, RippleNet};

const SIGMOID_SCALE: f32 = 600.0;

struct Sample {
    l1: Vec<i32>,
    kr: Vec<i32>,
    hand: Vec<i32>,
    ksq: [i32; 2],
    codes: [u8; 81],
    stm: u8,
    target: f32,
    next: Option<(Vec<i32>, Vec<i32>)>,
}

fn board_rows(b: &RippleBoard) -> (Vec<i32>, Vec<i32>) {
    let mut l1 = Vec::with_capacity(81 * L1_PER_SQ);
    let mut kr = Vec::with_capacity(81 * 2);
    let mut rows = [0u16; L1_PER_SQ];
    for s in 0..81 {
        b.l1_rows(s, &mut rows);
        l1.extend(rows.iter().map(|&r| i32::from(r)));
        kr.extend(b.king_rows(s).iter().map(|&r| i32::from(r)));
    }
    (l1, kr)
}

/// 1手進めた局面。記録の指し手が合法ならそれを、そうでなければ最初の合法手を指す。
/// 合法手がなければ None。
fn next_position(pos: &Position, m16: u16) -> Option<Position> {
    let mut p = pos.clone();
    let mv = himawari_core::Move16::from_yaneura(m16)
        .and_then(|m| p.to_move(m))
        .filter(|&m| p.pseudo_legal(m) && p.is_legal(m));
    let mv = match mv {
        Some(m) => m,
        None => {
            let mut list = MoveList::default();
            generate_legal(&p, false, &mut list);
            *list.as_slice().first()?
        }
    };
    p.do_move(mv);
    Some(p)
}

fn extract_one(
    raw: &[u8; PSV_BYTES],
    lambda_: f32,
    score_clamp: i16,
    with_next: bool,
) -> Option<Sample> {
    let rec = PackedSfenValue::from_bytes(raw);
    let pos = unpack(&rec.sfen, rec.game_ply).ok()?;
    let b = RippleBoard::from_position(&pos);
    let (l1, kr) = board_rows(&b);
    let mut hand = Vec::with_capacity(HAND_PER_COLOR);
    b.hand_rows(&mut hand);
    let mut hand: Vec<i32> = hand.iter().map(|&r| i32::from(r)).collect();
    hand.resize(HAND_PER_COLOR, i32::from(HAND_PAD));
    let score = if score_clamp > 0 {
        rec.score.clamp(-score_clamp, score_clamp)
    } else {
        rec.score
    };
    let p_score = 1.0 / (1.0 + (-f32::from(score) / SIGMOID_SCALE).exp());
    let p_result = (f32::from(rec.game_result) + 1.0) / 2.0;
    let next = if with_next {
        let np = next_position(&pos, rec.move16).unwrap_or_else(|| pos.clone());
        Some(board_rows(&RippleBoard::from_position(&np)))
    } else {
        None
    };
    Some(Sample {
        l1,
        kr,
        hand,
        ksq: b.ksq_rows().map(i32::from),
        codes: b.codes,
        stm: b.stm.index() as u8,
        target: lambda_ * p_score + (1.0 - lambda_) * p_result,
        next,
    })
}

/// バッチを抽出して辞書で返す。配列は平らにしてあり、学習側で形を戻す。
///
/// - `l1`: [N, 81, 21]（詰め物は `L1_PAD`）
/// - `kr`: [N, 81, 2]（玉がなければ `KING_ROWS`）
/// - `hand`: [N, 38]（詰め物は `HAND_PAD`）
/// - `ksq`: [N, 2]、`codes`: [N, 81]、`stm`: [N]、`target`: [N]
/// - `with_next` なら `l1_next`・`kr_next`（1手進めた局面）
#[pyfunction]
#[pyo3(signature = (records, lambda_ = 0.7, score_clamp = 0, with_next = false))]
pub fn ripple_extract_batch<'py>(
    py: Python<'py>,
    records: &[u8],
    lambda_: f32,
    score_clamp: i16,
    with_next: bool,
) -> PyResult<Bound<'py, PyDict>> {
    if !records.len().is_multiple_of(PSV_BYTES) {
        return Err(pyo3::exceptions::PyValueError::new_err(
            "バイト数が40の倍数でない",
        ));
    }
    let per: Vec<Sample> = py.allow_threads(|| {
        records
            .par_chunks_exact(PSV_BYTES)
            .filter_map(|c| extract_one(c.try_into().unwrap(), lambda_, score_clamp, with_next))
            .collect()
    });
    let n = per.len();
    let mut l1 = Vec::with_capacity(n * 81 * L1_PER_SQ);
    let mut kr = Vec::with_capacity(n * 162);
    let mut hand = Vec::with_capacity(n * HAND_PER_COLOR);
    let mut ksq = Vec::with_capacity(n * 2);
    let mut codes = Vec::with_capacity(n * 81);
    let mut stm = Vec::with_capacity(n);
    let mut target = Vec::with_capacity(n);
    let mut l1n = Vec::new();
    let mut krn = Vec::new();
    for s in per {
        l1.extend(s.l1);
        kr.extend(s.kr);
        hand.extend(s.hand);
        ksq.extend(s.ksq);
        codes.extend(s.codes.iter().map(|&c| i32::from(c)));
        stm.push(i32::from(s.stm));
        target.push(s.target);
        if let Some((a, b)) = s.next {
            l1n.extend(a);
            krn.extend(b);
        }
    }
    let d = PyDict::new(py);
    d.set_item("n", n)?;
    d.set_item("l1", l1.into_pyarray(py))?;
    d.set_item("kr", kr.into_pyarray(py))?;
    d.set_item("hand", hand.into_pyarray(py))?;
    d.set_item("ksq", ksq.into_pyarray(py))?;
    d.set_item("codes", codes.into_pyarray(py))?;
    d.set_item("stm", stm.into_pyarray(py))?;
    d.set_item("target", target.into_pyarray(py))?;
    if with_next {
        d.set_item("l1_next", l1n.into_pyarray(py))?;
        d.set_item("kr_next", krn.into_pyarray(py))?;
    }
    Ok(d)
}

/// 反転の対応表と次元。学習側が重みを結ぶのに使う。
#[pyfunction]
pub fn ripple_tables(py: Python<'_>) -> PyResult<Bound<'_, PyDict>> {
    let d = PyDict::new(py);
    let map = |n: usize, f: fn(usize) -> usize| -> Bound<'_, PyArray1<i64>> {
        (0..n)
            .map(|r| f(r) as i64)
            .collect::<Vec<_>>()
            .into_pyarray(py)
    };
    d.set_item("l1_flip", map(L1_ROWS, flip_l1_row))?;
    d.set_item("king_flip", map(KING_ROWS, flip_king_row))?;
    d.set_item("hand_flip", map(HAND_ROWS, flip_hand_row))?;
    d.set_item("ksq_flip", map(KSQ_ROWS, flip_ksq_row))?;
    d.set_item("L1_ROWS", L1_ROWS)?;
    d.set_item("L1_PER_SQ", L1_PER_SQ)?;
    d.set_item("KING_ROWS", KING_ROWS)?;
    d.set_item("HAND_ROWS", HAND_ROWS)?;
    d.set_item("HAND_PER_COLOR", HAND_PER_COLOR)?;
    d.set_item("KSQ_ROWS", KSQ_ROWS)?;
    d.set_item("PIECE_CODES", PIECE_CODES)?;
    Ok(d)
}

/// 学習側が展開した重みから波紋ネットのファイルを書く。並びは `RippleNet` の各欄と同じ。
#[pyfunction]
#[pyo3(signature = (path, lineage, layers, t1, t2, c2, tk, readout, hand, ksq, g0, w1, b1, w2, b2, wo, bo, psqt_board, psqt_hand))]
#[allow(clippy::too_many_arguments)]
pub fn ripple_save(
    path: &str,
    lineage: &str,
    layers: usize,
    t1: Vec<f32>,
    t2: Vec<f32>,
    c2: Vec<f32>,
    tk: Vec<f32>,
    readout: Vec<f32>,
    hand: Vec<f32>,
    ksq: Vec<f32>,
    g0: Vec<f32>,
    w1: Vec<f32>,
    b1: Vec<f32>,
    w2: Vec<f32>,
    b2: Vec<f32>,
    wo: Vec<f32>,
    bo: f32,
    psqt_board: Vec<f32>,
    psqt_hand: Vec<f32>,
) -> PyResult<()> {
    let net = RippleNet {
        layers,
        t1,
        t2,
        c2,
        tk,
        readout,
        hand,
        ksq,
        g0,
        w1,
        b1,
        w2,
        b2,
        wo,
        bo,
        psqt_board,
        psqt_hand,
        lineage: lineage.to_string(),
        t2n: Vec::new(),
        qnet: None,
    };
    let mut buf = Vec::new();
    net.save(&mut buf)
        .map_err(|e| pyo3::exceptions::PyIOError::new_err(e.to_string()))?;
    // 読み直して長さを検査する。欄の取り違えは読み込みの失敗で分かる
    RippleNet::load(&mut buf.as_slice()).map_err(pyo3::exceptions::PyValueError::new_err)?;
    std::fs::write(path, buf).map_err(|e| pyo3::exceptions::PyIOError::new_err(e.to_string()))
}

/// 波紋ネットのファイルで、psvの局面をロジット（手番視点）で評価する。
/// 状態のビット（層1・層2）の立っている数も返す。
#[pyfunction]
pub fn ripple_evaluate_records(
    path: &str,
    records: &[u8],
) -> PyResult<(Vec<f32>, Vec<u32>, Vec<u32>)> {
    let mut f = std::fs::File::open(path)
        .map_err(|e| pyo3::exceptions::PyIOError::new_err(e.to_string()))?;
    let net = RippleNet::load(&mut f).map_err(pyo3::exceptions::PyValueError::new_err)?;
    let res: Vec<(f32, u32, u32)> = records
        .par_chunks_exact(PSV_BYTES)
        .map(|c| {
            let rec = PackedSfenValue::from_bytes(c.try_into().unwrap());
            let pos =
                unpack(&rec.sfen, rec.game_ply).map_err(pyo3::exceptions::PyValueError::new_err)?;
            let b = RippleBoard::from_position(&pos);
            if net.is_relaxed() {
                return Ok((net.evaluate_logit(&b), 0, 0));
            }
            let st = net.compute(&b);
            let on1 = st.bits1.iter().map(|x| x.count_ones()).sum();
            let on2 = st.bits2.iter().map(|x| x.count_ones()).sum();
            Ok((net.head(&b, &st.global), on1, on2))
        })
        .collect::<PyResult<_>>()?;
    Ok((
        res.iter().map(|r| r.0).collect(),
        res.iter().map(|r| r.1).collect(),
        res.iter().map(|r| r.2).collect(),
    ))
}
