import Model.RequiredLog

open RequiredLog

def casesToPrint : List (String × Report) := [
  ("passed", .passed), ("failed", .failed), ("unverified", .unverified),
  ("rejected", .rejected), ("absent", .absent), ("invalidJson", .invalidJson),
  ("noResult", .noResult), ("badResult", .badResult)]

def main : IO Unit := do
  IO.println "cmd_ok,timed_out,tool_ok,report,accept"
  for c in [false, true] do
    for t in [false, true] do
      for l in [false, true] do
        for (label, report) in casesToPrint do
          IO.println s!"{c},{t},{l},{label},{accepts c t l report}"
