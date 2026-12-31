import Std

namespace RequiredLog

/-- The transport and Python classifier supply this value. -/
inductive Report where
  | passed | failed | unverified | rejected | absent | invalidJson | noResult | badResult
  deriving DecidableEq

/-- LOG-01 applies only when structured test evidence is required. -/
def Valid (cmdOK timedOut toolOK : Bool) (report : Report) : Prop :=
  cmdOK = true ∧ timedOut = false ∧ toolOK = true ∧ report = .passed

end RequiredLog
