"""Print repeatable, synthetic timings without connecting to any network."""
import json
from itertools import product
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
from test_fast_recovery import simulate


def timing(mode, **options):
    case = unittest.TestCase()
    try:
        lab, record = simulate(case, mode, **options)
        record["actions"] = lab.actions
        record["fresh_app_connections"] = len(lab.probe_sessions)
        record["device_status_calls"] = lab.called_cli
        record["portal_seconds"] = lab.portal_delay
        if record["risk"] == "continuous":
            case.assertEqual(lab.actions, ["refresh"])
        else:
            case.assertEqual(lab.actions, ["refresh", "logout", "login"])
            case.assertLess(record["steps"]["login"], 300)
        return record
    finally:
        case.doCleanups()


if __name__ == "__main__":
    if "--matrix" in sys.argv:
        cases = []
        for mode, setup, portal in (("steady", 1, 1.01), ("split", 1, 0.1), ("split", 2.4, 0.95)):
            for early in (0, 1, 2):
                for flags in product((False, True), repeat=4):
                    fast = tuple(i for i, flag in enumerate(flags, 2) if flag)
                    cases.append(timing(mode, split_setup=setup, portal_delay=portal, offline_delay=1.2,
                                        at_probe=early, fast_rounds=fast))
        print(json.dumps({"clock": "synthetic seconds from outage", "cases": cases}, indent=2))
        raise SystemExit
    cases = [
        timing("response"),
        timing("connect", interval=3, upgrade=True),
        timing("read", upgrade=True),
        timing("two"),
        timing("two-proxy", interval=1440, upgrade=True),
        timing("connect", phase=22.5),
        timing("connect", phase=44.99),
        timing("read", risk="previous"),
        timing("connect", risk="late"),
        timing("read", risk="continuous"),
        timing("mixed", interval=3, upgrade=True),
        timing("limits", risk="previous"),
        timing("queued"),
        timing("split", portal_delay=0.1),
        timing("split", phase=22.5, portal_delay=0.1),
        timing("split", phase=44, portal_delay=0.1),
        timing("split", at_probe=1, portal_delay=0.1),
        timing("mixed", at_probe=2, portal_delay=0.1),
        timing("limits", at_probe=2, portal_delay=0.1),
        timing("steady", interval=3, upgrade=True, portal_delay=1.01),
        timing("steady", interval=3, upgrade=True, portal_delay=1.01, at_probe=2),
        timing("steady", interval=3, upgrade=True, portal_delay=1.01, fast_rounds=(3, 5)),
        timing("steady", portal_delay=1.01, fast_rounds=(3, 5), offline_delay=1.2),
        timing("split", portal_delay=0.1, offline_delay=1.2),
        timing("split", portal_delay=0.1, split_setup=1.5, offline_delay=1.2),
        timing("split", portal_delay=0.95, split_setup=2.4, offline_delay=0.95),
        timing("split", native=True, portal_delay=0.1, split_setup=1.5, slow_votes=1),
        timing("split", native=True, portal_delay=0.1, split_setup=1.5, slow_votes=2),
        timing("split", native=True, portal_delay=0.1, split_setup=1, offline_delay=1.2),
        timing("split", native=True, portal_delay=0.1, split_setup=1.5, slow_pre=1),
        timing("split", native=True, portal_delay=0.1, split_setup=1.5, slow_pre=2),
        timing("split", native=True, portal_delay=0.1, split_setup=1, status_delay=1.2),
        timing("split", native=True, portal_delay=0.1, split_setup=0.6, status_delay=1.2),
        timing("split", native=True, portal_delay=1.2, split_setup=1, status_delay=1.2),
        timing("split", native=True, portal_delay=1.2, split_setup=2.4, status_delay=1.2, at_probe=1),
    ]
    print(json.dumps({"clock": "synthetic seconds from outage", "cases": cases}, indent=2))
