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

test('schedule has no personal editing hooks, gestures or write actions', () => {
    const source = readAppSource();
    const template = fs.readFileSync(path.join(__dirname, '../templates/index.html'), 'utf8');
    const main = fs.readFileSync(path.join(__dirname, '../static/js/main.js'), 'utf8');
    assert.doesNotMatch(template, /schedule-add-course|schedule-course-editor|新增课程/);
    assert.doesNotMatch(main, /schedule-editor|addScheduleCourse/);
    assert.doesNotMatch(source, /mountScheduleEditor|schedule-course-draft|api\/schedule\/(personal|overrides|undo)/);
});

test('schedule tools share a single set of actions between desktop and mobile', () => {
    const html = fs.readFileSync(path.join(__dirname, '../templates/index.html'), 'utf8');
    const schedule = html.slice(html.indexOf('id="page-schedule"'), html.indexOf('id="page-grades"'));
    for (const view of ['week','day','exams']) {
        assert.equal(schedule.split('data-schedule-view="' + view + '"').length, 2);
    }
    for (const action of ['update','update-exams','wakeup','history','export']) {
        assert.equal(schedule.split('data-schedule-action="' + action + '"').length, 2);
    }
    assert.doesNotMatch(schedule, /schedule-quick-action|schedule-actions-reveal|schedule-mobile-more/);
    assert.match(schedule, /id="schedule-tools-toggle".*aria-controls="schedule-tools-list"/);
    assert.match(schedule, /id="schedule-prev-week".*上一周/);
    assert.match(schedule, /id="schedule-next-week".*下一周/);
});

test('day view orders actual event times and never mixes adjacent weeks or dates', () => {
    const context = vm.createContext({window:{},document:{},console});
    vm.runInContext(fs.readFileSync(path.join(__dirname,'../static/js/calendar-export.js'),'utf8'), context);
    vm.runInContext(readAppSource(['schedule-views']), context);
    const map = new Map([
        ['next', {week:2,dayNumber:1,section:1,duration:1}],
        ['tomorrow', {week:1,dayNumber:2,section:1,duration:1}],
        ['exam', {week:1,dayNumber:1,kind:'exam',time:'12:15-13:00'}],
        ['undated', {week:1,dayNumber:1,kind:'exam',time:'待定'}],
        ['study', {week:1,dayNumber:1,kind:'study',start:610,end:665}],
        ['course', {week:1,dayNumber:1,section:1,duration:2}],
        ['midnight', {week:1,dayNumber:1,start:0,end:70}],
    ]);
    const rows = context.scheduleDayItems(map, 1, 1, [{start:'08:00',end:'08:45'},{start:'08:55',end:'09:40'}]);
    assert.deepEqual(Array.from(rows, item => item.id), ['midnight','course','study','exam','undated']);
    assert.equal(rows[0].start,'00:00');
    assert.equal(rows[1].end,'09:40');
    assert.equal(rows[2].start,'10:10');
    assert.equal(rows[3].start,'12:15');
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

test('a reference grid distinguishes an unknown semester from missing weeks', async () => {
    const message = {style:{}};
    const document = {addEventListener(){}, getElementById: id => id === 'schedule-message' ? message : null};
    const context = vm.createContext({document, window:{}, console, localStorage:{setItem(){}}});
    installApi(context);
    vm.runInContext(readAppSource(['schedule']), context);
    vm.runInContext(`
        state.cachedSchedule = {};
        currentSemesterStartValue = () => '2026-09-07';
        displaySchedule = () => {};
    `, context);
    for (const [reason, description] of [['unknown_semester','学期未确认'],
        ['different_semester','来源为其他学期'], ['', '上课周次未提供']]) {
        context.scheduleReference = {reason};
        await context.loadSchedule(1);
        assert.ok(message.textContent.includes(description), message.textContent);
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

test('school course times still match grid rows, details and exam conflicts', async () => {
    const { exactCoursesForWeek, courseClockLabel, hasCourseTimeConflict } =
        await import('../static/js/modules/schedule-time.js');
    const periods = [{start: '08:20', end: '09:05'}, {start: '09:15', end: '10:00'}];
    const raw = { start_at: '2026-09-28T08:20:00+08:00', end_at: '2026-09-28T10:00:00+08:00' };
    const [course] = exactCoursesForWeek({4: [raw]}, 4, '2026-09-07', periods);
    assert.equal(course.day, 1);
    assert.equal(course.section, 1);
    assert.equal(course.duration, 2);
    assert.equal(courseClockLabel(raw), '08:20–10:00');
    assert.equal(hasCourseTimeConflict(course, [course], course.date, periods), false);
    assert.equal(hasCourseTimeConflict(course, [course, {kind: 'exam', time: '09:30-10:30'}], course.date, periods), true);
});
