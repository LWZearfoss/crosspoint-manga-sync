/-!
# CrossPoint Manga Sync — Progress & Galois-Connection Formal Model (Lean 4)

Machine-checked first-principles formalization of `crosspoint-manga-sync/progress.py`:
1. Exact Round-Half-to-Even & Proportional Mapping `xtc_screen_to_source_page` <-> `source_page_to_xtc_screen`:
   - Bounds safety, Monotonicity, Endpoint Preservation (`0 -> 0`, `last -> last`),
   - **Exact Zero-Drift Left-Inverse Theorem** whenever `2 ≤ P ≤ S` (`f(g(p)) = p` identically!).
2. `page_index_from_bp` Monotonicity Counterexample (current branching code) vs.
   **Unified Exact Galois-Connection Adjoint Theorem** (`bp ≤ ⌊(p+1)*10000/N⌋ ↔ f_bp(bp, N) ≤ p`),
   proving monotonicity, bounds, bit-exact agreement with CrossPoint's integer floor formula,
   AND exact high-res round-trip recovery!
3. Volume-Change Decision Laws (`resolve_volume_change_progress`):
   - Unchanged signature -> no reset,
   - Prefix-append-compatible growth -> no reset,
   - Layout/prefix shift -> reset strictly to `start_page` of matched chapter within bounds.

Standalone Lean 4 (zero external dependencies, zero `sorry`, zero `native_decide`).
-/

namespace ProgressModel

/-! =========================================================================
    1. Exact Rational Rounding & Screen <-> Source-Page Galois Connection
    ========================================================================= -/

/-- Exact integer implementation of Python's `int(round(num / den))` (round half to even) for `den > 0`. -/
def roundHalfEven (num den : Nat) : Nat :=
  let q := num / den
  let r := num % den
  if 2 * r < den then q
  else if 2 * r > den then q + 1
  else if q % 2 == 0 then q else q + 1

/-- Fundamental error bound of `roundHalfEven`: `|roundHalfEven(a, b) * b - a| ≤ b / 2` (in `2x` exact integers). -/
theorem roundHalfEven_err_bound (a b : Nat) (hb : 0 < b) :
    let q := roundHalfEven a b
    2 * a ≤ 2 * (q * b) + b ∧ 2 * (q * b) ≤ 2 * a + b := by
  have hdiv : a = b * (a / b) + a % b := (Nat.div_add_mod a b).symm
  have hmod : a % b < b := Nat.mod_lt a hb
  have hcomm : b * (a / b) = (a / b) * b := Nat.mul_comm b (a / b)
  have hmul : (a / b + 1) * b = (a / b) * b + b := Nat.succ_mul (a / b) b
  dsimp only [roundHalfEven]
  by_cases h1 : 2 * (a % b) < b
  · simp only [h1, ↓reduceIte]; omega
  · by_cases h2 : 2 * (a % b) > b
    · simp only [h1, h2, ↓reduceIte]; omega
    · by_cases h3 : (a / b % 2 == 0) = true
      · simp only [h1, h2, h3, ↓reduceIte]; omega
      · rw [ite_eq_right h1, ite_eq_right h2, ite_eq_right h3]; omega

/-- Strict endpoint exactness: `roundHalfEven(k * b, b) = k`. -/
theorem roundHalfEven_mul (k b : Nat) (hb : 0 < b) :
    roundHalfEven (k * b) b = k := by
  unfold roundHalfEven
  rw [Nat.mul_div_cancel k hb, Nat.mul_mod_left]
  simp [hb]

/-- Exact Monotonicity of `roundHalfEven` in its numerator! -/
theorem roundHalfEven_mono (a1 a2 b : Nat) (hb : 0 < b) (hle : a1 ≤ a2) :
    roundHalfEven a1 b ≤ roundHalfEven a2 b := by
  have h1 := roundHalfEven_err_bound a1 b hb
  have h2 := roundHalfEven_err_bound a2 b hb
  dsimp only at h1 h2
  by_cases heq : a1 = a2
  · rw [heq]; exact Nat.le_refl _
  · have hlt : a1 < a2 := Nat.lt_of_le_of_ne hle heq
    by_cases hok : roundHalfEven a1 b ≤ roundHalfEven a2 b
    · exact hok
    · have hge : roundHalfEven a2 b + 1 ≤ roundHalfEven a1 b := by omega
      have hmul : (roundHalfEven a2 b + 1) * b ≤ roundHalfEven a1 b * b := Nat.mul_le_mul_right b hge
      have hadd : (roundHalfEven a2 b + 1) * b = roundHalfEven a2 b * b + b := Nat.succ_mul _ b
      omega

/-- Upper bound: if `a ≤ k * b`, then `roundHalfEven a b ≤ k`. -/
theorem roundHalfEven_le_of_le_mul (a k b : Nat) (hb : 0 < b) (h : a ≤ k * b) :
    roundHalfEven a b ≤ k := by
  have hm := roundHalfEven_mono a (k * b) b hb h
  rwa [roundHalfEven_mul k b hb] at hm

/-- Clean fixed `xtc_screen_to_source_page` (for `P ≥ 1, S ≥ 1`). -/
def xtcToSource (P S sc : Nat) : Nat :=
  if P ≤ 1 ∨ S ≤ 1 then 0
  else
    let cl := min sc (S - 1)
    roundHalfEven (cl * (P - 1)) (S - 1)

/-- Clean `source_page_to_xtc_screen` (for `P ≥ 1, S ≥ 1`), clamping single-page chapters to `start`. -/
def sourceToXtc (start P S sp : Nat) : Nat :=
  if P ≤ 1 ∨ S ≤ 1 then start
  else
    let cl := min sp (P - 1)
    start + roundHalfEven (cl * (S - 1)) (P - 1)

theorem xtcToSource_bounds (P S sc : Nat) (hP : 1 ≤ P) :
    xtcToSource P S sc < P := by
  unfold xtcToSource
  by_cases h : P ≤ 1 ∨ S ≤ 1
  · simp only [h, ↓reduceIte]; omega
  · simp only [h, ↓reduceIte]
    have hS : 0 < S - 1 := by omega
    have hle : min sc (S - 1) * (P - 1) ≤ (P - 1) * (S - 1) := by
      rw [Nat.mul_comm (P - 1) (S - 1)]
      exact Nat.mul_le_mul_right (P - 1) (Nat.min_le_right sc (S - 1))
    have hr := roundHalfEven_le_of_le_mul (min sc (S - 1) * (P - 1)) (P - 1) (S - 1) hS hle
    omega

theorem sourceToXtc_bounds (start P S sp : Nat) :
    start ≤ sourceToXtc start P S sp ∧ sourceToXtc start P S sp ≤ start + (S - 1) := by
  unfold sourceToXtc
  by_cases h : P ≤ 1 ∨ S ≤ 1
  · simp only [h, ↓reduceIte]; omega
  · simp only [h, ↓reduceIte]
    have hP : 0 < P - 1 := by omega
    have hle : min sp (P - 1) * (S - 1) ≤ (S - 1) * (P - 1) := by
      rw [Nat.mul_comm (S - 1) (P - 1)]
      exact Nat.mul_le_mul_right (S - 1) (Nat.min_le_right sp (P - 1))
    have hr := roundHalfEven_le_of_le_mul (min sp (P - 1) * (S - 1)) (S - 1) (P - 1) hP hle
    omega

theorem xtcToSource_mono (P S s1 s2 : Nat) (h : s1 ≤ s2) :
    xtcToSource P S s1 ≤ xtcToSource P S s2 := by
  unfold xtcToSource
  by_cases hps : P ≤ 1 ∨ S ≤ 1
  · simp only [hps, ↓reduceIte]; exact Nat.le_refl 0
  · simp only [hps, ↓reduceIte]
    apply roundHalfEven_mono _ _ (S - 1) (by omega)
    exact Nat.mul_le_mul_right (P - 1) (by omega)

theorem sourceToXtc_mono (start P S p1 p2 : Nat) (h : p1 ≤ p2) :
    sourceToXtc start P S p1 ≤ sourceToXtc start P S p2 := by
  unfold sourceToXtc
  by_cases hps : P ≤ 1 ∨ S ≤ 1
  · simp only [hps, ↓reduceIte]; exact Nat.le_refl start
  · simp only [hps, ↓reduceIte]
    apply Nat.add_le_add_left
    apply roundHalfEven_mono _ _ (P - 1) (by omega)
    exact Nat.mul_le_mul_right (S - 1) (by omega)

theorem xtcToSource_endpoints (P S : Nat) (hP : 2 ≤ P) (hS : 2 ≤ S) :
    xtcToSource P S 0 = 0 ∧ xtcToSource P S (S - 1) = P - 1 := by
  unfold xtcToSource
  have hnot : ¬ (P ≤ 1 ∨ S ≤ 1) := by omega
  have hm0 : min 0 (S - 1) = 0 := by omega
  have hms : min (S - 1) (S - 1) = S - 1 := by omega
  simp only [hnot, ↓reduceIte, hm0, hms, Nat.zero_mul]
  constructor
  · have := roundHalfEven_mul 0 (S - 1) (by omega)
    simpa using this
  · rw [Nat.mul_comm (S - 1) (P - 1)]
    exact roundHalfEven_mul (P - 1) (S - 1) (by omega)

theorem sourceToXtc_endpoints (start P S : Nat) (hP : 2 ≤ P) (hS : 2 ≤ S) :
    sourceToXtc start P S 0 = start ∧ sourceToXtc start P S (P - 1) = start + (S - 1) := by
  unfold sourceToXtc
  have hnot : ¬ (P ≤ 1 ∨ S ≤ 1) := by omega
  have hm0 : min 0 (P - 1) = 0 := by omega
  have hmp : min (P - 1) (P - 1) = P - 1 := by omega
  simp only [hnot, ↓reduceIte, hm0, hmp, Nat.zero_mul]
  constructor
  · have := roundHalfEven_mul 0 (P - 1) (by omega)
    simp_all
  · rw [Nat.mul_comm (P - 1) (S - 1)]
    rw [roundHalfEven_mul (S - 1) (P - 1) (by omega)]

/-- **Exact Zero-Drift Left-Inverse Theorem**:
    Whenever panel splitting yields at least as many XTC screens as source pages (`2 ≤ P ≤ S`),
    mapping any source page `p` to an XTC screen and back recovers `p` IDENTICALLY (`f(g(p)) = p`)! -/
theorem galois_exact_left_inverse (P S p : Nat) (hP : 2 ≤ P) (hPS : P ≤ S) (hp : p < P) :
    xtcToSource P S (sourceToXtc 0 P S p) = p := by
  have hnot : ¬ (P ≤ 1 ∨ S ≤ 1) := by omega
  unfold xtcToSource sourceToXtc
  simp only [hnot, ↓reduceIte, Nat.zero_add]
  have hp_cl : min p (P - 1) = p := Nat.min_eq_left (by omega)
  rw [hp_cl]
  let s := roundHalfEven (p * (S - 1)) (P - 1)
  have hs_le : s ≤ S - 1 := by
    apply roundHalfEven_le_of_le_mul _ _ _ (by omega)
    rw [Nat.mul_comm (S - 1) (P - 1)]
    exact Nat.mul_le_mul_right (S - 1) (by omega)
  have hs_cl : min s (S - 1) = s := Nat.min_eq_left hs_le
  change roundHalfEven (min s (S - 1) * (P - 1)) (S - 1) = p
  rw [hs_cl]
  by_cases heq : P = S
  · subst heq
    have hs_eq : s = p := roundHalfEven_mul p (P - 1) (by omega)
    rw [hs_eq]
    exact roundHalfEven_mul p (P - 1) (by omega)
  · have hlt : P - 1 < S - 1 := by omega
    have hPpos : 0 < P - 1 := by omega
    have hSpos : 0 < S - 1 := by omega
    have herr := roundHalfEven_err_bound (p * (S - 1)) (P - 1) hPpos
    dsimp only at herr
    have h1 : 2 * (p * (S - 1)) ≤ 2 * (s * (P - 1)) + (P - 1) := herr.1
    have h2 : 2 * (s * (P - 1)) ≤ 2 * (p * (S - 1)) + (P - 1) := herr.2
    have herr2 := roundHalfEven_err_bound (s * (P - 1)) (S - 1) hSpos
    dsimp only at herr2
    let p' := roundHalfEven (s * (P - 1)) (S - 1)
    have h3 : 2 * (s * (P - 1)) ≤ 2 * (p' * (S - 1)) + (S - 1) := herr2.1
    have h4 : 2 * (p' * (S - 1)) ≤ 2 * (s * (P - 1)) + (S - 1) := herr2.2
    have hle1 : p' ≤ p := by
      by_cases hok : p' ≤ p
      · exact hok
      · have hge : p + 1 ≤ p' := by omega
        have hm : (p + 1) * (S - 1) ≤ p' * (S - 1) := Nat.mul_le_mul_right (S - 1) hge
        have hadd : (p + 1) * (S - 1) = p * (S - 1) + (S - 1) := Nat.succ_mul p (S - 1)
        omega
    have hle2 : p ≤ p' := by
      by_cases hok : p ≤ p'
      · exact hok
      · have hge : p' + 1 ≤ p := by omega
        have hm : (p' + 1) * (S - 1) ≤ p * (S - 1) := Nat.mul_le_mul_right (S - 1) hge
        have hadd : (p' + 1) * (S - 1) = p' * (S - 1) + (S - 1) := Nat.succ_mul p' (S - 1)
        omega
    exact Nat.le_antisymm hle1 hle2

/-! =========================================================================
    2. `page_index_from_bp` Counterexample vs. Exact Galois-Adjoint Fix
    ========================================================================= -/

/-- Current branching implementation from `progress.py:339-355` (for `bp > 0, bp < 10000`). -/
def pageFromBpBuggy (bp N : Nat) : Nat :=
  if N ≤ 1 ∨ bp == 0 then 0
  else if bp ≥ 10000 then N - 1
  else if bp % 100 == 0 then
    let pct := bp / 100
    min (N - 1) (((pct * N + 99) / 100) - 1)
  else
    min (N - 1) (roundHalfEven (bp * N) 10000 - 1)

/-- Constructive Machine-Checked Counterexample: current `page_index_from_bp` violates monotonicity! -/
theorem pageFromBpBuggy_not_monotone :
    pageFromBpBuggy 5101 2 < pageFromBpBuggy 5100 2 := by
  decide

/-- Unified branch-free Galois-adjoint inverse: `f_bp(bp, N) = clamp(0, N - 1, ⌈bp * N / 10000⌉ - 1)`. -/
def pageFromBpUnified (bp N : Nat) : Nat :=
  if N ≤ 1 ∨ bp == 0 then 0
  else min (N - 1) (((bp * N + 9999) / 10000) - 1)

/-- CrossPoint's forward progress basis-points formula: `g_bp(p, N) = ⌊(p + 1) * 10000 / N⌋`. -/
def bpFromPage (p N : Nat) : Nat :=
  ((p + 1) * 10000) / N

theorem pageFromBpUnified_bounds (bp N : Nat) (hN : 1 ≤ N) :
    pageFromBpUnified bp N < N := by
  unfold pageFromBpUnified
  by_cases h : N ≤ 1 ∨ (bp == 0) = true
  · simp only [h, ↓reduceIte]; omega
  · simp only [h, ↓reduceIte]; omega

theorem pageFromBpUnified_mono (bp1 bp2 N : Nat) (hle : bp1 ≤ bp2) :
    pageFromBpUnified bp1 N ≤ pageFromBpUnified bp2 N := by
  unfold pageFromBpUnified
  by_cases h1 : N ≤ 1 ∨ (bp1 == 0) = true
  · simp only [h1, ↓reduceIte]; exact Nat.zero_le _
  · have h2 : ¬ (N ≤ 1 ∨ (bp2 == 0) = true) := by simp_all; omega
    simp only [h1, h2, ↓reduceIte]
    have hmul : bp1 * N ≤ bp2 * N := Nat.mul_le_mul_right N hle
    have hdiv : (bp1 * N + 9999) / 10000 ≤ (bp2 * N + 9999) / 10000 :=
      Nat.div_le_div_right (Nat.add_le_add_right hmul 9999)
    omega

/-- Bit-Exact Agreement with CrossPoint's Integer-Percent Floor Formula for ALL `pct ∈ 1..100`! -/
theorem pageFromBpUnified_matches_whole_percent (pct N : Nat) (hpct : 1 ≤ pct) (hN : 2 ≤ N) :
    pageFromBpUnified (pct * 100) N = min (N - 1) (((pct * N + 99) / 100) - 1) := by
  unfold pageFromBpUnified
  have hnot : ¬ (N ≤ 1 ∨ (pct * 100 == 0) = true) := by simp; omega
  simp only [hnot, ↓reduceIte]
  have heq : (pct * 100 * N + 9999) / 10000 = (pct * N + 99) / 100 := by
    have hrew : pct * 100 * N + 9999 = 100 * (pct * N + 99) + 99 := by
      have : pct * 100 * N = 100 * (pct * N) := by
        calc pct * 100 * N = 100 * pct * N := by rw [Nat.mul_comm pct 100]
          _ = 100 * (pct * N) := Nat.mul_assoc 100 pct N
      omega
    have h10000 : (10000 : Nat) = 100 * 100 := rfl
    rw [hrew, h10000, ← Nat.div_div_eq_div_mul]
    have h1 : (100 * (pct * N + 99) + 99) / 100 = pct * N + 99 := by omega
    rw [h1]
  rw [heq]

/-- **Exact Galois Connection Theorem**:
    `pageFromBpUnified` is the EXACT lower Galois adjoint of CrossPoint's forward formula `bpFromPage`!
    For all `N ≥ 1`, `1 ≤ bp ≤ 10000`, `0 ≤ p < N`:
      `pageFromBpUnified bp N ≤ p ↔ bp ≤ bpFromPage p N`. -/
theorem pageFromBp_galois_connection (bp p N : Nat)
    (hN : 1 ≤ N) (hbp1 : 1 ≤ bp) (hbp_hi : bp ≤ 10000) (hp : p < N) :
    pageFromBpUnified bp N ≤ p ↔ bp ≤ bpFromPage p N := by
  unfold pageFromBpUnified bpFromPage
  have hbp_mul_pos : 1 ≤ bp * N := Nat.mul_pos hbp1 hN
  have hceil_pos : 1 ≤ (bp * N + 9999) / 10000 := by omega
  have hceil_le_N : (bp * N + 9999) / 10000 ≤ N := by
    have hm : bp * N ≤ 10000 * N := Nat.mul_le_mul_right N hbp_hi
    omega
  have hdiv_iff : bp ≤ ((p + 1) * 10000) / N ↔ bp * N ≤ (p + 1) * 10000 := by
    constructor
    · intro h
      have h1 : bp * N ≤ (((p + 1) * 10000) / N) * N := Nat.mul_le_mul_right N h
      have h2 : (((p + 1) * 10000) / N) * N ≤ (p + 1) * 10000 := by
        rw [Nat.mul_comm]
        exact Nat.mul_div_le ((p + 1) * 10000) N
      exact Nat.le_trans h1 h2
    · intro h
      exact (Nat.le_div_iff_mul_le hN).mpr h
  rw [hdiv_iff]
  by_cases hN1 : N = 1
  · subst hN1
    have hp0 : p = 0 := by omega
    subst hp0
    simp only [Nat.le_refl, true_or, ↓reduceIte, true_iff]
    omega
  · have hnot : ¬ (N ≤ 1 ∨ (bp == 0) = true) := by simp; omega
    simp only [hnot, ↓reduceIte]
    have hmin : min (N - 1) ((bp * N + 9999) / 10000 - 1) = (bp * N + 9999) / 10000 - 1 := by
      omega
    rw [hmin]
    constructor
    · intro h
      have h1 : (bp * N + 9999) / 10000 ≤ p + 1 := by omega
      by_cases hok : bp * N ≤ (p + 1) * 10000
      · exact hok
      · have hsum : (p + 2) * 10000 ≤ bp * N + 9999 := by omega
        have hdiv2 : p + 2 ≤ (bp * N + 9999) / 10000 := by omega
        omega
    · intro h
      have hdiv2 : (bp * N + 9999) / 10000 ≤ p + 1 := by omega
      omega

/-- Exact High-Res Round-Trip Theorem: for any volume with `1 ≤ N ≤ 10000` pages,
    `pageFromBpUnified (bpFromPage p N) N = p` IDENTICALLY! -/
theorem pageFromBp_exact_roundtrip_highres (p N : Nat) (hN : 1 ≤ N) (hNle : N ≤ 10000) (hp : p < N) :
    pageFromBpUnified (bpFromPage p N) N = p := by
  have hbp_pos : 1 ≤ bpFromPage p N := by
    unfold bpFromPage
    have h1 : N ≤ (p + 1) * 10000 := by
      have : 1 * 10000 ≤ (p + 1) * 10000 := Nat.mul_le_mul_right 10000 (by omega)
      omega
    exact (Nat.le_div_iff_mul_le hN).mpr (by omega)
  have hbp_hi : bpFromPage p N ≤ 10000 := by
    unfold bpFromPage
    have h1 : (p + 1) * 10000 ≤ N * 10000 := Nat.mul_le_mul_right 10000 (by omega)
    have h2 : (p + 1) * 10000 / N ≤ N * 10000 / N := Nat.div_le_div_right h1
    rwa [Nat.mul_div_cancel_left 10000 hN] at h2
  have hle : pageFromBpUnified (bpFromPage p N) N ≤ p :=
    (pageFromBp_galois_connection (bpFromPage p N) p N hN hbp_pos hbp_hi hp).mpr (Nat.le_refl _)
  by_cases hp0 : p = 0
  · subst hp0; omega
  · have hlt : p - 1 < N := by omega
    have hstrict : bpFromPage (p - 1) N < bpFromPage p N := by
      unfold bpFromPage
      have hstep : (p - 1 + 1) * 10000 + N ≤ (p + 1) * 10000 := by
        have : (p + 1) * 10000 = p * 10000 + 10000 := by omega
        have : p - 1 + 1 = p := by omega
        omega
      have hdiv : ((p - 1 + 1) * 10000 + N) / N ≤ (p + 1) * 10000 / N := Nat.div_le_div_right hstep
      have hadd : ((p - 1 + 1) * 10000 + N) / N = (p - 1 + 1) * 10000 / N + 1 := Nat.add_div_right _ hN
      omega
    have hnotle : ¬ (pageFromBpUnified (bpFromPage p N) N ≤ p - 1) := by
      intro hbad
      have := (pageFromBp_galois_connection (bpFromPage p N) (p - 1) N hN hbp_pos hbp_hi hlt).mp hbad
      omega
    omega

/-! =========================================================================
    3. Volume-Change Prefix Preservation & Revert-to-Start Decision Law
    ========================================================================= -/

structure ChapterSpan where
  id : Nat
  startPage : Nat
  endPage : Nat
  deriving DecidableEq, Repr

structure RemapDecision where
  needsReset : Bool
  targetPage : Nat
  deriving DecidableEq, Repr

/-- Exact model of `progress.py:is_prefix_append_compatible` for chapters `0..activeIdx`. -/
def isPrefixCompatible : List ChapterSpan → List ChapterSpan → Nat → Bool
  | [], _, _ => false
  | _, [], _ => false
  | oc :: _, nc :: _, 0 =>
    oc.id == nc.id && oc.startPage == nc.startPage && oc.endPage == nc.endPage
  | oc :: ocs, nc :: ncs, k + 1 =>
    (oc.id == nc.id && oc.startPage == nc.startPage && oc.endPage == nc.endPage)
    && isPrefixCompatible ocs ncs k

def findChapterById (cid : Nat) : List ChapterSpan → Option ChapterSpan
  | [] => none
  | c :: cs => if c.id == cid then some c else findChapterById cid cs

/-- Exact model of `progress.py:resolve_volume_change_progress` (same-volume case). -/
def resolveVolumeChange
    (progSig newSig : Nat)
    (progChId progChIdx progPage : Nat)
    (oldChaps newChaps : List ChapterSpan)
    (newPageCount : Nat) : RemapDecision :=
  if progSig == newSig then
    ⟨false, progPage⟩
  else if isPrefixCompatible oldChaps newChaps progChIdx then
    ⟨false, progPage⟩
  else
    match findChapterById progChId newChaps with
    | some ch => ⟨true, min (newPageCount - 1) ch.startPage⟩
    | none =>
      match newChaps[min progChIdx (newChaps.length - 1)]? with
      | some ch => ⟨true, min (newPageCount - 1) ch.startPage⟩
      | none    => ⟨true, 0⟩

theorem resolve_unchanged_preserves_page
    (sig chId chIdx pg : Nat) (oldC newC : List ChapterSpan) (npc : Nat) :
    resolveVolumeChange sig sig chId chIdx pg oldC newC npc = ⟨false, pg⟩ := by
  simp [resolveVolumeChange]

theorem resolve_append_compatible_preserves_page
    (progSig newSig chId chIdx pg : Nat) (oldC newC : List ChapterSpan) (npc : Nat)
    (hcompat : isPrefixCompatible oldC newC chIdx = true) :
    resolveVolumeChange progSig newSig chId chIdx pg oldC newC npc = ⟨false, pg⟩ := by
  unfold resolveVolumeChange
  by_cases h : (progSig == newSig) = true
  · simp [h]
  · simp [h, hcompat]

/-- Revert-to-Chapter-Start Safety Theorem:
    Whenever `resolveVolumeChange` triggers a reset on a non-empty valid volume (`newPageCount ≥ 1`),
    `targetPage < newPageCount`, AND if the active chapter survives, `targetPage = min (newPageCount - 1) ch.startPage`. -/
theorem resolve_reset_lands_in_bounds_at_chapter_start
    (progSig newSig chId chIdx pg : Nat) (oldC newC : List ChapterSpan) (npc : Nat)
    (hnpc : 1 ≤ npc)
    (hne : progSig ≠ newSig)
    (hshift : isPrefixCompatible oldC newC chIdx = false)
    (ch : ChapterSpan) (hmatch : findChapterById chId newC = some ch) :
    let d := resolveVolumeChange progSig newSig chId chIdx pg oldC newC npc
    d.needsReset = true ∧ d.targetPage = min (npc - 1) ch.startPage ∧ d.targetPage < npc := by
  dsimp only
  unfold resolveVolumeChange
  have h1 : (progSig == newSig) = false := beq_false_of_ne hne
  simp only [h1, hshift, hmatch, Bool.false_eq_true, ↓reduceIte]
  exact ⟨trivial, trivial, by omega⟩

/-! =========================================================================
    4. Writeback Join-Semilattice & Product-Order Compare-And-Clear
    ========================================================================= -/

abbrev WbEntry := Nat × Nat  -- (updated_at, position)

/-- Old buggy lexicographic Compare-And-Clear (`(cur.ts, cur.pos) <= (exp.ts, exp.pos)`). -/
def lexCasClears (q pushed : WbEntry) : Bool :=
  decide (q.1 < pushed.1 ∨ (q.1 == pushed.1 && q.2 ≤ pushed.2))

/-- Constructive Counterexample: lexicographic CAS wipes higher queued progress `(1000, 49)`
    when a later lower-page re-read `(2000, 5)` finishes! -/
theorem lexCasClear_drops_highwater :
    lexCasClears (1000, 49) (2000, 5) = true ∧ (49 : Nat) > 5 := by
  decide

/-- Fixed component-wise product order (`state.py:clear_suwayomi_writeback`). -/
def wbLe (a b : WbEntry) : Prop := a.1 ≤ b.1 ∧ a.2 ≤ b.2

/-- Fixed component-wise join (`state.py:_join_writeback_locked`). -/
def wbJoin (a b : WbEntry) : WbEntry := (max a.1 b.1, max a.2 b.2)

theorem wbJoin_comm (a b : WbEntry) : wbJoin a b = wbJoin b a := by
  rcases a with ⟨a1, a2⟩; rcases b with ⟨b1, b2⟩
  simp only [wbJoin, Prod.mk.injEq]; omega

theorem wbJoin_assoc (a b c : WbEntry) : wbJoin (wbJoin a b) c = wbJoin a (wbJoin b c) := by
  rcases a with ⟨a1, a2⟩; rcases b with ⟨b1, b2⟩; rcases c with ⟨c1, c2⟩
  simp only [wbJoin, Prod.mk.injEq]; omega

theorem wbJoin_idem (a : WbEntry) : wbJoin a a = a := by
  rcases a with ⟨a1, a2⟩
  simp only [wbJoin, Prod.mk.injEq]; omega

theorem wbJoin_le_iff (a b c : WbEntry) : wbLe (wbJoin a b) c ↔ wbLe a c ∧ wbLe b c := by
  rcases a with ⟨a1, a2⟩; rcases b with ⟨b1, b2⟩; rcases c with ⟨c1, c2⟩
  simp only [wbLe, wbJoin]; omega

/-- Product-Order Compare-And-Clear High-Water Safety Theorem:
    Clearing `q` against `pushed` ONLY when `wbLe q pushed` guarantees `q.2 ≤ pushed.2` —
    it is mathematically IMPOSSIBLE to drop unpushed higher reading progress! -/
theorem casClear_preserves_highwater (q pushed : WbEntry) (hclear : wbLe q pushed) :
    q.2 ≤ pushed.2 :=
  hclear.2

theorem casClear_never_drops_unpushed_highwater (q pushed : WbEntry) (hhi : pushed.2 < q.2) :
    ¬ wbLe q pushed := by
  intro h; have := h.2; omega

/-! =========================================================================
    5. Sticky-RTC Offline Monotonicity Law (`state.py:record_device_progress`)
    ========================================================================= -/

structure ProgState where
  pos : Nat
  rtcTs : Nat
  isRtc : Bool
  deriving DecidableEq, Repr

/-- Old non-sticky transition that overwrote `isRtc := evIsRtc` on offline advance. -/
def applyProgressNonSticky (prev : ProgState) (evPos evTs : Nat) (evIsRtc : Bool) : ProgState :=
  if evIsRtc ∧ prev.isRtc ∧ evTs < prev.rtcTs then prev
  else if !evIsRtc ∧ prev.isRtc ∧ evPos ≤ prev.pos then prev
  else ⟨evPos, if evIsRtc then evTs else prev.rtcTs, evIsRtc⟩

/-- Constructive Counterexample: non-sticky RTC allows `RTC(1000, 20) → Off(25) → Off(2)`
    to regress below verified RTC page 20 (AND allows older delayed `RTC(500, 1)` to regress)! -/
theorem nonStickyRtc_counterexample :
    let s0 : ProgState := ⟨20, 1000, true⟩
    let s1 := applyProgressNonSticky s0 25 0 false
    let s2 := applyProgressNonSticky s1 2 0 false
    let s3 := applyProgressNonSticky s1 1 500 true
    s2.pos < s0.pos ∧ s3.pos < s0.pos := by
  decide

/-- Fixed Sticky-RTC transition (`state.py:610-625`):
    once `isRtc = true`, offline advances preserve `isRtc = true` and `rtcTs` stickily! -/
def applyProgressSticky (prev : ProgState) (evPos evTs : Nat) (evIsRtc : Bool) : ProgState :=
  if evIsRtc ∧ prev.isRtc ∧ evTs < prev.rtcTs then prev
  else if !evIsRtc ∧ prev.isRtc ∧ evPos ≤ prev.pos then prev
  else ⟨evPos, if evIsRtc then evTs else prev.rtcTs, evIsRtc || prev.isRtc⟩

theorem stickyRtc_preserves_flag (prev : ProgState) (evPos evTs : Nat) (evIsRtc : Bool)
    (h : prev.isRtc = true) :
    (applyProgressSticky prev evPos evTs evIsRtc).isRtc = true := by
  unfold applyProgressSticky
  split
  · exact h
  · split
    · exact h
    · simp [h]

theorem stickyRtc_preserves_online_floor (prev : ProgState) (evPos : Nat)
    (h : prev.isRtc = true) :
    prev.pos ≤ (applyProgressSticky prev evPos 0 false).pos := by
  unfold applyProgressSticky
  simp only [Bool.false_eq_true, false_and, ↓reduceIte, Bool.not_false, h, true_and]
  by_cases hle : evPos ≤ prev.pos
  · simp [hle]
  · simp only [hle, ↓reduceIte]; omega

theorem stickyRtc_rejects_stale_rtc (prev : ProgState) (offPos stalePos staleTs : Nat)
    (h : prev.isRtc = true) (hstale : staleTs < prev.rtcTs) :
    let afterOff := applyProgressSticky prev offPos 0 false
    applyProgressSticky afterOff stalePos staleTs true = afterOff := by
  intro afterOff
  have hflag : afterOff.isRtc = true := stickyRtc_preserves_flag prev offPos 0 false h
  have hts : afterOff.rtcTs = prev.rtcTs := by
    dsimp only [afterOff]
    unfold applyProgressSticky
    simp only [Bool.false_eq_true, false_and, ↓reduceIte, Bool.not_false, h, true_and]
    split <;> rfl
  unfold applyProgressSticky
  have hcond : true = true ∧ afterOff.isRtc = true ∧ staleTs < afterOff.rtcTs :=
    ⟨rfl, hflag, by rw [hts]; exact hstale⟩
  simp [hcond]

/-! =========================================================================
    6. Chapter-ID-First Matching Under Duplicate Names & Renames
    ========================================================================= -/

structure NamedChapter where
  suwId : Option Nat
  name : Nat       -- canonical normalized title key
  startPage : Nat
  deriving DecidableEq, Repr

def findChapterByNameOnly (targetName : Nat) : List NamedChapter → Option NamedChapter
  | [] => none
  | c :: cs => if c.name == targetName then some c else findChapterByNameOnly targetName cs

/-- Constructive Counterexample: name-only matching on `[Ch 1 (101), Extra (102), Ch 2 (103), Extra (105)]`
    corrupts progress on the 2nd `"Extra"` (`id=105, start=40`) by returning the 1st (`id=102, start=10`)! -/
theorem nameOnlyMatch_dup_extra_bug :
    let vol : List NamedChapter := [⟨some 101, 1, 0⟩, ⟨some 102, 99, 10⟩, ⟨some 103, 2, 20⟩, ⟨some 105, 99, 40⟩]
    findChapterByNameOnly 99 vol = some ⟨some 102, 99, 10⟩ := by
  decide

def findChapterBySuwId (cid : Nat) : List NamedChapter → Option NamedChapter
  | [] => none
  | c :: cs => if c.suwId == some cid then some c else findChapterBySuwId cid cs

/-- Fixed ID-first lookup (`progress.py:_find_matching_chapter`, `suwayomi_client.py`). -/
def findChapterByIdThenName (cid : Option Nat) (targetName : Nat) (cs : List NamedChapter) : Option NamedChapter :=
  match cid with
  | some id =>
    match findChapterBySuwId id cs with
    | some c => some c
    | none => findChapterByNameOnly targetName cs
  | none => findChapterByNameOnly targetName cs

/-- Unique Chapter-ID Recovery Theorem:
    Whenever `suwayomi_chapter_id` is unique across a volume, ID-first lookup recovers the EXACT
    chapter `ch` regardless of duplicate `"Extra"` names or arbitrary scanlator title renames! -/
theorem findChapterByIdThenName_unique (cid anyName : Nat) (ch : NamedChapter)
    (hch : ch.suwId = some cid) :
    ∀ cs : List NamedChapter,
      ch ∈ cs →
      (∀ c ∈ cs, c.suwId = some cid → c = ch) →
      findChapterByIdThenName (some cid) anyName cs = some ch := by
  intro cs hmem huniq
  unfold findChapterByIdThenName
  suffices h : findChapterBySuwId cid cs = some ch by dsimp only; rw [h]
  induction cs with
  | nil => cases hmem
  | cons hd tl ih =>
    unfold findChapterBySuwId
    by_cases hhd : hd.suwId = some cid
    · have heq : hd = ch := huniq hd (List.Mem.head tl) hhd
      subst heq
      simp [hhd]
    · have hne : (hd.suwId == some cid) = false := beq_false_of_ne hhd
      simp only [hne, Bool.false_eq_true, ↓reduceIte]
      cases hmem with
      | head => exact False.elim (hhd hch)
      | tail _ htl =>
        exact ih htl (fun c hc => huniq c (List.Mem.tail hd hc))

end ProgressModel
