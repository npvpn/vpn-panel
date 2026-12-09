const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const controller = fs.readFileSync(0, 'utf8');
const release = 'https://github.com/INCY-DEV/incy-platforms/releases/download';
const configuredArm = 'https://downloads.example.test/incy-macos-arm64.dmg';
const configuredIntel = 'https://downloads.example.test/incy-macos-intel.dmg';
const manifestIntel = `${release}/desktop-v4.0.0/incy-macos-intel.dmg`;
const rejectedArm = 'https://downloads.example.test/incy-macos-arm64-untrusted.dmg';
const fallbackArm = `${release}/desktop-v3.9.5/incy-macos-arm64.dmg`;
const fallbackIntel = `${release}/desktop-v3.9.5/incy-macos-intel.dmg`;
const ruStore = 'https://apps.apple.com/ru/app/incy/id6756943388';
const globalStore = 'https://apps.apple.com/us/app/incy/id6756943388';
const manifestUrl = 'https://raw.githubusercontent.com/INCY-DEV/incy-platforms/main/RELEASE.json';
const urls = (links) => Array.from(links, (link) => link.url);

function createScenario(configuredDownloads, app = 'incy') {
  const requests = [];
  let state;
  const context = vm.createContext({
    URL,
    document: { addEventListener: (_, callback) => callback() },
    initialDevices: [],
    fetch: async (url) => {
      if (url === '/settings') return { headers: new Map() };
      requests.push(url);
      return {
        ok: true,
        json: async () => ({ desktop: { macos: { arm64: rejectedArm, intel: manifestIntel } } }),
      };
    },
    Alpine: { data: (_, factory) => { state = factory(); } },
  });
  vm.runInContext(controller, context);
  state.selectedOs = state.osOptions.find((os) => os.platform === 'macos').id;
  state.clientApps = {
    platforms: {
      macos: {
        primary: {
          id: app,
          scheme: app,
          install: [
            ...(app === 'incy' ? [{ region: 'ru', url: ruStore }] : []),
            ...configuredDownloads.map((url) => ({ url })),
          ],
        },
      },
    },
  };
  return { state, requests };
}

async function verify() {
  const storeOnly = createScenario([]);
  assert.equal(storeOnly.state.macPrimaryOptions[0].officialSite, 'https://incy.cc/');
  assert.deepEqual(urls(storeOnly.state.macPrimaryOptions[0].store), [ruStore, globalStore]);
  assert.deepEqual(urls(storeOnly.state.macPrimaryOptions[0].direct), [fallbackArm, fallbackIntel]);
  storeOnly.state.loadIncyMacDownloads();
  await storeOnly.state.incyManifestRequest;
  assert.deepEqual(storeOnly.requests, [manifestUrl]);
  assert.deepEqual(urls(storeOnly.state.macPrimaryOptions[0].direct), [fallbackArm, manifestIntel]);

  const oneArchitecture = createScenario([configuredArm]);
  oneArchitecture.state.loadIncyMacDownloads();
  await oneArchitecture.state.incyManifestRequest;
  assert.deepEqual(oneArchitecture.requests, [manifestUrl]);
  assert.deepEqual(urls(oneArchitecture.state.macPrimaryOptions[0].direct), [configuredArm, manifestIntel]);

  const bothArchitectures = createScenario([configuredIntel, configuredArm]);
  bothArchitectures.state.loadIncyMacDownloads();
  assert.deepEqual(bothArchitectures.requests, []);
  assert.deepEqual(urls(bothArchitectures.state.macPrimaryOptions[0].direct), [configuredArm, configuredIntel]);

  const configuredSite = 'https://happ.info/ru';
  const happRelease = 'https://github.com/Happ-proxy/happ-desktop/releases/latest';
  const happFallback = `${happRelease}/download/Happ.macOS.universal.dmg`;
  const withoutSite = createScenario([], 'happ').state.macPrimaryOptions[0];
  assert.equal(withoutSite.officialSite, 'https://happ.info/');
  const withSite = createScenario([configuredSite], 'happ').state.macPrimaryOptions[0];
  assert.equal(withSite.officialSite, withoutSite.officialSite);
  assert.deepEqual(urls(withSite.direct), [happFallback]);
  const withRelease = createScenario([happRelease], 'happ').state.macPrimaryOptions[0];
  assert.deepEqual(urls(withRelease.direct), [happRelease]);
  assert.equal(withRelease.officialSite, withoutSite.officialSite);

  const extensionlessUrl = 'https://downloads.example.test/get?platform=macos';
  const customClient = createScenario([extensionlessUrl], 'v2raytun').state.macPrimaryOptions[0];
  assert.deepEqual(urls(customClient.direct), [extensionlessUrl]);
  assert.equal(customClient.officialSite, undefined);
  const happWithCustomDownload = createScenario([extensionlessUrl], 'happ').state.macPrimaryOptions[0];
  assert.deepEqual(urls(happWithCustomDownload.direct), [extensionlessUrl]);
  assert.equal(happWithCustomDownload.officialSite, withoutSite.officialSite);
}

verify().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
