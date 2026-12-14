"""What every service definition must satisfy (offline). A new service in
cloudfs/services/ is checked here without a test of its own."""

from __future__ import annotations

import re

import botocore.session
import pytest

from cloudfs.explorer import DISCOVERY
from cloudfs.guard import CORE_OPERATIONS, allowlist, default_allowlist
from cloudfs.nodes import CustomCategory, DirDef, FileDef, LinkDef, LinksDef, ResourceDef
from cloudfs.services import all_services
from cloudfs.services.metrics import OPERATIONS as METRIC_OPERATIONS

SERVICES = all_services()
READERS = [*SERVICES, DISCOVERY]
BOTO = botocore.session.get_session()
# Operation names that read bodies, receive messages or change anything.
FORBIDDEN = re.compile(r"^(Put|Create|Delete|Update|Send|Receive|Set|Modify|Terminate|Start|Stop|Reboot|Attach|"
                       r"Detach|Publish|Purge|Tag|Untag|Copy|Restore|Invoke|Run)|^GetObject$")


def ids(items):
    return [s.name for s in items]


def cloud_control_only(service) -> bool:
    """Every category is a generic Cloud Control inventory (the catalog's):
    no native listing, no native read, and children that call nothing
    (metadata.json, links derived from the model)."""
    return all(isinstance(c, ResourceDef) and c.list_page is None and c.get is None
               and all((isinstance(ch, FileDef) and ch.source == "resource") or isinstance(ch, LinkDef)
                       or (isinstance(ch, LinksDef) and not ch.lazy) for ch in c.children)
               for c in service.categories)


@pytest.mark.parametrize("service", READERS, ids=ids(READERS))
def test_declares_the_operations_it_calls_and_they_exist(service):
    if not service.operations:
        # Only the catalog's services get by on the core allowlist alone.
        assert cloud_control_only(service), f"{service.name} declares no operations"
    for boto_service, op in sorted(service.operations):
        model = BOTO.get_service_model(boto_service)  # a typo in the service name raises here
        assert op in model.operation_names, f"{boto_service} has no operation {op}"


@pytest.mark.parametrize("service", READERS, ids=ids(READERS))
def test_declares_only_reads(service):
    bad = [op for _, op in service.operations if FORBIDDEN.match(op) and op != "CreateSession"]
    assert not bad, bad


@pytest.mark.parametrize("service", SERVICES, ids=ids(SERVICES))
def test_a_service_that_reads_metrics_says_so(service):
    has_metrics_dir = any(isinstance(c, DirDef) and c.name == "metrics"
                          for cat in service.categories if isinstance(cat, ResourceDef) for c in cat.children)
    if has_metrics_dir:
        assert METRIC_OPERATIONS <= service.operations


@pytest.mark.parametrize("service", SERVICES, ids=ids(SERVICES))
def test_categories_are_well_formed(service):
    names = [c.category if isinstance(c, ResourceDef) else c.name for c in service.categories]
    assert names and len(names) == len(set(names))
    if service.flat:
        assert len(service.categories) == 1 and isinstance(service.categories[0], ResourceDef)
    for cat in service.categories:
        if isinstance(cat, CustomCategory):
            continue
        assert cat.service == service.name
        assert cat.type_name.startswith("AWS::")
        children = [c.name for c in cat.children]
        assert len(children) == len(set(children)), f"{cat.category}: duplicate child names"
        assert all(c and "/" not in c for c in children), f"{cat.category}: a child name is not one path segment"
        assert all(isinstance(c, (FileDef, DirDef, LinkDef, LinksDef)) for c in cat.children)


@pytest.mark.parametrize("service", SERVICES, ids=ids(SERVICES))
def test_metric_tables_name_a_namespace_and_units(service):
    for table in service.metric_tables:
        assert table.namespace and table.metrics
        for name, spec in table.metrics.items():
            assert name and (spec.unit is None or spec.unit[0].isupper())


def test_the_allowlist_is_the_core_plus_what_the_services_declare():
    assert default_allowlist() == allowlist(SERVICES) == CORE_OPERATIONS.union(*(s.operations for s in SERVICES))
    assert ("s3", "GetObject") not in default_allowlist()
    assert ("sqs", "ReceiveMessage") not in default_allowlist()


def test_service_names_are_unique_directory_names():
    names = [s.name for s in SERVICES]
    assert len(names) == len(set(names)) and all(re.fullmatch(r"[a-z0-9-]+", n) for n in names)
