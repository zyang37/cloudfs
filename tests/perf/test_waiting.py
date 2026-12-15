"""How long a command waits on AWS when every request takes the same time.

Measured in request times: 41 requests that took as long as 5 is a wait of 5. It goes up when requests
that ran side by side start to wait for each other, which the number of requests does not show.
"""

from __future__ import annotations

from fake_account import Account
from simulation import run, session

REQUEST = 0.05  # seconds
COMMANDS = ["ls", "ls -l '/*/sqs'", "tree sqs", "grep -r Timeout sqs", "grep -r Timeout lambda/functions",
            "find . -name 'queue-00003'"]


def waited(spans: list[tuple[float, float]]) -> float:
    """Seconds during which at least one request was in flight."""
    total = until = 0.0
    for start, end in sorted(spans):
        total += max(0.0, end - max(start, until))
        until = max(until, end)
    return total


def test_waiting_on_aws(measurements):
    account, found = Account(20), {}
    for command in COMMANDS:
        times = []
        for _ in range(3):  # the best of three: what else the machine does only adds
            with session(account) as (sh, factory):
                factory.delay = REQUEST
                factory.spans.clear()
                run(sh, command)
                times.append(waited(factory.spans) / REQUEST)
        found[command] = min(times)
    measurements.check("time waiting on AWS, in requests one after another", found)
