"""Диспетчер устройств панели загружает текущие привязки при каждом открытии."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_reopening_device_manager_excludes_history():
    node = shutil.which("node")
    if not node:
        pytest.skip("нужен Node.js для выполнения загрузчика")
    source = (Path(__file__).parents[1] / "app/dashboard/src/components/UserDialog.tsx").read_text()
    loader = source[source.index("const loadDevices =") : source.index("const openDevices =")]
    script = (
        """
        const assert = require("node:assert/strict");
        const editingUser = {username: "owner"};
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
            assert.deepEqual(devices.map(d => d.id), [0, 1]);
            rows[0].status = "unlinked";
            await loadDevices();
            assert.deepEqual(devices.map(d => d.id), [1]);
        })().catch(err => {console.error(err); process.exitCode = 1});
    """
    )
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stderr
