"""Offline AWS clients backed by fixed responses and botocore service models."""

from __future__ import annotations

import datetime
import json
import threading
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import botocore.session
from botocore.exceptions import ParamValidationError
from botocore.paginate import Paginator
from botocore.validate import ParamValidator

OnCall = Callable[[str, str, str, dict], Any]

def _restore_dates(value):
    if isinstance(value, dict):
        if value.keys() == {"__datetime__"}:
            return datetime.datetime.fromisoformat(value["__datetime__"])
        return {key: _restore_dates(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_dates(item) for item in value]
    return value


class MissingResponse(LookupError):
    """An AWS call missing from the fixture."""


_models_lock = threading.Lock()
_models: dict[str, Any] = {}


def _template(service: str):
    """A real, never-called botocore client for ``service``: its model, method
    names, exceptions and paginator configs. Needs no credentials."""
    with _models_lock:
        if service not in _models:
            s = botocore.session.get_session()
            _models[service] = s.create_client(service, region_name="us-east-1",
                                               aws_access_key_id="replay", aws_secret_access_key="replay")
        return _models[service]


class _Meta:
    def __init__(self, service: str, region: str, template) -> None:
        self.region_name = region
        self.service_model = template.meta.service_model
        self.method_to_api_mapping = template.meta.method_to_api_mapping
        self.service_name = service


class FixtureClient:
    """A boto3-compatible client that answers from fixtures."""

    def __init__(self, factory: "FixtureClientFactory", service: str, region: str,
                 on_call: OnCall | None = None) -> None:
        self._factory = factory
        self._service = service
        self._template = _template(service)
        self.meta = _Meta(service, region, self._template)
        self.exceptions = self._template.exceptions
        self._on_call = on_call

    def __repr__(self) -> str:
        return f"<FixtureClient {self._service} {self.meta.region_name}>"

    def __getattr__(self, name: str):
        mapping = self.__dict__.get("meta").method_to_api_mapping if "meta" in self.__dict__ else {}
        if name not in mapping:
            raise AttributeError(f"{self.__dict__.get('_service')} client has no method {name!r}")
        operation = mapping[name]

        def call(**params):
            return self._call(operation, params)

        call.__name__ = name
        return call

    def _call(self, operation: str, params: dict):
        if self._on_call is not None:
            self._on_call(self._service, self.meta.region_name, operation, params)
        op_model = self.meta.service_model.operation_model(operation)
        if op_model.input_shape is not None:
            report = ParamValidator().validate(params, op_model.input_shape)
            if report.has_errors():
                raise ParamValidationError(report=report.generate_report())
        entry = self._factory.response_for(self._service, self.meta.region_name, operation, params)
        if "error" in entry:
            err = entry["error"]
            status = entry.get("http_status", 400)
            cls = self.exceptions.from_code(err.get("Code"))
            raise cls({"Error": err, "ResponseMetadata": {"HTTPStatusCode": status}}, operation)
        response = _restore_dates(entry["response"])
        response["ResponseMetadata"] = {"HTTPStatusCode": 200, "RetryAttempts": 0}
        return response

    def can_paginate(self, method_name: str) -> bool:
        return self._template.can_paginate(method_name)

    def get_paginator(self, method_name: str) -> Paginator:
        if not self.can_paginate(method_name):
            raise ValueError(f"{self._service}.{method_name} cannot be paginated")
        operation = self.meta.method_to_api_mapping[method_name]
        config = (botocore.session.get_session().get_paginator_model(self._service)
                  .get_paginator(operation))
        return Paginator(getattr(self, method_name), config,
                         self.meta.service_model.operation_model(operation))


class FixtureClientFactory:
    """Serve fixture responses by service, region, operation and validated parameters."""

    isolate_schema_cache = True

    def __init__(self, source: Path | str | Iterable[dict], *, on_call: OnCall | None = None) -> None:
        entries = json.loads(Path(source).read_text()) if isinstance(source, (Path, str)) else source
        self.on_call = on_call
        self._responses = {}
        for entry in entries:
            key = (entry["service"], entry["region"], entry["operation"])
            self._responses.setdefault(key, []).append((_restore_dates(entry["params"]), entry))

    def client(self, service: str, region: str | None = None, *, region_name: str | None = None,
               on_call: OnCall | None = None) -> FixtureClient:
        return FixtureClient(self, service, region or region_name or "us-east-1",
                            on_call if on_call is not None else self.on_call)

    def response_for(self, service: str, region: str, operation: str, params: dict) -> dict:
        for expected, entry in self._responses.get((service, region, operation), ()):
            if expected == params:
                return entry
        raise MissingResponse(f"No fixture for {service}.{operation} in {region} with {params!r}")
