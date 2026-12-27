import unittest

from Agent.Model.features import POLICIES
from Agent.Model.pairwise.rules import D, candidate_vector, label, recommendation, vote


def sample(policy, rps, latency, throughput, *, technical=True):
    return {"case": "mixed", "scheduler": policy, "target_rps": D(1000), "actual_rps": D(rps),
            "request_p99_us": D(latency), "back_events_s": D(throughput),
            "rps_tolerance": D("0.02"), "latency_limit_us": D(30000), "technical_valid": technical}


class PairwiseTest(unittest.TestCase):
    def test_strict_decimal_boundaries_and_throughput_margin(self):
        a = sample("default", "980", "30000", "100")
        b = sample("scx_lavd", "1020", "30000", "105")
        self.assertEqual(vote(a, b), (None, None, "score_gap_small"))
        b["back_events_s"] = D("105.01")
        self.assertEqual(vote(a, b)[0], "scx_lavd")
        b["actual_rps"] = D("1020.01")
        self.assertEqual(vote(a, b)[0], "default")
        b["technical_valid"] = False
        self.assertEqual(vote(a, b), (None, None, "technical_failure"))

    def test_r_does_not_mix_votes_or_accept_tradeoffs(self):
        a = sample("default", "1000", "30500", "100")
        b = sample("scx_lavd", "1000", "32000", "1000")
        auxiliary = vote(a, b)
        self.assertEqual(auxiliary, (None, "default", "auxiliary_excess"))
        self.assertEqual(label([auxiliary] * 2, ("default", "scx_lavd"), "mixed")[:2], ("R", "default"))
        self.assertEqual(label([auxiliary, ("default", None, "one_front_pass")],
                               ("default", "scx_lavd"), "mixed")[0], "abstain")
        self.assertEqual(label([auxiliary] * 2 + [("scx_lavd", None, "one_front_pass")],
                               ("default", "scx_lavd"), "mixed")[0], "abstain")
        a["actual_rps"] = D("950")
        self.assertEqual(vote(a, b)[2], "excess_tradeoff")

    def test_candidate_encoding_and_conservative_switches(self):
        for i, policy in enumerate(POLICIES):
            self.assertEqual(candidate_vector([3], policy), [3, *(int(j == i) for j in range(4))])
        for scores, expected in (({"scx_lavd": 0.65}, "default"), ({"scx_lavd": None}, "default"),
                                 ({"scx_lavd": 0.66}, "scx_lavd"),
                                 ({"scx_lavd": 0.9, "scx_rusty": 0.9}, "default")):
            self.assertEqual(recommendation("default", scores)[0], expected)
