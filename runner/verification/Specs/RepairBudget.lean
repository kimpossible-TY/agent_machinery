import Std

namespace Review

inductive Event where
  | clean | repair | unverified | resume | drift
  deriving DecidableEq, Repr

inductive Phase where
  | reviewing | awaitingVerification | ready | blocked
  deriving DecidableEq, Repr

structure Budget where
  remaining : Nat
  used : Nat
  phase : Phase

def Conserves (before after : Budget) : Prop :=
  before.remaining + before.used = after.remaining + after.used

end Review
