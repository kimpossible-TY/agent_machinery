import Model.RequiredLog

namespace RequiredLog

theorem accepts_iff (c t l : Bool) (r : Report) :
    accepts c t l r = true ↔ Valid c t l r := by
  unfold Valid
  cases c <;> cases t <;> cases l <;> cases r <;> decide

theorem normal : accepts true false true .passed = true := by decide

theorem missing : accepts true false true .absent = false := by decide

end RequiredLog
