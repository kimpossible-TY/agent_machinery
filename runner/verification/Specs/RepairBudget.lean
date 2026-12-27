import Std

namespace Review

inductive Event where
  | clean | repair | unverified | resume | drift
  deriving DecidableEq, Repr

inductive Phase where
  | reviewing | awaitingVerification | ready | blocked
  deriving DecidableEq, Repr

structure Budget where
  /-- The minimum of the remaining run and PR quotas within this budget epoch. -/
  remaining : Nat
  used : Nat
  phase : Phase

def initialBudget (runRemaining prRemaining : Nat) : Budget :=
  ⟨min runRemaining prRemaining, 0, .reviewing⟩

def Conserves (before after : Budget) : Prop :=
  before.remaining + before.used = after.remaining + after.used

end Review
