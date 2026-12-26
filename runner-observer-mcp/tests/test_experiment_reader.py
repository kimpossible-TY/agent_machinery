import json

from experiment_fixture import Rehearsal
from experiment_reader import get_experiment


class Refetch(Rehearsal):
    def test_access_is_independent_and_read_only(self):
        state = self.update()
        args = {
            "project": "agent_machinery",
            "experiment_id": "finder-ranking",
            "revision": 1,
            "occurrence": state["occurrence"],
        }
        denied = {"status": "recheck_unavailable"}
        self.assertEqual(get_experiment(self.log, self.entry, self.app.allowed, self.subject, **args), denied)

        def allow(actor, action, project):
            return (actor, action, project) == ("reader", "get_experiment", "agent_machinery")

        for change in (
            {"revision": True},
            {"experiment_id": "observer-shadow"},
            {"project": "lagrangian"},
            {"occurrence": "exp_" + "0" * 32},
        ):
            self.assertEqual(
                get_experiment(self.log, self.entry, allow, "reader", **{**args, **change}), denied
            )
        result = get_experiment(self.log, self.entry, allow, "reader", **args)
        self.assertEqual(result["status"], "current")
        self.assertEqual(result["reasons"], ["measurement_blocked"])
        self.assertEqual(
            set(result),
            {"status", "sequence", "reasons", "decision_due_at", "counts", "role_proposed", "next_action"},
        )
        for text in ("fingerprint", "whsec_", "operator_uid", str(self.log.directory)):
            self.assertNotIn(text, json.dumps(result))
        self.assertEqual(self.log.inspect(self.entry)["local"], state)
        self.update(False)
        self.assertEqual(get_experiment(self.log, self.entry, allow, "reader", **args), denied)
