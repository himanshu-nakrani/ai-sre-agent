| Arm | Top-1 | 95% CI (Wilson) | Top-3 | Abstained | Failed | Invalid references | Trajectory errors | Replay concurrency | p95 replay/arm wall time | Total model cost | Cost per correct |
|---|---|---|---|---|---|---|---|---|---|---|---|
| deviation | 30/30 (100%) | 89% to 100% | 30/30 | 0/30 | 0/30 | 0 | 0 | 1 | 12.0 s | $0.0000 | $0.0000 |

p95 is replay/arm wall time at the recorded concurrency shown above, not the real API alert-to-report gate.
Trajectory errors must be zero for gate evidence; zero alone does not establish a gate pass.

Top-1 by fault class. These groups are small: read them as anecdotes, not a ranking.

| Arm | cpu | delay | disk | loss | mem | socket |
|---|---|---|---|---|---|---|
| deviation | 3/3 | 6/6 | 6/6 | 3/3 | 6/6 | 6/6 |

