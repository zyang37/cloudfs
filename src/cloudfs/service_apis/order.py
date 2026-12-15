"""The order Cloud Control gives a record's properties in.

`cat metadata.json` prints a record as it was read, so the order of its
properties is part of what a user sees. Cloud Control's looks arbitrary:

    {"KeyName": ..., "KeyType": ..., "KeyPairId": ..., "KeyFingerprint": ..., "PublicKeyMaterial": ..., "Tags": []}

It is not. Every object in its answers, nested ones and the policy documents
a user wrote included, comes out in the iteration order of a Java HashMap:
by bucket, where a key's bucket is its `String.hashCode`, spread, modulo the
table size, and the table is the default one for the number of keys (16,
doubling when three quarters full). Two keys in one bucket stay in the order
they were put in.

Keys that share a bucket use schema declaration order. EC2 instances use
property names to break ties. See `Shape.ordered` and `Reader.by_name`.

Lists follow from the same cause. An array the schema marks `uniqueItems`
is a Java HashSet in the handler, so its items come by bucket of their hash
too: text by `String.hashCode`, an object (a tag) by the hash Lombok
generates over its declared fields (`value_hash`). Any other array keeps the
order the service gave it.
"""

from __future__ import annotations

import struct
from collections.abc import Callable
from typing import Any

M = 0xFFFFFFFF


def java_hash(text: str) -> int:
    """`String.hashCode()`: over UTF-16 code units, 32 bits."""
    h = 0
    data = text.encode("utf-16-be", "surrogatepass")
    for i in range(0, len(data), 2):
        h = (31 * h + ((data[i] << 8) | data[i + 1])) & 0xFFFFFFFF
    return h


def table_size(n: int) -> int:
    """The capacity of a default HashMap that holds `n` entries."""
    capacity = 16
    while n > capacity * 0.75:
        capacity *= 2
    return capacity


def bucket(key: str, capacity: int) -> int:
    h = java_hash(key)
    return (h ^ (h >> 16)) & (capacity - 1)


def value_hash(value: Any, declared: list[tuple[str, Callable[[Any], int]]] | None = None) -> int:
    """`hashCode()` of a value as the handler holds it: a String, a Boolean,
    an Integer or Double, a list (`List.hashCode`), a free-form object
    (`Map.hashCode`), or, given `declared` (its fields in the schema's order,
    each with the hash of its own values), a generated class: Lombok's
    `result * 59 + field`, 43 for a field that is absent."""
    if isinstance(value, str):
        return java_hash(value)
    if isinstance(value, bool):
        return 1231 if value else 1237
    if isinstance(value, int):
        return value & M if -2 ** 31 <= value < 2 ** 31 else ((value ^ (value >> 32)) & M)
    if isinstance(value, float):
        bits = struct.unpack(">q", struct.pack(">d", value))[0]
        return (bits ^ (bits >> 32)) & M
    if isinstance(value, list):
        h = 1
        for item in value:
            h = (31 * h + value_hash(item)) & M
        return h
    if isinstance(value, dict):
        if declared is not None:
            h = 1
            for name, field_hash in declared:
                h = (h * 59 + (field_hash(value[name]) if value.get(name) is not None else 43)) & M
            return h
        return sum(java_hash(str(k)) ^ value_hash(v) for k, v in value.items()) & M
    return 0  # null


def set_order(items: list[Any], hash_of: Callable[[Any], int] = value_hash) -> list[Any]:
    """`items` in the iteration order of a Java HashSet they were added to in this order."""
    capacity = table_size(len(items))
    return sorted(items, key=lambda item: (lambda h: (h ^ (h >> 16)) & (capacity - 1))(hash_of(item)))
