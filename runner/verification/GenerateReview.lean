import Lean
import Lean.Replay

open Lean Meta

/-! The checker reads the compiler outputs named by its own ordered module
inventory as declaration data. In particular, it does not import their
environment extensions or generated code. Replay checks the declarations in
the kernel against the trusted Lean library. -/
private def replayReview (build : System.FilePath) (env : Environment) (modules : List String) : IO Environment := do
  let mut constants : Std.HashMap Name ConstantInfo := {}
  for moduleName in modules do
    let (data, _) ← readModuleData (build / (moduleName ++ ".olean"))
    for constant in data.constants do
      if constants.contains constant.name || env.contains constant.name then
        throw <| IO.userError s!"duplicate declaration {constant.name}"
      constants := constants.insert constant.name constant
  return (← env.replay constants).registerNamespace `Review

private def audit (source : String) : MetaM Unit := do
  let (_, messages) ← Elab.process source (← getEnv) (← getOptions) (fileName := "Audit.lean")
  for msg in messages.toList do
    if msg.severity == .information then
      IO.println (← msg.data.toString)
    else
      throwError (← msg.data.toString)

/-! The reference tables are computed by kernel-style definitional reduction
(`whnf` with all definitions transparent and smart unfolding disabled), never by
executing the compiled implementation of candidate definitions. Attributes such
as `@[implemented_by]` or `@[extern]` can change compiled execution without
changing the kernel definition used by the proofs; reduction doesn't consult
them. -/

private def kernelWhnf (e : Expr) : MetaM Expr :=
  withOptions (fun o => o.setBool `smartUnfolding false) do
    withTransparency .all do
      whnf e

private def evalBool (e : Expr) : MetaM Bool := do
  let e ← kernelWhnf e
  if e.isConstOf ``Bool.true then return true
  if e.isConstOf ``Bool.false then return false
  throwError "expected kernel Bool, got {e}"

private partial def evalNatKernel (e : Expr) : MetaM Nat := do
  let e ← kernelWhnf e
  match e with
  | .lit (.natVal n) => return n
  | _ =>
    if e.isConstOf ``Nat.zero then return 0
    if e.getAppFn.isConstOf ``Nat.succ then
      return (← evalNatKernel e.appArg!) + 1
    throwError "expected kernel Nat, got {e}"

private def evalPhase (e : Expr) : MetaM String := do
  let e ← kernelWhnf e
  let fn := e.getAppFn
  if fn.isConstOf `Review.Phase.reviewing then return "reviewing"
  if fn.isConstOf `Review.Phase.awaitingVerification then return "awaitingVerification"
  if fn.isConstOf `Review.Phase.ready then return "ready"
  if fn.isConstOf `Review.Phase.blocked then return "blocked"
  throwError "expected kernel Phase, got {e}"

private def evalBudget (e : Expr) : MetaM (Nat × Nat × String) := do
  let e ← kernelWhnf e
  unless e.getAppFn.isConstOf `Review.Budget.mk do
    throwError "expected kernel Budget, got {e}"
  let args := e.getAppArgs
  unless args.size == 3 do
    throwError "expected three Budget fields, got {args.size}"
  let remaining ← evalNatKernel args[0]!
  let used ← evalNatKernel args[1]!
  let phase ← evalPhase args[2]!
  return (remaining, used, phase)

private def boolStr (b : Bool) : String :=
  if b then "true" else "false"

private def mkEvidence (bits : List Bool) : Expr :=
  mkAppN (mkConst `Review.Evidence.mk)
    (bits.map (fun b => mkConst (if b then ``Bool.true else ``Bool.false))).toArray

private partial def wordsOf {α : Type} (xs : List α) : Nat → List (List α)
  | 0 => [[]]
  | n + 1 =>
    let tails := wordsOf xs n
    xs.flatMap fun a => tails.map (a :: ·)

private def gateTable : MetaM (List String) := do
  let mut rows := ["legacy_allows,bound,coverage_complete,tests_passed,no_blockers,no_should_fix,no_required_unverified,prior_resolved,eligible"]
  for row in wordsOf [false, true] 8 do
    let eligible ← evalBool (mkApp (mkConst `Review.eligible) (mkEvidence row))
    let fields := (row.map boolStr) ++ [boolStr eligible]
    rows := rows ++ [String.intercalate "," fields]
  return rows

private def eventTable : List (String × Name) :=
  [("clean", `Review.Event.clean),
   ("repair", `Review.Event.repair),
   ("unverified", `Review.Event.unverified),
   ("resume", `Review.Event.resume),
   ("drift", `Review.Event.drift)]

private def mkStart (n : Nat) : Expr :=
  -- Equal limits give a representative for each projected initial budget.
  mkApp2 (mkConst `Review.initialBudget) (mkRawNatLit n) (mkRawNatLit n)

private def budgetTable : MetaM (List String) := do
  let mut rows : Array String := #[]
  for n in List.range 4 do
    for length in List.range 5 do
      for events in wordsOf eventTable length do
        let eventExprs := events.map (fun (_, name) => mkConst name)
        let eventsExpr ← mkListLit (mkConst `Review.Event) eventExprs
        let replayExpr := mkApp2 (mkConst `Review.replay) (mkStart n) eventsExpr
        let (remaining, used, phase) ← evalBudget replayExpr
        let names := String.intercalate "," (events.map fun (name, _) => "\"" ++ name ++ "\"")
        rows := rows.push ("{\"initial\":" ++ toString n ++ ",\"events\":[" ++ names
          ++ "],\"remaining\":" ++ toString remaining ++ ",\"used\":" ++ toString used
          ++ ",\"phase\":\"" ++ phase ++ "\"}")
  return rows.toList

private def emitLines (lines : List String) : MetaM Unit := do
  for line in lines do
    IO.println line

run_meta do
  let some build ← IO.getEnv "REVIEW_BUILD"
    | throwError "REVIEW_BUILD is not set"
  let some source ← IO.getEnv "REVIEW_AUDIT"
    | throwError "REVIEW_AUDIT is not set"
  let some moduleSpec ← IO.getEnv "REVIEW_MODULES"
    | throwError "REVIEW_MODULES is not set"
  let modules := (moduleSpec.splitOn ",").filter (fun name => name != "")
  if modules.isEmpty then
    throwError "REVIEW_MODULES is empty"
  let env ← replayReview build (← getEnv) modules
  withEnv env do
    audit source
    gateTable >>= emitLines
    budgetTable >>= emitLines
