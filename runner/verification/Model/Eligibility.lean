import Specs.Eligibility

namespace Review

def eligible (e : Evidence) : Bool :=
  e.legacyAllows && e.bound && e.coverageComplete && e.testsPassed &&
  e.noBlockers && e.noShouldFix && e.noRequiredUnverified && e.priorResolved

end Review
