const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { readAppSource } = require('./helpers/app-source');
const { installApi } = require('./helpers/browser-api');

function createMockElement(tag, id = '') {
    const listeners = new Map();
    const attrs = new Map();
    const el = {
        tagName: tag.toUpperCase(),
        id,
        type: '',
        name: '',
        value: '',
        checked: false,
        disabled: false,
        hidden: false,
        textContent: '',
        innerHTML: '',
        className: '',
        dataset: {},
        style: {},
        children: [],
        parentElement: null,
        isConnected: true,
        classList: {
            add() {},
            remove() {},
            toggle() {},
            contains() { return false; },
        },
        setAttribute(name, val) {
            attrs.set(name, String(val));
            if (name === 'id') el.id = String(val);
            if (name.startsWith('data-')) {
                const key = name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
                el.dataset[key] = String(val);
            }
        },
        getAttribute(name) {
            if (name.startsWith('data-')) {
                const key = name.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
                if (key in el.dataset) return el.dataset[key];
            }
            return attrs.has(name) ? attrs.get(name) : null;
        },
        removeAttribute(name) {
            attrs.delete(name);
        },
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, new Set());
            listeners.get(type).add(fn);
        },
        removeEventListener(type, fn) {
            listeners.get(type)?.delete(fn);
        },
        dispatchEvent(event) {
            const evt = event || {};
            if (!evt.target) evt.target = el;
            evt.preventDefault ||= () => { evt.defaultPrevented = true; };
            evt.stopPropagation ||= () => { evt.stopped = true; };
            for (const fn of [...(listeners.get(evt.type) || [])]) fn(evt);
            return !evt.defaultPrevented;
        },
        append(...nodes) {
            for (const node of nodes) {
                node.parentElement = el;
                el.children.push(node);
            }
        },
        replaceChildren(...nodes) {
            el.children = [];
            el.append(...nodes);
        },
        closest(selector) {
            let cur = el;
            while (cur) {
                if (selector === '[data-grade-alerts-action]' && cur.dataset.gradeAlertsAction) return cur;
                cur = cur.parentElement;
            }
            return null;
        },
        focus() {
            el._focusedCount = (el._focusedCount || 0) + 1;
        },
        _focusedCount: 0,
    };
    return el;
}

function collectText(node) {
    if (!node || node.hidden) return '';
    const parts = [];
    if (node.textContent) parts.push(node.textContent);
    for (const child of node.children || []) {
        const text = collectText(child);
        if (text) parts.push(text);
    }
    return parts.join(' ').trim();
}

function createGradeAlertsHarness({ withMemberPage = true, csrfMeta = 'csrf-meta-token-123' } = {}) {
    const nodes = new Map();
    const ids = [
        'grade-alerts-entry',
        'grade-alerts-heading',
        'grade-alerts-badge',
        'grade-alerts-desc',
        'grade-alerts-meta',
        'grade-alerts-summary-actions',
        'grade-alerts-toggle',
        'grade-alerts-feedback',
        'grade-alerts-panel',
        'grade-alerts-panel-title',
        'grade-alerts-panel-note',
        'grade-alerts-form',
        'grade-alerts-email',
        'grade-alerts-email-error',
        'grade-alerts-send-code',
        'grade-alerts-code',
        'grade-alerts-code-error',
        'grade-alerts-include-scores',
        'grade-alerts-consent',
        'grade-alerts-consent-error',
        'grade-alerts-form-error',
        'grade-alerts-submit',
        'grade-alerts-cancel',
        'grade-alerts-disable-zone',
        'grade-alerts-disable-row',
        'grade-alerts-disable-trigger',
        'grade-alerts-disable-confirm-box',
        'grade-alerts-disable-confirm',
        'grade-alerts-disable-cancel',
        'grades-content',
        'grades-overview',
        'grades-result',
        'grades-result-title',
        'grades-result-description',
        'grades-page-title',
        'grades-kpi-semester',
        'grades-kpi-gpa',
        'grades-kpi-credits',
        'grades-kpi-failed',
        'grades-gpa-note',
    ];
    for (const id of ids) {
        const tag = id.includes('email') || id.includes('code') || id.includes('include') || id.includes('consent')
            ? 'input'
            : id.includes('form') ? 'form' : 'div';
        nodes.set(id, createMockElement(tag, id));
    }
    if (withMemberPage) nodes.set('page-member', createMockElement('div', 'page-member'));
    nodes.get('grade-alerts-entry').dataset.gradeAlertsRoot = '';
    nodes.get('grade-alerts-panel').hidden = true;
    nodes.get('grade-alerts-feedback').hidden = true;
    nodes.get('grade-alerts-meta').hidden = true;
    nodes.get('grade-alerts-disable-zone').hidden = true;
    nodes.get('grade-alerts-disable-confirm-box').hidden = true;

    const csrfNode = csrfMeta
        ? { getAttribute: name => (name === 'content' ? csrfMeta : null) }
        : null;

    const document = {
        activeElement: null,
        cookie: '',
        addEventListener() {},
        createElement: tag => createMockElement(tag),
        getElementById(id) {
            if (id === 'page-member' && !withMemberPage) return null;
            return nodes.get(id) || null;
        },
        querySelector(selector) {
            if (selector === '[data-grade-alerts-root]') return nodes.get('grade-alerts-entry');
            if (selector.includes('csrf-token')) return csrfNode;
            return null;
        },
        querySelectorAll() { return []; },
    };

    const localStorage = {
        getItem(key) { return key === 'device_id' ? 'alerts-test-device' : null; },
        setItem() {},
        removeItem() {},
    };

    const context = vm.createContext({
        document,
        localStorage,
        window: {},
        console,
        TextEncoder,
        setInterval,
        clearInterval,
        setTimeout,
        clearTimeout,
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/schedule-layout.js'), 'utf8'), context);
    installApi(context);
    vm.runInContext(readAppSource(), context);

    const shortcuts = [];
    let loginOpens = 0;
    context.openHomeShortcut = page => { shortcuts.push(page); };
    context.showLoginModal = () => { loginOpens++; };
    vm.runInContext("isGuestMode = false; currentUsername = '2415108118';", context);

    return {
        context,
        nodes,
        shortcuts,
        getLoginOpens: () => loginOpens,
        clickSummaryAction(action) {
            const container = nodes.get('grade-alerts-summary-actions');
            const btn = container.children.find(child => child.dataset.gradeAlertsAction === action);
            assert.ok(btn, `expected summary button for action "${action}"`);
            container.dispatchEvent({ type: 'click', target: btn });
            return btn;
        },
    };
}

test('template and grade-alerts module contain zero middots and never pre-check consent or include_scores', () => {
    const html = fs.readFileSync(path.join(__dirname, '../templates/index.html'), 'utf8');
    const js = fs.readFileSync(path.join(__dirname, '../static/js/modules/grade-alerts.js'), 'utf8');
    const css = fs.readFileSync(path.join(__dirname, '../static/css/grades.css'), 'utf8');

    const sectionMatch = html.match(/<section id="grade-alerts-entry"[\s\S]*?<\/section>/);
    assert.ok(sectionMatch, 'grade-alerts-entry section must exist in templates/index.html');
    const sectionHtml = sectionMatch[0];

    assert.doesNotMatch(sectionHtml, /\u00b7/, 'grade alerts template must not contain middot');
    assert.doesNotMatch(css, /\u00b7/, 'grades.css must not contain middot');
    assert.doesNotMatch(js, /['"`][^'"`]*\u00b7[^'"`]*['"`]/, 'grade-alerts.js copy must not contain middot');
    assert.doesNotMatch(sectionHtml, /id="grade-alerts-consent"[^>]*checked/i, 'consent checkbox must not be pre-checked');
    assert.doesNotMatch(sectionHtml, /id="grade-alerts-include-scores"[^>]*checked/i, 'include_scores checkbox must default unchecked');
});

test('all eight backend states and load error render status-first copy, masked email, last checked time and actions', async () => {
    const cases = [
        {
            payload: { ok: true, state: 'off', masked_email: null, last_checked_at: null, include_scores: false, message: '' },
            badge: '未开启',
            actions: ['toggle'],
        },
        {
            payload: { ok: true, state: 'active', masked_email: 'ab***@example.com', last_checked_at: '2026-12-23T06:30:00Z', include_scores: false, message: '' },
            badge: '已开启',
            actions: ['toggle'],
            expectMeta: ['ab***@example.com', '仅提示出分', '2026-12-23 14:30'],
        },
        {
            payload: { ok: true, state: 'paused', masked_email: 'ab***@example.com', last_checked_at: '2026-12-23 09:05:00', include_scores: true, message: '连续登录失败已暂停' },
            badge: '已暂停',
            actions: ['toggle'],
            expectMeta: ['ab***@example.com', '含具体分数', '2026-12-23 09:05'],
        },
        {
            payload: { ok: true, state: 'expired', masked_email: 'ab***@example.com', last_checked_at: null, include_scores: false, message: '会员已到期' },
            badge: '已到期',
            actions: ['member', 'toggle'],
            expectMeta: ['ab***@example.com'],
        },
        {
            payload: { ok: true, state: 'relogin', masked_email: 'ab***@example.com', last_checked_at: null, include_scores: false, message: '教务会话失效' },
            badge: '需重新登录',
            actions: ['login', 'retry'],
        },
        {
            payload: { ok: true, state: 'unbound', masked_email: null, last_checked_at: null, include_scores: false, message: '请先绑定账号' },
            badge: '未绑定账号',
            actions: ['login', 'retry'],
        },
        {
            payload: { ok: true, state: 'nonmember', masked_email: null, last_checked_at: null, include_scores: false, message: '需要会员' },
            badge: '会员专享',
            actions: ['member', 'retry'],
        },
        {
            payload: { ok: false, state: 'unavailable', masked_email: null, last_checked_at: null, include_scores: false, message: '邮件服务维护中' },
            badge: '暂不可用',
            actions: ['retry'],
        },
    ];

    for (const item of cases) {
        const harness = createGradeAlertsHarness();
        harness.context.fetch = async url => {
            assert.equal(url, '/api/grade-alerts');
            return { json: async () => item.payload };
        };
        harness.context.mountGradeAlerts();
        await new Promise(resolve => setTimeout(resolve, 15));

        assert.equal(harness.nodes.get('grade-alerts-badge').textContent, item.badge);
        assert.equal(harness.nodes.get('grade-alerts-panel').hidden, true, `${item.payload.state} should stay collapsed initially`);
        const renderedActions = harness.nodes.get('grade-alerts-summary-actions').children
            .map(child => child.dataset.gradeAlertsAction);
        assert.deepEqual(renderedActions, item.actions, `actions for ${item.payload.state}`);

        const metaText = collectText(harness.nodes.get('grade-alerts-meta'));
        assert.doesNotMatch(metaText, /\u00b7/);
        for (const snippet of item.expectMeta || []) {
            assert.match(metaText, new RegExp(snippet.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')));
        }
        harness.context.unmountGradeAlerts();
    }
});

test('send-code cooldown, consent guard, enable, rebind, disable and re-GET contract with auth and CSRF headers', async () => {
    const harness = createGradeAlertsHarness({ csrfMeta: 'test-csrf-abc' });
    const requests = [];
    let currentServerState = {
        ok: true,
        state: 'off',
        masked_email: '',
        last_checked_at: null,
        include_scores: false,
        message: '',
    };

    harness.context.fetch = async (url, options = {}) => {
        const method = (options.method || 'GET').toUpperCase();
        const headers = options.headers ? Object.fromEntries(new Headers(options.headers).entries()) : {};
        const body = options.body ? JSON.parse(options.body) : null;
        requests.push({ url, method, headers, body });

        if (url === '/api/grade-alerts' && method === 'GET') {
            return { json: async () => ({ ...currentServerState }) };
        }
        if (url === '/api/grade-alerts/send-code' && method === 'POST') {
            return { json: async () => ({ ok: true, message: '验证码已发送到邮箱', cooldown_seconds: 2 }) };
        }
        if (url === '/api/grade-alerts/enable' && method === 'POST') {
            currentServerState = {
                ok: true,
                state: 'active',
                masked_email: body.email.replace(/^(.{2}).+(@.+)$/, '$1***$2'),
                last_checked_at: '2026-12-23T08:00:00Z',
                include_scores: Boolean(body.include_scores),
                message: '',
            };
            return { json: async () => ({ ok: true, message: '提醒设置已生效' }) };
        }
        if (url === '/api/grade-alerts/disable' && method === 'POST') {
            currentServerState = {
                ok: true,
                state: 'off',
                masked_email: '',
                last_checked_at: null,
                include_scores: false,
                message: '',
            };
            return { json: async () => ({ ok: true, message: '提醒已关闭' }) };
        }
        throw new Error(`unexpected ${method} ${url}`);
    };

    harness.context.mountGradeAlerts();
    await new Promise(resolve => setTimeout(resolve, 15));
    assert.equal(harness.nodes.get('grade-alerts-badge').textContent, '未开启');

    // Expand setup panel on demand
    harness.clickSummaryAction('toggle');
    assert.equal(harness.nodes.get('grade-alerts-panel').hidden, false);
    assert.equal(harness.nodes.get('grade-alerts-consent').checked, false);
    assert.equal(harness.nodes.get('grade-alerts-include-scores').checked, false);

    // Invalid email is rejected without calling API
    harness.nodes.get('grade-alerts-email').value = 'bad-email';
    await harness.context.gradeAlertsSendCode();
    assert.equal(harness.nodes.get('grade-alerts-email-error').hidden, false);
    assert.equal(requests.filter(r => r.url.endsWith('/send-code')).length, 0);

    // Valid email sends code with X-Device-ID and X-CSRF-Token, starts cooldown, triggers re-GET without wiping form
    harness.nodes.get('grade-alerts-email').value = 'student@example.com';
    await harness.context.gradeAlertsSendCode();
    await new Promise(resolve => setTimeout(resolve, 20));

    const sendReq = requests.find(r => r.url === '/api/grade-alerts/send-code');
    assert.ok(sendReq);
    assert.deepEqual(sendReq.body, { email: 'student@example.com' });
    assert.equal(sendReq.headers['x-device-id'], 'alerts-test-device');
    assert.equal(sendReq.headers['x-csrf-token'], 'test-csrf-abc');
    assert.equal(harness.nodes.get('grade-alerts-send-code').disabled, true);
    assert.match(harness.nodes.get('grade-alerts-send-code').textContent, /秒后重发/);
    assert.equal(harness.nodes.get('grade-alerts-panel').hidden, false, 're-GET after send-code keeps panel open');
    assert.equal(harness.nodes.get('grade-alerts-email').value, 'student@example.com');

    // Submitting without explicit consent is blocked
    harness.nodes.get('grade-alerts-code').value = '123456';
    await harness.context.gradeAlertsSubmitEnable();
    assert.equal(harness.nodes.get('grade-alerts-consent-error').hidden, false);
    assert.equal(requests.filter(r => r.url.endsWith('/enable')).length, 0);

    // Check consent, leave include_scores unchecked (default notify-only), submit enable
    harness.nodes.get('grade-alerts-consent').checked = true;
    await harness.context.gradeAlertsSubmitEnable();
    await new Promise(resolve => setTimeout(resolve, 20));

    const enableReqs = requests.filter(r => r.url === '/api/grade-alerts/enable');
    assert.equal(enableReqs.length, 1);
    assert.deepEqual(enableReqs[0].body, {
        email: 'student@example.com',
        code: '123456',
        consent: true,
        include_scores: false,
    });
    assert.equal(harness.nodes.get('grade-alerts-panel').hidden, true);
    assert.equal(harness.nodes.get('grade-alerts-badge').textContent, '已开启');
    assert.match(collectText(harness.nodes.get('grade-alerts-meta')), /st\*\*\*@example\.com/);
    assert.match(collectText(harness.nodes.get('grade-alerts-meta')), /仅提示出分/);

    // Rebind flow: open panel again -> consent MUST start unchecked again -> update email + include_scores: true
    harness.clickSummaryAction('toggle');
    assert.equal(harness.nodes.get('grade-alerts-consent').checked, false, 'consent must reset unchecked on rebind');
    harness.nodes.get('grade-alerts-email').value = 'newmail@example.com';
    harness.nodes.get('grade-alerts-code').value = '654321';
    harness.nodes.get('grade-alerts-include-scores').checked = true;
    harness.nodes.get('grade-alerts-consent').checked = true;
    await harness.context.gradeAlertsSubmitEnable();
    await new Promise(resolve => setTimeout(resolve, 20));

    const rebindReq = requests.filter(r => r.url === '/api/grade-alerts/enable')[1];
    assert.deepEqual(rebindReq.body, {
        email: 'newmail@example.com',
        code: '654321',
        consent: true,
        include_scores: true,
    });
    assert.match(collectText(harness.nodes.get('grade-alerts-meta')), /ne\*\*\*@example\.com/);
    assert.match(collectText(harness.nodes.get('grade-alerts-meta')), /含具体分数/);

    // Disable flow: open panel -> confirm -> POST /disable {} -> re-GET -> off
    harness.clickSummaryAction('toggle');
    harness.nodes.get('grade-alerts-disable-trigger').dispatchEvent({ type: 'click' });
    assert.equal(harness.nodes.get('grade-alerts-disable-confirm-box').hidden, false);
    await harness.context.gradeAlertsConfirmDisable();
    await new Promise(resolve => setTimeout(resolve, 20));

    const disableReq = requests.find(r => r.url === '/api/grade-alerts/disable');
    assert.ok(disableReq);
    assert.deepEqual(disableReq.body, {});
    assert.equal(disableReq.headers['x-csrf-token'], 'test-csrf-abc');
    assert.equal(harness.nodes.get('grade-alerts-badge').textContent, '未开启');
    assert.equal(harness.nodes.get('grade-alerts-panel').hidden, true);
    assert.equal(requests[requests.length - 1].method, 'GET');
    assert.equal(requests[requests.length - 1].url, '/api/grade-alerts');

    harness.context.unmountGradeAlerts();
});

test('error recovery, guidance navigation, and failure isolation from ordinary grade queries', async () => {
    const harness = createGradeAlertsHarness();
    let failAlerts = true;

    harness.context.fetch = async url => {
        if (url === '/api/grade-alerts') {
            if (failAlerts) {
                return { status: 503, ok: false, json: async () => ({ ok: false, message: '提醒服务暂时繁忙' }) };
            }
            return { json: async () => ({ ok: true, state: 'nonmember', masked_email: '', last_checked_at: null, include_scores: false, message: '请先开通会员' }) };
        }
        if (url.endsWith('/api/grades/latest_summary')) {
            return { json: async () => ({ success: true, semester: '2026-2027学年第一学期', passed: [{ course: '编译原理', credit: '3', score: '91' }], failed: { current: [], past: [] } }) };
        }
        if (url.endsWith('/api/grades/gpa')) {
            return { json: async () => ({ success: true, gpa: { '学分绩点': '3.88', '学期绩点明细': [{ '学年学期': '2026-2027学年第一学期', '学分绩点': '3.88' }] } }) };
        }
        if (url.endsWith('/api/grades/latest_makeup')) {
            return { json: async () => ({ success: true, latest_session: null, latest_published: null }) };
        }
        if (url.endsWith('/api/member/status')) {
            return { json: async () => ({ success: true, data: { is_member: true } }) };
        }
        throw new Error(`unexpected ${url}`);
    };

    harness.context.mountGrades();
    await new Promise(resolve => setTimeout(resolve, 25));

    // Grade alerts failed, but ordinary grades dashboard loaded normally!
    assert.equal(harness.nodes.get('grade-alerts-badge').textContent, '获取失败');
    assert.match(harness.nodes.get('grade-alerts-desc').textContent, /提醒服务暂时繁忙/);
    assert.match(harness.nodes.get('grades-content').innerHTML, /编译原理/);
    assert.equal(harness.nodes.get('grades-kpi-gpa').textContent, '3.88');

    // Retry recovers grade alerts to nonmember and member CTA navigates cleanly
    failAlerts = false;
    harness.clickSummaryAction('retry');
    await new Promise(resolve => setTimeout(resolve, 20));
    assert.equal(harness.nodes.get('grade-alerts-badge').textContent, '会员专享');
    harness.clickSummaryAction('member');
    assert.deepEqual(harness.shortcuts, ['member']);

    // Unbound / relogin CTA invokes login modal
    harness.context.fetch = async () => ({
        json: async () => ({ ok: true, state: 'unbound', masked_email: '', last_checked_at: null, include_scores: false, message: '需先绑定账号' }),
    });
    await harness.context.refreshGradeAlerts();
    harness.clickSummaryAction('login');
    assert.equal(harness.getLoginOpens(), 1);

    harness.context.unmountGrades();
});

test('enable error preserves user input and account switch clears form and cooldown', async () => {
    const harness = createGradeAlertsHarness();
    harness.context.fetch = async (url, options = {}) => {
        if (url === '/api/grade-alerts') {
            return { json: async () => ({ ok: true, state: 'off', masked_email: '', last_checked_at: null, include_scores: false, message: '' }) };
        }
        if (url === '/api/grade-alerts/send-code') {
            return { json: async () => ({ ok: true, message: '已发送', cooldown_seconds: 30 }) };
        }
        if (url === '/api/grade-alerts/enable') {
            return { status: 400, ok: false, json: async () => ({ ok: false, message: '验证码错误或已过期' }) };
        }
        throw new Error(`unexpected ${options.method || 'GET'} ${url}`);
    };

    harness.context.mountGradeAlerts();
    await new Promise(resolve => setTimeout(resolve, 15));
    harness.clickSummaryAction('toggle');

    harness.nodes.get('grade-alerts-email').value = 'keepme@example.com';
    await harness.context.gradeAlertsSendCode();
    harness.nodes.get('grade-alerts-code').value = '999999';
    harness.nodes.get('grade-alerts-include-scores').checked = true;
    harness.nodes.get('grade-alerts-consent').checked = true;
    await harness.context.gradeAlertsSubmitEnable();

    // Error keeps inputs intact for retry
    assert.match(harness.nodes.get('grade-alerts-form-error').textContent, /验证码错误或已过期/);
    assert.equal(harness.nodes.get('grade-alerts-email').value, 'keepme@example.com');
    assert.equal(harness.nodes.get('grade-alerts-code').value, '999999');
    assert.equal(harness.nodes.get('grade-alerts-include-scores').checked, true);

    // Account switch resets draft and cooldown
    harness.context.resetGradeAlertsForAccountSwitch();
    assert.equal(harness.nodes.get('grade-alerts-email').value, '');
    assert.equal(harness.nodes.get('grade-alerts-code').value, '');
    assert.equal(harness.nodes.get('grade-alerts-consent').checked, false);
    assert.equal(harness.nodes.get('grade-alerts-send-code').disabled, false);

    harness.context.unmountGradeAlerts();
});
