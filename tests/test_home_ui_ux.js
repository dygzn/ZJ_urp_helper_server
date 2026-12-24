const { readAppSource } = require('./helpers/app-source');
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.resolve(__dirname, '..');
const indexHtml = fs.readFileSync(path.join(root, 'templates/index.html'), 'utf8');
const styleCss = fs.readFileSync(path.join(root, 'static/css/style.css'), 'utf8');
const appearanceCss = fs.readFileSync(path.join(root, 'static/css/appearance.css'), 'utf8');
const homeToolsCss = fs.readFileSync(path.join(root, 'static/css/home-tools.css'), 'utf8');
const appearanceJs = fs.readFileSync(path.join(root, 'static/js/appearance.js'), 'utf8');

function createClassList(initial = []) {
    const set = new Set(initial);
    return {
        add: (...names) => names.forEach(n => set.add(n)),
        remove: (...names) => names.forEach(n => set.delete(n)),
        toggle: (name, force) => {
            if (force === undefined) {
                if (set.has(name)) { set.delete(name); return false; }
                set.add(name); return true;
            }
            if (force) set.add(name); else set.delete(name);
            return Boolean(force);
        },
        contains: name => set.has(name),
    };
}

function createMockElement(tag = 'div', id = '') {
    const attrs = new Map();
    const listeners = new Map();
    return {
        tagName: tag.toUpperCase(),
        id,
        hidden: false,
        disabled: false,
        value: '',
        type: '',
        textContent: '',
        innerHTML: '',
        className: '',
        dataset: {},
        children: [],
        classList: createClassList(),
        setAttribute(k, v) { attrs.set(k, String(v)); },
        getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
        removeAttribute(k) { attrs.delete(k); },
        hasAttribute(k) { return attrs.has(k); },
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(fn);
        },
        dispatchEvent(event) {
            for (const fn of (listeners.get(event.type) || [])) fn(event);
        },
        appendChild(child) { this.children.push(child); return child; },
        prepend(child) { this.children.unshift(child); return child; },
        focus() { this._focused = true; },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        contains(node) { return node === this || this.children.includes(node); },
    };
}

test('H3/H2/L1: index.html enforces single-h1 semantics, DOM tab order, screen-reader order, and accurate copy', () => {
    // Heading semantics & landmarks
    assert.match(indexHtml, /<p id="page-title"[^>]*>首页<\/p>/);
    assert.match(indexHtml, /<h1 id="home-page-heading">课务概览<\/h1>/);
    assert.match(indexHtml, /<main class="login-card" aria-labelledby="login-modal-title">/);
    assert.match(indexHtml, /<h1 id="login-modal-title" tabindex="-1">登录教务账号<\/h1>/);
    assert.doesNotMatch(indexHtml, /<h1 id="page-title"/);

    // Header DOM order: announcement-trigger precedes header-ad-slot; header-account-menu exists
    const headerStart = indexHtml.indexOf('<header class="header">');
    const headerEnd = indexHtml.indexOf('</header>', headerStart);
    const headerBlock = indexHtml.slice(headerStart, headerEnd);
    assert.ok(headerBlock.includes('id="header-account-menu"'));
    assert.ok(headerBlock.indexOf('id="header-account-menu"') < headerBlock.indexOf('id="announcement-trigger"'));
    assert.ok(headerBlock.indexOf('id="announcement-trigger"') < headerBlock.indexOf('id="header-ad-slot"'));

    // H2: Login wechat_tip is after </form> so submit button stays above fold
    const loginStart = indexHtml.indexOf('id="login-modal"');
    const loginEnd = indexHtml.indexOf('</main>', loginStart);
    const loginBlock = indexHtml.slice(loginStart, loginEnd);
    assert.ok(loginBlock.indexOf('</form>') < loginBlock.indexOf('{{ wechat_tip() }}'));

    // H2: Home removes duplicate member link in tools header and groups bottom promos
    const homeStart = indexHtml.indexOf('id="page-home"');
    const homeEnd = indexHtml.indexOf('{% if chat_enabled | default(false) %}\n            <div id="page-chat"', homeStart);
    const homeBlock = indexHtml.slice(homeStart, homeEnd);
    assert.doesNotMatch(homeBlock, /class="home-group-link"/);
    assert.match(homeBlock, /<div class="home-quick-promos">[\s\S]*data-home-install[\s\S]*id="miniapp-notice"/);

    // H3: Feature card DOM places <strong> before .home-feature-badge for screen readers
    for (const card of homeBlock.matchAll(/<button type="button" class="home-feature-card"[\s\S]*?<\/button>/g)) {
        const html = card[0];
        const strongIdx = html.indexOf('<strong>');
        const badgeIdx = html.indexOf('class="home-feature-badge"');
        assert.ok(strongIdx > 0 && badgeIdx > strongIdx, 'feature title must precede badge in DOM');
    }

    // L1: Copy accuracy & terminology consistency
    assert.match(indexHtml, /\('历年课表'/);
    assert.doesNotMatch(indexHtml, /\('教务查询'/);
    assert.match(indexHtml, /data-install>如何用浏览器打开<\/button>/);
    assert.match(indexHtml, /<span class="tablet-only">URP 教务助手<\/span>/);
    assert.match(homeBlock, /<strong>成绩查询<\/strong>/);
    assert.match(homeBlock, /<strong>教学评估<\/strong>/);
});

test('H1/H3/M4: CSS fixes header-ad overlap/popover/tokens, appearance insertion, and 360px CTA', () => {
    // H1: Header ad zero overlap + floating popover + semantic tokens
    assert.match(styleCss, /\.header-ad-options\s*\{[^}]*right:\s*48px;/);
    assert.match(styleCss, /\.header-ad-close\s*\{[^}]*right:\s*2px;/);
    assert.match(styleCss, /\.header-ad-detail\s*\{[^}]*position:\s*absolute;/);
    const adCssSegment = styleCss.slice(styleCss.indexOf('.header-ad-card {'), styleCss.indexOf('.login-status-indicator {'));
    assert.doesNotMatch(adCssSegment, /rgba\(0,\s*122,\s*255/i);

    // H3: Appearance trigger inserted before header-account-menu without flex order hack
    assert.match(appearanceJs, /createTrigger\(document\.querySelector\('\.header'\),\s*'appearance-trigger-header',\s*'#header-account-menu,\s*#announcement-trigger'\)/);
    assert.doesNotMatch(appearanceCss, /appearance-trigger-header\s*\{[^}]*order:/);

    // M4: 360px full-width member CTA rule present in home-tools.css
    assert.match(homeToolsCss, /@media\s*\(max-width:\s*360px\)\s*\{[^}]*\.home-member-cta\s*\{\s*width:\s*100%;/);
});

test('H1: ad.js collapses #header-ad-slot on dismiss and restores via low-noise triggers', () => {
    const slot = createMockElement('div', 'header-ad-slot');
    const card = createMockElement('div', 'header-ad-card');
    const detail = createMockElement('div', 'header-ad-detail');
    const optionsBtn = createMockElement('button', '');
    const restoreBtn = createMockElement('button', 'header-ad-restore');
    const desktopRestore = createMockElement('button', 'desktop-ad-restore');
    const moreRestore = createMockElement('button', 'more-ad-restore');
    const toastRegion = createMockElement('div', 'ui-toast-region');
    toastRegion.replaceChildren = function() { this.children = []; };
    const storageMap = () => {
        const m = new Map();
        return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) };
    };
    const elements = {
        'header-ad-slot': slot, 'header-ad-card': card, 'header-ad-detail': detail,
        'header-ad-restore': restoreBtn, 'desktop-ad-restore': desktopRestore,
        'more-ad-restore': moreRestore, 'ui-toast-region': toastRegion,
    };
    const document = {
        addEventListener() {},
        removeEventListener() {},
        getElementById: id => elements[id] || null,
        querySelector: sel => sel === '.header-ad-options' ? optionsBtn : null,
        createElement: tag => createMockElement(tag),
    };
    const context = vm.createContext({
        document, window: { setTimeout: () => 1 }, console, TextEncoder,
        localStorage: storageMap(), sessionStorage: storageMap(),
        setTimeout: () => 1, clearTimeout() {},
        fetch: async () => ({ ok: true, json: async () => ({ success: true }) }),
    });
    vm.runInContext(readAppSource(), context);

    context.renderHeaderAd();
    assert.equal(slot.hidden, false);
    assert.equal(desktopRestore.hidden, true);
    assert.equal(moreRestore.hidden, true);

    context.handleHeaderAdAction('dismiss');
    assert.equal(slot.hidden, true, 'dismissing ad must hide #header-ad-slot to reclaim header height');
    assert.equal(restoreBtn.hidden, true);
    assert.equal(desktopRestore.hidden, false);
    assert.equal(moreRestore.hidden, false);

    context.handleHeaderAdAction('restore');
    assert.equal(slot.hidden, false);
    assert.equal(desktopRestore.hidden, true);
    assert.equal(moreRestore.hidden, true);
});

test('M2: refreshUrgentEvent reports local-cache receipt on success, never on error, and renders clickable cards + stale actions', async () => {
    const content = createMockElement('div', 'urgent-content');
    const examSection = createMockElement('section', 'home-exams');
    const examList = createMockElement('ol', 'home-exams-list');
    const today = createMockElement('time', 'home-today-date');
    const status = createMockElement('p', 'home-refresh-status');
    const followup = createMockElement('div', 'home-followup');
    const source = createMockElement('div', 'home-source');
    const refreshBtn = createMockElement('button', '');
    const refreshSpan = createMockElement('span', '');
    refreshBtn.querySelector = () => refreshSpan;

    const elements = {
        'urgent-content': content, 'home-exams': examSection, 'home-exams-list': examList,
        'home-today-date': today, 'home-refresh-status': status,
        'home-followup': followup, 'home-source': source,
    };
    const document = {
        addEventListener() {},
        removeEventListener() {},
        getElementById: id => elements[id] || null,
        querySelector: sel => sel === '#page-home .refresh-btn' ? refreshBtn : null,
        querySelectorAll: () => [],
        createElement: tag => createMockElement(tag),
    };
    let nextResponse = {
        success: true,
        event: {
            current_week: 12,
            schedule_cached_at: '2026-09-30 08:15:00',
            exams_cached_at: '2026-09-30 08:15:00',
            schedule_cache_stale: false,
            exams_cache_stale: false,
            current: { title: '操作系统', location: '教三402', time: '14:00-15:40', remaining: 20 },
            upcoming_label: '今日后续课程',
            upcoming: [{ status: 'upcoming', time: '19:00-20:40', title: '英语', location: '外语305' }],
            upcoming_exams: [{ title: '数据结构', time: '2026-09-30 19:00-21:00', location: '教一201', seat: '12' }],
        },
    };
    const context = vm.createContext({
        document, window: {}, console, TextEncoder,
        localStorage: { getItem() { return null; } },
        setInterval: () => 1, clearInterval() {},
        setTimeout: () => 1, clearTimeout() {},
        fetch: async () => ({ ok: true, json: async () => nextResponse }),
    });
    for (const file of ['schedule-layout.js', 'calendar-export.js', 'main.js']) {
        vm.runInContext(
            file === 'main.js' ? readAppSource() : fs.readFileSync(path.join(root, 'static/js', file), 'utf8'),
            context,
        );
    }
    vm.runInContext(`checkLoginStatus = () => {}; getDeviceId = () => 'dev';
        updateScheduleTimeline = () => {}; getCalendarChinaToday = () => '2026-09-30';
        currentUsername = '2023010203'; isGuestMode = false;`, context);

    // Manual refresh success shows truthful local-cache receipt
    await context.refreshUrgentEvent();
    assert.equal(status.hidden, false);
    assert.equal(status.classList.contains('is-success'), true);
    assert.match(status.textContent, /已刷新本地缓存/);
    assert.doesNotMatch(status.textContent, /教务同步成功/);
    assert.equal(refreshSpan.textContent, '已刷新');

    // Clickable event card, clickable exam trigger, and <h2> followup heading
    assert.match(content.innerHTML, /role="button" tabindex="0" data-home-shortcut="schedule"/);
    assert.match(examList.innerHTML, /<button type="button" class="home-exam-trigger"/);
    assert.match(followup.innerHTML, /^<h2>今日后续课程<\/h2>/);

    // Manual refresh failure does NOT show success receipt
    nextResponse = { success: false, message: '服务暂不可用' };
    await context.refreshUrgentEvent();
    assert.equal(status.classList.contains('is-success'), false);
    assert.doesNotMatch(status.textContent, /已刷新本地缓存/);
    assert.match(status.textContent, /刷新失败/);

    // Stale caches prepend unified actionable notice with both update actions
    nextResponse = {
        success: true,
        event: {
            current_week: 1,
            schedule_cache_stale: true,
            exams_cache_stale: true,
            current: null,
            next: null,
        },
    };
    content.children = [];
    await context.loadUrgentEvent();
    assert.equal(content.children.length, 1);
    const staleNotice = content.children[0];
    assert.match(staleNotice.className, /is-actionable/);
    const actionRow = staleNotice.children[1];
    assert.deepEqual(actionRow.children.map(b => b.textContent), ['去更新课表', '去更新考试']);
});

test('L2: login page toggles reveal aria-label and clears aria-invalid/error on input', async () => {
    const page = createMockElement('div', 'login-modal');
    const form = createMockElement('form', 'login-form');
    const reveal = createMockElement('button', 'login-reveal');
    const username = createMockElement('input', 'username');
    const password = createMockElement('input', 'password');
    password.type = 'password';
    const bind = createMockElement('input', 'bind-account');
    bind.checked = false;
    const note = createMockElement('p', 'login-session-note');
    note.textContent = '默认临时登录，最多 10 分钟，不保存密码。';
    const errorDiv = createMockElement('div', 'login-error');
    const submitBtn = createMockElement('button', '');
    submitBtn.textContent = '立即登录';
    page.querySelector = sel => sel === 'form' ? form : null;
    page.querySelectorAll = () => [];

    const elements = {
        'login-modal': page, 'login-form': form, 'login-reveal': reveal,
        'username': username, 'password': password, 'bind-account': bind,
        'login-session-note': note, 'login-error': errorDiv,
    };
    const document = {
        addEventListener() {},
        removeEventListener() {},
        getElementById: id => elements[id] || null,
        querySelector: sel => sel === '#login-form button[type="submit"]' ? submitBtn : null,
        querySelectorAll: () => [],
    };
    const context = vm.createContext({
        document, window: { addEventListener() {} }, console, TextEncoder,
        localStorage: { getItem() { return null; } },
        sessionStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
        queueMicrotask,
        fetch: async () => ({ ok: true, json: async () => ({ success: false, message: '学号或密码错误' }) }),
    });
    vm.runInContext(readAppSource(), context);
    vm.runInContext(`getDeviceId = () => 'dev';`, context);

    context.initializeLoginPage();
    assert.equal(reveal.getAttribute('aria-label'), '显示密码');
    reveal.dispatchEvent({ type: 'click' });
    assert.equal(password.type, 'text');
    assert.equal(reveal.getAttribute('aria-pressed'), 'true');
    assert.equal(reveal.getAttribute('aria-label'), '隐藏密码');
    reveal.dispatchEvent({ type: 'click' });
    assert.equal(password.type, 'password');
    assert.equal(reveal.getAttribute('aria-label'), '显示密码');

    username.value = '2023010203';
    password.value = 'bad';
    await context.handleLogin({ preventDefault() {} });
    assert.equal(errorDiv.textContent, '学号或密码错误');
    assert.equal(username.getAttribute('aria-invalid'), 'true');
    assert.equal(password.getAttribute('aria-invalid'), 'true');
    assert.equal(password.getAttribute('aria-describedby'), 'login-error');

    password.dispatchEvent({ type: 'input' });
    assert.equal(errorDiv.textContent, '');
    assert.equal(username.getAttribute('aria-invalid'), null);
    assert.equal(password.getAttribute('aria-invalid'), null);
    assert.equal(password.getAttribute('aria-describedby'), null);
});
