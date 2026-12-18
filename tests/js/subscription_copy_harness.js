const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const scenario = JSON.parse(fs.readFileSync(0, 'utf8'));
const document = {};
const clipboard = [];
const close = {};
let state;
let createState;
let onTimeout;

const context = vm.createContext({
  document,
  window: { location: { origin: 'https://panel.example.test' } },
  navigator: { clipboard: { writeText: async (text) => clipboard.push(text) } },
  DOMException,
  initialDevices: [],
  fetch: async () => ({ headers: new Map() }),
  setTimeout(callback) {
    onTimeout = callback;
    return 1;
  },
  clearTimeout() {
    onTimeout = undefined;
  },
  Alpine: { data: (_, factory) => { createState = factory; } },
});
document.addEventListener = (event, callback) => {
  assert.equal(event, 'alpine:init');
  callback();
};
vm.runInContext(scenario.controller, context);
state = createState();
state.$refs = { [scenario.closeRef]: close };
context.state = state;

const evaluateBinding = (expression) => vm.runInContext(`with (state) { (${expression}) }`, context);
const assertShareFeedback = (feedback) => {
  assert.equal(state.shareFeedback, feedback);
  assert.equal(Boolean(evaluateBinding(scenario.descriptionVisibility)), !feedback);
  assert.equal(Boolean(evaluateBinding(scenario.feedbackVisibility)), Boolean(feedback));
};

async function verify() {
  assert.equal(evaluateBinding(scenario.inertBinding), '');

  // Run the real handlers wired to the QR and platform buttons in the rendered page.
  for (const [index, copyHandler] of scenario.copyHandlers.entries()) {
    const trigger = {
      focus(options) {
        assert.equal(options.preventScroll, true);
        document.activeElement = trigger;
      },
    };
    document.activeElement = trigger;
    await evaluateBinding(copyHandler);
    assert.equal(clipboard.length, index + 1);
    assert.equal(clipboard.at(-1), scenario.expectedUrl);
    assert.equal(state.toast, 'Ключ скопирован');
    assert.equal(state.toastKind, 'success');
    assert.equal(evaluateBinding(scenario.inertBinding), null);

    document.activeElement = close;
    if (index === 0) {
      evaluateBinding(scenario.closeHandler);
    } else {
      onTimeout();
    }
    assert.equal(document.activeElement, trigger);
    assert.equal(evaluateBinding(scenario.inertBinding), '');
    assert.equal(onTimeout, undefined);
  }

  await evaluateBinding(scenario.copyHandlers[0]);
  const otherControl = {};
  document.activeElement = otherControl;
  onTimeout();
  assert.equal(document.activeElement, otherControl);

  assert.equal(evaluateBinding(scenario.shareVisibility), false);
  const manualDescription = 'Скопируйте ключ и отправьте его по почте или через мессенджер. Telegram не нужен.';
  assert.equal(evaluateBinding(scenario.descriptionText), manualDescription);
  assertShareFeedback('');
  const { navigator } = context;
  navigator.share = async ({ text }) => assert.equal(text, scenario.expectedShareText);
  navigator.canShare = () => false;
  assert.equal(evaluateBinding(scenario.shareVisibility), false);
  assert.equal(evaluateBinding(scenario.descriptionText), manualDescription);
  navigator.canShare = () => true;
  assert.equal(evaluateBinding(scenario.shareVisibility), true);
  assert.equal(evaluateBinding(scenario.descriptionText), 'Отправьте ключ на другое устройство, чтобы подключить VPN без Telegram');

  delete navigator.canShare;
  assert.equal(evaluateBinding(scenario.shareVisibility), true);
  const subscriptionUrl = state.user.subscription_url;
  state.user.subscription_url = '';
  assert.equal(evaluateBinding(scenario.shareVisibility), false);
  state.user.subscription_url = subscriptionUrl;

  let finishShare;
  let shares = 0;
  navigator.share = ({ text }) => {
    assert.equal(text, scenario.expectedShareText);
    shares += 1;
    return new Promise(resolve => { finishShare = resolve; });
  };
  const pendingShare = evaluateBinding(scenario.shareHandler);
  assert.equal(evaluateBinding(scenario.shareDisabled), true);
  await evaluateBinding(scenario.shareHandler);
  assert.equal(shares, 1);
  finishShare();
  await pendingShare;
  assert.equal(evaluateBinding(scenario.shareDisabled), false);

  navigator.share = async ({ text }) => assert.equal(text, scenario.expectedShareText);
  await evaluateBinding(scenario.shareHandler);
  assertShareFeedback('');
  navigator.userAgent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)';
  await evaluateBinding(scenario.shareHandler);
  assertShareFeedback('hint');
  evaluateBinding(scenario.closeShareHint);
  assertShareFeedback('');
  await evaluateBinding(scenario.shareHandler);
  assertShareFeedback('');

  state = createState();
  state.$refs = { [scenario.closeRef]: close };
  context.state = state;
  navigator.userAgent = 'Mozilla/5.0 (Android 15)';
  navigator.share = async () => { throw new DOMException('Canceled', 'AbortError'); };
  await evaluateBinding(scenario.shareHandler);
  assertShareFeedback('hint');
  await evaluateBinding(scenario.copyHandlers[0]);
  assert.equal(clipboard.at(-1), scenario.expectedUrl);
  assertShareFeedback('');
  await evaluateBinding(scenario.shareHandler);
  assertShareFeedback('');

  navigator.share = async () => { throw new DOMException('Denied', 'NotAllowedError'); };
  await evaluateBinding(scenario.shareHandler);
  assertShareFeedback('error');

  evaluateBinding(scenario.closeHandler);
  const writeText = navigator.clipboard.writeText;
  navigator.clipboard.writeText = async () => { throw new DOMException('Denied', 'NotAllowedError'); };
  state.copyWithSelection = () => false;
  await evaluateBinding(scenario.copyHandlers[0]);
  assertShareFeedback('copy-error');
  assert.equal(evaluateBinding(scenario.inertBinding), '');

  state.copyWithSelection = () => true;
  await evaluateBinding(scenario.copyHandlers[0]);
  assertShareFeedback('');
  assert.equal(state.toast, 'Ключ скопирован');
  evaluateBinding(scenario.closeHandler);

  state.copyWithSelection = () => false;
  await evaluateBinding(scenario.copyHandlers[1]);
  assertShareFeedback('');
  assert.equal(state.toast, 'Не удалось скопировать');
  assert.equal(state.toastKind, 'error');
  navigator.clipboard.writeText = writeText;
}

verify().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
