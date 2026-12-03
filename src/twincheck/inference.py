"""Repeated-observation compatibility contract inference."""
from __future__ import annotations
import re
from datetime import date, datetime
from typing import Any
from .contract import CompatibilityContract, OutputContract, ValueRule

_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$")


def _pointer(parts: tuple[str, ...]) -> str:
    return "/" + "/".join(item.replace("~", "~0").replace("/", "~1") for item in parts)


def _iso8601(value: str) -> bool:
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except ValueError:
        try:
            date.fromisoformat(value)
            return True
        except ValueError:
            return False


def _infer_type(values: list[Any]) -> str | None:
    if all(isinstance(value, str) and _UUID.fullmatch(value) for value in values):
        return "uuid"
    if all(isinstance(value, str) and _iso8601(value) for value in values):
        return "iso8601"
    return None


def _collect(
    values: list[Any],
    path: tuple[str, ...],
    ignore: list[str],
    typed: dict[str, dict[str, str]],
    samples: dict[str, list[Any]],
) -> None:
    if len(values) < 2 or all(value == values[0] for value in values[1:]):
        return
    pointer = _pointer(path) if path else ""
    if all(isinstance(value, dict) for value in values):
        keys = set.intersection(*(set(value) for value in values))
        for key in sorted(keys):
            _collect([value[key] for value in values], path + (str(key),), ignore, typed, samples)
        for key in sorted(set.union(*(set(value) for value in values)) - keys):
            missing_pointer = _pointer(path + (str(key),))
            ignore.append(missing_pointer)
            samples[missing_pointer] = [value.get(key, "<missing>") for value in values]
        return
    if all(isinstance(value, list) for value in values):
        lengths = [len(value) for value in values]
        if len(set(lengths)) != 1:
            ignore.append(pointer)
            samples[pointer] = values
            return
        if not values[0]:
            return
        for index in range(len(values[0])):
            _collect([value[index] for value in values], path + ("*",), ignore, typed, samples)
        return
    sample_values = values
    samples[pointer] = sample_values
    inferred = _infer_type(sample_values)
    if inferred:
        typed[pointer] = {"type": inferred}
    else:
        ignore.append(pointer)


def infer_contract_from_samples(
    observations: list[dict[str, Any]],
    *,
    name: str = "inferred-compatibility",
) -> tuple[CompatibilityContract, dict[str, Any]]:
    """Infer volatile JSON pointers from two or more decoded JSON snapshots.

    Only values that vary across observations are relaxed. Stable structure and
    values stay strict. UUID and ISO-8601 fields use typed rules; other varying
    paths become ignored fields and retain their source samples in a sidecar.
    """
    if len(observations) < 2:
        raise ValueError("contract inference requires at least two valid JSON observations")
    if any(not isinstance(item, dict) for item in observations):
        raise ValueError("each inference observation must be a JSON object")
    ignored: list[str] = []
    typed: dict[str, dict[str, str]] = {}
    sample_values: dict[str, list[Any]] = {}
    _collect(observations, (), ignored, typed, sample_values)
    # Preserve uniqueness and deterministic output order.
    ignored = sorted(set(path for path in ignored if path))
    output = OutputContract(
        mode="json",
        ignore_paths=tuple(ignored),
        value_rules=tuple(sorted((path, ValueRule(rule["type"], rule.get("pattern"))) for path, rule in typed.items())),
    )
    contract = CompatibilityContract(
        name=name,
        stdout=output,
        schema_version=2,
    )
    samples = {
        "schema_version": 1,
        "observation_count": len(observations),
        "observations": observations,
        "inferred_samples": sample_values,
        "rules": {
            "ignore_paths": ignored,
            "value_rules": typed,
        },
        "notes": [
            "Inference is based only on the supplied repeated observations.",
            "Varying values not recognized as UUID or ISO-8601 are ignored; review every inferred rule before adopting it.",
            "A clean comparison under an inferred contract is not proof of equivalence.",
        ],
    }
    return contract, samples
