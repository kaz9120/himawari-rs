"""波紋ネットの学習側のモデル。

設計は「波紋ネット 実装設計書」（2026-12-02）に従う。升の層1・層2、読み出し、後段、
駒の点数の近道を持つ。推論側（crates/engine/src/ripple）と同じ計算を浮動小数で行う。

先後の対称性（設計書 第9章）は重みの結び方で持つ。学習するのは表の半分で、
残りの半分は反転の対応表で作る。対応表は推論と同じRustの関数から受け取る。

状態の作り方（act）:
- binary: 合計が正なら1。逆方向は合計が0の近く（|z| < 1）だけ傾き1を通す
- relaxed: clamp(z, 0, 1)。2値化の代わりの連続値。網の形の容量を見る統制
"""

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F

import himawari

_T = himawari.ripple_tables()
L1_ROWS = _T["L1_ROWS"]
L1_PER_SQ = _T["L1_PER_SQ"]
KING_ROWS = _T["KING_ROWS"]
HAND_ROWS = _T["HAND_ROWS"]
HAND_PER_COLOR = _T["HAND_PER_COLOR"]
KSQ_ROWS = _T["KSQ_ROWS"]
PIECE_CODES = _T["PIECE_CODES"]

BITS = 32
HALF = BITS // 2
GLOBAL = 128
GHALF = GLOBAL // 2
GROUPS = 4
H1 = 16
H2 = 32


def _swap_code(c):
    if 1 <= c <= 14:
        return c + 14
    if 15 <= c <= 28:
        return c - 14
    return c


def _psqt_board_flip():
    idx = np.zeros(81 * PIECE_CODES, dtype=np.int64)
    for s in range(81):
        for c in range(PIECE_CODES):
            idx[s * PIECE_CODES + c] = (80 - s) * PIECE_CODES + _swap_code(c)
    return idx


class _BinarySTE(torch.autograd.Function):
    @staticmethod
    def forward(ctx, z):
        ctx.save_for_backward(z)
        return (z > 0).to(z.dtype)

    @staticmethod
    def backward(ctx, g):
        (z,) = ctx.saved_tensors
        return g * (z.abs() < 1.0).to(g.dtype)


class RippleModel(nn.Module):
    def __init__(self, layers=2, act="binary", readout="bits", bits=BITS):
        super().__init__()
        if layers not in (1, 2, 3):
            raise ValueError("layers は1か2か3")
        if act not in ("binary", "relaxed", "anneal"):
            raise ValueError("act は binary か relaxed か anneal")
        if readout not in ("bits", "table"):
            raise ValueError("readout は bits か table")
        self.layers = layers
        self.act = act
        # 升の層のビット数。推論側は32だけを持つ。ほかの値は検証損失の足切り用
        self.bits = bits
        self.half = bits // 2
        # anneal: clamp(k·z + 0.5, 0, 1)。kを学習の進みで上げ、Noneなら2値（STE）
        self.anneal_k = 1.0 if act == "anneal" else None
        # table: 段階2。256通りの行を自由に持つ。行 = ビットごとの行の和 + 残差。
        # 残差は直接学習し、ビットへの勾配はビットごとの行（段階1）から取る
        self.readout = readout
        for name in ("l1_flip", "king_flip", "hand_flip", "ksq_flip"):
            self.register_buffer(name, torch.from_numpy(np.asarray(_T[name], dtype=np.int64)),
                                 persistent=False)
        self.register_buffer("psqt_flip", torch.from_numpy(_psqt_board_flip()), persistent=False)

        # 合計がおよそ標準偏差1になる大きさで始める。層1は1升に約13行が立つ
        self.t1 = nn.Parameter(torch.empty(L1_ROWS, self.half).uniform_(-0.45, 0.45))
        # 層2: 畳み込みの重みの前半（出力の前半16）[16, 32, 3, 3]
        self.t2 = nn.Parameter(torch.empty(self.half, self.bits, 3, 3).uniform_(-0.1, 0.1))
        self.c2 = nn.Parameter(torch.zeros(81, self.half))
        self.tk = nn.Parameter(torch.empty(KING_ROWS, self.half).uniform_(-0.1, 0.1))
        if layers == 3:
            # 層3は層2と同じ形の畳み込み。検証損失の足切り用で、推論側には書き出せない
            self.t3 = nn.Parameter(torch.empty(self.half, self.bits, 3, 3).uniform_(-0.1, 0.1))
            self.c3 = nn.Parameter(torch.zeros(81, self.half))
            self.tk3 = nn.Parameter(torch.empty(KING_ROWS, self.half).uniform_(-0.1, 0.1))
        # 読み出しの段階1（ビットごとの行）[81, 32, 64]
        self.u = nn.Parameter(torch.empty(81, self.bits, GHALF).uniform_(-0.05, 0.05))
        if readout == "table":
            self.resid = nn.Parameter(torch.zeros(81, GROUPS, 256, GHALF))
        self.hand = nn.Parameter(torch.zeros(HAND_ROWS, GHALF))
        self.ksq = nn.Parameter(torch.zeros(KSQ_ROWS, GHALF))
        self.g0 = nn.Parameter(torch.full((GHALF,), 0.0))
        self.fc1 = nn.Linear(GLOBAL, H1)
        self.fc2 = nn.Linear(H1, H2)
        self.fc_out = nn.Linear(H2, 1)
        nn.init.uniform_(self.fc1.weight, -0.1, 0.1)
        nn.init.zeros_(self.fc1.bias)
        nn.init.uniform_(self.fc2.weight, -0.3, 0.3)
        nn.init.zeros_(self.fc2.bias)
        nn.init.uniform_(self.fc_out.weight, -0.3, 0.3)
        nn.init.zeros_(self.fc_out.bias)
        # 駒の点数の近道（先手から見たロジット）。反対称に結ぶ
        self.psqt_b = nn.Parameter(torch.zeros(81 * PIECE_CODES))
        self.psqt_h = nn.Parameter(torch.zeros(HAND_ROWS))

    # ---- 結んだ表を展開する ----
    @staticmethod
    def _tie(free, flip):
        return torch.cat([free, free[flip]], dim=1)

    @staticmethod
    def _pad(t):
        return torch.cat([t, t.new_zeros(1, t.shape[1])], dim=0)

    def tables(self):
        t1 = self._pad(self._tie(self.t1, self.l1_flip))
        w2 = torch.cat([self.t2, self.t2.roll(self.half, dims=1).flip(2, 3)], dim=0)
        c2 = torch.cat([self.c2, self.c2.flip(0)], dim=1)
        tk = self._pad(self._tie(self.tk, self.king_flip))
        u = torch.cat([self.u, self.u.flip(0).roll(self.half, dims=1)], dim=2)
        hand = self._pad(self._tie(self.hand, self.hand_flip))
        ksq = self._pad(self._tie(self.ksq, self.ksq_flip))
        g0 = torch.cat([self.g0, self.g0])
        pb = self.psqt_b - self.psqt_b[self.psqt_flip]
        ph = self._pad((self.psqt_h - self.psqt_h[self.hand_flip]).unsqueeze(1)).squeeze(1)
        tb = dict(t1=t1, w2=w2, c2=c2, tk=tk, u=u, hand=hand, ksq=ksq, g0=g0, pb=pb, ph=ph)
        if self.layers == 3:
            tb["w3"] = torch.cat([self.t3, self.t3.roll(self.half, dims=1).flip(2, 3)], dim=0)
            tb["c3"] = torch.cat([self.c3, self.c3.flip(0)], dim=1)
            tb["tk3"] = self._pad(self._tie(self.tk3, self.king_flip))
        if self.readout == "table":
            # [s][j][v][n+64] = resid[80-s][(j+2)%4][v][n]
            r2 = self.resid.flip(0).roll(-2, dims=1)
            tb["resid"] = torch.cat([self.resid, r2], dim=3).view(81 * GROUPS * 256, GLOBAL)
        return tb

    def activate(self, z):
        if self.act == "relaxed":
            return z.clamp(0.0, 1.0)
        if self.act == "anneal" and self.anneal_k is not None and self.training:
            return (self.anneal_k * z + 0.5).clamp(0.0, 1.0)
        return _BinarySTE.apply(z)

    def states(self, tb, l1, kr):
        """升の層の状態を返す。l1: [B,81,21]、kr: [B,81,2]（long）。"""
        b = l1.shape[0]
        z1 = F.embedding_bag(l1.view(-1, L1_PER_SQ), tb["t1"], mode="sum",
                             padding_idx=L1_ROWS).view(b, 81, self.bits)
        s1 = self.activate(z1)
        if self.layers == 1:
            return z1, s1, None, s1
        x = s1.view(b, 9, 9, self.bits).permute(0, 3, 1, 2)
        z2 = F.conv2d(x, tb["w2"], padding=1).permute(0, 2, 3, 1).reshape(b, 81, self.bits)
        z2 = z2 + tb["c2"] + F.embedding_bag(
            kr.view(-1, 2), tb["tk"], mode="sum", padding_idx=KING_ROWS
        ).view(b, 81, self.bits)
        s2 = self.activate(z2)
        if self.layers == 3:
            # 層3の状態を最後の層として返す（読み出しはこれを読む）
            x = s2.view(b, 9, 9, self.bits).permute(0, 3, 1, 2)
            z3 = F.conv2d(x, tb["w3"], padding=1).permute(0, 2, 3, 1).reshape(b, 81, self.bits)
            z3 = z3 + tb["c3"] + F.embedding_bag(
                kr.view(-1, 2), tb["tk3"], mode="sum", padding_idx=KING_ROWS
            ).view(b, 81, self.bits)
            return z1, s1, z3, self.activate(z3)
        return z1, s1, z2, s2

    def head(self, tb, s2, hand, ksq, codes, stm):
        b = s2.shape[0]
        g = s2.reshape(b, 81 * self.bits) @ tb["u"].reshape(81 * self.bits, GLOBAL)
        g = g + tb["g0"]
        if self.readout == "table":
            bits = (s2.detach() > 0.5).view(b, 81, GROUPS, 8).long()
            v = (bits << torch.arange(8, device=s2.device)).sum(3)  # [B,81,4]
            idx = (torch.arange(81 * GROUPS, device=s2.device).view(81, GROUPS) * 256 + v)
            g = g + F.embedding_bag(idx.view(b, -1), tb["resid"], mode="sum")
        g = g + F.embedding_bag(hand, tb["hand"], mode="sum", padding_idx=HAND_ROWS)
        g = g + F.embedding_bag(ksq, tb["ksq"], mode="sum", padding_idx=KSQ_ROWS)
        white = (stm == 1).unsqueeze(1)
        x = torch.where(white, g.roll(GHALF, dims=1), g).clamp(0.0, 1.0)
        h = self.fc1(x).clamp(0.0, 1.0)
        h = self.fc2(h).clamp(0.0, 1.0)
        out = self.fc_out(h).squeeze(1)
        sq = torch.arange(81, device=codes.device) * PIECE_CODES
        p = tb["pb"][codes + sq].sum(1) + tb["ph"][hand].sum(1)
        p = torch.where(stm == 1, -p, p)
        return out + p

    def forward(self, batch, tb=None, return_states=False):
        tb = tb if tb is not None else self.tables()
        z1, s1, z2, s2 = self.states(tb, batch["l1"], batch["kr"])
        out = self.head(tb, s2, batch["hand"], batch["ksq"], batch["codes"], batch["stm"])
        if return_states:
            return out, (z1, s1, z2, s2)
        return out

    # ---- 書き出し ----
    @torch.no_grad()
    def export(self, path, lineage):
        if self.bits != BITS:
            raise ValueError(f"推論側は{BITS}ビットだけを持つ")
        tb = {k: v.detach().float().cpu() for k, v in self.tables().items()}
        # 層2の表 [k][d][n]、d = (df+1)*3+(dr+1)。conv の重みは [n][k][i][j]
        t2 = tb["w2"].permute(1, 2, 3, 0).reshape(BITS, 9, BITS)
        # 読み出し表 R[s][j][v] = Σ_i bit_i(v) × u[s][8j+i]
        v = torch.arange(256)
        bitsv = ((v.unsqueeze(1) >> torch.arange(8)) & 1).float()  # [256, 8]
        u = tb["u"].view(81, GROUPS, 8, GLOBAL)
        readout = torch.einsum("vi,sjin->sjvn", bitsv, u)
        if self.readout == "table":
            readout = readout + tb["resid"].view(81, GROUPS, 256, GLOBAL)
        himawari.ripple_save(
            # 連続値の網は層の数に印（16）を足す。推論側は2値化せずに計算する
            path, lineage, self.layers + (16 if self.act == "relaxed" else 0),
            tb["t1"][:L1_ROWS].flatten().tolist(),
            t2.flatten().tolist(),
            tb["c2"].flatten().tolist(),
            tb["tk"][:KING_ROWS].flatten().tolist(),
            readout.flatten().tolist(),
            tb["hand"][:HAND_ROWS].flatten().tolist(),
            tb["ksq"][:KSQ_ROWS].flatten().tolist(),
            tb["g0"].tolist(),
            self.fc1.weight.detach().cpu().flatten().tolist(),
            self.fc1.bias.detach().cpu().tolist(),
            self.fc2.weight.detach().cpu().flatten().tolist(),
            self.fc2.bias.detach().cpu().tolist(),
            self.fc_out.weight.detach().cpu().flatten().tolist(),
            float(self.fc_out.bias.detach().cpu()[0]),
            tb["pb"].tolist(),
            tb["ph"][:HAND_ROWS].tolist(),
        )


def to_device(d, device):
    """抽出した辞書をテンソルの辞書にする。"""
    n = d["n"]
    out = {
        "l1": torch.from_numpy(d["l1"]).view(n, 81, L1_PER_SQ),
        "kr": torch.from_numpy(d["kr"]).view(n, 81, 2),
        "hand": torch.from_numpy(d["hand"]).view(n, HAND_PER_COLOR),
        "ksq": torch.from_numpy(d["ksq"]).view(n, 2),
        "codes": torch.from_numpy(d["codes"]).view(n, 81),
        "stm": torch.from_numpy(d["stm"]),
        "target": torch.from_numpy(d["target"]),
    }
    if "l1_next" in d:
        out["l1_next"] = torch.from_numpy(d["l1_next"]).view(n, 81, L1_PER_SQ)
        out["kr_next"] = torch.from_numpy(d["kr_next"]).view(n, 81, 2)
    res = {}
    for k, v in out.items():
        v = v.to(device, non_blocking=True)
        if k != "target":
            v = v.long()
        res[k] = v
    return res
