import Proofs.Eligibility
import Proofs.RepairBudget

open Review

private def bits := [false, true]
private def shortName [Repr α] (v : α) : String :=
  ((reprStr v).splitOn ".").getLast!

private def csv (xs : List String) := IO.println (String.intercalate "," xs)

private def wordsOf (xs : List α) : Nat → List (List α)
  | 0 => [[]]
  | n + 1 =>
    let tails := wordsOf xs n
    xs.flatMap fun a => tails.map (a :: ·)

private def gateTable : IO Unit := do
  csv ["legacy_allows", "bound", "coverage_complete", "tests_passed", "no_blockers",
    "no_should_fix", "no_required_unverified", "prior_resolved", "eligible"]
  for row in wordsOf bits 8 do
    let [a,b,c,d,e,f,g,h] := row | throw (IO.userError "bad row")
    csv ((row ++ [eligible ⟨a,b,c,d,e,f,g,h⟩]).map toString)

private def budgetTable : IO Unit := do
  let alphabet : List Event := [.clean, .repair, .unverified, .resume, .drift]
  for n in List.range 4 do
    for length in List.range 5 do
      for events in wordsOf alphabet length do
        let b := replay ⟨n,0,.reviewing⟩ events
        let names := String.intercalate "," (events.map fun e => "\"" ++ shortName e ++ "\"")
        IO.println ("{\"initial\":" ++ toString n ++ ",\"events\":[" ++ names
          ++ "],\"remaining\":" ++ toString b.remaining ++ ",\"used\":" ++ toString b.used
          ++ ",\"phase\":\"" ++ shortName b.phase ++ "\"}")

def main (args : List String) : IO Unit := do
  match args with
  | ["eligibility"] => gateTable
  | ["repair_traces"] => budgetTable
  | _ => throw (IO.userError "expected eligibility or repair_traces")
