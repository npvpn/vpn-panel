"""Диспетчер устройств панели загружает текущие привязки при каждом открытии."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


def _run_node(script: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("нужен Node.js")
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stderr


def test_device_loader_preserves_history_on_refresh():
    source = (Path(__file__).parents[1] / "app/dashboard/src/components/UserDialog.tsx").read_text()
    loader = source[source.index("const loadDevices =") : source.index("const openDevices =")]
    script = (
        """
        const assert = require("node:assert/strict");
        const editingUser = {username: "owner"};
        const deviceRequest = {current: 0};
        const deviceUser = {current: "owner"};
        const rows = ["active", "limited", "unlinked", "revoked"].map((status, id) => ({id, status}));
        const fetch = async () => ({devices: rows});
        const setDevicesLoading = () => {};
        const setDevicesError = err => assert.equal(err, null);
        let devices;
        const setDevices = result => {devices = result};
    """
        + loader.replace("fetch<UserDevicesResponse>", "fetch").replace("err: any", "err")
        + """
        (async () => {
            await loadDevices();
            assert.deepEqual(devices.map(d => d.id), [0, 1, 2, 3]);
            rows[0].status = "unlinked";
            await loadDevices();
            assert.deepEqual(devices.map(d => d.id), [0, 1, 2, 3]);
        })().catch(err => {console.error(err); process.exitCode = 1});
    """
    )
    _run_node(script)


def test_stale_load_cannot_replace_new_user_or_reopened_results():
    source = (Path(__file__).parents[1] / "app/dashboard/src/components/UserDialog.tsx").read_text()
    loader = source[source.index("const loadDevices =") : source.index("const openDevices =")]
    script = (
        """
      const assert = require('node:assert/strict');
      const editingUser = {username: 'first'};
      const deviceRequest = {current: 0}, deviceUser = {current: 'first'};
      let resolve, devices = [];
      const fetch = () => new Promise(r => resolve = r);
      const setDevicesLoading = () => {}, setDevicesError = () => {};
      const setDevices = value => {devices = value};
    """
        + loader.replace("fetch<UserDevicesResponse>", "fetch").replace("err: any", "err")
        + """
      (async () => {
        const pending = loadDevices();
        deviceUser.current = 'second'; deviceRequest.current++;
        resolve({devices: [{id: 1}]}); await pending;
        assert.deepEqual(devices, []);
        deviceUser.current = 'first';
        const reopened = loadDevices(); deviceRequest.current++;
        resolve({devices: [{id: 2}]}); await reopened;
        assert.deepEqual(devices, []);
      })().catch(err => {console.error(err); process.exitCode = 1});
    """
    )
    _run_node(script)


@pytest.mark.parametrize("delete_fails", [False, True])
def test_delete_error_allows_retry_but_failed_refresh_removes_unlinked_device(delete_fails):
    source = (Path(__file__).parents[1] / "app/dashboard/src/components/UserDialog.tsx").read_text()
    loader = source[source.index("const loadDevices =") : source.index("const openDevices =")]
    delete = source[source.index("const deleteDevice =") : source.index("const handleResetUsage =")]
    script = (
        """
      const assert = require('node:assert/strict');
      const editingUser = {username: 'owner'}, deviceUser = {current: 'owner'}, deviceRequest = {current: 0};
      const pendingDeviceDelete = {current: new Map()};
      let devices = [{id: 1, status: 'limited'}], error, deletingId;
      const calls = [];
      const fetch = async (url, opts) => {
        calls.push(opts.method);
        if (opts.method === 'DELETE' && !deleteFails) return;
        throw Error('offline');
      };
      const setDevices = value => {devices = typeof value === 'function' ? value(devices) : value};
      const setDevicesError = value => {error = value};
      const setDevicesLoading = () => {}, setDeletingDeviceId = id => {deletingId = id}, toast = () => {};
      const t = key => key;
    """
        + loader.replace("fetch<UserDevicesResponse>", "fetch").replace("err: any", "err")
        + delete.replace("deviceId: number", "deviceId").replace("err: any", "err")
        + """
      (async () => {
        const deletion = deleteDevice(1);
        assert.equal(deletingId, 1);
        await deletion;
        assert.equal(deletingId, null);
        assert.equal(pendingDeviceDelete.current.size, 0);
        assert.deepEqual(calls, deleteFails ? ['DELETE'] : ['DELETE', 'GET']);
        assert.deepEqual(devices, deleteFails ? [{id: 1, status: 'limited'}] : []);
        assert.equal(error, deleteFails ? 'userDialog.deviceDeleteError' : 'userDialog.devicesLoadError');
      })().catch(err => {console.error(err); process.exitCode = 1});
    """
    )
    _run_node(f"const deleteFails = {json.dumps(delete_fails)};\n" + script)


def test_history_filter_and_actions_cover_all_statuses():
    source = (Path(__file__).parents[1] / "app/dashboard/src/components/DevicesModal.tsx").read_text()
    expression = source[source.index("const isLinked =") : source.index("const getStatusColor")]
    script = (
        """
      const assert = require('node:assert/strict');
      const devices = ['active', 'limited', 'unlinked', 'revoked'].map(status => ({status}));
      const visible = showHistory => {"""
        + expression.replace("status: string", "status")
        + """; return visibleDevices.map(d => d.status)};
      assert.deepEqual(visible(false), ['active', 'limited']);
      assert.deepEqual(visible(true), ['active', 'limited', 'unlinked', 'revoked']);
    """
    )
    _run_node(script)
    assert "visibleDevices.map(" in source
    assert "isChecked={showHistory}" in source
    assert "setShowHistory(event.target.checked)" in source
    assert "isLinked(device.status) &&" in source
    assert source.count("t(`userDialog.deviceStatus.${device.status}`)") == 2


def test_opening_resets_history_and_previous_devices():
    source = (Path(__file__).parents[1] / "app/dashboard/src/components/UserDialog.tsx").read_text()
    opening = source[source.index("const openDevices =") : source.index("const closeDevices =")]
    script = (
        """
      const assert = require('node:assert/strict');
      let history = true, devices = [1], opened = false, loads = 0;
      const editingUser = {username: 'owner'}, deviceUser = {current: 'owner'}, deviceRequest = {current: 0};
      const pendingDeviceDelete = {current: new Map()}, setDevicesLoading = () => {};
      const setDevices = value => {devices = value};
      const setShowDeviceHistory = value => {history = value};
      const setDevicesOpen = value => {opened = value};
      const loadDevices = () => {loads++};
    """
        + opening
        + """
      openDevices(); assert.deepEqual(devices, []); assert.equal(history, false);
      assert.equal(opened, "owner"); assert.equal(loads, 1);
    """
    )
    _run_node(script)


@pytest.mark.parametrize("failed", [False, True])
def test_reopening_waits_for_pending_delete(failed):
    """Переоткрытие во время DELETE не получает старый список и не теряет историю."""
    source = (Path(__file__).parents[1] / "app/dashboard/src/components/UserDialog.tsx").read_text()
    actions = source[source.index("const loadDevices =") : source.index("const handleResetUsage =")]
    script = (
        """
        const assert = require("node:assert/strict");
        const editingUser = {username: "owner"}, deviceUser = {current: "owner"}, deviceRequest = {current: 0};
        const pendingDeviceDelete = {current: new Map()};
        let finish, devices = [], open = null, history = true;
        const calls = [], errors = [];
        const fetch = async (path, {method}) => {
            calls.push([method, path]);
            if (method === "DELETE") return new Promise((resolve, reject) => {finish = failed ? reject : resolve});
            return {devices: [{id: 3, status: failed ? "limited" : "unlinked"}]};
        };
        const setDevices = value => {devices = typeof value === "function" ? value(devices) : value};
        const setDevicesOpen = name => {open = name};
        const setShowDeviceHistory = value => {history = value};
        const setDevicesLoading = () => {}, setDeletingDeviceId = () => {};
        const setDevicesError = err => assert.equal(err, null);
        const t = key => key, toast = event => errors.push(event.title);
        """
        + actions.replace("fetch<UserDevicesResponse>", "fetch")
        .replace("err: any", "err")
        .replace("deviceId: number", "deviceId")
        + """
        (async () => {
            const deletion = deleteDevice(3);
            closeDevices();
            const reopening = openDevices();
            assert.equal(open, "owner");
            assert.equal(history, false);
            assert.deepEqual(calls, [["DELETE", "/user/owner/devices/3"]]);
            finish(new Error("offline"));
            await Promise.all([deletion, reopening]);
            assert.deepEqual(errors, failed ? ["userDialog.deviceDeleteError"] : []);
            assert.deepEqual(calls.slice(1), [["GET", "/user/owner/devices"]]);
            assert.deepEqual(devices, [{id: 3, status: failed ? "limited" : "unlinked"}]);
        })().catch(err => {console.error(err); process.exitCode = 1});
        """
    )
    _run_node(f"const failed = {json.dumps(failed)};\n" + script)
    assert "isOpen={!!devicesOpen && devicesOpen === editingUser?.username}" in source


def test_unlink_confirmation_describes_preserved_history():
    """В подтверждении и у кнопки указана отвязка, запись остаётся в истории."""
    dashboard = Path(__file__).parents[1] / "app/dashboard"
    modal = (dashboard / "src/components/DevicesModal.tsx").read_text()
    assert 'aria-label={t("userDialog.unlinkDevice")}' in modal
    for locale in ("en", "ru", "fa", "zh"):
        texts = json.loads((dashboard / f"public/statics/locales/{locale}.json").read_text())
        assert texts["userDialog.unlinkDevice"]
        assert texts["userDialog.noLinkedDevices"]
        if locale == "ru":
            assert "обновление" in texts["userDialog.deviceLastSeen"]
        prompt = texts["userDialog.deviceDeleteConfirm.prompt"]
        assert "{{device}}" in prompt and "{{username}}" in prompt
        if locale == "ru":
            assert "истори" in prompt
            assert "отвяз" in texts["userDialog.deviceDeleted"].lower()
