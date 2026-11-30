import Trackio

/-!
# "Deep Residual Learning for Image Recognition" against its own numbers

Numbers transcribed from the LaTeX source of arXiv:1512.03385v1 (He, Zhang, Ren, Sun,
2015): the architecture of Table 1 and its FLOPs, Tables 2–4 and 6, and the text of
Sections 3.3, 4.1 and 4.2. Architectures are defined layer by layer, and their
parameter counts and multiply-adds (the paper's "FLOPs") are computed exactly.
Nothing here uses our own training runs; `Claims.lean` does that.
-/

open Trackio Exact

namespace Paper

/-! ## CIFAR-10 networks (Section 4.2)

A 3×3 convolution with 16 filters, then `2n` 3×3 convolutions on each of the 32×32,
16×16 and 8×8 maps with 16, 32 and 64 filters, global average pooling and a 10-way
fully-connected layer. Convolutions have no bias; each is followed by batch norm, which
has a scale and a shift per channel. Option A shortcuts add no parameters. -/

def widths : List Nat := [16, 32, 64]

/-- `(input channels, output channels, output map side)` of every 3×3 convolution. -/
def cifarConvs (n : Nat) : List (Nat × Nat × Nat) :=
  (3, 16, 32) ::
  ([(16, 32), (32, 16), (64, 8)].zip [16, 16, 32]).flatMap fun ((c, side), cin) =>
    (cin, c, side) :: List.replicate (2 * n - 1) (c, c, side)

def cifarParams (n : Nat) : Nat :=
  ((cifarConvs n).map fun (cin, c, _) => 9 * cin * c + 2 * c).sum + 64 * 10 + 10

def cifarMultiplyAdds (n : Nat) : Nat :=
  ((cifarConvs n).map fun (cin, c, side) => side * side * c * 9 * cin).sum + 64 * 10

def depth (n : Nat) : Nat := (cifarConvs n).length + 1

/-- "There are totally 6n+2 stacked weighted layers": n = 3, 5, 7, 9, 18, 200 give the
20, 32, 44, 56, 110 and 1202 layers of Table 6. -/
theorem depths :
    [3, 5, 7, 9, 18, 200].map depth = [20, 32, 44, 56, 110, 1202] := by decide +kernel

/-- Table 6's parameter counts. -/
def table6Params : List (Nat × Int × Int) :=
  [(3, 27, -2), (5, 46, -2), (7, 66, -2), (9, 85, -2), (18, 17, -1), (200, 194, -1)]

/-- Every printed count (in millions) is the exact count rounded: 269,722 for ResNet-20,
1,727,962 for ResNet-110, 19,421,274 for ResNet-1202. -/
theorem table6_params :
    table6Params.all (fun (n, m, e) => printsAs (q (cifarParams n)) m (e + 6)) = true ∧
    cifarParams 3 = 269722 ∧ cifarParams 18 = 1727962 ∧ cifarParams 200 = 19421274 := by
  decide +kernel

/-! ## Table 6: CIFAR-10 test error -/

/-- `(name, layers, params as mantissa and exponent, error in hundredths of a percent)` -/
def table6 : List (String × Nat × Q × Nat) :=
  [("FitNet", 19, 2.5, 839), ("Highway", 19, 2.3, 754), ("Highway", 32, 1.25, 880),
   ("ResNet", 20, 0.27, 875), ("ResNet", 32, 0.46, 751), ("ResNet", 44, 0.66, 717),
   ("ResNet", 56, 0.85, 697), ("ResNet", 110, 1.7, 643), ("ResNet", 1202, 19.4, 793)]

def resnetErrors : List Nat := (table6.filter (·.1 == "ResNet")).map (·.2.2.2)

/-- "our ResNets ... demonstrate accuracy gains when the depth increases": the error
falls at every step from 20 to 110 layers, and 1202 layers is worse than 110
("because of overfitting", Section 4.2). -/
theorem table6_errors_fall_with_depth_to_110 :
    resnetErrors = [875, 751, 717, 697, 643, 793] ∧
    ([875, 751, 717, 697, 643].zip [751, 717, 697, 643]).all (fun (a, b) => b < a) = true := by
  decide +kernel

/-- ResNet-110 "has fewer parameters than other deep and thin networks such as FitNet
and Highway (Table 6)". It has more than the 32-layer Highway network in the same
table (1.7M against 1.25M); it is fewer only than the two 19-layer networks. -/
theorem resnet110_not_fewer_than_highway32 :
    decide ((1.25 : Q) < 1.7) = true ∧ decide ((1.7 : Q) < 2.3) = true := by decide +kernel

/-- "6.43 (6.61±0.16)" for five runs of ResNet-110: the LaTeX source keeps the five
results in a comment, `6.64, 6.43, 6.61, 6.53, 6.86`. Their minimum is 6.43, their mean
6.614 and their sample standard deviation 0.1598, so the printed best, mean and std
all follow. (The population std would be 0.14.) -/
def resnet110Runs : List Q := [6.64, 6.43, 6.61, 6.53, 6.86]

theorem resnet110_best_mean_std :
    resnet110Runs.all (fun x => decide (6.43 ≤ x)) = true ∧
    (Stats.mean? resnet110Runs).map (fun m => printsAs m 661 (-2)) = some true ∧
    (Stats.var? resnet110Runs).map (fun v =>
      decide (0.155 * 0.155 ≤ v) && decide (v < 0.165 * 0.165)) = some true := by
  decide +kernel

/-! ## ImageNet networks (Table 1)

224×224 inputs; conv1 is 7×7 with 64 filters and stride 2 (112×112), then a 3×3 max
pool with stride 2 (56×56). Multiply-adds of a convolution are
`out side² × out channels × k² × in channels`; the classifier adds `in × 1000`. -/

def conv (side cout k cin : Nat) : Nat := side * side * cout * k * k * cin

def stem : Nat := conv 112 64 7 3

/-- Stages of 3×3 "basic" blocks (two 3×3 convolutions each) on 56, 28, 14 and 7 with
64, 128, 256 and 512 filters. With `proj`, the first block of a stage whose width
increases has a 1×1 projection shortcut (option B). -/
def basicMultiplyAdds (blocks : List Nat) (proj : Bool) : Nat :=
  let stages := [(64, 56), (128, 28), (256, 14), (512, 7)]
  let go := fun (acc : Nat × Nat) ((c, side), nb) =>
    let cin := acc.2
    let first := conv side c 3 cin + conv side c 3 c + (if proj && cin != c then conv side c 1 cin else 0)
    (acc.1 + first + (nb - 1) * (2 * conv side c 3 c), c)
  ((stages.zip blocks).foldl go (stem, 64)).1 + 512 * 1000

/-- Bottleneck blocks (1×1 reducing to `c`, 3×3, 1×1 restoring to `4c`) with a 1×1
projection shortcut where the width changes (option B). As released (Caffe, "v1"),
the stride-2 downsampling is in the first 1×1 convolution; `strideIn3x3` moves it to
the 3×3 convolution, as in torchvision's "v1.5". -/
def bottleneckMultiplyAdds (blocks : List Nat) (strideIn3x3 : Bool) : Nat :=
  let stages := [(64, 56), (128, 28), (256, 14), (512, 7)]
  let go := fun (acc : Nat × Nat × Nat) ((c, side), nb) =>
    let (total, cin, inSide) := acc
    let reduce := if strideIn3x3 then conv inSide c 1 cin else conv side c 1 cin
    let first := reduce + conv side c 3 c + conv side (4 * c) 1 c +
      (if cin != 4 * c then conv side (4 * c) 1 cin else 0)
    let rest := (nb - 1) * (conv side c 1 (4 * c) + conv side c 3 c + conv side (4 * c) 1 c)
    (total + first + rest, 4 * c, side)
  ((stages.zip blocks).foldl go (stem, 64, 56)).1 + 2048 * 1000

/-- VGG: 3×3 convolutions at the given widths, a max pool after each group, then three
fully-connected layers (25088→4096→4096→1000). Returns (convolutions only, total). -/
def vggMultiplyAdds (groups : List (List Nat)) : Nat × Nat :=
  let go := fun (acc : Nat × Nat × Nat) (g : List Nat) =>
    let (total, cin, side) := acc
    let (t, c) := g.foldl (fun (t, cin) c => (t + conv side c 3 cin, c)) (total, cin)
    (t, c, side / 2)
  let convs := (groups.foldl go (0, 3, 224)).1
  (convs, convs + 25088 * 4096 + 4096 * 4096 + 4096 * 1000)

def vgg16 := vggMultiplyAdds [[64, 64], [128, 128], [256, 256, 256], [512, 512, 512], [512, 512, 512]]
def vgg19 := vggMultiplyAdds [[64, 64], [128, 128], [256, 256, 256, 256], [512, 512, 512, 512], [512, 512, 512, 512]]

def r18 := basicMultiplyAdds [2, 2, 2, 2] false
def r34 := basicMultiplyAdds [3, 4, 6, 3] false
def r50 := bottleneckMultiplyAdds [3, 4, 6, 3] false
def r101 := bottleneckMultiplyAdds [3, 4, 23, 3] false
def r152 := bottleneckMultiplyAdds [3, 8, 36, 3] false

/-- Table 1's FLOPs for 18, 34, 101 and 152 layers are the exact multiply-adds rounded
to one decimal (in billions): 1.79, 3.64, 7.57 and 11.28 × 10⁹. Plain-34 and
ResNet-34 with option A have the same count, 3.6 × 10⁹, as Figure 3 says. -/
theorem table1_flops :
    printsAs (q r18) 18 8 ∧ printsAs (q r34) 36 8 ∧ printsAs (q r101) 76 8 ∧
    printsAs (q r152) 113 8 = true := by
  decide +kernel

/-- ResNet-50's "3.8 billion FLOPs" is 3.86 × 10⁹, which rounds to 3.9; with the
stride moved to the 3×3 convolution it is 4.09 × 10⁹. Truncating instead of rounding
would give 3.8, but would also turn ResNet-18's 1.79 into 1.7. -/
theorem resnet50_flops :
    r50 = 3857973248 ∧ printsAs (q r50) 39 8 = true ∧ printsAs (q r50) 38 8 = false ∧
    bottleneckMultiplyAdds [3, 4, 6, 3] true = 4089184256 := by
  decide +kernel

/-- "VGG-16/19 nets (15.3/19.6 billion FLOPs)" count different things: 15.3 is
VGG-16's convolutions alone (15.35 × 10⁹; 15.47 with its classifier), while 19.6 is
VGG-19 with its classifier (19.51 × 10⁹ for convolutions alone). Counted one way the
pair is 15.3/19.5; counted the other, 15.5/19.6. -/
theorem vgg_flops_count_different_things :
    printsAs (q vgg16.1) 153 8 = true ∧ printsAs (q vgg16.2) 153 8 = false ∧
    printsAs (q vgg19.2) 196 8 = true ∧ printsAs (q vgg19.1) 196 8 = false := by
  decide +kernel

/-- "Our 34-layer baseline has 3.6 billion FLOPs, which is only 18% of VGG-19": that is
the ratio of the rounded numbers (3.6/19.6 = 18.4%). The exact counts give 18.6%,
which rounds to 19%. -/
theorem plain34_share_of_vgg19 :
    printsAs ((3.6 : Q) * Exact.inv 19.6 * 100) 18 0 = true ∧
    printsAs (q r34 * Exact.inv (q vgg19.2) * 100) 19 0 = true := by
  decide +kernel

/-- The 152-layer ResNet has lower complexity than VGG-16 and VGG-19 however they are
counted, and is 8 times as deep as VGG-19. -/
theorem resnet152_cheaper_than_vgg :
    r152 < vgg16.1 ∧ r152 < vgg19.1 ∧ 152 = 8 * 19 := by decide +kernel

/-- Figure 5: a basic block on 56×56 with 64 filters and a bottleneck block on 256
channels "have similar time complexity" (73,728 and 69,632 multiply-adds per position),
and replacing the bottleneck's identity shortcut with a 256→256 projection would
nearly double its cost and size ("doubled": 1.94×). -/
theorem bottleneck_complexity :
    let basicBlock := 2 * 9 * 64 * 64
    let bottleneck := 256 * 64 + 9 * 64 * 64 + 64 * 256
    let projection := 256 * 256
    basicBlock = 73728 ∧ bottleneck = 69632 ∧
    10 * basicBlock ≤ 11 * bottleneck ∧
    190 * bottleneck ≤ 100 * (bottleneck + projection) ∧ bottleneck + projection ≤ 2 * bottleneck := by
  decide +kernel

/-- "the extra parameters introduced by many (thirteen) projection shortcuts": ResNet-34
has 3 + 4 + 6 + 3 = 16 shortcuts. Option B projects the 3 that cross a width change, so
option C, which projects all of them, adds 13. -/
theorem thirteen_projections : [3, 4, 6, 3].sum - 3 = 13 := by decide +kernel

/-! ## Tables 2–4: ImageNet error rates -/

/-- Table 2 (top-1, 10-crop) in hundredths of a percent. -/
def plain18 : Nat := 2794
def plain34 : Nat := 2854
def res18 : Nat := 2788
def res34 : Nat := 2503

/-- "the 34-layer ResNet is better than the 18-layer ResNet (by 2.8%)" (2.85, which
prints as 2.8 or 2.9); "the 34-layer ResNet reduces the top-1 error by 3.5%" (3.51);
the 18-layer nets are "comparably accurate" (0.06 apart); plain-34 is worse than
plain-18 (the degradation problem). -/
theorem table2_text :
    printsAs (q (res18 - res34) * q 1 100) 28 (-1) ∧
    printsAs (q (plain34 - res34) * q 1 100) 35 (-1) ∧
    res18 + 6 = plain18 ∧ plain18 < plain34 := by
  decide +kernel

/-- Table 3 (10-crop) and Table 4 (single model): `(top-1, top-5)` in hundredths. -/
def table3 : List (String × Nat × Nat) :=
  [("plain-34", 2854, 1002), ("ResNet-34 A", 2503, 776), ("ResNet-34 B", 2452, 746),
   ("ResNet-34 C", 2419, 740), ("ResNet-50", 2285, 671), ("ResNet-101", 2175, 605),
   ("ResNet-152", 2143, 571)]

def table4 : List (String × Nat × Nat) :=
  [("ResNet-34 B", 2184, 571), ("ResNet-34 C", 2153, 560), ("ResNet-50", 2074, 525),
   ("ResNet-101", 1987, 460), ("ResNet-152", 1938, 449)]

def strictlyDecreasing (xs : List Nat) : Bool := (xs.zip xs.tail).all fun (a, b) => b < a

/-- "all three options are considerably better than the plain counterpart. B is slightly
better than A ... C is marginally better than B"; and "the benefits of depth are
witnessed for all evaluation metrics": from 34 (B) to 50, 101 and 152 layers every
column of Tables 3 and 4 falls. -/
theorem tables34_ordering :
    strictlyDecreasing (table3.map (·.2.1)) ∧ strictlyDecreasing (table3.map (·.2.2)) ∧
    strictlyDecreasing ((table4.filter (·.1 != "ResNet-34 C")).map (·.2.1)) ∧
    strictlyDecreasing ((table4.filter (·.1 != "ResNet-34 C")).map (·.2.2)) = true := by
  decide +kernel

end Paper
