import Model.RepairBudget

namespace Review

theorem budget_nonincreasing (b : Budget) (e : Event) :
    (step b e).remaining ≤ b.remaining := by
  rcases b with ⟨n, u, p⟩
  cases p <;> cases e <;> cases n <;> simp [step]

theorem exhausted_never_repairs (b : Budget) (e : Event) (h : b.remaining = 0) :
    (step b e).used = b.used := by
  rcases b with ⟨n, u, p⟩
  change n = 0 at h
  subst n
  cases p <;> cases e <;> rfl

theorem step_conserves (b : Budget) (e : Event) : Conserves b (step b e) := by
  rcases b with ⟨n, u, p⟩
  cases p <;> cases e <;> cases n <;> simp [Conserves, step, Nat.succ_add, Nat.add_assoc]

theorem replay_conserves (b : Budget) (events : List Event) :
    Conserves b (replay b events) := by
  induction events generalizing b with
  | nil => rfl
  | cons e es ih =>
    exact Eq.trans (step_conserves b e) (ih (step b e))

theorem repairs_bounded (runRemaining prRemaining : Nat) (events : List Event) :
    (replay (initialBudget runRemaining prRemaining) events).used ≤ min runRemaining prRemaining := by
  have h := replay_conserves (initialBudget runRemaining prRemaining) events
  change min runRemaining prRemaining =
    (replay (initialBudget runRemaining prRemaining) events).remaining +
    (replay (initialBudget runRemaining prRemaining) events).used at h
  omega

theorem non_repair_preserves (b : Budget) (e : Event)
    (h : ¬ (b.phase = .reviewing ∧ e = .repair ∧ b.remaining > 0)) :
    (step b e).remaining = b.remaining ∧ (step b e).used = b.used := by
  rcases b with ⟨n, u, p⟩
  cases p <;> cases e <;> cases n <;> simp [step] at h ⊢

theorem last_check (used : Nat) :
    (step ⟨0, used, .reviewing⟩ .clean).phase = .ready := by rfl

theorem spends_iff (b : Budget) (e : Event) :
    (step b e).used = b.used + 1 ↔
      b.phase = .reviewing ∧ e = .repair ∧ b.remaining > 0 := by
  rcases b with ⟨n, u, p⟩
  cases p <;> cases e <;> cases n <;> simp [step]

theorem last_failure (used : Nat) :
    (step ⟨0, used, .reviewing⟩ .repair).phase = .blocked := by rfl

theorem ready_drift_reviews (b : Budget) (h : b.phase = .ready) :
    (step b .drift).phase = .reviewing ∧
      (step b .drift).remaining = b.remaining ∧ (step b .drift).used = b.used := by
  rcases b with ⟨n, u, p⟩
  cases p <;> simp [step] at h ⊢

theorem clean_drift_repair_spends :
    replay (initialBudget 1 1) [.clean, .drift, .repair] = ⟨0, 1, .reviewing⟩ := by
  rfl

end Review
