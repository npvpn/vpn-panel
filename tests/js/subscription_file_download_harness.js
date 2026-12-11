const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const controller = fs.readFileSync(0, 'utf8');
let state;
const context = vm.createContext({
  URL,
  document: { addEventListener: (_, callback) => callback() },
  initialDevices: [],
  fetch: async () => ({ headers: new Map() }),
  Alpine: { data: (_, factory) => { state = factory(); } },
});
vm.runInContext(controller, context);

const files = [
  'https://github.com/Happ-proxy/happ-desktop/releases/latest/download/setup-Happ.x64.exe',
  'https://github.com/Happ-proxy/happ-desktop/releases/latest/download/Happ.linux.x64.deb',
  'https://example.test/app.apk?hl=ru',
  'https://example.test/App.MSI',
  'https://example.test/client.tar.gz',
  'https://example.test/client.AppImage',
];
const pages = [
  'https://play.google.com/store/apps/details?id=com.happproxy&hl=ru',
  'https://incy.cc/',
  'https://v2raytun.com/',
  'https://example.test/download',
  '',
  'not a url',
];

for (const url of files) assert.equal(state.isFileDownload(url), true, url);
for (const url of pages) assert.equal(state.isFileDownload(url), false, url);

const kinds = [
  [files[0], 'file'],
  ['https://play.google.com/store/apps/details?id=com.happproxy&hl=ru', 'store'],
  ['https://apps.apple.com/ru/app/incy/id6756943388', 'store'],
  ['https://itunes.apple.com/app/id1', 'store'],
  ['https://www.happ.info/', 'site'],
  ['https://v2raytun.com/', 'site'],
  ['https://incy.cc/', 'site'],
];
for (const [url, kind] of kinds) assert.equal(state.installLinkKind(url), kind, url);

const appleStoreAndSite = {
  name: 'Happ Proxy',
  install: [
    { region: 'ru', url: 'https://happ.info/' },
    { region: 'global', url: 'https://apps.apple.com/us/app/happ/id1' },
  ],
};
assert.equal(state.installButtonLabel(appleStoreAndSite, appleStoreAndSite.install[0], 'site'), 'Сайт Happ Proxy');
assert.equal(state.installButtonLabel(appleStoreAndSite, appleStoreAndSite.install[1], 'store'), 'Happ Proxy (другие страны)');
assert.equal(state.siteLinkAsIcon(appleStoreAndSite).url, 'https://happ.info/');
assert.deepEqual(
  state.installButtons(appleStoreAndSite).map((link) => link.url),
  [appleStoreAndSite.install[1].url],
);

const appleFileAndSite = {
  name: 'Happ Proxy',
  install: [
    { region: 'ru', url: 'https://happ.info/' },
    { region: 'global', url: files[0] },
  ],
};
assert.equal(state.installButtonLabel(appleFileAndSite, appleFileAndSite.install[1], 'file'), 'Скачать Happ Proxy');
assert.equal(state.siteLinkAsIcon(appleFileAndSite).url, 'https://happ.info/');

const windowsFile = {
  name: 'Happ Proxy',
  install: [{ region: 'default', url: files[0] }],
};
assert.equal(state.siteLinkAsIcon(windowsFile), null);
assert.equal(state.installButtonLabel(windowsFile, windowsFile.install[0], 'file'), 'Скачать Happ Proxy');

const onlySite = { name: 'Incy', install: [{ region: 'ru', url: 'https://incy.cc/' }] };
assert.equal(state.siteLinkAsIcon(onlySite), null);
assert.equal(state.installButtonLabel(onlySite, onlySite.install[0], 'site'), 'Сайт Incy');

const twoSites = {
  name: 'Incy',
  install: [
    { region: 'ru', url: 'https://incy.cc/' },
    { region: 'global', url: 'https://incy.cc/en' },
  ],
};
assert.equal(state.siteLinkAsIcon(twoSites), null);
assert.equal(state.installButtonLabel(twoSites, twoSites.install[0], 'site'), 'Сайт Incy (Россия)');
assert.equal(state.installButtonLabel(twoSites, twoSites.install[1], 'site'), 'Сайт Incy (другие страны)');
