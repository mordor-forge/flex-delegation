import Mathlib

/-!
# Formal Invariants for `flex-delegation/decision_client.py`

Machine-checked in Lean 4 + Mathlib (zero `sorry`s, verified via `proof-finder` `lean_check`).

1. `unique_confident_choice`: On any finite probability simplex with routing threshold `τ > 1/2`
   (such as `DEFAULT_MIN_CONFIDENCE = 0.75`), at most one choice can pass the auto-routing gate —
   eliminating tie-break ambiguity.
2. `normalized_choice_simplex`: Any non-negative fallback weights with strictly positive sum
   normalize into a valid probability simplex (`0 ≤ p_i ≤ 1`, `∑ p_i = 1`).
3. `cooldown_spacing_lower_bound`: Under a 429 cooldown `C > 0` (`DEFAULT_COOLDOWN_SECONDS = 30.0`),
   successive primary attempts satisfy `t k ≥ t 0 + k * C`, strictly bounding primary retries in
   any window `[t 0, t 0 + T]` to at most `⌊T / C⌋ + 1`.
-/

namespace FlexDecisionInvariants

theorem unique_confident_choice {n : ℕ} (p : Fin n → ℝ) (τ : ℝ)
    (h_nonneg : ∀ i, 0 ≤ p i)
    (h_sum : (∑ i : Fin n, p i) = 1)
    (h_tau : (1 : ℝ) / 2 < τ)
    {i j : Fin n} (hi : τ ≤ p i) (hj : τ ≤ p j) : i = j := by
  by_contra hne
  have hpair : p i + p j ≤ ∑ k : Fin n, p k := by
    have hsub : ({i, j} : Finset (Fin n)) ⊆ Finset.univ := Finset.subset_univ _
    have hle := Finset.sum_le_sum_of_subset_of_nonneg hsub (fun k _ _ => h_nonneg k)
    simpa [Finset.sum_pair hne] using hle
  linarith

theorem normalized_choice_simplex {n : ℕ} (w : Fin n → ℝ)
    (h_nonneg : ∀ i, 0 ≤ w i)
    (h_pos : 0 < ∑ i : Fin n, w i) :
    (∀ i, 0 ≤ w i / (∑ k : Fin n, w k)) ∧
    (∀ i, w i / (∑ k : Fin n, w k) ≤ 1) ∧
    (∑ i : Fin n, w i / (∑ k : Fin n, w k)) = 1 := by
  set S : ℝ := ∑ k : Fin n, w k
  have hS_ne : S ≠ 0 := ne_of_gt h_pos
  refine ⟨?_, ?_, ?_⟩
  · intro i
    exact div_nonneg (h_nonneg i) (le_of_lt h_pos)
  · intro i
    have hle : w i ≤ S :=
      Finset.single_le_sum (fun k _ => h_nonneg k) (Finset.mem_univ i)
    exact (div_le_one h_pos).2 hle
  · rw [← Finset.sum_div, div_self hS_ne]

theorem cooldown_spacing_lower_bound (t : ℕ → ℝ) (C : ℝ)
    (h_step : ∀ k, t k + C ≤ t (k + 1)) :
    ∀ k : ℕ, t 0 + (k : ℝ) * C ≤ t k := by
  intro k
  induction k with
  | zero => simp
  | succ m ih =>
    have h1 := h_step m
    push_cast
    linarith

end FlexDecisionInvariants
