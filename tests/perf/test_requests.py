"""How many AWS requests a command sends: the first time, when repeated, and as the account grows."""

from __future__ import annotations

from collections import Counter

import pytest
from fake_account import Account
from simulation import run, session

SMALL, LARGE = 20, 200  # resources of each type
COMMANDS = [
    "ls /",
    "ls",              # a region: 134 requests before Resource Explorer answered for it (3a031e5)
    "ls /us-west-2",
    "ls -l sqs",
    "ls -l lambda/functions",
    "ls -l logs/log-groups",
    "ls -l ec2/volumes",
    "ls -l dynamodb/tables",
    "ls -l /global/iam/roles",
    "ls -l '/*/sqs'",
    "ls -R sqs",
    "cat sqs/queue-00003",
    "cat lambda/functions/function-00003",
    "cat logs/log-groups/group-00003",
    "cat dynamodb/tables/table-00003",
    "cat /global/iam/roles/role-00003",
    "rel sqs/queue-00003",
    "tree sqs",
    "find sqs -name 'queue-0000*'",
    "find . -name 'queue-00003'",
    "grep -r Timeout sqs",
    "grep -r Timeout lambda/functions",
]


def sent(factory, since: int = 0) -> Counter[str]:
    """The AWS calls made, and how often each."""
    return Counter(f"{request.service}:{request.operation}" for request in factory.requests[since:] if request.sent)


def calls_of(sh, factory, command: str) -> Counter[str]:
    before = len(factory.requests)
    run(sh, command)
    return sent(factory, before)


@pytest.mark.parametrize("size", [SMALL, LARGE])
def test_requests_per_command(size, measurements):
    account, calls = Account(size), {}
    with session(account) as (_, factory):
        calls["opening a session"] = sent(factory)
    for command in COMMANDS:
        with session(account) as (sh, factory):
            calls[command] = calls_of(sh, factory, command)
    measurements.check(f"AWS requests, {size} resources of each type",
                       {name: made.total() for name, made in calls.items()}, calls=calls)


def test_a_repeated_command_is_answered_from_the_cache(measurements):
    account, calls = Account(SMALL), {}
    for command in COMMANDS:
        with session(account) as (sh, factory):
            run(sh, command)
            calls[command] = calls_of(sh, factory, command)
    measurements.check("AWS requests when a command is repeated", {c: made.total() for c, made in calls.items()}, calls=calls)


def test_reading_one_resource_costs_the_same_in_a_large_account(measurements):
    extra = {}
    for command in (c for c in COMMANDS if c.startswith("cat ")):
        counts = []
        for size in (SMALL, LARGE):
            with session(Account(size)) as (sh, factory):
                counts.append(calls_of(sh, factory, command).total())
        extra[command] = counts[1] - counts[0]
    measurements.check("extra AWS requests to read one resource in a large account", extra)
