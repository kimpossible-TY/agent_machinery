import Std

namespace Stream

-- Zero denotes the absence of a session. Message keys in traces are positive.
structure Owner where
  parent : Nat := 0
  closed : Bool := false
  deriving BEq, Repr

def Owner.discover (o : Owner) (sid : Nat) : Owner :=
  if o.parent == 0 && !o.closed then { o with parent := sid } else o

def Owner.accepts (o : Owner) (sid : Nat) : Bool :=
  sid == o.parent && (sid != 0 || !o.closed)

structure State where
  owner : Owner := {}
  blocked : Bool := false
  active : Option Nat := none
  seen : List Nat := []
  sealed : Option Nat := none
  diagnostic : Nat := 0 -- 0 absent, 1 retry, 2 permanent error
  deriving BEq, Repr

inductive Input where
  | start (sid : Nat)
  | fragment (sid key : Nat)
  | stop (sid key : Nat) (clean : Bool)
  | retry (sid : Nat)
  | invalidate (sid : Nat)
  | gap
  deriving Repr

def State.reset (s : State) : State :=
  { s with active := none, sealed := none }

def State.fragment (s : State) (key : Nat) : State :=
  if s.blocked then s.reset
  else if s.active == some key then s
  else if s.seen.contains key then { s with sealed := none }
  else { s with active := some key, seen := key :: s.seen, sealed := none }

def State.stop (s : State) (key : Nat) (clean : Bool) : State :=
  if !clean then
    { s.reset with
      diagnostic := 2
      seen := if s.seen.contains key then s.seen else key :: s.seen }
  else if !s.blocked && s.active == some key then
    { s.reset with
      sealed := some key
      seen := s.seen.filter (· != key)
      diagnostic := if s.diagnostic == 1 then 0 else s.diagnostic }
  else s.reset

def step (s : State) : Input → State
  | .gap => { s with owner := { s.owner with closed := true }, active := none, blocked := true }
  | .start sid =>
    if sid == 0 then
      if s.owner.parent == 0 then { s.reset with blocked := true } else s.reset
    else
      let owner := s.owner.discover sid
      if owner.accepts sid then { owner, diagnostic := s.diagnostic }
      else s
  | .fragment sid key => if s.owner.accepts sid then s.fragment key else s
  | .stop sid key clean => if s.owner.accepts sid then s.stop key clean else s
  | .retry sid =>
    if s.owner.accepts sid then { s.reset with diagnostic := max 1 s.diagnostic } else s
  | .invalidate sid => if s.owner.accepts sid then s.reset else s

def run (s : State) (trace : List Input) : State :=
  trace.foldl step s

theorem discover_keeps_parent (o : Owner) (sid : Nat) (h : o.parent ≠ 0) :
    o.discover sid = o := by
  simp [Owner.discover, h]

theorem closed_discovery (o : Owner) (sid : Nat) (h : o.closed = true) :
    o.discover sid = o := by
  simp [Owner.discover, h]

theorem known_parent_stable (s : State) (i : Input) (h : s.owner.parent ≠ 0) :
    (step s i).owner.parent = s.owner.parent := by
  cases i <;> simp [step, discover_keeps_parent _ _ h, State.fragment, State.stop, State.reset]
  all_goals repeat' first | split | rfl

theorem gap_closure_monotone (s : State) (i : Input) (h : s.owner.closed = true) :
    (step s i).owner.closed = true := by
  cases i <;> simp [step, closed_discovery _ _ h, State.fragment, State.stop, State.reset]
  all_goals repeat' first | split | exact h

theorem unknown_after_gap (s : State) (trace : List Input) (h : s.owner.parent = 0) :
    (run (step s .gap) trace).owner.parent = 0 := by
  have invariant (t : State) (inputs : List Input)
      (parent : t.owner.parent = 0) (closed : t.owner.closed = true) :
      (run t inputs).owner.parent = 0 := by
    induction inputs generalizing t with
    | nil => exact parent
    | cons i rest ih =>
      apply ih _ _ (gap_closure_monotone t i closed)
      cases i <;>
        simp [step, closed_discovery _ _ closed, State.fragment, State.stop, State.reset, parent]
      all_goals repeat' first | split | exact parent
  exact invariant _ trace h rfl

theorem foreign_input_inert (s : State) (sid key : Nat) (clean : Bool)
    (h : s.owner.accepts sid = false) :
    step s (.fragment sid key) = s ∧
    step s (.stop sid key clean) = s ∧ step s (.retry sid) = s := by
  simp [step, h]

theorem sealed_survives_gap (s : State) : (step s .gap).sealed = s.sealed := rfl

theorem gap_preserves_diagnostic (s : State) :
    (step s .gap).diagnostic = s.diagnostic := rfl

theorem gap_discards_partial (s : State) : (step s .gap).active = none := rfl

theorem stop_needs_matching_active (s : State) (key : Nat) (clean : Bool)
    (h : s.active ≠ some key) : (s.stop key clean).sealed = none := by
  cases clean <;> simp [State.stop, State.reset, h]

theorem bad_stop_never_seals (s : State) (key : Nat) :
    (s.stop key false).sealed = none := rfl

theorem superseded_key_cannot_reopen (s : State) (key : Nat)
    (active : s.active ≠ some key) (seen : key ∈ s.seen) :
    (s.fragment key).active ≠ some key := by
  simp [State.fragment, State.reset, active, seen]
  split <;> simp [*]

def parseInput (text : String) : Option Input := do
  match text.splitOn " " with
  | ["g"] => pure .gap
  | ["s", sid] => pure (.start (← sid.toNat?))
  | ["f", sid, key] => pure (.fragment (← sid.toNat?) (← key.toNat?))
  | ["t", sid, key] => pure (.stop (← sid.toNat?) (← key.toNat?) true)
  | ["e", sid, key] => pure (.stop (← sid.toNat?) (← key.toNat?) false)
  | ["r", sid] => pure (.retry (← sid.toNat?))
  | ["i", sid] => pure (.invalidate (← sid.toNat?))
  | _ => none

def render (s : State) : String :=
  s!"{s.owner.parent},{s.active.getD 0},{s.sealed.getD 0},{s.diagnostic},{s.owner.closed},{s.blocked}"

end Stream

def main (args : List String) : IO Unit := do
  for trace in args do
    let some inputs := (trace.splitOn ";").mapM Stream.parseInput
      | throw (IO.userError s!"Invalid trace: {trace}")
    IO.println (Stream.render (Stream.run {} inputs))
