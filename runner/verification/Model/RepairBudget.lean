import Specs.RepairBudget

namespace Review

/-- A repair event represents a fresh authorized request in one budget epoch.
    A resume event allows a review awaiting evidence to be evaluated again.
    A drift event from the ready phase returns to reviewing without changing
    either budget figure, because the spent budget is not refunded. -/
def step (b : Budget) (e : Event) : Budget :=
  match b.phase, e with
  | .reviewing, .clean => { b with phase := .ready }
  | .ready, .drift => { b with phase := .reviewing }
  | .reviewing, .unverified => { b with phase := .awaitingVerification }
  | .awaitingVerification, .resume => { b with phase := .reviewing }
  | .reviewing, .repair =>
    match b.remaining with
    | 0 => { b with phase := .blocked }
    | n + 1 => ⟨n, b.used + 1, .reviewing⟩
  | _, _ => b

def replay (b : Budget) (events : List Event) : Budget :=
  events.foldl step b

end Review
