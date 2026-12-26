import Model.Eligibility

namespace Review

theorem eligible_iff (e : Evidence) : eligible e = true ↔ Ready e := by
  simp [eligible, Ready, and_assoc]

theorem eligible_implies_legacy (e : Evidence) (h : eligible e = true) :
    e.legacyAllows = true := ((eligible_iff e).mp h).1

theorem all_clear : eligible ⟨true, true, true, true, true, true, true, true⟩ = true := by
  decide

end Review
