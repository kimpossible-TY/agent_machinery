import unittest


class PilotPolicyCanary(unittest.TestCase):
    def test_merge_gate_intentional_failure(self):
        self.fail("Intentional pilot failure before the model verifier")
