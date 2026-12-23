const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const { controller, limited, expired, poll, attributes } = JSON.parse(fs.readFileSync(0, 'utf8'));
const requests = [];
const errors = [];
let reloads = 0;
let state;
let status;
vm.runInNewContext(controller, {
  initialDevices: [1, 2, 3].map(id => ({ id, status: 'active' })),
  document: { addEventListener: (_, init) => init() },
  Alpine: { data: (_, factory) => { state = factory(); } },
  window: {
    location: { reload: () => reloads++ },
    history: { state: null, replaceState(next) { this.state = next; } },
  },
  clearTimeout: () => {},
  setTimeout: () => {},
  alert: message => errors.push(message),
  fetch: async (url, options = {}) => {
    if (url === '/settings') return { headers: new Map() };
    requests.push({ url, options });
    if (status === 0) throw new TypeError('Network error');
    return new Response(status === 200 ? '<html>Challenge</html>' : null, { status });
  },
});

async function revoke(id, responseStatus) {
  status = responseStatus;
  state.openRevokeModal(state.devices.find(device => device.id === id));
  await state.revokeDevice(id);
  assert.equal(state.revokingId, null);
  assert.equal(state.showRevokeModal, false);
  assert.equal(state.selectedDevice, null);
  assert.equal(requests.at(-1).url, `/sub/TOKEN/devices/${id}/revoke`);
}

async function testRevoke() {
  if (expired) return;
  state.deviceLimit = limited ? 2 : 4;
  for (const failure of [200, 202, 403, 0]) {
    const previousErrors = errors.length;
    await revoke(2, failure);
    assert.deepEqual(Array.from(state.devices, device => device.id), [1, 2, 3]);
    assert.equal(errors.length, previousErrors + 1);
    assert.equal(reloads, 0);
  }
  await revoke(2, 204);
  assert.deepEqual(Array.from(state.devices, device => device.id), [1, 3]);
  assert.equal(state.toast, 'Устройство удалено');
  assert.equal(state.toastKind, 'success');
  assert.equal(reloads, 0);
  await revoke(3, 204);
  assert.deepEqual(Array.from(state.devices, device => device.id), [1]);
  assert.equal(reloads, limited ? 1 : 0);
  assert.equal(errors.length, 4);
  for (const { options } of requests) {
    assert.equal(options.method ?? 'GET', 'GET');
    assert.equal(options.referrerPolicy, 'no-referrer');
  }
}

async function testPoll() {
  let tick;
  let reloads = 0;
  const dataset = {
    infoUrl: attributes['info-url'],
    initialStatus: attributes['initial-status'],
    deviceLimitMode: attributes['device-limit-mode'],
    reloadOnGone: attributes['reload-on-gone'],
  };
  let response;
  let request;
  vm.runInNewContext(poll, {
    document: { currentScript: { dataset } },
    window: { location: { reload: () => reloads++ } },
    setInterval: callback => { tick = callback; },
    fetch: async (url, options = {}) => {
      request = [url, options.referrerPolicy];
      return response;
    },
  });
  async function check(nextResponse, shouldReload) {
    response = nextResponse;
    request = null;
    reloads = 0;
    await tick();
    assert.deepEqual(request, ['/sub/TOKEN/info', 'no-referrer']);
    assert.equal(reloads, Number(shouldReload));
  }
  await check(new Response('<html>Challenge</html>'), false);
  await check(Response.json({ status: 'active' }), expired);
  await check(Response.json({ status: 'expired' }), !expired);
  await check(Response.json({ devices_used: 2, device_limit: 2 }), !limited && !expired);
  await check(Response.json({ devices_used: 1, device_limit: 2 }), limited);
  await check(new Response(null, { status: 404 }), !limited && !expired);
}

testRevoke().then(testPoll).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
