# /// script
# requires-python = ">=3.10"
# dependencies = ["torch", "datasets", "numpy", "pillow"]
# ///
"""Rerun the CIFAR-10 experiments of "Deep Residual Learning for Image Recognition"
(He et al., 2015), Section 4.2.

Plain and residual networks of depth 6n+2 (n = 3, 5, 7, 9, 18 gives 20, 32, 44, 56,
110 layers): a 3x3 convolution, three stages of 2n 3x3 convolutions with 16, 32 and 64
filters on 32x32, 16x16 and 8x8 maps, global average pooling and a 10-way
fully-connected layer. Residual networks add an identity shortcut to every pair of 3x3
layers, zero-padding the new channels where the width doubles (option A), so both
kinds have exactly the same parameters.

The recipe is the paper's: per-pixel mean subtraction, 4-pixel padding with random
32x32 crops and horizontal flips, SGD with momentum 0.9 and weight decay 1e-4, batch
128, learning rate 0.1 divided by 10 at 32k and 48k iterations, 64k iterations in all,
and for 110 layers a learning rate of 0.01 until the training error (over the last 50
minibatches) falls below 80%, or for at most 1000 iterations.
Mixed precision (bf16) is the one departure.

Every run logs to Trackio: training error and loss (on the augmented minibatches, as in
the paper's Figure 6) and test error every 400 iterations; the parameter count and
multiply-adds per image; and at the end, the standard deviation of every 3x3 layer's
response on the test set (Figure 7), logged with the layer's index as the step.

    python train_resnet.py --depths 20 56 --kinds plain residual --seeds 0 --workers 4
"""

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ.setdefault("TRACKIO_DIR", str(HERE / ".trackio"))

import numpy as np  # noqa: E402
import torch  # noqa: E402
import torch.nn as nn  # noqa: E402
import torch.nn.functional as F  # noqa: E402
from datasets import load_dataset  # noqa: E402

import trackio  # noqa: E402
from trackio.bucket_storage import (  # noqa: E402
    create_bucket_if_not_exists,
    upload_project_to_bucket,
)

PROJECT = "resnet-cifar10"
WIDTHS = (16, 32, 64)


class Block(nn.Module):
    def __init__(self, cin, cout, stride, residual):
        super().__init__()
        self.conv1 = nn.Conv2d(cin, cout, 3, stride, 1, bias=False)
        self.bn1 = nn.BatchNorm2d(cout)
        self.conv2 = nn.Conv2d(cout, cout, 3, 1, 1, bias=False)
        self.bn2 = nn.BatchNorm2d(cout)
        self.residual = residual
        self.stride = stride
        self.pad = cout - cin

    def shortcut(self, x):
        if self.stride > 1:
            x = x[:, :, :: self.stride, :: self.stride]
        if self.pad:
            x = F.pad(x, (0, 0, 0, 0, 0, self.pad))
        return x

    def forward(self, x):
        out = F.relu(self.bn1(self.conv1(x)))
        out = self.bn2(self.conv2(out))
        if self.residual:
            out = out + self.shortcut(x)
        return F.relu(out)


class Net(nn.Module):
    def __init__(self, n, residual):
        super().__init__()
        self.conv = nn.Conv2d(3, WIDTHS[0], 3, 1, 1, bias=False)
        self.bn = nn.BatchNorm2d(WIDTHS[0])
        blocks = []
        cin = WIDTHS[0]
        for stage, cout in enumerate(WIDTHS):
            for i in range(n):
                stride = 2 if stage > 0 and i == 0 else 1
                blocks.append(Block(cin, cout, stride, residual))
                cin = cout
        self.blocks = nn.Sequential(*blocks)
        self.fc = nn.Linear(WIDTHS[-1], 10)
        for m in self.modules():
            if isinstance(m, nn.Conv2d):
                nn.init.kaiming_normal_(m.weight, mode="fan_out", nonlinearity="relu")

    def forward(self, x):
        x = F.relu(self.bn(self.conv(x)))
        x = self.blocks(x)
        return self.fc(x.mean(dim=(2, 3)))

    def response_layers(self):
        layers = [self.bn]
        for b in self.blocks:
            layers += [b.bn1, b.bn2]
        return layers


def multiply_adds(model):
    total = 0

    def hook(m, inp, out):
        nonlocal total
        if isinstance(m, nn.Conv2d):
            k = m.kernel_size[0] * m.kernel_size[1] * m.in_channels
            total += out.shape[1] * out.shape[2] * out.shape[3] * k
        elif isinstance(m, nn.Linear):
            total += m.in_features * m.out_features

    hooks = [
        m.register_forward_hook(hook)
        for m in model.modules()
        if isinstance(m, (nn.Conv2d, nn.Linear))
    ]
    with torch.no_grad():
        model.eval()
        model(torch.zeros(1, 3, 32, 32, device=next(model.parameters()).device))
        model.train()
    for h in hooks:
        h.remove()
    return total


def load(split, device):
    ds = load_dataset("uoft-cs/cifar10", split=split)
    x = np.stack([np.asarray(im, dtype=np.uint8) for im in ds["img"]])
    x = torch.tensor(x).permute(0, 3, 1, 2).float().div(255.0)
    return x.to(device), torch.tensor(ds["label"]).to(device)


def augment(x, gen):
    b = x.shape[0]
    padded = F.pad(x, (4, 4, 4, 4))
    oy = torch.randint(0, 9, (b,), device=x.device, generator=gen)
    ox = torch.randint(0, 9, (b,), device=x.device, generator=gen)
    ar = torch.arange(32, device=x.device)
    rows = (oy[:, None] + ar)[:, None, :, None].expand(b, 3, 32, 32)
    cols = (ox[:, None] + ar)[:, None, None, :].expand(b, 3, 32, 32)
    bi = torch.arange(b, device=x.device)[:, None, None, None]
    ci = torch.arange(3, device=x.device)[None, :, None, None]
    out = padded[bi, ci, rows, cols]
    flip = torch.rand(b, device=x.device, generator=gen) < 0.5
    return torch.where(flip[:, None, None, None], out.flip(3), out)


@torch.no_grad()
def error(model, x, y, autocast, batch=1000):
    model.eval()
    wrong = 0
    for i in range(0, x.shape[0], batch):
        with torch.autocast(x.device.type, dtype=torch.bfloat16, enabled=autocast):
            wrong += (
                (model(x[i : i + batch]).argmax(1) != y[i : i + batch]).sum().item()
            )
    model.train()
    return wrong / x.shape[0]


@torch.no_grad()
def response_stds(model, x, autocast, batch=1000):
    layers = model.response_layers()
    sums = [torch.zeros((), dtype=torch.float64, device=x.device) for _ in layers]
    squares = [torch.zeros((), dtype=torch.float64, device=x.device) for _ in layers]
    counts = [0 for _ in layers]

    def make_hook(i):
        def hook(m, inp, out):
            o = out.double()
            sums[i] += o.sum()
            squares[i] += (o * o).sum()
            counts[i] += o.numel()

        return hook

    hooks = [m.register_forward_hook(make_hook(i)) for i, m in enumerate(layers)]
    model.eval()
    for i in range(0, x.shape[0], batch):
        with torch.autocast(x.device.type, dtype=torch.bfloat16, enabled=autocast):
            model(x[i : i + batch])
    model.train()
    for h in hooks:
        h.remove()
    return [
        ((sq / c - (s / c) ** 2).clamp(min=0) ** 0.5).item()
        for s, sq, c in zip(sums, squares, counts)
    ]


def train_run(depth, kind, seed, args, device):
    n = (depth - 2) // 6
    residual = kind == "residual"
    torch.manual_seed(seed)
    gen = torch.Generator(device=device).manual_seed(seed)
    xtr, ytr = load("train", device)
    xte, yte = load("test", device)
    mean = xtr.mean(dim=0, keepdim=True)
    xtr, xte = xtr - mean, xte - mean
    model = Net(n, residual).to(device).to(memory_format=torch.channels_last)
    params = sum(p.numel() for p in model.parameters())
    macs = multiply_adds(model)
    warmup = depth >= 110
    optimizer = torch.optim.SGD(
        model.parameters(),
        lr=0.01 if warmup else args.lr,
        momentum=0.9,
        weight_decay=1e-4,
    )
    trackio.init(
        project=args.project,
        name=f"{kind}-{depth}-s{seed}{args.run_suffix}",
        group=f"{kind}-{depth}",
        config={
            "kind": kind,
            "depth": depth,
            "n": n,
            "shortcut": "identity, zero-padded (option A)" if residual else "none",
            "seed": seed,
            "iterations": args.iterations,
            "lr": args.lr,
            "lr_drops": args.drops,
            "warmup_lr": 0.01 if warmup else None,
            "batch": args.batch,
            "momentum": 0.9,
            "weight_decay": 1e-4,
            "precision": args.precision,
            "device": torch.cuda.get_device_name(device)
            if device.type == "cuda"
            else device.type,
        },
    )
    trackio.log({"model/params": params, "model/multiply_adds": macs}, step=0)
    autocast = args.precision == "bf16"
    perm = torch.randperm(xtr.shape[0], device=device, generator=gen)
    pos = 0
    wrong = seen = 0
    loss_sum = 0.0
    recent = []
    t0 = time.perf_counter()
    for it in range(1, args.iterations + 1):
        if pos + args.batch > xtr.shape[0]:
            perm = torch.randperm(xtr.shape[0], device=device, generator=gen)
            pos = 0
        idx = perm[pos : pos + args.batch]
        pos += args.batch
        xb = augment(xtr[idx], gen).contiguous(memory_format=torch.channels_last)
        yb = ytr[idx]
        with torch.autocast(device.type, dtype=torch.bfloat16, enabled=autocast):
            logits = model(xb)
            loss = F.cross_entropy(logits.float(), yb)
        optimizer.zero_grad(set_to_none=True)
        loss.backward()
        optimizer.step()
        batch_wrong = (logits.argmax(1) != yb).sum()
        wrong += batch_wrong
        seen += yb.shape[0]
        loss_sum += loss.detach() * yb.shape[0]
        if warmup:
            recent.append(batch_wrong.item() / yb.shape[0])
            recent = recent[-50:]
            if (len(recent) == 50 and sum(recent) / 50 < 0.8) or it == 1000:
                warmup = False
                for g in optimizer.param_groups:
                    g["lr"] = args.lr
                trackio.log({"train/warmup_end": it}, step=it)
        if it in args.drops:
            for g in optimizer.param_groups:
                g["lr"] /= 10
        if it % args.eval_every == 0 or it == args.iterations:
            test_err = error(model, xte, yte, autocast)
            train_err = (wrong / seen).item()
            trackio.log(
                {
                    "train/error": train_err,
                    "train/loss": (loss_sum / seen).item(),
                    "test/error": test_err,
                    "lr": optimizer.param_groups[0]["lr"],
                    "time/seconds": time.perf_counter() - t0,
                },
                step=it,
            )
            print(
                f"{kind}-{depth} s{seed} it {it}: train {train_err:.4f} test {test_err:.4f}",
                flush=True,
            )
            wrong = seen = 0
            loss_sum = 0.0
    trackio.log(
        {"final/train_error_clean": error(model, xtr, ytr, autocast)},
        step=args.iterations,
    )
    for i, s in enumerate(response_stds(model, xte, autocast)):
        trackio.log({"responses/std": s}, step=i + 1)
    trackio.finish()


def run_in_parallel(args):
    jobs = [
        (d, k, s)
        for d in sorted(args.depths, reverse=True)
        for k in args.kinds
        for s in args.seeds
    ]
    gpus = max(1, torch.cuda.device_count())
    shared = [
        "--project",
        args.project,
        f"--run-suffix={args.run_suffix}",
        "--iterations",
        str(args.iterations),
        "--drops",
        *map(str, args.drops),
        "--lr",
        str(args.lr),
        "--batch",
        str(args.batch),
        "--precision",
        args.precision,
        "--eval-every",
        str(args.eval_every),
    ]
    running = []
    launched = 0
    while jobs or running:
        while jobs and len(running) < args.workers:
            depth, kind, seed = jobs.pop(0)
            env = {**os.environ, "CUDA_VISIBLE_DEVICES": str(launched % gpus)}
            cmd = [sys.executable, os.path.abspath(__file__), *shared]
            cmd += ["--depths", str(depth), "--kinds", kind, "--seeds", str(seed)]
            running.append(subprocess.Popen(cmd, env=env))
            launched += 1
            time.sleep(3)
        for proc in list(running):
            if proc.poll() is not None:
                running.remove(proc)
                if proc.returncode != 0:
                    raise SystemExit(f"Worker failed: {' '.join(proc.args)}")
        time.sleep(2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", default=PROJECT)
    parser.add_argument("--run-suffix", default="")
    parser.add_argument("--depths", nargs="+", type=int, default=[20, 32, 44, 56, 110])
    parser.add_argument(
        "--kinds",
        nargs="+",
        choices=["plain", "residual"],
        default=["plain", "residual"],
    )
    parser.add_argument("--seeds", nargs="+", type=int, default=[0])
    parser.add_argument("--iterations", type=int, default=64000)
    parser.add_argument("--drops", nargs="+", type=int, default=[32000, 48000])
    parser.add_argument("--lr", type=float, default=0.1)
    parser.add_argument("--batch", type=int, default=128)
    parser.add_argument("--precision", choices=["bf16", "fp32"], default="bf16")
    parser.add_argument("--eval-every", type=int, default=400)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--upload-bucket")
    parser.add_argument("--static-space")
    parser.add_argument(
        "--trackio-wheel", help="Trackio wheel the HF Job installed (not used here)"
    )
    args = parser.parse_args()
    for d in args.depths:
        if (d - 2) % 6:
            raise SystemExit(f"Depth {d} is not 6n+2")

    if args.workers > 1:
        run_in_parallel(args)
    else:
        device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        for d in args.depths:
            for k in args.kinds:
                for s in args.seeds:
                    train_run(d, k, s, args, device)
    if args.upload_bucket:
        create_bucket_if_not_exists(args.upload_bucket, private=False)
        upload_project_to_bucket(args.project, args.upload_bucket)
        print(f"Uploaded {args.project} to hf://buckets/{args.upload_bucket}")
    if args.static_space:
        trackio.sync(project=args.project, space_id=args.static_space, sdk="static")


if __name__ == "__main__":
    main()
