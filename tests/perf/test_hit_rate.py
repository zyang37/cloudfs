"""How often background reads have the answer before a command asks, and what they cost."""

from __future__ import annotations

from fake_account import Account
from simulation import Replay, browse, replay

from cloudfs import cli

SEEDS, STEPS = range(1, 6), 100
PLENTY = 1000.0  # no limit of a service's own, where the limit is on the total

# What `cfs shell` uses unless told otherwise.
DEFAULT = {"rate": cli.SERVICE_APIS_PREFETCH_RATE, "burst": cli.SERVICE_APIS_PREFETCH_RATE, "width": cli.SERVICE_APIS_PREFETCH_WIDTH,
           "cc_rate": cli.CLOUD_CONTROL_RATE, "cc_width": cli.CLOUD_CONTROL_READS}


def limited(policy: str, rate: float) -> dict:
    return {"policy": policy, "rate": PLENTY, "burst": PLENTY, "total_rate": rate}


SETTINGS = {
    "browse, no prefetch": None,
    "browse, prefetch nearby, 1 request a second": limited("nearby", 1.0),
    "browse, prefetch nearby, 5 requests a second": limited("nearby", 5.0),
    "browse, prefetch learned, 1 request a second": limited("learned", 1.0),
    "browse, prefetch learned, 5 requests a second": limited("learned", 5.0),
    "browse, prefetch nearby, default settings": {"policy": "nearby", **DEFAULT},
}


def test_prefetch(measurements):
    account = Account(50)
    walks = [browse(account, seed, STEPS) for seed in SEEDS]
    totals = {name: sum((replay(account, walk, options) for walk in walks), Replay())
              for name, options in SETTINGS.items()}

    none = totals.pop("browse, no prefetch")
    measurements.check("cache hit rate", {"browse, no prefetch": none.hit_rate, **{n: t.hit_rate for n, t in totals.items()}})
    measurements.check("background requests per command", {n: t.background / t.commands for n, t in totals.items()})
    measurements.check("hit rate added by prefetch", {n: t.hit_rate - none.hit_rate for n, t in totals.items()})
    measurements.check("requests the user waits for, compared with no prefetch",
                       {n: t.foreground / none.foreground for n, t in totals.items()})


def test_the_same_session_gives_the_same_numbers():
    account = Account(20)
    walk = browse(account, seed=1, steps=40)
    first, second = (replay(account, walk, limited("nearby", 1.0)) for _ in range(2))
    assert first == second, "the simulation is not repeatable, so its other numbers cannot be trusted"
