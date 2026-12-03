"""波紋ネットの学習。

NNUEの学習（train.py）と同じ教師・同じバッチの並び・同じ学習率の形で学習する。
違うのはモデルと、状態の変化・まばらさの計測と損失である。

計測（ログの1行ごと）:
- rate1/rate2: 層1・層2で立っているビットの割合
- flip1: 1手進めたときに層1で反転するビットの数（1局面あたり）
- sub2: 1手進めたときに層2で変わる部分状態（8ビットの組）の数
"""

import argparse
import math
import os
import sys
import time

import numpy as np
import torch
import torch.nn.functional as F

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import himawari  # noqa: E402
from dataset import PsvBatchLoader  # noqa: E402
from ripple_model import BITS, RippleModel, to_device  # noqa: E402


class RippleLoader(PsvBatchLoader):
    """PsvBatchLoaderと同じ並びで、波紋ネットの入力を抽出する。"""

    def __init__(self, *a, with_next=False, **kw):
        super().__init__(*a, **kw)
        self.with_next = with_next

    def _extract(self, raw):
        d = himawari.ripple_extract_batch(raw.tobytes(), self.lambda_, self.score_clamp,
                                          self.with_next)
        return d if d["n"] > 0 else None


def lr_lambda(step, warmup, total, min_lr, peak_lr):
    if step < warmup:
        return step / max(warmup, 1)
    progress = (step - warmup) / max(total - warmup, 1)
    ratio = min_lr / peak_lr
    return ratio + (1.0 - ratio) * 0.5 * (1.0 + math.cos(math.pi * progress))


def change_counts(s, s_next):
    """反転したビットの数と、変わった部分状態の数（1局面あたり、平均）。"""
    diff = (s != s_next)
    flips = diff.sum(dim=(1, 2)).float().mean()
    groups = diff.view(diff.shape[0], 81, -1, 8).any(dim=3).sum(dim=(1, 2)).float().mean()
    return flips, groups


def validate(model, loader, device):
    model.eval()
    tot, n = 0.0, 0
    with torch.no_grad():
        tb = model.tables()
        for d in loader:
            if d is None:
                continue
            b = to_device(d, device)
            out = model(b, tb)
            tot += F.binary_cross_entropy_with_logits(out, b["target"], reduction="sum").item()
            n += b["target"].numel()
    model.train()
    return tot / max(n, 1)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--data", required=True)
    p.add_argument("--valid", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--name", default="")
    p.add_argument("--positions", type=int, default=None)
    p.add_argument("--epochs", type=int, default=1)
    p.add_argument("--batch", type=int, default=16384)
    p.add_argument("--peak-lr", type=float, default=1e-3)
    p.add_argument("--min-lr", type=float, default=1e-6)
    p.add_argument("--warmup-steps", type=int, default=100)
    p.add_argument("--lambda", type=float, default=0.7, dest="lambda_")
    p.add_argument("--layers", type=int, default=2)
    p.add_argument("--act", default="binary", choices=("binary", "relaxed", "anneal"))
    p.add_argument("--anneal-end", type=float, default=0.8,
                   help="anneal で連続値を使う区間（総ステップに対する割合）。後は2値")
    p.add_argument("--bits", type=int, default=32, help="升の層のビット数（32以外は書き出せない）")
    p.add_argument("--anneal-kmax", type=float, default=64.0)
    p.add_argument("--readout", default="bits", choices=("bits", "table"),
                   help="bits=段階1（ビットごとの行）、table=段階2（256通りの行）")
    p.add_argument("--change-coef", type=float, default=0.0,
                   help="1手で反転するビットの数（層1＋層2）に掛ける係数")
    p.add_argument("--sparse-coef", type=float, default=0.0)
    p.add_argument("--sparse-target", type=float, default=0.05)
    p.add_argument("--device", default="mps")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--log-interval", type=int, default=100)
    p.add_argument("--valid-interval", type=int, default=2000)
    p.add_argument("--max-steps", type=int, default=0, help="試運転用。0なら全ステップ")
    p.add_argument("--log-file", default="")
    p.add_argument("--checkpoint", default="", help="最良の検証損失のstate_dictの置き場")
    p.add_argument("--resume", default="")
    p.add_argument("--init", default="", help="重みの初期値にするチェックポイント（形の合う表だけ読む）")
    p.add_argument("--init-shift", action="store_true",
                   help="連続値の網を初期値にして anneal で学ぶとき、層の合計を0.5ずらして k=1 で一致させる")
    p.add_argument("--teacher", default="", help="蒸留の教師にする連続値の網のチェックポイント")
    p.add_argument("--distill", type=float, default=0.0,
                   help="教師の出力を的に混ぜる割合。的 = (1-a)・ラベル + a・sigmoid(教師)")
    args = p.parse_args()

    torch.manual_seed(args.seed)
    np.random.seed(args.seed)
    device = torch.device(args.device)
    need_next = True  # 変化の量は常に測る。損失に使うかは係数で決める

    train = RippleLoader(args.data, args.batch, lambda_=args.lambda_, mmap=True,
                         seed=args.seed, positions=args.positions, with_next=need_next)
    valid = RippleLoader(args.valid, args.batch, lambda_=args.lambda_, shuffle=False)
    total = args.epochs * len(train)
    if args.max_steps:
        total = min(total, args.max_steps)

    model = RippleModel(layers=args.layers, act=args.act, readout=args.readout, bits=args.bits).to(device)
    opt = torch.optim.Adam(model.parameters(), lr=args.peak_lr)
    sched = torch.optim.lr_scheduler.LambdaLR(
        opt, lambda s: lr_lambda(s, args.warmup_steps, total, args.min_lr, args.peak_lr))
    if args.init:
        sd = torch.load(args.init, map_location=device)["model"]
        own = model.state_dict()
        sd = {k: v for k, v in sd.items() if k in own and own[k].shape == v.shape}
        model.load_state_dict(sd, strict=False)
        print(f"初期値: {args.init}（{len(sd)}個の表）", file=sys.stderr, flush=True)
        if args.init_shift:
            # 連続値の clamp(z,0,1) を anneal の clamp(k·z+0.5,0,1) の k=1 に合わせる。
            # 層の合計から0.5を引く。層1は1升に1つだけ立つ自分の升の行、層2は升ごとの定数で引く
            with torch.no_grad():
                model.t1[240:240 + 81 * 29] -= 0.5
                model.c2 -= 0.5
            print("初期値の層の合計を0.5ずらした", file=sys.stderr, flush=True)
    teacher = None
    if args.teacher:
        teacher = RippleModel(layers=args.layers, act="relaxed", readout=args.readout).to(device)
        teacher.load_state_dict(torch.load(args.teacher, map_location=device)["model"])
        teacher.eval()
        for q in teacher.parameters():
            q.requires_grad_(False)
        print(f"蒸留の教師: {args.teacher}（割合 {args.distill}）", file=sys.stderr, flush=True)
    step = 0
    best = float("inf")
    if args.resume:
        ck = torch.load(args.resume, map_location=device)
        model.load_state_dict(ck["model"])
        opt.load_state_dict(ck["opt"])
        sched.load_state_dict(ck["sched"])
        step = ck["step"]
        best = ck.get("best", best)
        train.skip_batches = step % len(train)
        train.epoch = step // len(train)

    print(f"学習 {train.n}局面 × {args.epochs}周 total_steps={total}、"
          f"層{args.layers} {args.act} {args.readout} change={args.change_coef} sparse={args.sparse_coef}",
          file=sys.stderr, flush=True)
    log = open(args.log_file, "a") if args.log_file else None
    if log and not args.resume:
        log.write("step\tloss\tvalid\tlr\trate1\trate2\tflip1\tsub2\tflip2\telapsed\n")

    acc = {"loss": 0.0, "rate1": 0.0, "rate2": 0.0, "flip1": 0.0, "sub2": 0.0, "flip2": 0.0}
    nacc = 0
    t0 = time.time()
    done = False
    while not done:
        for d in train:
            if d is None:
                continue
            b = to_device(d, device)
            if args.act == "anneal":
                frac = step / max(total, 1)
                model.anneal_k = (args.anneal_kmax ** min(frac / args.anneal_end, 1.0)
                                  if frac < args.anneal_end else None)
            tb = model.tables()
            out, (z1, s1, z2, s2) = model(b, tb, return_states=True)
            loss = F.binary_cross_entropy_with_logits(out, b["target"])
            total_loss = loss
            if teacher is not None and args.distill > 0:
                with torch.no_grad():
                    tout = torch.sigmoid(teacher(b, teacher.tables()))
                mix = (1 - args.distill) * b["target"] + args.distill * tout
                total_loss = F.binary_cross_entropy_with_logits(out, mix)
            rate1 = s1.mean()
            rate2 = s2.mean()
            if args.sparse_coef > 0:
                pen = F.relu(rate1 - args.sparse_target)
                if args.layers >= 2:
                    pen = pen + F.relu(rate2 - args.sparse_target)
                total_loss = total_loss + args.sparse_coef * pen
            if args.change_coef > 0:
                _, n1, _, n2 = model.states(tb, b["l1_next"], b["kr_next"])
                ch = (s1 - n1).abs().sum(dim=(1, 2)).mean()
                if args.layers >= 2:
                    ch = ch + (s2 - n2).abs().sum(dim=(1, 2)).mean()
                total_loss = total_loss + args.change_coef * ch
            opt.zero_grad(set_to_none=True)
            total_loss.backward()
            opt.step()
            sched.step()
            step += 1

            acc["loss"] += loss.item()
            acc["rate1"] += rate1.item()
            acc["rate2"] += rate2.item()
            nacc += 1
            if step % args.log_interval == 0:
                # 変化の量はバッチの先頭2048局面で測る
                with torch.no_grad():
                    k = 2048
                    _, n1, _, n2 = model.states(tb, b["l1_next"][:k], b["kr_next"][:k])
                    f1, _ = change_counts(s1[:k] > 0.5, n1 > 0.5)
                    f2, g2 = change_counts(s2[:k] > 0.5, n2 > 0.5)
                el = time.time() - t0
                msg = (f"step {step} samples {step * args.batch} loss {acc['loss'] / nacc:.5f} "
                       f"rate1 {acc['rate1'] / nacc:.3f} rate2 {acc['rate2'] / nacc:.3f} "
                       f"flip1 {f1.item():.1f} sub2 {g2.item():.1f} flip2 {f2.item():.1f} "
                       f"lr {sched.get_last_lr()[0]:.2e} {step / el:.2f}step/s")
                valid_loss = ""
                if step % args.valid_interval == 0 or step == total:
                    v = validate(model, valid, device)
                    valid_loss = f"{v:.5f}"
                    msg += f"\n  valid loss {v:.5f}"
                    if v < best and args.checkpoint:
                        best = v
                        torch.save({"model": model.state_dict(), "opt": opt.state_dict(),
                                    "sched": sched.state_dict(), "step": step, "best": best},
                                   args.checkpoint)
                print(msg, file=sys.stderr, flush=True)
                if log:
                    log.write(f"{step}\t{acc['loss'] / nacc:.6f}\t{valid_loss}\t"
                              f"{sched.get_last_lr()[0]:.3e}\t{acc['rate1'] / nacc:.4f}\t"
                              f"{acc['rate2'] / nacc:.4f}\t{f1.item():.2f}\t{g2.item():.2f}\t"
                              f"{f2.item():.2f}\t{el:.0f}\n")
                    log.flush()
                acc = dict.fromkeys(acc, 0.0)
                nacc = 0
            if step >= total:
                done = True
                break

    v = validate(model, valid, device)
    print(f"最終 valid {v:.5f}（最良 {min(best, v):.5f}）", file=sys.stderr, flush=True)
    if args.bits != 32 or args.layers == 3:
        torch.save({"model": model.state_dict()}, args.out + ".final.ckpt")
        print(f"書き出し: {args.out}.final.ckpt（{args.bits}ビット・層{args.layers}は推論側に書き出せない）",
              file=sys.stderr, flush=True)
        return
    model.export(args.out, f"ripple layers={args.layers} act={args.act} readout={args.readout} name={args.name} "
                           f"data={args.data} n={train.n} step={step} valid={v:.5f}")
    print(f"書き出し: {args.out}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
