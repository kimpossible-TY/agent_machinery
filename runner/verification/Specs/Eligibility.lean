import Std

namespace Review

structure Evidence where
  legacyAllows : Bool
  bound : Bool
  coverageComplete : Bool
  testsPassed : Bool
  noBlockers : Bool
  noShouldFix : Bool
  noRequiredUnverified : Bool
  priorResolved : Bool

def Ready (e : Evidence) : Prop :=
  e.legacyAllows = true ∧ e.bound = true ∧ e.coverageComplete = true ∧
  e.testsPassed = true ∧ e.noBlockers = true ∧ e.noShouldFix = true ∧
  e.noRequiredUnverified = true ∧ e.priorResolved = true

end Review
