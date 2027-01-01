import Specs.RequiredLog

namespace RequiredLog

def accepts (cmdOK timedOut toolOK : Bool) (report : Report) : Bool :=
  if timedOut || !cmdOK then false
  else match report with
    | .passed => toolOK
    | _ => false

end RequiredLog
