const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../static/js/appearance.js'), 'utf8');
const snowKey = 'urp_ui_snow';

function createPage({ now = '2026-12-01T00:00:00Z', preference, storageDisabled = false, pageClass = 'urp-app' } = {}) {
    const window = new EventTarget();
    const document = new EventTarget();
    const dialog = new EventTarget();
    const toggle = new EventTarget();
    const reset = new EventTarget();
    const description = {};
    const reducedMotion = new EventTarget();
    const colorMode = new EventTarget();
    const values = new Map(preference === undefined ? [] : [[snowKey, preference]]);
    const controls = new Map([
        ['input[name="ui-snow"]', toggle],
        ['.appearance-snow-reset', reset],
        ['#appearance-snow-description', description],
        ['.appearance-close', new EventTarget()],
    ]);

    window.matchMedia = query => query.includes('reduced-motion') ? reducedMotion : colorMode;
    document.readyState = 'complete';
    document.documentElement = { dataset: {} };
    document.body = { dataset: {}, classList: { contains: value => value === pageClass }, append() {} };
    document.querySelector = document.getElementById = () => null;
    document.querySelectorAll = () => [];
    document.createElement = () => dialog;
    dialog.querySelector = selector => controls.get(selector);
    dialog.setAttribute = () => {};
    toggle.focus = () => { document.activeElement = toggle; };

    function checkStorage() {
        if (storageDisabled) throw new Error('storage unavailable');
    }
    const localStorage = {
        getItem(key) { checkStorage(); return values.get(key) ?? null; },
        setItem(key, value) { checkStorage(); values.set(key, value); },
        removeItem(key) { checkStorage(); values.delete(key); },
    };
    let midnight;
    window.setTimeout = (fn, delay) => { midnight = { fn, delay }; };
    window.clearTimeout = () => { midnight = undefined; };
    const DateImpl = class extends Date { static now() { return Date.parse(now); } };
    vm.runInNewContext(source, { window, document, localStorage, Date: DateImpl });

    return {
        values, document, dialog, toggle, reset, description,
        get mode() { return document.documentElement.dataset.uiSnow; },
        get timer() { return midnight; },
        advanceTo: date => { now = date; },
        setSnow(next) {
            toggle.checked = next;
            toggle.dispatchEvent(new Event('change'));
        },
        syncTab(key, storageArea = localStorage) {
            window.dispatchEvent(Object.assign(new Event('storage'), { key, storageArea }));
        },
        reduceMotion() {
            reducedMotion.matches = true;
            reducedMotion.dispatchEvent(new Event('change'));
        },
    };
}

test('飘雪以北京时间判定冬季，且不保存季节默认值', () => {
    const boundaries = [
        ['2026-11-30T15:59:59Z', 'off'],
        ['2026-11-30T16:00:00Z', 'on'],
        ['2026-12-31T16:00:00Z', 'on'],
        ['2027-02-28T15:59:59Z', 'on'],
        ['2027-02-28T16:00:00Z', 'off'],
    ];
    for (const [now, expected] of boundaries) {
        const page = createPage({ now });
        assert.equal(page.mode, expected, now);
        assert.equal(page.toggle.checked, expected === 'on', now);
        assert.equal(page.reset.hidden, true);
        assert.equal(page.values.has(snowKey), false);
    }
});

test('保持打开的页面在北京时间午夜切换季节，手动选择后停止定时检查', () => {
    const page = createPage({ now: '2028-02-29T15:59:59Z' });
    assert.equal(page.mode, 'on');
    assert.equal(page.timer.delay, 1000);
    page.advanceTo('2028-02-29T16:00:00Z');
    page.timer.fn();
    assert.equal(page.mode, 'off');
    page.setSnow(true);
    assert.equal(page.timer, undefined);
});

test('手动开关持久化，恢复自动时将焦点交还开关', () => {
    const page = createPage();
    page.setSnow(false);
    assert.equal(page.values.get(snowKey), 'off');
    assert.equal(page.mode, 'off');
    assert.equal(page.reset.hidden, false);
    const reloaded = createPage({ preference: page.values.get(snowKey) });
    assert.equal(reloaded.mode, 'off');
    page.document.activeElement = page.reset;
    page.reset.dispatchEvent(new Event('click'));
    assert.equal(page.values.has(snowKey), false);
    assert.equal(page.mode, 'on');
    assert.equal(page.reset.hidden, true);
    assert.equal(page.document.activeElement, page.toggle);
});

test('同源标签同步手动值和清空操作，其他存储区域的事件不影响状态', () => {
    const page = createPage({ now: '2026-08-01T00:00:00Z', preference: 'invalid' });
    assert.equal(page.mode, 'off');
    assert.equal(page.reset.hidden, true);
    page.values.set(snowKey, 'on');
    page.syncTab(snowKey, {});
    assert.equal(page.mode, 'off');
    page.syncTab(snowKey);
    assert.equal(page.mode, 'on');
    assert.equal(page.toggle.checked, true);
    page.values.clear();
    page.syncTab(null);
    assert.equal(page.mode, 'off');
    assert.equal(page.toggle.checked, false);
});

test('存储禁用时本页开关有效，恢复前台重算自动设置', () => {
    const page = createPage({ storageDisabled: true });
    page.advanceTo('2027-03-01T00:00:00Z');
    page.document.hidden = true;
    page.document.dispatchEvent(new Event('visibilitychange'));
    assert.equal(page.mode, 'on');
    page.document.hidden = false;
    page.document.dispatchEvent(new Event('visibilitychange'));
    assert.equal(page.mode, 'off');
    page.setSnow(true);
    page.document.dispatchEvent(new Event('visibilitychange'));
    assert.equal(page.mode, 'on');
    page.reset.dispatchEvent(new Event('click'));
    assert.equal(page.mode, 'off');
});

test('仅用户端展示飘雪，减少动态效果时说明暂停状态', () => {
    const admin = createPage({ pageClass: 'urp-admin' });
    assert.equal(admin.mode, undefined);
    assert.doesNotMatch(admin.dialog.innerHTML, /name="ui-snow"/);
    const page = createPage();
    assert.match(page.dialog.innerHTML, /type="checkbox" role="switch" name="ui-snow"/);
    page.reduceMotion();
    assert.match(page.description.textContent, /飘雪暂停/);
    assert.equal(page.toggle.checked, true);
});
