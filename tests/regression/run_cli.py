"""Run the CloudFS command line on the made-up account (account.py), never on AWS.

test_regression.py starts this in a process of its own: python run_cli.py exec ...
Connecting to anything, or sending a request the account has no answer for, exits with UNSAFE.
"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # tests/, for fakes

import account
from fakes import FakeFactory

from cloudfs import cli

UNSAFE = 99


def main() -> None:
    problems: list[str] = []
    factories: list[FakeFactory] = []

    def refuse(_socket, address):
        problems.append(f"tried to connect to {address}")
        raise OSError("regression tests have no network")

    def fake_aws(guard, **_options) -> FakeFactory:
        factory = FakeFactory(guard)
        account.setup(factory)
        factories.append(factory)
        return factory

    run = cli.Shell.run

    def run_shown(shell, line):
        """With --text, print each command above its output, as a terminal would show it."""
        if not shell.json_mode:
            print(f"$ {line}", flush=True)
        return run(shell, line)

    cli.Shell.run = run_shown
    socket.socket.connect = socket.socket.connect_ex = refuse
    cli.Boto3Factory = fake_aws
    try:
        cli.app()
    finally:
        for factory in factories:
            problems += [f"no answer for {service}:{operation} in {region} with {params}"
                         for service, region, operation, params in factory.calls
                         if (service, operation) not in factory.handlers]
        if problems:
            print("\n".join(dict.fromkeys(problems)), file=sys.stderr)
            sys.exit(UNSAFE)


if __name__ == "__main__":
    main()
