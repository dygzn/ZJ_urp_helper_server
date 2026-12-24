const { readAppSource } = require('./helpers/app-source');
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

function homeContext(response) {
    const content = { innerHTML: '' };
    const examSection = { hidden: true }, examList = { innerHTML: '' }, today = { textContent: '', dateTime: '' };
    const document = { addEventListener() {}, getElementById: id => ({
        'urgent-content': content, 'home-exams': examSection, 'home-exams-list': examList,
        'home-today-date': today, 'current-remaining': { textContent: '' },
    }[id] || null) };
    const context = vm.createContext({ document, window: {}, console, TextEncoder,
        localStorage: { getItem() { return null; } },
        setInterval: () => 1, clearInterval() {},
        fetch: async () => ({ json: async () => response }),
    });
    for (const file of ['schedule-layout.js', 'calendar-export.js', 'main.js']) {
        vm.runInContext((file === 'main.js' ? readAppSource() : fs.readFileSync(path.join(__dirname, '../static/js', file), 'utf8')), context);
    }
    vm.runInContext(`checkLoginStatus = () => {}; getDeviceId = () => 'device';
        updateScheduleTimeline = () => {}; getCalendarChinaToday = () => '2026-09-30';`, context);
    return { context, content, examSection, examList, today };
}

test('home date shows the actual teaching week from the reminder response', async () => {
    const { context, today } = homeContext({ success: true, event: { current_week: 4, current: null, next: null } });
    vm.runInContext('currentWeek = 23', context);
    await context.loadUrgentEvent();
    assert.equal(today.dateTime, '2026-09-30');
    assert.match(today.textContent, /9月30日.*星期三.*第 4 周/);
    assert.doesNotMatch(today.textContent, /23/);
});

test('home does not invent a week when the semester has not started or is invalid', async () => {
    for (const [current_week, suffix] of [[0, '未开学'], [null, '周次未设置']]) {
        const { context, today } = homeContext({ success: true, event: { current_week, current: null, next: null } });
        await context.loadUrgentEvent();
        assert.ok(today.textContent.endsWith(suffix));
        assert.doesNotMatch(today.textContent, /第 1 周/);
    }
});

test('failed home queries report failure instead of claiming there are no classes', async () => {
    const { context, content } = homeContext({ success: false, message: '查询失败，请重试' });
    await context.loadUrgentEvent();
    assert.match(content.innerHTML, /查询失败/);
    assert.doesNotMatch(content.innerHTML, /今天没有课程|好好休息/);
});

test('home highlights the next class and its teaching day', () => {
    const { context, content } = homeContext();
    const next = { type: 'class', title: '高等数学', time: '2026-10-01 08:20-10:00', location: 'A201' };
    context.displayUrgentEvent({ current: null, next, upcoming: [
        next, { title: '程序设计', time: '2026-10-01 14:10-15:50', location: '实验楼302' },
    ] });
    assert.match(content.innerHTML, /下一节课/);
    assert.match(content.innerHTML, /明天 08:20-10:00/);
    assert.match(content.innerHTML, /高等数学/);
    assert.match(content.innerHTML, /A201/);
    assert.doesNotMatch(content.innerHTML, /程序设计/);
});

test('home displays the membership expiry separately and clears it when there is no active expiry', () => {
    const { context } = homeContext();
    const title = { dataset: {}, textContent: '基础会员 3 元 / 180 天' };
    const benefits = '教务查询、网上选课、实验提交、一键评教';
    const desc = { dataset: {}, textContent: benefits };
    const stripDesc = { dataset: {}, textContent: benefits };
    const expiry = { hidden: true };
    const cta = { classList: { toggle() {} } };
    context.document.getElementById = id => ({
        'home-member-title': title, 'home-member-expiry': expiry,
        'home-member-desc': desc, 'home-member-cta': cta,
        'more-member-strip-title': {}, 'more-member-strip-desc': stripDesc,
    }[id] || null);
    context.document.querySelector = () => null;
    context.document.querySelectorAll = () => [];
    vm.runInContext("currentUsername = 'student'; isGuestMode = false;", context);

    context.applyMemberPreviewUi({ is_member: true, member_type: 'advanced', expire_time: '4765-08-19 12:00:00' });
    assert.equal(title.textContent, '支持版生效中');
    assert.equal(expiry.textContent, '有效期至 4765-08-19');
    assert.equal(expiry.dateTime, '4765-08-19');
    assert.equal(expiry.hidden, false);

    context.applyMemberPreviewUi({ is_expired: true, expire_time: '2026-10-01 12:00:00' });
    assert.equal(title.textContent, '会员已于 2026-10-01 到期');
    assert.equal(expiry.hidden, true);
    assert.equal(expiry.textContent, '');
    assert.equal(desc.textContent, benefits);
    assert.equal(stripDesc.textContent, benefits);

    context.applyMemberPreviewUi(null);
    assert.equal(title.textContent, '基础会员 3 元 / 180 天');
    assert.equal(desc.textContent, benefits);
    assert.equal(stripDesc.textContent, benefits);
});

test('home exam reminders retain the end time and label the countdown as an exam', () => {
    const { context, content } = homeContext();
    context.displayUrgentEvent({ current: null, next: { type: 'exam', title: '软件工程',
        location: '教B-106', time: '2026-09-30 14:00-16:00', seat: '50', countdown: 90 } });
    assert.match(content.innerHTML, /14:00-16:00/);
    assert.match(content.innerHTML, /后考试/);
    assert.doesNotMatch(content.innerHTML, /后上课/);
    assert.match(content.innerHTML, /50/);
});

test('home reminders render course names and locations as text', () => {
    const { context, content } = homeContext();
    context.displayUrgentEvent({ current: { title: '设计 <基础>', location: 'A&B',
        time: '2026-09-30 08:20-10:00', remaining: 20 }, next: null });
    assert.match(content.innerHTML, /设计 &lt;基础&gt;/);
    assert.match(content.innerHTML, /A&amp;B/);
    assert.doesNotMatch(content.innerHTML, /<基础>/);
});

test('home with no upcoming events provides one clear empty state and a schedule action', () => {
    const { context, content } = homeContext();
    context.displayUrgentEvent({ current: null, next: null, upcoming: [] });
    assert.match(content.innerHTML, /暂无后续安排/);
    assert.match(content.innerHTML, /openHomeShortcut\('schedule'\)/);
    assert.doesNotMatch(content.innerHTML, /今天没课|好好休息|rest-message/);
});

test('guests can log in directly from the home reminder', async () => {
    const { context, content } = homeContext();
    vm.runInContext('isGuestMode = true', context);
    await context.loadUrgentEvent();
    assert.match(content.innerHTML, /showLoginModal\(\)/);
    assert.match(content.innerHTML, /登录教务账号/);
});

test('failed home queries have an actionable retry and escape the server message', async () => {
    const { context, content } = homeContext({ success: false, message: '学校 <暂不可用>' });
    await context.loadUrgentEvent();
    assert.match(content.innerHTML, /refreshUrgentEvent\(\)/);
    assert.match(content.innerHTML, /学校 &lt;暂不可用&gt;/);
    assert.doesNotMatch(content.innerHTML, /<暂不可用>/);
});

test('a pending course response cannot replace the guest login prompt', async () => {
    const { context, content } = homeContext();
    let respond;
    context.fetch = () => new Promise(resolve => { respond = resolve; });
    const pending = context.loadUrgentEvent();
    vm.runInContext('isGuestMode = true', context);
    await context.loadUrgentEvent();
    respond({ json: async () => ({ success: true, event: { current: null,
        next: { type: 'class', title: '旧查询课程', location: 'A201', time: '2026-09-30 10:15', countdown: 35 } } }) });
    await pending;
    assert.match(content.innerHTML, /登录教务账号/);
    assert.doesNotMatch(content.innerHTML, /旧查询课程/);
});
test('cross-day personal reminders show the real start and end dates', () => {
    const { context, content } = homeContext();
    const current = { title: '夜间学习', time: '23:13-00:27', remaining: 20,
        start_at: '2026-10-04T23:13:00+08:00', end_at: '2026-10-05T00:27:00+08:00' };
    context.displayUrgentEvent({ current });
    assert.match(content.innerHTML, /10月4日 23:13 至 10月5日 00:27/);
});

test('loading cached home agenda never checks academic login', async () => {
    const { context } = homeContext({ success: true, event: {current:null,next:null,upcoming:[]} });
    let checks = 0;
    context.checkLoginStatus = () => { checks++; };
    await context.loadUrgentEvent();
    assert.equal(checks, 0);
});


test('all two-week exams remain visible alongside an earlier class without duplicate exams', () => {
    const { context, content, examSection, examList } = homeContext();
    const exam = { type: 'exam', title: '高等数学期末', time: '2026-10-07 08:30-10:30', location: '教A201', seat: '12' };
    context.displayUrgentEvent({ next: { type: 'class', title: '程序设计', time: '2026-09-30 08:00-10:00' },
        upcoming_exams: [exam, { ...exam, title: '大学英语期末' }] });
    assert.match(content.innerHTML, /程序设计/);
    assert.equal(examSection.hidden, false);
    assert.match(examList.innerHTML, /高等数学期末/);
    assert.match(examList.innerHTML, /大学英语期末/);
    assert.match(examList.innerHTML, /08:30-10:30/);
    assert.match(examList.innerHTML, /座位号 12/);
    context.displayUrgentEvent({ next: exam, upcoming_exams: [exam, { ...exam, title: '大学英语期末' }] });
    assert.equal(content.innerHTML.split('高等数学期末').length - 1, 1);
    assert.doesNotMatch(examList.innerHTML, /高等数学期末/);
    assert.match(examList.innerHTML, /大学英语期末/);
    context.displayUrgentEvent({ next: exam, upcoming_exams: [exam] });
    assert.equal(examSection.hidden, true);
});

test('exam across two Monday boundaries uses the exact date', () => {
    const { context, content } = homeContext();
    vm.runInContext("getCalendarChinaToday = () => '2026-12-12'", context);
    context.displayUrgentEvent({ next: { type: 'exam', title: '统计学', time: '2026-12-21 15:00-17:00' } });
    assert.match(content.innerHTML, /12月21日 周一 15:00-17:00/);
    assert.doesNotMatch(content.innerHTML, /下周一/);
});

test('a same-account refresh keeps the agenda, coalesces repeated clicks and reports failure in place', async () => {
    const { context, content, today } = homeContext({ success: true, event: {
        current_week: 5, next: { title: '大学英语', time: '2026-10-01 08:00', type: 'class' },
    } });
    const status = {};
    const lookup = context.document.getElementById;
    context.document.getElementById = id => id === 'home-refresh-status' ? status : lookup(id);
    await context.loadUrgentEvent();
    const previous = content.innerHTML;
    let respond, requests = 0;
    context.fetch = () => new Promise(resolve => { respond = resolve; requests++; });
    const refresh = context.loadUrgentEvent();
    await context.loadUrgentEvent();
    assert.equal(requests, 1);
    assert.equal(content.innerHTML, previous);
    assert.match(today.textContent, /第 5 周/);
    respond({ json: async () => ({ success: false, message: '网络不可用' }) });
    await refresh;
    assert.equal(content.innerHTML, previous);
    assert.equal(status.hidden, false);
    assert.match(status.textContent, /上次读取.*网络不可用/);
});

test('account changes discard the previous snapshot and its pending response', async () => {
    const data = { success: true, event: { next: { title: '旧课程', time: '2026-10-01 08:00', type: 'class' } } };
    const { context, content } = homeContext(data);
    context.currentUsername = 'A';
    await context.loadUrgentEvent();
    assert.match(content.innerHTML, /旧课程/);
    let respond;
    context.fetch = () => new Promise(resolve => { respond = resolve; });
    const pending = context.loadUrgentEvent();
    context.currentUsername = 'B';
    context.fetch = async () => ({ json: async () => ({ success: false, message: '读取失败' }) });
    await context.loadUrgentEvent();
    respond({ json: async () => data });
    await pending;
    assert.doesNotMatch(content.innerHTML, /旧课程/);
    assert.match(content.innerHTML, /读取失败/);
});

test('a future-only agenda recalibrates on foreground after Beijing midnight', async () => {
    const { context, today, content } = homeContext({ success: true, event: {
        next: { title: '大学英语', time: '2026-10-01 08:00', type: 'class' },
    } });
    let resume;
    context.document.addEventListener = (type, callback) => { if (type === 'visibilitychange') resume = callback; };
    context.document.visibilityState = 'visible';
    await context.mountHome();
    assert.match(content.innerHTML, /明天/);
    context.getCalendarChinaToday = () => '2026-10-01';
    resume();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(today.dateTime, '2026-10-01');
    assert.doesNotMatch(content.innerHTML, /明天/);
    assert.match(content.innerHTML, /大学英语/);
});

test('a response arriving after Beijing midnight is replaced by a new reading', async () => {
    const { context, content } = homeContext();
    let calls = 0;
    context.fetch = async () => {
        const title = ++calls === 1 ? '昨天的课程' : '今天的课程';
        context.getCalendarChinaToday = () => '2026-10-01';
        return { json: async () => ({ success: true, event: { next: { title, time: '2026-10-01 10:00' } } }) };
    };
    await context.loadUrgentEvent();
    assert.equal(calls, 2);
    assert.match(content.innerHTML, /今天的课程/);
    assert.doesNotMatch(content.innerHTML, /昨天的课程/);
});

test('repeated date changes stop retrying without showing stale data or locking refresh', async () => {
    const { context, content } = homeContext();
    let calls = 0;
    context.fetch = async () => {
        calls++;
        context.getCalendarChinaToday = () => `2026-10-0${calls}`;
        return { json: async () => ({ success: true, event: { next: { title: '过期课程' } } }) };
    };
    await context.loadUrgentEvent({ manual: true });
    assert.equal(calls, 3);
    assert.match(content.innerHTML, /日期已变更/);
    assert.doesNotMatch(content.innerHTML, /过期课程/);
    assert.equal(vm.runInContext('homeRequest', context), null);
});

test('failed automatic refresh after class ends cannot leave a live course on screen', async () => {
    const { context, content } = homeContext({ success: true, event: {
        current: { title: '高数', remaining: 0, time: '08:20-10:00' },
    } });
    await context.loadUrgentEvent();
    context.fetch = async () => ({ json: async () => ({ success: false, message: '读取失败' }) });
    vm.runInContext('syncHomeClock()', context);
    await new Promise(resolve => setImmediate(resolve));
    assert.doesNotMatch(content.innerHTML, /正在上课/);
    assert.match(content.innerHTML, /读取失败.*重试/s);
});

test('an empty agenda has one schedule action and labels stale data', () => {
    const { context, content } = homeContext();
    const source = {}, followup = {};
    const lookup = context.document.getElementById;
    context.document.getElementById = id => ({ 'home-source': source, 'home-followup': followup }[id] || lookup(id));
    for (const stale of [false, true]) {
        context.displayUrgentEvent({ schedule_cache_stale: stale });
        const html = content.innerHTML + source.innerHTML;
        assert.equal(html.split("openHomeShortcut('schedule')").length, 2);
        assert.match(html, stale ? /去更新课表/ : /查看课表/);
    }
});

test('course progress uses real duration and exam urgency follows Beijing days', () => {
    const { context, content, examList } = homeContext();
    context.displayUrgentEvent({
        current: { title: '高数', remaining: 35, start_at: '2026-09-30T08:20:00+08:00', end_at: '2026-09-30T10:00:00+08:00' },
        upcoming_exams: ['2026-09-30', '2026-10-01', '2026-10-02'].map(date => ({ title: '高数', time: date + ' 14:00-16:00' })),
    });
    assert.match(content.innerHTML, /max="100" value="65"/);
    assert.equal(examList.innerHTML.match(/exam-today/g).length, 1);
    assert.equal(examList.innerHTML.match(/exam-tomorrow/g).length, 1);
    assert.match(examList.innerHTML, /10月1日 周四/);
});

test('auth expiry (401 or HTTP 200 unbound) clears prior snapshot and offers relogin', async () => {
    for (const authFailure of [
        { status: 401, ok: false, json: async () => ({ success: false, code: 'AUTH_EXPIRED', requires_relogin: true, message: '请先登录教务账号。' }) },
        { status: 200, ok: true, json: async () => ({ success: false, code: 'AUTH_EXPIRED', requires_relogin: true, message: '请先绑定账号后使用此功能' }) },
        { status: 200, ok: true, json: async () => ({ success: false, message: '请先绑定账号后使用此功能' }) },
    ]) {
        const { context, content, examSection, examList } = homeContext({
            success: true,
            account: 'studentA',
            event: {
                current_week: 4,
                next: { type: 'class', title: '旧账号课程', location: 'A101', time: '2026-10-01 08:20-10:00' },
                upcoming_exams: [{ type: 'exam', title: '高数期末', time: '2026-10-03 09:00-11:00', location: 'A101', seat: '8' }],
            },
        });
        const source = { hidden: false, innerHTML: '' };
        const status = { hidden: true, textContent: '' };
        const lookup = context.document.getElementById;
        context.document.getElementById = id => ({ 'home-source': source, 'home-refresh-status': status }[id] || lookup(id));
        vm.runInContext("currentUsername = 'studentA'; isGuestMode = false;", context);

        await context.loadUrgentEvent();
        assert.match(content.innerHTML, /旧账号课程/);
        assert.equal(examSection.hidden, false);

        context.fetch = async () => authFailure;
        await context.loadUrgentEvent();
        assert.doesNotMatch(content.innerHTML, /旧账号课程/);
        assert.equal(examSection.hidden, true);
        assert.equal(examList.innerHTML, '');
        assert.equal(source.hidden, true);
        assert.match(content.innerHTML, /重新登录/);
        assert.match(content.innerHTML, /showLoginModal\(\)/);
    }
});

test('account A rejects a response belonging to account B and clears stale content', async () => {
    const { context, content } = homeContext();
    let seenHeaders = null;
    vm.runInContext("currentUsername = 'userA'; isGuestMode = false;", context);
    context.fetch = async (_url, opts) => {
        seenHeaders = opts?.headers || {};
        return {
            status: 200,
            ok: true,
            json: async () => ({
                success: true,
                account: 'userB',
                event: { next: { type: 'class', title: 'B的保密课程', time: '2026-10-01 08:20-10:00', location: 'B202' } },
            }),
        };
    };
    await context.loadUrgentEvent();
    assert.equal(seenHeaders['X-Account'], 'userA');
    assert.doesNotMatch(content.innerHTML, /B的保密课程/);
    assert.match(content.innerHTML, /重新登录|账号/);
});

test('success response with null event is treated as an error instead of an empty agenda', async () => {
    const { context, content } = homeContext({ success: true, event: null });
    await context.loadUrgentEvent();
    assert.doesNotMatch(content.innerHTML, /暂无后续安排/);
    assert.match(content.innerHTML, /异常|失败|重试/);
    assert.match(content.innerHTML, /refreshUrgentEvent\(\)/);
});

test('hanging response body times out, retries once, releases lock, and allows subsequent refresh', async () => {
    const { context, content } = homeContext();
    context.setTimeout = setTimeout;
    context.clearTimeout = clearTimeout;
    vm.runInContext('setHomeRequestTimeoutMs(40);', context);
    let attempts = 0;
    context.fetch = async (_url, options) => {
        attempts++;
        if (attempts <= 2) {
            return {
                status: 200,
                ok: true,
                json: () => new Promise((_resolve, reject) => {
                    options?.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true });
                }),
            };
        }
        return {
            status: 200,
            ok: true,
            json: async () => ({
                success: true,
                event: { next: { type: 'class', title: '恢复后的课程', time: '2026-10-01 08:20-10:00', location: 'C303' } },
            }),
        };
    };

    await context.loadUrgentEvent();
    assert.equal(attempts, 2, 'first hanging body must time out and retry once');
    assert.match(content.innerHTML, /超时|重试/);

    await context.refreshUrgentEvent();
    assert.equal(attempts, 3, 'request lock must be released after timeout so manual refresh can run');
    assert.match(content.innerHTML, /恢复后的课程/);
});

test('first-failure network error retries automatically and succeeds on second attempt', async () => {
    const { context, content } = homeContext();
    vm.runInContext('if (typeof setHomeRequestTimeoutMs === "function") setHomeRequestTimeoutMs(50);', context);
    let calls = 0;
    context.fetch = async () => {
        calls++;
        if (calls === 1) throw new TypeError('Failed to fetch');
        return {
            status: 200,
            ok: true,
            json: async () => ({
                success: true,
                event: { next: { type: 'class', title: '重试成功的课程', time: '2026-10-01 08:20-10:00', location: 'D101' } },
            }),
        };
    };
    await context.loadUrgentEvent();
    assert.equal(calls, 2);
    assert.match(content.innerHTML, /重试成功的课程/);
});

test('home renders ongoing exam with exam wording, seat, and end-time progress without middle dots', () => {
    const { context, content, today } = homeContext();
    const source = { hidden: true, innerHTML: '' };
    const followup = { hidden: true, innerHTML: '' };
    const lookup = context.document.getElementById;
    context.document.getElementById = id => ({ 'home-source': source, 'home-followup': followup }[id] || lookup(id));

    context.displayUrgentEvent({
        current_week: 4,
        schedule_status: 'ready',
        exams_status: 'ready',
        schedule_cached_at: '2026-09-30T08:00+08:00',
        exams_cached_at: '2026-09-30T08:15+08:00',
        current: {
            type: 'exam',
            title: '高等数学',
            location: '教A101',
            seat: '18',
            time: '2026-09-30 09:00-11:00',
            time_range: '09:00-11:00',
            remaining: 90,
            start_at: '2026-09-30T09:00:00+08:00',
            end_at: '2026-09-30T11:00:00+08:00',
        },
        next: null,
        upcoming_exams: [],
    });
    assert.match(content.innerHTML, /正在考试/);
    assert.match(content.innerHTML, /座位号 18/);
    assert.match(content.innerHTML, /后结束/);
    assert.match(content.innerHTML, /max="120" value="30"/);
    assert.doesNotMatch(content.innerHTML, /正在上课|后下课/);
    assert.doesNotMatch(today.textContent, /·/);
    assert.doesNotMatch(source.innerHTML, /·/);
});

test('home distinguishes unsynced, valid empty, stale, and partial failure with real sync times and actions', () => {
    const { context, content } = homeContext();
    const source = { hidden: true, innerHTML: '' };
    const followup = { hidden: true, innerHTML: '' };
    const lookup = context.document.getElementById;
    context.document.getElementById = id => ({ 'home-source': source, 'home-followup': followup }[id] || lookup(id));

    // Unsynced
    context.displayUrgentEvent({
        schedule_status: 'unsynced',
        exams_status: 'unsynced',
        schedule_cached_at: null,
        exams_cached_at: null,
    });
    assert.match(content.innerHTML + source.innerHTML, /未同步/);
    assert.match(source.innerHTML, /syncHomeSchedule|同步课表/);
    assert.match(source.innerHTML, /syncHomeExams|同步考试/);

    // Valid empty
    context.displayUrgentEvent({
        schedule_status: 'empty',
        exams_status: 'empty',
        schedule_cached_at: '2026-09-30T08:15+08:00',
        exams_cached_at: '2026-09-30T08:16+08:00',
    });
    assert.match(content.innerHTML, /暂无后续安排/);
    assert.match(source.innerHTML, /08:15/);
    assert.match(source.innerHTML, /08:16/);

    // Partial failure: schedule valid, exams corrupt
    context.displayUrgentEvent({
        schedule_status: 'ready',
        exams_status: 'error',
        exams_error: '本地考试缓存损坏，请重新同步考试安排',
        schedule_cached_at: '2026-09-30T08:15+08:00',
        exams_cached_at: null,
        next: { type: 'class', title: '操作系统', location: '教B201', time: '2026-09-30 14:10-15:50', countdown: 60 },
    });
    assert.match(content.innerHTML, /操作系统/);
    assert.match(content.innerHTML + source.innerHTML, /本地考试缓存损坏/);
    assert.match(source.innerHTML, /syncHomeExams/);
});

test('home auto-reloads when background daily exam sync is still running on initial GET', async () => {
    const { context, examList, examSection } = homeContext();
    const activeTimers = new Map();
    let nextTimerId = 1;
    context.setTimeout = (fn, delay) => {
        const id = nextTimerId++;
        activeTimers.set(id, { fn, delay });
        return id;
    };
    context.clearTimeout = id => { activeTimers.delete(id); };
    let calls = 0;
    context.fetch = async () => {
        calls++;
        if (calls === 1) {
            return {
                status: 200,
                ok: true,
                json: async () => ({
                    success: true,
                    event: {
                        schedule_status: 'empty',
                        exams_status: 'unsynced',
                        exams_syncing: true,
                        upcoming_exams: [],
                    },
                }),
            };
        }
        return {
            status: 200,
            ok: true,
            json: async () => ({
                success: true,
                event: {
                    schedule_status: 'empty',
                    exams_status: 'ready',
                    exams_syncing: false,
                    exams_cached_at: '2026-09-30T08:20+08:00',
                    upcoming_exams: [{ type: 'exam', title: '同步后的考试', time: '2026-10-03 09:00-11:00', location: '教B202', seat: '15' }],
                },
            }),
        };
    };

    await context.loadUrgentEvent();
    assert.equal(calls, 1);
    assert.equal(activeTimers.size, 1, 'should schedule automatic re-read while exams_syncing is true');
    const [pollTimer] = activeTimers.values();
    activeTimers.clear();
    pollTimer.fn();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls, 2);
    assert.equal(examSection.hidden, false);
    assert.match(examList.innerHTML, /同步后的考试/);
    assert.match(examList.innerHTML, /教B202/);
});

test('first-load missing exam file triggers one automatic re-read and stops if still unsynced', async () => {
    const { context, examList, examSection } = homeContext();
    const activeTimers = new Map();
    let nextTimerId = 1;
    context.setTimeout = (fn, delay) => {
        const id = nextTimerId++;
        activeTimers.set(id, { fn, delay });
        return id;
    };
    context.clearTimeout = id => { activeTimers.delete(id); };
    let calls = 0;
    context.fetch = async () => {
        calls++;
        if (calls === 1) {
            return {
                status: 200, ok: true,
                json: async () => ({
                    success: true,
                    event: { schedule_status: 'empty', exams_status: 'unsynced', exams_syncing: false, upcoming_exams: [] },
                }),
            };
        }
        return {
            status: 200, ok: true,
            json: async () => ({
                success: true,
                event: {
                    schedule_status: 'empty', exams_status: 'ready', exams_syncing: false,
                    upcoming_exams: [{ type: 'exam', title: '晚到的考试', time: '2026-10-04 09:00-11:00', location: '教C301', seat: '7' }],
                },
            }),
        };
    };

    await context.loadUrgentEvent();
    assert.equal(activeTimers.size, 1);
    const [recheck] = activeTimers.values();
    activeTimers.clear();
    recheck.fn();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(calls, 2);
    assert.equal(examSection.hidden, false);
    assert.match(examList.innerHTML, /晚到的考试/);
    assert.equal(activeTimers.size, 0);
});

test('out-of-order slow home response cannot overwrite a newer forced reload', async () => {
    const { context, content } = homeContext();
    const resolvers = [];
    context.fetch = () => new Promise(resolve => { resolvers.push(resolve); });

    const first = context.loadUrgentEvent();
    const second = context.invalidateHomeCache({ reload: true });
    assert.equal(resolvers.length, 2);

    // Newer response resolves first
    resolvers[1]({
        status: 200, ok: true,
        json: async () => ({ success: true, event: { next: { type: 'class', title: '最新课表', location: 'B202', time: '2026-10-01 08:20-10:00' } } }),
    });
    await second;
    assert.match(content.innerHTML, /最新课表/);

    // Older slow response resolves later -> MUST NOT overwrite
    resolvers[0]({
        status: 200, ok: true,
        json: async () => ({ success: true, event: { next: { type: 'class', title: '过期乱序课表', location: 'A101', time: '2026-10-01 08:20-10:00' } } }),
    });
    await first;
    assert.match(content.innerHTML, /最新课表/);
    assert.doesNotMatch(content.innerHTML, /过期乱序课表/);
});

test('direct home sync updates schedule and immediately refreshes home agenda', async () => {
    const { context, content } = homeContext();
    const status = { hidden: true, textContent: '' };
    const lookup = context.document.getElementById;
    context.document.getElementById = id => id === 'home-refresh-status' ? status : lookup(id);
    let synced = false;
    context.fetch = async (url, opts = {}) => {
        if (url === '/api/update_schedule' && opts.method === 'POST') {
            synced = true;
            return { status: 200, ok: true, json: async () => ({ success: true, message: '课程表更新成功' }) };
        }
        return {
            status: 200, ok: true,
            json: async () => ({
                success: true,
                event: synced
                    ? { schedule_status: 'ready', next: { type: 'class', title: '同步后的高等数学', location: '教A201', time: '2026-10-01 08:20-10:00' } }
                    : { schedule_status: 'unsynced', exams_status: 'unsynced' },
            }),
        };
    };

    await context.loadUrgentEvent();
    assert.match(content.innerHTML, /尚未同步/);
    await context.syncHomeSchedule();
    assert.match(content.innerHTML, /同步后的高等数学/);
});

test('updating exams from modal while on home immediately refreshes home from A101 to B202', async () => {
    let examRoom = 'A101';
    const content = { innerHTML: '' };
    const examSection = { hidden: true };
    const examList = { innerHTML: '' };
    const examsModalContent = { innerHTML: '', textContent: '' };
    const today = { textContent: '', dateTime: '' };
    const updateBtn = { disabled: false, textContent: '更新考试安排' };
    const elements = {
        'urgent-content': content,
        'home-exams': examSection,
        'home-exams-list': examList,
        'exams-content': examsModalContent,
        'home-today-date': today,
        'update-exams-btn': updateBtn,
        'sidebar-username': { textContent: 'student' },
    };
    const document = {
        addEventListener() {},
        removeEventListener() {},
        dispatchEvent() {},
        getElementById: id => elements[id] || null,
        querySelector: () => null,
        querySelectorAll: () => [],
    };
    const context = vm.createContext({
        document, window: {}, console, TextEncoder, Headers, AbortController, DOMException,
        localStorage: { getItem() { return 'dev-1'; }, setItem() {} },
        setInterval: () => 1, clearInterval() {}, setTimeout, clearTimeout,
        fetch: async (url, options = {}) => {
            if (url === '/api/update_exams' && options.method === 'POST') {
                examRoom = 'B202';
                return { status: 200, ok: true, headers: new Headers({ 'Content-Type': 'application/json' }), clone() { return this; }, json: async () => ({ success: true }) };
            }
            if (url === '/api/exams') {
                return {
                    status: 200, ok: true, headers: new Headers({ 'Content-Type': 'application/json' }), clone() { return this; },
                    json: async () => ({
                        success: true, account: 'student', cache_stale: false, semester_start: '2026-09-07',
                        exams: [{ exam_name: '期末考试', course: '高等数学', week: '4', day: '5', time: '09:00-11:00', location: examRoom, seat: '12' }],
                    }),
                };
            }
            if (url === '/api/urgent_event') {
                return {
                    status: 200, ok: true, headers: new Headers({ 'Content-Type': 'application/json' }), clone() { return this; },
                    json: async () => ({
                        success: true, account: 'student',
                        event: {
                            current_week: 4,
                            next: { type: 'exam', title: '高等数学', location: examRoom, time: '2026-10-02 09:00-11:00', seat: '12', countdown: 200 },
                            upcoming_exams: [{ type: 'exam', title: '高等数学', location: examRoom, time: '2026-10-02 09:00-11:00', seat: '12', countdown: 200 }],
                        },
                    }),
                };
            }
            return { status: 200, ok: true, headers: new Headers({ 'Content-Type': 'application/json' }), clone() { return this; }, json: async () => ({ success: true }) };
        },
    });
    for (const file of ['schedule-layout.js', 'calendar-export.js', 'api.js', 'main.js']) {
        vm.runInContext(file === 'main.js' ? readAppSource() : fs.readFileSync(path.join(__dirname, '../static/js', file), 'utf8'), context);
    }
    vm.runInContext(`
        currentPage = 'home';
        currentUsername = 'student';
        isGuestMode = false;
        getCalendarChinaToday = () => '2026-09-30';
        updateScheduleTimeline = () => {};
        showUiToast = () => {};
    `, context);

    await context.mountHome();
    assert.match(content.innerHTML, /A101/);

    await context.mountExams();
    await context.updateExamsData();
    assert.match(content.innerHTML, /B202/);
    assert.doesNotMatch(content.innerHTML, /A101/);
});

test('double-stale schedule clears old semester exam A101 and shows newly synced exam B202 even while schedule stays stale', async () => {
    const displayed = [];
    const scheduleMsg = { textContent: '', className: '', style: {} };
    const elements = {
        'schedule-message': scheduleMsg,
        'sidebar-username': { textContent: 'student' },
    };
    const document = {
        addEventListener() {},
        removeEventListener() {},
        dispatchEvent() {},
        getElementById: id => elements[id] || null,
        querySelector: () => null,
        querySelectorAll: () => [],
    };
    let schedulePayload;
    const context = vm.createContext({
        document, window: {}, console, TextEncoder, Headers, AbortController, DOMException,
        localStorage: { getItem() { return 'dev-1'; }, setItem() {} },
        setInterval: () => 1, clearInterval() {}, setTimeout, clearTimeout,
        fetch: async () => ({
            status: 200,
            ok: true,
            headers: new Headers({ 'Content-Type': 'application/json' }),
            clone() { return this; },
            json: async () => schedulePayload,
        }),
    });
    for (const file of ['schedule-layout.js', 'calendar-export.js', 'api.js', 'main.js']) {
        vm.runInContext(file === 'main.js' ? readAppSource() : fs.readFileSync(path.join(__dirname, '../static/js', file), 'utf8'), context);
    }
    context.recordDisplayed = () => displayed.push(JSON.parse(vm.runInContext('JSON.stringify({ stale: scheduleExamsStale, exams: cachedScheduleExams })', context)));
    vm.runInContext(`
        currentUsername = 'student';
        isGuestMode = false;
        getCalendarChinaToday = () => '2026-09-30';
        resetScheduleDisplay = () => {};
        resetScheduleEditor = () => {};
        updateScheduleDates = () => {};
        displaySchedule = () => { recordDisplayed(); };
        cachedScheduleExams = [{ course: '上学期旧考', location: 'A101', week: '4', day: '3', time: '09:00-11:00' }];
        scheduleExamsStale = false;
    `, context);

    // Phase 1: Both schedule and exams are stale -> old A101 MUST be cleared immediately!
    schedulePayload = {
        success: true,
        account: 'student',
        data: {
            schedule: {},
            cache_stale: true,
            exams_cache_stale: true,
            exams: [{ course: '上学期旧考', location: 'A101', week: '4', day: '3', time: '09:00-11:00' }],
            semester_start: '2026-09-07',
            revision: 0,
        },
    };
    await context.loadSchedule(4);
    assert.equal(displayed[0].stale, true);
    assert.deepEqual(displayed[0].exams, []);

    // Phase 2: Exams are updated (B202) while schedule is still stale -> new B202 MUST be loaded and displayed!
    schedulePayload = {
        success: true,
        account: 'student',
        data: {
            schedule: {},
            cache_stale: true,
            exams_cache_stale: false,
            exams: [{ course: '本学期新考', location: 'B202', week: '4', day: '3', time: '09:00-11:00' }],
            semester_start: '2026-09-07',
            revision: 0,
        },
    };
    await context.loadSchedule(4);
    assert.equal(displayed[1].stale, false);
    assert.equal(displayed[1].exams.length, 1);
    assert.equal(displayed[1].exams[0].location, 'B202');
});

test('manual refresh receipt is never shown on 401, account mismatch, null event, or account switch/unmount', async () => {
    const status = {
        hidden: true,
        textContent: '',
        _cls: new Set(),
        classList: {
            add(c) { status._cls.add(c); },
            remove(c) { status._cls.delete(c); },
            contains(c) { return status._cls.has(c); },
        },
    };
    const refreshSpan = { textContent: '刷新提醒' };
    const refreshBtn = {
        attrs: new Map(),
        _cls: new Set(),
        setAttribute(k, v) { this.attrs.set(k, String(v)); },
        getAttribute(k) { return this.attrs.get(k); },
        classList: { toggle(c, f) { if (f) refreshBtn._cls.add(c); else refreshBtn._cls.delete(c); } },
        querySelector: () => refreshSpan,
    };
    const { context, content } = homeContext();
    const lookup = context.document.getElementById;
    context.document.getElementById = id => id === 'home-refresh-status' ? status : lookup(id);
    context.document.querySelectorAll = () => [];
    context.document.querySelector = sel => sel === '#page-home .refresh-btn' ? refreshBtn : null;
    vm.runInContext("currentUsername = 'userA'; isGuestMode = false;", context);

    // 1. 401 auth expiry
    context.fetch = async () => ({
        status: 401, ok: false,
        json: async () => ({ success: false, code: 'AUTH_EXPIRED', requires_relogin: true, message: '登录已失效' }),
    });
    await context.refreshUrgentEvent();
    assert.equal(status.classList.contains('is-success'), false);
    assert.equal(refreshSpan.textContent, '刷新提醒');
    assert.match(content.innerHTML, /重新登录/);

    // 2. Account mismatch
    context.fetch = async () => ({
        status: 200, ok: true,
        json: async () => ({ success: true, account: 'userB', event: { current: null, next: null } }),
    });
    await context.refreshUrgentEvent();
    assert.equal(status.classList.contains('is-success'), false);
    assert.equal(refreshSpan.textContent, '刷新提醒');

    assert.equal(context.currentUsername, null);
    assert.equal(context.isGuestMode, true);
    // Reauthenticate before testing unrelated failures.
    vm.runInContext("currentUsername = 'userA'; rememberBoundUsername('userA'); isGuestMode = false;", context);

    // 3. event === null
    context.fetch = async () => ({
        status: 200, ok: true,
        json: async () => ({ success: true, account: 'userA', event: null }),
    });
    await context.refreshUrgentEvent();
    assert.equal(status.classList.contains('is-success'), false);
    assert.equal(refreshSpan.textContent, '刷新提醒');

    // 4. Switch accounts before the response arrives
    let resolveSlow;
    context.fetch = () => new Promise(resolve => { resolveSlow = resolve; });
    const switched = context.refreshUrgentEvent();
    vm.runInContext("currentUsername = 'userB';", context);
    resolveSlow({ status: 200, ok: true, json: async () => ({ success: true, account: 'userA', event: { current: null, next: null } }) });
    await switched;
    assert.equal(status.classList.contains('is-success'), false);
    assert.equal(refreshSpan.textContent, '刷新提醒');

    // 5. Unmount mid-request
    vm.runInContext("currentUsername = 'userA';", context);
    const pending = context.refreshUrgentEvent();
    context.unmountHome();
    resolveSlow({ status: 200, ok: true, json: async () => ({ success: true, account: 'userA', event: { current: null, next: null } }) });
    await pending;
    assert.equal(status.classList.contains('is-success'), false);
    assert.equal(refreshSpan.textContent, '刷新提醒');
});

test('ongoing exam card wires clickable exam shortcut while ongoing class card wires schedule shortcut', () => {
    const { context, content } = homeContext();
    context.displayUrgentEvent({
        current: {
            type: 'exam', title: '高数期中', location: '教A101', seat: '12',
            time: '2026-09-30 09:00-11:00', time_range: '09:00-11:00', remaining: 60,
            start_at: '2026-09-30T09:00:00+08:00', end_at: '2026-09-30T11:00:00+08:00',
        },
        next: {
            type: 'class', title: '操作系统', location: '教B201',
            time: '2026-09-30 14:10-15:50', time_range: '14:10-15:50', countdown: 120,
        },
    });
    assert.match(content.innerHTML, /data-home-shortcut="exams"[^>]*onclick="openHomeShortcut\('exams'\)"/);
    assert.match(content.innerHTML, /查看考试 ›/);
    assert.match(content.innerHTML, /data-home-shortcut="schedule"[^>]*onclick="openHomeShortcut\('schedule'\)"/);
    assert.match(content.innerHTML, /查看日程 ›/);
});

test('an exact end_at triggers a read in one second and replaces the old countdown', async () => {
    const { context, content } = homeContext({ success: true, event: { current: null, next: null } });
    let now = Date.parse('2026-09-30T10:59:59+08:00');
    context.Date = class extends Date { static now() { return now; } };
    const timers = new Map();
    let id = 0;
    context.setTimeout = (fn, delay) => { timers.set(++id, { fn, delay }); return id; };
    context.clearTimeout = key => timers.delete(key);
    const current = { type: 'exam', title: '期末', remaining: 1, end_at: '2026-09-30T11:00:00+08:00' };
    context.displayUrgentEvent({ current });
    context.displayUrgentEvent({ current });
    assert.equal(timers.size, 1);
    const [boundary] = timers.values();
    assert.equal(boundary.delay, 1000);
    now += 1000;
    boundary.fn();
    await new Promise(resolve => setImmediate(resolve));
    assert.doesNotMatch(content.innerHTML, /正在考试/);
    assert.match(content.innerHTML, /暂无后续安排/);
});

test('mixed missing, corrupt and undated caches cannot masquerade as a confirmed empty agenda', () => {
    const { context, content } = homeContext();
    for (const [schedule_status, exams_status, title] of [
        ['empty', 'unsynced', '尚未同步考试'], ['unsynced', 'empty', '尚未同步课表'],
        ['error', 'error', '安排暂时未能读取'], ['empty', 'error', '安排暂时未能读取'],
    ]) {
        context.displayUrgentEvent({ schedule_status, exams_status });
        assert.ok(content.innerHTML.includes(title));
        assert.doesNotMatch(content.innerHTML, /暂无后续安排|当前暂无本地缓存/);
    }
    context.displayUrgentEvent({ unplaced_exams_count: 2, schedule_status: 'empty', exams_status: 'ready' });
    assert.match(content.innerHTML, /2 场考试暂未排定时间/);
    assert.match(content.innerHTML, /openHomeShortcut\('exams'\)/);
    context.displayUrgentEvent({ unplaced_exams_count: 1, current: { type: 'class', remaining: 30, title: '高数' } });
    assert.match(content.innerHTML, /另有 1 场考试时间待确认/);
});
