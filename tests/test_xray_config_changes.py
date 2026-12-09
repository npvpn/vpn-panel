"""Классификация изменений общего Xray-конфига и отдельных инбаундов."""

from __future__ import annotations

from app.xray.config_changes import ConfigChange, classify_config_change


def _config(*inbounds: dict, **extra) -> dict:
    return {"log": {"logLevel": "warning"}, "inbounds": list(inbounds), "outbounds": [{"tag": "direct"}], **extra}


def test_classify_config_change_ignores_inbound_order():
    """Одна перестановка инбаундов не требует перезапуска."""
    first = {"tag": "first", "port": 443}
    second = {"tag": "second", "port": 8443}

    change = classify_config_change(_config(first, second), _config(second, first))

    assert change == ConfigChange(common_changed=False, changed_inbound_tags=frozenset())


def test_classify_config_change_reports_changed_added_and_removed_inbounds():
    """Изменённые, добавленные и удалённые теги входят в один результат."""
    change = classify_config_change(
        _config(
            {"tag": "changed", "port": 443},
            {"tag": "removed", "port": 8443},
            {"tag": "unchanged", "port": 9443},
        ),
        _config(
            {"tag": "unchanged", "port": 9443},
            {"tag": "changed", "port": 444},
            {"tag": "added", "port": 7443},
        ),
    )

    assert change == ConfigChange(common_changed=False, changed_inbound_tags=frozenset({"changed", "added", "removed"}))


def test_classify_config_change_reports_non_inbound_change():
    """Правка общей секции охватывает все ноды независимо от тегов."""
    inbound = {"tag": "unchanged", "port": 443}

    change = classify_config_change(
        _config(inbound, log={"logLevel": "warning"}),
        _config(inbound, log={"logLevel": "debug"}),
    )

    assert change == ConfigChange(common_changed=True, changed_inbound_tags=frozenset())


def test_classify_config_change_distinguishes_boolean_and_number_in_common_section():
    change = classify_config_change(
        _config({"tag": "unchanged", "port": 443}, dns={"disableCache": 1}),
        _config({"tag": "unchanged", "port": 443}, dns={"disableCache": True}),
    )

    assert change == ConfigChange(common_changed=True, changed_inbound_tags=frozenset())


def test_classify_config_change_distinguishes_boolean_and_number_in_inbound():
    change = classify_config_change(
        _config({"tag": "changed", "port": 1}),
        _config({"tag": "changed", "port": True}),
    )

    assert change == ConfigChange(common_changed=False, changed_inbound_tags=frozenset({"changed"}))


def test_classify_config_change_does_not_hide_duplicate_tag_change():
    """Изменение одного дублирующегося тега нельзя потерять при группировке."""
    change = classify_config_change(
        _config({"tag": "duplicate", "port": 443}, {"tag": "duplicate", "port": 8443}),
        _config({"tag": "duplicate", "port": 9443}, {"tag": "duplicate", "port": 8443}),
    )

    assert change == ConfigChange(common_changed=False, changed_inbound_tags=frozenset({"duplicate"}))
