const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const ui = require('../static/js/ui-ux.js');

test('cached older SPA entry still resolves all three named chat imports', async () => {
    const original = await import('../static/js/modules/chat.js?v=2');
    const indicators = await import('../static/js/modules/chat-indicators.js');
    assert.equal(original.initializeChatIndicators, indicators.initializeChatIndicators);
    assert.equal(typeof original.mountChat, 'function');
    assert.equal(typeof original.unmountChat, 'function');
});

test('chat visitors receive a login gate and the mobile primary navigation has four entries', () => {
    assert.equal(ui.getGuestAccessCopy('chat').title, '公共聊天室需要登录教务账号');
    const html = readFileSync(new URL('../templates/index.html', 'file://' + __filename), 'utf8');
    const primary = html.match(/<nav id="mobile-bottom-nav"[\s\S]*?<\/nav>/)[0];
    assert.deepEqual(Array.from(primary.matchAll(/data-page="([^"]+)"/g), match => match[1]), ['home', 'schedule', 'grades', 'more']);
});

test('message separators use Beijing days and five-minute intervals', async () => {
    const { chatDateLabel, needsChatDate } = await import('../static/js/modules/chat.js');
    const now = Date.parse('2026-11-27T00:00:00Z');
    assert.equal(chatDateLabel('2026-11-26T15:59:00Z', now), '昨天 23:59');
    assert.equal(chatDateLabel('2026-11-26T16:01:00Z', now), '今天 00:01');
    assert.equal(needsChatDate('2026-11-26T15:59:00Z', '2026-11-26T16:01:00Z'), true);
    assert.equal(needsChatDate('2026-11-26T16:01:00Z', '2026-11-26T16:05:00Z'), false);
    assert.equal(needsChatDate('2026-11-26T16:01:00Z', '2026-11-26T16:06:00Z'), true);
});

test('toggleUiClass coerces explicit undefined force to false so first chat entry never locks', async () => {
    const { toggleUiClass } = await import('../static/js/modules/ui.js');
    const { state } = await import('../static/js/modules/store.js');
    assert.equal(state.chatSessionStale, false);

    const classes = new Set();
    const element = {
        classList: {
            toggle(name, force) {
                if (force === undefined) {
                    if (classes.has(name)) { classes.delete(name); return false; }
                    classes.add(name);
                    return true;
                }
                if (force) classes.add(name);
                else classes.delete(name);
                return Boolean(force);
            },
        },
    };
    toggleUiClass(element, 'is-access-locked', undefined);
    assert.equal(classes.has('is-access-locked'), false);
    toggleUiClass(element, 'is-access-locked', true);
    assert.equal(classes.has('is-access-locked'), true);
    toggleUiClass(element, 'is-access-locked', false);
    assert.equal(classes.has('is-access-locked'), false);
});

test('mobile keyboard state hides bottom nav on focus/Android resize and restores when dismissed', async () => {
    const { computeMobileKeyboardState, isGroupedMessage } = await import('../static/js/modules/chat.js');

    // Focusing input immediately hides bottom nav even before viewport animation finishes
    assert.equal(computeMobileKeyboardState({
        viewportHeight: 844, innerHeight: 844, baseHeight: 844, inputFocused: true, hadHeightShrink: false,
    }).keyboardOpen, true);

    // Android Chrome / WeChat shrinks both innerHeight and visualViewport.height together
    const androidOpen = computeMobileKeyboardState({
        viewportHeight: 520, innerHeight: 520, baseHeight: 844, inputFocused: true, hadHeightShrink: false,
    });
    assert.equal(androidOpen.keyboardOpen, true);
    assert.equal(androidOpen.heightShrunk, true);

    // System back/hide keyboard restores height even if input remains focused
    const dismissed = computeMobileKeyboardState({
        viewportHeight: 844, innerHeight: 844, baseHeight: 844, inputFocused: true, hadHeightShrink: true,
    });
    assert.equal(dismissed.keyboardOpen, false);

    // Consecutive messages by the same sender within 2 minutes are grouped
    const a = { status: 'normal', is_own: false, author: { role: 'user', display_name: '24级 同学#1234' }, create_time: '2026-11-27T06:00:00Z' };
    const b = { status: 'normal', is_own: false, author: { role: 'user', display_name: '24级 同学#1234' }, create_time: '2026-11-27T06:01:30Z' };
    const c = { status: 'normal', is_own: false, author: { role: 'user', display_name: '24级 同学#1234' }, create_time: '2026-11-27T06:04:00Z' };
    assert.equal(isGroupedMessage(a, b), true);
    assert.equal(isGroupedMessage(b, c), false);
});
