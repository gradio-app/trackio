# Deep Residual Learning for Image Recognition (He et al., arXiv:1512.03385)

```bash
lake build   # about 10 seconds
```

| File | What it is |
|---|---|
| `Paper.lean` | The CIFAR-10 and ImageNet architectures defined layer by layer, their exact parameter counts and multiply-adds, and Tables 1–4 and 6 and the text of Sections 3.3 and 4, transcribed from the LaTeX source of v1 and checked against each other |
| `train_resnet.py` | Section 4.2: plain and residual networks of 20, 32, 44, 56 and 110 layers on CIFAR-10, two seeds each, with the paper's recipe (64k iterations, batch 128, learning rate 0.1 divided by 10 at 32k and 48k) |
| `ResnetCifar10.lean` | `trackio export --format lean` of the 20 runs the script logged on Hugging Face Jobs |
| `Claims.lean` | Section 4.2's claims, checked against the runs |

The runs trained in five parallel jobs, one bucket each
(`abidlabs/trackio-resnet-data-{110p,110r,56,44,20-32}`), merged into one project,
`abidlabs/trackio-resnet-data`, and shown on the dashboard
[abidlabs/trackio-resnet-cifar10](https://huggingface.co/spaces/abidlabs/trackio-resnet-cifar10).
`trackio verify --project resnet-cifar10 --file train_resnet.py` checks that all 20 runs
recorded this script's hash and that each job executed the same file.

## Results

**The paper against itself (`Paper.lean`)**

| Paper says | Check |
|---|---|
| Table 6: 0.27M, 0.46M, 0.66M, 0.85M, 1.7M and 19.4M parameters for 20 to 1202 layers | ✅ the exact counts (269,722 to 19,421,274) rounded |
| "6n+2 stacked weighted layers"; n = 3, 5, 7, 9, 18, 200 | ✅ 20, 32, 44, 56, 110, 1202 |
| Table 1: 1.8, 3.6, 7.6, 11.3 × 10⁹ FLOPs for 18, 34, 101, 152 layers | ✅ the exact multiply-adds rounded |
| Table 1: 3.8 × 10⁹ FLOPs for ResNet-50 | ⚠️ 3.86 × 10⁹, which rounds to 3.9 (4.09 with the stride in the 3×3 convolution) |
| "VGG-16/19 nets (15.3/19.6 billion FLOPs)" | ⚠️ 15.3 counts VGG-16's convolutions only; 19.6 includes VGG-19's classifier (15.3/19.5 or 15.5/19.6 counted consistently) |
| Plain-34's 3.6 billion FLOPs are "only 18% of VGG-19" | ⚠️ 18% of the rounded figures; the exact counts give 18.6% |
| ResNet-152 has lower complexity than VGG-16/19 and is 8× deeper | ✅ |
| A bottleneck block and a basic block "have similar time complexity"; a projection shortcut would double it | ✅ 69,632 vs 73,728 multiply-adds per position; 1.94× |
| Option C adds "thirteen" projection shortcuts | ✅ 16 shortcuts in ResNet-34, 3 of them already projections in option B |
| Table 2's text: ResNet-34 beats ResNet-18 "by 2.8%" and plain-34 "by 3.5%" | ✅ 2.85 and 3.51 |
| Tables 3 and 4: B better than A, C better than B, and every metric improves from 34 to 50, 101, 152 layers | ✅ |
| Table 6: errors fall with depth from 20 to 110 layers; 1202 is worse than 110 | ✅ |
| ResNet-110: "6.43 (6.61±0.16)" over 5 runs | ✅ the five results left in a LaTeX comment give best 6.43, mean 6.614 and sample std 0.160 |
| ResNet-110 "has fewer parameters than other deep and thin networks such as FitNet and Highway (Table 6)" | ❌ Table 6's 32-layer Highway network has 1.25M, ResNet-110 has 1.7M |

**The code (`Claims.lean`)**

Every run's network has the parameter count and multiply-adds that `Paper.lean` computes
for Section 4.2's architecture, so plain and residual networks of a depth are identical in
size; every run used batch 128 for 64k iterations with the paper's learning-rate schedule.

**The experiments (`Claims.lean`)**

| Model | Paper (Table 6) | Rerun, mean of 2 seeds |
|---|---|---|
| ResNet-20 | 8.75 | 8.38 |
| ResNet-32 | 7.51 | 7.41 |
| ResNet-44 | 7.17 | 7.05 |
| ResNet-56 | 6.97 | 6.99 |
| ResNet-110 | 6.61 (mean of 5) | 6.92 |

| Paper says | Rerun |
|---|---|
| Plain nets "exhibit higher training error when going deeper" | ✅ mean training error 1.2%, 1.2%, 2.5%, 6.2%, 67% from 20 to 110 layers; test error rises too |
| "The error of plain-110 is higher than 60%" | ✅ 64–68% for both seeds, on training and test data |
| ResNets "demonstrate accuracy gains when the depth increases" | ✅ mean training and test error fall at every depth, but from 44 layers on the gains are within the spread of the two seeds |
| Table 6's errors | ✅ within 0.4 points at every depth |
| Residual nets beat their plain counterparts | ✅ every residual run beats every plain run of the same depth, on training and test error |
| Figure 7: "ResNets have generally smaller responses than their plain counterparts" | ✅ from 20 to 56 layers, at most layers and on average; ⚠️ at 110 layers, where plain-110 did not train, smaller on average but larger at most layers |
| Figure 7: "the deeper ResNet has smaller magnitudes of responses" | ✅ the mean response falls at every depth, for both seeds |
| ResNet-110's warmup at 0.01 takes "about 400 iterations" | ⚠️ ours reached the 80% threshold within 100 iterations |

The rerun uses bf16 mixed precision and trains on all 50k images, and uses two seeds rather
than the paper's single runs (five for ResNet-110).
