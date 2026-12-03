"""Чистая классификация изменений общего Xray-конфига и его инбаундов."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ConfigChange:
    """Какая часть нормализованного Xray-конфига изменилась."""

    common_changed: bool
    changed_inbound_tags: frozenset[str]


def _same_json(previous: Any, candidate: Any) -> bool:
    """Сравнить JSON-значения без Python-эквивалентности bool и int."""
    if type(previous) is not type(candidate):
        return False
    if isinstance(previous, Mapping):
        return previous.keys() == candidate.keys() and all(
            _same_json(value, candidate[key]) for key, value in previous.items()
        )
    if isinstance(previous, list):
        return len(previous) == len(candidate) and all(
            _same_json(value, candidate[index]) for index, value in enumerate(previous)
        )
    return previous == candidate


def _inbounds_by_tag(config: Mapping[str, Any]) -> dict[str, list[Mapping[str, Any]]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for inbound in config.get("inbounds", []):
        grouped.setdefault(inbound["tag"], []).append(inbound)
    return grouped


def _same_inbound_group(previous: list[Mapping[str, Any]], candidate: list[Mapping[str, Any]]) -> bool:
    """Сравнить тела одного тега как мультимножества, не меняя исходные списки."""
    if len(previous) != len(candidate):
        return False

    unmatched = list(candidate)
    for inbound in previous:
        for index, other in enumerate(unmatched):
            if _same_json(inbound, other):
                unmatched.pop(index)
                break
        else:
            return False
    return True


def classify_config_change(previous: Mapping[str, Any], candidate: Mapping[str, Any]) -> ConfigChange:
    """Разделить общие изменения конфига и изменения тел инбаундов по тегам."""
    common_changed = not _same_json(
        {key: value for key, value in previous.items() if key != "inbounds"},
        {key: value for key, value in candidate.items() if key != "inbounds"},
    )
    previous_inbounds = _inbounds_by_tag(previous)
    candidate_inbounds = _inbounds_by_tag(candidate)
    changed_tags = frozenset(
        tag
        for tag in previous_inbounds.keys() | candidate_inbounds.keys()
        if not _same_inbound_group(previous_inbounds.get(tag, []), candidate_inbounds.get(tag, []))
    )
    return ConfigChange(common_changed=common_changed, changed_inbound_tags=changed_tags)
