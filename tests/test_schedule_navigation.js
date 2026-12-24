const { readAppSource } = require('./helpers/app-source');
const { installApi } = require('./helpers/browser-api');
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

test('removed cross-major schedule has no modal, state or callable entry', () => {
    const context = vm.createContext({ document: { addEventListener() {} }, window: {}, console, TextEncoder,
        localStorage: { getItem() { return null; } } });
    vm.runInContext(readAppSource(), context);
    for (const name of ['showOtherMajorModal', 'loadOtherMajorSchedule', 'closeOtherMajorModal', 'backToMySchedule']) {
        assert.equal(vm.runInContext(`typeof ${name}`, context), 'undefined');
    }
    assert.equal(vm.runInContext("'otherMajorScheduleData' in state", context), false);
    assert.doesNotMatch(fs.readFileSync(path.join(__dirname, '../templates/index.html'), 'utf8'), /other-major-modal/);
});

test('mobile schedule keeps the update action in the menu', () => {
    let externalUpdates = 0;
    const controls = { querySelector:()=>null, append(){} };
    const week = { querySelector:()=>controls };
    const toolbar = { prepend(){} };
    const container = { querySelector:s=>s==='.schedule-toolbar'?toolbar:week, prepend(){} };
    const nodes = { 'schedule-mobile-gesture':{append(){}},
        'schedule-mobile-actions':{prepend(){externalUpdates++}}, 'update-schedule-btn':{} };
    const document = { addEventListener(){}, getElementById:id=>nodes[id]||null,
        querySelector:s=>s==='#page-schedule .schedule-container'?container:null };
    const context = vm.createContext({document,window:{},console,TextEncoder,localStorage:{getItem(){return null}}});
    vm.runInContext(readAppSource(),context);
    context.createMobileScheduleLayout()(true);
    assert.equal(externalUpdates,0);
});

test('desktop schedule puts every action including update in the more menu', () => {
    const update={id:'update-schedule-btn'}, add={id:'schedule-add-course'}, moved=[];
    const nav={children:[],querySelectorAll:()=>[]};
    const menu={querySelector:()=>({append:button=>moved.push(button)})};
    const nodes={sidebar:{querySelector:()=>nav},'desktop-navigation':{append(){}},'desktop-nav-more':menu,'schedule-more':menu};
    const document={addEventListener(){},getElementById:id=>nodes[id]||null,
        querySelector:()=>({querySelectorAll:()=>[update,add],insertBefore(){throw Error('unexpected exposed action')}})};
    const context=vm.createContext({document,window:{},console,TextEncoder,localStorage:{getItem(){return null}}});
    vm.runInContext(readAppSource(),context);
    context.createDesktopWorkspaceLayout({listen(){}})(true);
    assert.deepEqual(moved,[update,add]);
});

test('switching to an empty week hides the header message and retains the grid', async () => {
    const message = { style: {} };
    const document = { addEventListener() {}, getElementById: id => id === 'schedule-message' ? message : null };
    const context = vm.createContext({ document, window: {}, console, localStorage: { setItem() {} } });
    installApi(context);
    vm.runInContext(readAppSource(['schedule']), context);
    vm.runInContext(`
        state.cachedSchedule = { 14: [{ 课程名: '高等数学' }], 16: [] };
        state.scheduleExamsStale = true;
        currentSemesterStartValue = () => '2026-09-07';
        updateScheduleDates = () => {};
        displaySchedule = data => { window.renderedWeeks = Object.keys(data); };
    `, context);
    await context.loadSchedule(14);
    assert.match(message.textContent, /考试缓存属于旧学期/);
    assert.equal(message.style.display, 'block');
    for (const week of [15, 16]) {
        await context.loadSchedule(week);
        assert.equal(message.style.display, 'none');
        assert.equal(context.window.renderedWeeks.length, 0);
    }
});

function loadMiniProgramPage(name, handleRequest, now = Date.now, getToken = () => 'test-token') {
    const app = {
        globalData: { bindingRevision: 1 },
        beginAccountRequest: () => ({ revision: app.globalData.bindingRevision }),
        isCurrentAccountRequest: (_page, context) => context.revision === app.globalData.bindingRevision,
        acceptAccountResponse: (_page, _context, binding) => Boolean(binding),
        forgetAccountPage() {},
    };
    let page;
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../miniprogram/pages', name, 'index.js'), 'utf8'), {
        getApp: () => app,
        Page: definition => { page = definition; },
        wx: { showToast() {} },
        Date: { now },
        require: file => {
            if (file.endsWith('auth.js')) return { ensureSession: async () => {}, getToken };
            if (file.endsWith('request.js')) return handleRequest;
            return require('../miniprogram/utils/format.js');
        },
    });
    page.setData = data => Object.assign(page.data, data);
    return page;
}

test('mini program turns cached weeks locally and refreshes directly from the update response', async () => {
    let now = 0;
    const calls = [];
    const page = loadMiniProgramPage('schedule', async ({ path, data }) => {
        calls.push(path);
        if (path.endsWith('/account')) return { bound: true, username: 'student' };
        const name = path.endsWith('/update_schedule') ? '更新后的课程' : '原课程';
        return { data: { schedule: { 2: [{ 星期: 1, 课程名: name }] } } };
    }, () => now);
    await page.loadInitialSchedule();
    await page.loadWeek(2);
    assert.equal(page.data.groups[0].courses[0].courseName, '原课程');
    assert.deepEqual(calls, ['/api/wechat/account', '/api/wechat/schedule']);

    await page.refreshSchedule();
    await page.loadWeek(2);
    assert.equal(page.data.groups[0].courses[0].courseName, '更新后的课程');
    assert.equal(calls.at(-1), '/api/wechat/update_schedule');

    now += 60_000;
    await page.loadWeek(2);
    assert.equal(calls.at(-1), '/api/wechat/schedule');
    page.clearAccountData();
    assert.equal(page.data.groups.length, 0);
});

test('mini program hides stale exams until the new semester refresh succeeds', async () => {
    const page = loadMiniProgramPage('exams', async ({ path }) => {
        if (path.endsWith('/account')) return { bound: true };
        if (path.endsWith('/update_exams')) return { exams: [], cache_stale: false };
        return { exams: [{ course: '旧考试' }], cache_stale: true };
    });
    page.data.exams = [{ course: '旧考试' }];
    await page.loadExams();
    assert.equal(page.data.exams.length, 0);
    assert.match(page.data.errorMessage, /学期已变更/);
    await page.refreshExams();
    assert.equal(page.data.errorMessage, '');
});

test('mini program uses the exams returned by a successful refresh', async () => {
    const calls = [];
    const page = loadMiniProgramPage('exams', async ({ path }) => {
        calls.push(path);
        if (path.endsWith('/account')) return { bound: true };
        return { exams: [{ 考试时间: '08:30' }] };
    });
    await page.refreshExams();
    assert.deepEqual(calls, ['/api/wechat/update_exams']);
    assert.equal(page.data.exams[0].displayTime, '08:30');
});

test('mini program never uses a course snapshot issued to a different token', async () => {
    let token = 'first-token';
    const calls = [];
    const page = loadMiniProgramPage('schedule', async ({ path }) => {
        calls.push(path);
        if (path.endsWith('/account')) return { bound: true };
        const name = token === 'first-token' ? '旧账号课程' : '当前账号课程';
        return { data: { schedule: { 1: [{ 星期: 1, 课程名: name }], 2: [{ 星期: 1, 课程名: name }] } } };
    }, Date.now, () => token);

    await page.loadInitialSchedule();
    token = 'second-token';
    await page.loadWeek(2);

    assert.deepEqual(calls, ['/api/wechat/account', '/api/wechat/schedule',
        '/api/wechat/account', '/api/wechat/schedule']);
    assert.equal(page.data.groups[0].courses[0].courseName, '当前账号课程');
});

for (const [name, refresh, response] of [
    ['schedule', 'refreshSchedule', { data: { schedule: {} } }],
    ['exams', 'refreshExams', { exams: [] }],
]) {
    test(`mini program ignores a late ${name} refresh after unload`, async () => {
        let resolve;
        const page = loadMiniProgramPage(name, () => new Promise(done => { resolve = done; }));
        const pending = page[refresh]();
        page.onUnload();
        page.setData = () => assert.fail('unloaded page received the refresh result');
        resolve(response);
        await pending;
        assert.notEqual(page.hasLoaded, true);
    });
}

test('mini program a late unauthorized response cannot clear a newer login token', async () => {
    let token = 'old-token';
    let complete;
    const module = { exports: {} };
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../miniprogram/utils/request.js'), 'utf8'), {
        module,
        require: () => ({ apiBaseUrl: 'https://example.test', tokenStorageKey: 'test-token' }),
        wx: {
            getStorageSync: () => token,
            removeStorageSync: () => { token = ''; },
            request: options => { complete = options.success; },
        },
    });

    const oldRequest = assert.rejects(module.exports({ path: '/api/wechat/account' }), { statusCode: 401 });
    token = 'new-token';
    complete({ statusCode: 401, data: { code: 'WECHAT_SESSION_REQUIRED' } });
    await oldRequest;
    assert.equal(token, 'new-token');

    const currentRequest = assert.rejects(module.exports({ path: '/api/wechat/account' }), { statusCode: 401 });
    complete({ statusCode: 401 });
    await currentRequest;
    assert.equal(token, '');
});

function exportContext(fetch) {
    const context = vm.createContext({
        fetch, window: {}, console, TextEncoder,
        document: { addEventListener() {}, getElementById: () => null, querySelectorAll: () => [] },
        localStorage: { getItem: () => 'dev' },
    });
    vm.runInContext(readAppSource(), context);
    vm.runInContext(`
        getDeviceId = () => 'dev';
        currentUsername = 'A';
        rememberBoundUsername('A', { syncStorage: false });
        cachedSchedule = { 4: [{ 位置: 'A301' }] };
        cachedScheduleExams = [{ location: 'A101' }];
        currentScheduleMap.set(1, 'A301');
    `, context);
    return context;
}

test('calendar rejects an old session even when its sibling already rejected or has no JSON body', async () => {
    for (const endpoint of ['/api/schedule', '/api/exams']) {
        for (const status of [401, 409, 200]) {
            let reply;
            const context = exportContext(async (url, { headers }) => {
                assert.equal(headers['X-Account'], 'A');
                if (url !== endpoint) throw new TypeError('offline');
                return new Promise(resolve => { reply = resolve; });
            });
            await context.openCalendarExport('all');
            assert.equal(context.currentUsername, 'A');
            reply({ status, ok: status === 200, json: async () => {
                if (status !== 200) throw new SyntaxError('invalid body');
                return { success: false, requires_relogin: true };
            } });
            await new Promise(resolve => setImmediate(resolve));
            assert.equal(context.currentUsername, null);
            assert.equal(context.isGuestMode, true);
            assert.equal(context.currentScheduleMap.size, 0);
            assert.equal(context.cachedSchedule, null);
            assert.equal(context.cachedScheduleExams.length, 0);
            assert.equal(context.calendarExportData, null);
        }
    }
});

test('a delayed export body cannot invalidate a new login, including one with the same username', async () => {
    for (const next of ['A', 'B']) {
        let release;
        const context = exportContext(async () => ({
            status: 200, ok: true, json: () => new Promise(resolve => { release = resolve; }),
        }));
        const pending = context.openCalendarExport('exams');
        await new Promise(resolve => setImmediate(resolve));
        context.rememberBoundUsername(null, { syncStorage: false });
        context.currentUsername = next;
        context.rememberBoundUsername(next, { syncStorage: false });
        context.cachedSchedule = { 4: [{ 位置: '新课程' }] };
        release({ success: false, code: 'ACCOUNT_MISMATCH' });
        await pending;
        assert.equal(context.currentUsername, next);
        assert.equal(context.isGuestMode, false);
        assert.equal(context.cachedSchedule[4][0].位置, '新课程');
        assert.equal(context.calendarExportData, null);
    }
});

test('calendar download checks the owner again before touching the file APIs', () => {
    const context = exportContext(async () => {});
    context.calendarExportData = { exams: [{ location: 'A101' }] };
    context.calendarExportKind = 'all';
    context.calendarExportAccount = 'A';
    context.currentUsername = 'B';
    context.downloadCalendarExport({ preventDefault() {} });
    assert.equal(context.calendarExportData, null);
    assert.equal(context.calendarExportKind, null);
});
