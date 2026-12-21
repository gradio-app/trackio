import ResnetCifar10
import Paper

/-!
# Section 4.2 (CIFAR-10), checked against our rerun

`ResnetCifar10.lean` is `trackio export` of the 20 runs `train_resnet.py` logged on
Hugging Face Jobs: plain and residual networks of 20, 32, 44, 56 and 110 layers, two
seeds each, trained with the paper's recipe for 64k iterations. Runs are selected by
their logged config. Errors are fractions (0.0698 is 6.98%); "training error" is on the
augmented minibatches of the last 400 iterations, as in the paper's Figure 6.
-/

open Trackio ResnetCifar10

namespace Claims

def depthOf (r : Run) : Option Nat := (cfg r .depth).bind Q.toNat?

def nOf (r : Run) : Option Nat := (cfg r .n).bind Q.toNat?

def seedOf (r : Run) : Option Nat := (cfg r .seed).bind Q.toNat?

def runsOf (kind : String) (d : Nat) : List Run :=
  runs.filter fun r => cfgStr r .kind == some kind && depthOf r == some d

def runOf (kind : String) (d seed : Nat) : Option Run :=
  (runsOf kind d).find? (seedOf · == some seed)

def depths : List Nat := [20, 32, 44, 56, 110]

/-- Normalized sum and mean, so long lists keep small denominators. -/
def sum (xs : List Q) : Q := xs.foldl Exact.add 0

def mean? (xs : List Q) : Option Q := if xs.isEmpty then none else some (Exact.norm ((sum xs).divNat xs.length))

def meanFinal (kind : String) (m : Metric) (d : Nat) : Option Q := do
  mean? (← (runsOf kind d).mapM (final · m))

def increasing (xs : List Q) : Bool := (xs.zip xs.tail).all fun (a, b) => decide (a < b)

def decreasing (xs : List Q) : Bool := (xs.zip xs.tail).all fun (a, b) => decide (b < a)

def near (x v : Q) : Bool := decide (Q.abs (x - v) * 1000 ≤ v)

/-- Two seeds of every network. -/
theorem twenty_runs :
    runs.length = 20 ∧
    depths.all (fun d => ["plain", "residual"].all fun k =>
      (runsOf k d).length == 2 && (runOf k d 0).isSome && (runOf k d 1).isSome) = true := by
  decide +kernel

/-! ## The code that ran is the paper's network and recipe -/

/-- Every run's network has `6n+2` layers and the parameter count and multiply-adds that
`Paper.lean` computes for Section 4.2's architecture, so plain and residual networks of
a depth are the same size, as the paper says (269,722 parameters at 20 layers). -/
theorem architecture_is_the_papers :
    runs.all (fun r => match nOf r, depthOf r, atStep r .model_params 0, atStep r .model_multiply_adds 0 with
      | some n, some d, some p, some m =>
        d == 6 * n + 2 && decide (p ≈ q (Paper.cifarParams n)) && decide (m ≈ q (Paper.cifarMultiplyAdds n))
      | _, _, _, _ => false) = true := by
  decide +kernel

/-- Batch 128 for 64k iterations, with the learning rate at 0.1 until 32k, 0.01 until
48k and 0.001 to the end. -/
theorem schedule_is_the_papers :
    runs.all (fun r =>
      (cfg r .batch).bind Q.toNat? == some 128 && (cfg r .iterations).bind Q.toNat? == some 64000 &&
      (series r .lr).all (fun (s, lr) =>
        if s < 1200 then true
        else if s < 32000 then near lr 0.1
        else if s < 48000 then near lr 0.01
        else near lr 0.001) &&
      (series r .lr).length == 160) = true := by
  decide +kernel

/-- For 110 layers the paper warms up at 0.01 "until the training error is below 80%
(about 400 iterations)". Our ResNet-110s got there within 100 iterations; our plain-110s
never did, and switched to 0.1 at the 1000-iteration cap. -/
theorem warmup_110 :
    (runsOf "residual" 110).all (fun r => ((final r .train_warmup_end).map fun x => decide (x < 100)) == some true) ∧
    (runsOf "plain" 110).all (fun r => ((final r .train_warmup_end).map fun x => decide (x ≈ (1000 : Q))) == some true) = true := by
  decide +kernel

/-! ## Figure 6 (left): plain networks degrade with depth -/

/-- "The deep plain nets suffer from increased depth, and exhibit higher training error
when going deeper": the mean final training error rises at every step from 20 to 110
layers (1.2%, 1.2%, 2.5%, 6.2%, 67%), and so does the test error (9.4% to 65%). -/
theorem plain_degrades_with_depth :
    (depths.mapM (meanFinal "plain" .train_error)).map increasing = some true ∧
    (depths.mapM (meanFinal "plain" .test_error)).map increasing = some true := by
  decide +kernel

/-- "The error of plain-110 is higher than 60%": both runs end above 60% on training
and test data. -/
theorem plain110_above_60_percent :
    (runsOf "plain" 110).all (fun r =>
      [Metric.train_error, .test_error, .final_train_error_clean].all fun m =>
        (final r m).map (fun x => decide (0.6 < x)) == some true) = true := by
  decide +kernel

/-! ## Figure 6 (middle) and Table 6: ResNets gain from depth -/

/-- "our ResNets manage to overcome the optimization difficulty and demonstrate accuracy
gains when the depth increases": mean training and test error fall at every step from
20 to 110 layers (test: 8.38%, 7.41%, 7.05%, 6.99%, 6.92%). -/
theorem residual_improves_with_depth :
    (depths.mapM (meanFinal "residual" .train_error)).map decreasing = some true ∧
    (depths.mapM (meanFinal "residual" .test_error)).map decreasing = some true := by
  decide +kernel

/-- At every depth, every residual run ends with lower training and test error than
every plain run. -/
theorem residual_beats_plain_at_every_depth :
    depths.all (fun d => (runsOf "residual" d).all fun r => (runsOf "plain" d).all fun p =>
      [Metric.train_error, .test_error].all fun m =>
        (do return decide ((← final r m) < (← final p m))) == some true) = true := by
  decide +kernel

/-- Mean test errors are within 0.4 points of Table 6 at every depth: 8.38 against 8.75,
7.41 against 7.51, 7.05 against 7.17, 6.99 against 6.97, and for 110 layers 6.92
against the paper's mean of five runs, 6.61. -/
theorem test_errors_match_table6 :
    ([(20, 875), (32, 751), (44, 717), (56, 697), (110, 661)] : List (Nat × Nat)).all (fun (d, e) =>
      (meanFinal "residual" .test_error d).map (fun x => decide (Q.abs (x * 10000 - q e) ≤ 40)) == some true) = true := by
  decide +kernel

def range (kind : String) (d : Nat) : Option (Q × Q) := do
  let xs ← (runsOf kind d).mapM (final · .test_error)
  return (xs.foldl Q.min 1, xs.foldl Q.max 0)

def overlap (a b : Q × Q) : Bool := decide (a.1 ≤ b.2) && decide (b.1 ≤ a.2)

/-- From 44 layers on the gains are within seed noise: the two seeds' test errors at 44
and 56 layers overlap, and so do 56 and 110. From 20 to 32 they do not. -/
theorem gains_beyond_44_within_seed_noise :
    (do return overlap (← range "residual" 44) (← range "residual" 56)) = some true ∧
    (do return overlap (← range "residual" 56) (← range "residual" 110)) = some true ∧
    (do return overlap (← range "residual" 20) (← range "residual" 32)) = some false := by
  decide +kernel

/-! ## Figure 7: layer responses

The standard deviation over the test set of every 3×3 layer's output, after batch norm
and before the nonlinearity or the addition; `responses/std` at step `i` is layer `i`. -/

def stds (r : Run) : List Q := (series r .responses_std).map (·.2)

def meanStd (r : Run) : Option Q := mean? (stds r)

/-- Layers at which the residual run's response is smaller than the plain run's, for the
same depth and seed. -/
def layersSmaller (d seed : Nat) : Option (Nat × Nat) := do
  let r ← runOf "residual" d seed
  let p ← runOf "plain" d seed
  return (((stds r).zip (stds p)).countP (fun (a, b) => decide (a < b)), (stds r).length)

/-- "ResNets have generally smaller responses than their plain counterparts": from 20
to 56 layers, for both seeds, the residual network's response is smaller at most
layers and smaller on average. -/
theorem residual_responses_smaller :
    [20, 32, 44, 56].all (fun d => [0, 1].all fun s =>
      (layersSmaller d s).map (fun (k, n) => 2 * k > n && n == 6 * ((d - 2) / 6) + 1) == some true &&
      (do return decide ((← meanStd (← runOf "residual" d s)) < (← meanStd (← runOf "plain" d s)))) == some true) = true := by
  decide +kernel

/-- At 110 layers, where the plain network did not train, the residual network's
response is smaller on average but larger at most layers. -/
theorem responses_at_110_mixed :
    [0, 1].all (fun s =>
      (layersSmaller 110 s).map (fun (k, n) => 2 * k < n) == some true &&
      (do return decide ((← meanStd (← runOf "residual" 110 s)) < (← meanStd (← runOf "plain" 110 s)))) == some true) = true := by
  decide +kernel

/-- "the deeper ResNet has smaller magnitudes of responses ... among ResNet-20, 56, and
110": the mean response falls at every depth from 20 to 110 layers, for both seeds. -/
theorem deeper_residual_smaller_responses :
    [0, 1].all (fun s => ((depths.mapM fun d => do meanStd (← runOf "residual" d s)).map decreasing) == some true) = true := by
  decide +kernel

end Claims
