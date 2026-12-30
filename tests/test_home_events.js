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
    const context = vm.createContext({ document, window: {}, console, TextEncoder, AbortController, DOMException,
        localStorage: { getItem() { return null; } },
        setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {},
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

test('a binding change reported by the exams dialog clears the old home and only loads the new account once', async () => {
    const {context, content, examList, examSection} = homeContext();
    const previous = {success:true,event:{
        current:{title:'原账号的课',type:'class',remaining:10,time:'09:00-10:00'},
        upcoming_exams:[{title:'原账号的考试',type:'exam',time:'2026-10-03 11:00-12:00'}],
        study_unchecked:true,
    }};
    const status = {}, source = {}, username = {}, exams = {}, evaluation = {};
    const lookup = context.document.getElementById;
    context.document.getElementById = id => ({
        'home-refresh-status':status, 'home-source':source,
        'sidebar-username':username, 'exams-content':exams, 'evaluation-result':evaluation,
    }[id] || lookup(id));
    context.document.querySelector = () => null;
    context.document.querySelectorAll = () => [];
    context.currentPage = 'home';
    context.currentUsername = 'a';
    context.rememberBoundUsername('a');
    const late = Promise.withResolvers(), fresh = Promise.withResolvers();
    const reports = [previous, late.promise, fresh.promise, {success:true,event:{
        current:{title:'新账号的课',type:'class',remaining:10,time:'09:00-10:00'},
    }}];
    let calls = 0;
    context.fetch = async url => url === '/api/urgent_event'
        ? {json: () => reports[calls++]} : {ok:false};
    await context.mountHome();
    assert.match(content.innerHTML, /原账号的课/);
    assert.match(examList.innerHTML, /原账号的考试/);
    assert.equal(source.hidden, false);
    assert.equal(status.hidden, false);
    const old = context.loadUrgentEvent();
    await new Promise(setImmediate);
    context.apiClient = {
        resetAuthState(){}, cancelRequest(){}, beginRequest:() => ({isCurrent:()=>true,cancel(){}}),
        request:async () => ({ok:true,json:async () => ({success:true,account:'b',exams:[],empty_verified:true})}),
    };
    await context.loadExams();
    await new Promise(setImmediate);
    assert.equal(username.textContent, 'b');
    assert.equal(calls, 3);
    assert.equal(context.countdownTimer, null);
    assert.doesNotMatch(content.innerHTML, /原账号/);
    assert.equal(examList.innerHTML, '');
    assert.equal(examSection.hidden, true);
    assert.equal(source.hidden, true);
    assert.equal(status.hidden, true);
    fresh.resolve({success:false,message:'新账号读取失败'});
    late.resolve(previous);
    await old;
    await new Promise(setImmediate);
    assert.match(content.innerHTML, /新账号读取失败/);
    assert.doesNotMatch(content.innerHTML, /原账号/);
    await context.refreshUrgentEvent();
    assert.match(content.innerHTML, /新账号的课/);
    context.unmountHome();
    evaluation.innerHTML = '上一次的评教结果';
    status.textContent = '上一次的提醒';
    context.currentUsername = 'c';
    context.rememberBoundUsername('c');
    await new Promise(setImmediate);
    assert.equal(calls, 4, 'leaving home removes its account listener');
    assert.equal(content.innerHTML, '');
    assert.equal(evaluation.innerHTML, '');
    assert.equal(status.textContent, '');
});

test('late own invitation responses cannot restore a switched account, device or temporary login', async () => {
    for (const change of ['account', 'generation', 'device', 'temporary', 'guest', 'active']) {
        const {context} = homeContext();
        const session = new Map([['pending_invitation_token','external']]);
        context.sessionStorage = {
            getItem:key=>session.get(key), removeItem:key=>session.delete(key),
            setItem:(key,value)=>session.set(key,value),
        };
        Object.assign(context, {URL, URLSearchParams, currentUsername:'a'});
        const location = new URL('https://urp.test/?invite=external');
        Object.assign(context.window, {location, history:{
            replaceState(_state, _title, url) { location.href = new URL(url, location).href; },
        }});
        context.rememberBoundUsername('a');
        const reply = Promise.withResolvers();
        context.fetch = async () => ({ok:true,json:() => reply.promise});
        const pending = context.ensureOwnInvitationTokenInUrl();
        await new Promise(setImmediate);
        if (change === 'account') {
            context.currentUsername = 'b';
            context.rememberBoundUsername('b');
        }
        if (change === 'generation') context.academicCacheGeneration++;
        if (change === 'device') context.getDeviceId = () => 'other';
        if (change === 'temporary') context.temporarySessionExpiresAt = Date.now()+60000;
        if (change === 'guest') context.isGuestMode = true;
        reply.resolve({success:true,data:{invite_url:'https://urp.test/?invite=own-a'}});
        assert.equal(await pending, change === 'active', change);
        assert.equal(location.searchParams.get('invite'), change === 'active' ? 'own-a' : 'external', change);
        assert.equal(session.get('own_invitation_token'), change === 'active' ? 'own-a' : undefined, change);
        assert.equal(session.get('pending_invitation_token'), 'external');
    }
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
    assert.match(content.innerHTML, /明天.*高等数学.*程序设计/s);
    assert.equal(content.innerHTML.match(/高等数学/g).length, 1);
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

// The stub deliberately ignores cancellation, like an already-buffered response.
function stallReminder(context, stage) {
    const timers = new Map();
    context.setTimeout = (callback, delay) => { timers.set(callback, delay); return callback; };
    context.clearTimeout = callback => timers.delete(callback);
    const original = context.fetch;
    let release, signal, calls = 0;
    const stalled = new Promise(resolve => { release = resolve; });
    context.fetch = async (url, options) => {
        if (url !== '/api/urgent_event' || ++calls !== 1) return original(url, options);
        signal = options.signal;
        if (stage === 'fetch') await stalled;
        return {json: async () => { await stalled; return {success:false, message:'迟到的旧响应'}; }};
    };
    return {
        timers, release, calls: () => calls, aborted: () => signal.aborted,
        expire() {
            const [fire] = timers.keys();
            assert.equal(timers.get(fire), 10000);
            timers.delete(fire);
            fire();
        },
    };
}

for (const stage of ['fetch', 'json']) {
    test(`a stuck ${stage} is aborted, unlocks refresh and cannot overwrite the retry`, async () => {
        const { context, content } = homeContext({success:true, event:{current:null, next:null}});
        const stalled = stallReminder(context, stage);
        const errors = [];
        context.console = {error: (...args) => errors.push(args)};
        const pending = context.loadUrgentEvent();
        await new Promise(setImmediate);
        await context.refreshUrgentEvent();
        assert.equal(stalled.calls(), 1);
        stalled.expire();
        await pending;
        assert.ok(stalled.aborted());
        assert.match(content.innerHTML, /refreshUrgentEvent\(\)/);
        await context.refreshUrgentEvent();
        assert.equal(stalled.calls(), 2);
        assert.equal(stalled.timers.size, 0);
        stalled.release();
        await new Promise(setImmediate);
        assert.match(content.innerHTML, /暂无后续安排/);
        assert.doesNotMatch(content.innerHTML, /迟到的旧响应/);
        assert.deepEqual(errors, []);
    });
}

test('a timed out refresh preserves the same-day agenda and releases its timer when leaving', async () => {
    const { context, content } = homeContext({success:true, event:{
        next:{title:'大学英语', time:'2026-10-01 08:00', type:'class'},
    }});
    const status = {};
    const lookup = context.document.getElementById;
    context.document.getElementById = id => id === 'home-refresh-status' ? status : lookup(id);
    await context.loadUrgentEvent();
    const previous = content.innerHTML;
    const stalled = stallReminder(context, 'json');
    const refresh = context.loadUrgentEvent();
    await new Promise(setImmediate);
    stalled.expire();
    await refresh;
    assert.equal(content.innerHTML, previous);
    assert.equal(status.hidden, false);
    assert.match(status.textContent, /上次读取/);

    const second = stallReminder(context, 'fetch');
    const leaving = context.loadUrgentEvent();
    context.unmountHome();
    await leaving;
    assert.ok(second.aborted());
    assert.equal(second.timers.size, 0);
    assert.equal(status.hidden, true);
});

test('a timeout after Beijing midnight refreshes the new day without retaining the old error', async () => {
    const { context, content } = homeContext({success:true, event:{
        next:{title:'国庆活动', time:'2026-10-01 08:00', type:'class'},
    }});
    const stalled = stallReminder(context, 'fetch');
    const pending = context.loadUrgentEvent();
    context.getCalendarChinaToday = () => '2026-10-01';
    stalled.expire();
    await pending;
    assert.equal(stalled.calls(), 2);
    assert.equal(stalled.timers.size, 0);
    assert.match(content.innerHTML, /国庆活动/);
    assert.doesNotMatch(content.innerHTML, /明天|重试/);
});

test('an old account timeout cannot end a newer request or show its error', async () => {
    const { context, content } = homeContext();
    context.currentUsername = 'A';
    const first = stallReminder(context, 'fetch');
    const old = context.loadUrgentEvent();
    context.currentUsername = 'B';
    let resolve;
    context.fetch = () => new Promise(done => { resolve = done; });
    const current = context.loadUrgentEvent();
    first.expire();
    await old;
    assert.match(content.innerHTML, /正在读取安排/);
    assert.equal(first.timers.size, 1);
    resolve({json: async () => ({success:true, event:{current:null, next:null}})});
    await current;
    assert.match(content.innerHTML, /暂无后续安排/);
    assert.equal(first.timers.size, 0);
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
    assert.doesNotMatch(content.innerHTML, /高等数学期末|下一场考试/);
    assert.equal(examList.innerHTML.split('高等数学期末').length - 1, 1);
    assert.match(examList.innerHTML, /大学英语期末/);
    context.displayUrgentEvent({ next: exam, upcoming_exams: [exam] });
    assert.equal(examSection.hidden, false);
    assert.match(content.innerHTML, /今明两天.*查看课表/s);
    assert.equal(examList.innerHTML.split('高等数学期末').length - 1, 1);
});

test('exam across two Monday boundaries uses the exact date', () => {
    const { context, content, examList } = homeContext();
    vm.runInContext("getCalendarChinaToday = () => '2026-12-12'", context);
    context.displayUrgentEvent({ next: { type: 'exam', title: '统计学', time: '2026-12-21 15:00-17:00' } });
    assert.doesNotMatch(content.innerHTML, /统计学/);
    assert.match(examList.innerHTML, /12月21日 周一.*15:00-17:00/s);
    assert.doesNotMatch(examList.innerHTML, /下周一/);
});

test('a later exam cannot get ahead of a class outside the current preview', () => {
    const { context, content, examList } = homeContext();
    const course = {type:'class', title:'物理课', time:'2026-10-02 08:20-10:00'};
    const exam = {type:'exam', title:'英语期末', time:'2026-10-04 14:00-16:00'};
    context.displayUrgentEvent({next:exam, upcoming:[course], upcoming_exams:[exam]});
    assert.doesNotMatch(content.innerHTML, /物理课|英语期末|下一场考试/);
    assert.match(content.innerHTML, /今明两天/);
    assert.match(examList.innerHTML, /英语期末/);

    context.getCalendarChinaToday = () => '2026-10-01';
    context.displayUrgentEvent({next:course, upcoming:[course], upcoming_exams:[exam]});
    assert.match(content.innerHTML, /明天.*物理课/s);
    assert.doesNotMatch(content.innerHTML, /英语期末/);
    assert.match(examList.innerHTML, /英语期末/);
});

test('tomorrow exams wait for the last class, then appear alongside tomorrow courses', () => {
    const { context, content, examList, examSection } = homeContext();
    const last = {type:'class', title:'晚课', time:'19:00-20:40', date:'2026-09-30'};
    const exam = {type:'exam', title:'电路', time:'2026-10-01 14:00-16:00'};
    context.displayUrgentEvent({current:last, next:exam, upcoming_exams:[exam]});
    assert.match(content.innerHTML, /正在上课/);
    assert.doesNotMatch(content.innerHTML, /电路/);
    assert.match(examList.innerHTML, /电路/);
    context.displayUrgentEvent({completed:[last], next:exam, upcoming_exams:[exam]});
    assert.match(content.innerHTML, /明天.*电路考试/s);
    assert.equal(examSection.hidden, true);
    const lesson = {type:'class', title:'实验课', time:'2026-10-01 08:20-10:00'};
    context.displayUrgentEvent({completed:[last], next:exam, upcoming:[lesson], upcoming_exams:[exam]});
    assert.match(content.innerHTML, /明天.*实验课.*电路考试/s);
    assert.equal(examSection.hidden, true);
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
    const source = {};
    const lookup = context.document.getElementById;
    context.document.getElementById = id => id === 'home-source' ? source : lookup(id);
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
    assert.equal(content.innerHTML.match(/exam-today/g).length, 1);
    assert.doesNotMatch(examList.innerHTML, /exam-today/);
    assert.equal(examList.innerHTML.match(/exam-tomorrow/g).length, 1);
    assert.match(examList.innerHTML, /10月1日 周四/);
});

test('home shows a study transfer with one countdown and no duplicate followup', () => {
    const {context, content} = homeContext();
    const current = {type:'study', title:'自习', location:'教A 201', time:'08:20-15:50', remaining:5,
        start_at:'2026-09-30T08:20:00+08:00', end_at:'2026-09-30T15:50:00+08:00'};
    const next = {type:'study', title:'自习', location:'教A <202>', time:'2026-09-30 15:50', time_range:'15:50-17:45',
        countdown:5, start_at:current.end_at, end_at:'2026-09-30T17:45:00+08:00', status:'upcoming'};
    context.displayUrgentEvent({current, next, upcoming:[next, {...next, location:'教A 203',
        time:'19:00-20:00', start_at:'2026-09-30T19:00:00+08:00'}]});
    assert.match(content.innerHTML, /正在自习/);
    assert.match(content.innerHTML, /后换教室/);
    assert.match(content.innerHTML, /下一间教室/);
    assert.match(content.innerHTML, /教A &lt;202&gt;/);
    assert.match(content.innerHTML, /今天 15:50-17:45/);
    assert.doesNotMatch(content.innerHTML, /后上课|后下课|next-remaining/);
    assert.match(content.innerHTML, /教A &lt;202&gt;.*教A 203/s);
    assert.equal(content.innerHTML.match(/教A &lt;202&gt;/g).length, 1);
    context.displayUrgentEvent({next});
    assert.match(content.innerHTML, /下一段自习/);
    assert.match(content.innerHTML, /后自习/);
});

test('returning to the home page picks up same-day study edits from another device', async () => {
    const {context, content} = homeContext({success:true,event:{current:null,next:null}});
    let resume;
    context.document.addEventListener = (type, callback) => { if (type === 'visibilitychange') resume = callback; };
    context.document.visibilityState = 'visible';
    await context.mountHome();
    context.fetch = async () => ({json: async () => ({success:true,event:{
        next:{type:'study', title:'自习', location:'教学楼203', time:'2026-09-30 19:00', countdown:30},
    }})});
    resume();
    await new Promise(resolve => setImmediate(resolve));
    assert.match(content.innerHTML,/下一段自习/);
    assert.match(content.innerHTML,/教学楼203/);
});

test('home orders the full teaching day without truncating it or merging different venues', () => {
    const { context, content, examList } = homeContext();
    const today = '2026-09-30';
    const course = { type:'class', title:'算法', location:'A301', time:'08:00-09:40', date:today };
    const lesson = { ...course, location:'B402' };
    const exam = { type:'exam', title:'法语', time:today+' 14:05-15:00', location:'C207', seat:'04' };
    const data = {
        next:{...course, time:today+' 08:00', time_range:course.time, countdown:42},
        upcoming_date:today,
        upcoming:[{ ...course, title:'晚课', time:'19:00-20:30' }, course, lesson,
            {...course, title:'力学', time:'10:15-11:55'}, {...course, title:'体育', time:'16:05-17:45'}],
        upcoming_exams:[exam, exam, {...exam, seat:'05'}],
    };
    context.displayUrgentEvent(data);
    assert.equal((content.innerHTML.match(/class="home-plan-row/g) || []).length, 7);
    assert.match(content.innerHTML, /A301.*B402.*力学.*法语考试.*04 号座位.*05 号座位.*体育.*晚课/s);
    assert.doesNotMatch(examList.innerHTML, /法语/);
});

test('class reminders stop at tomorrow and wait for the last class to end', () => {
    const { context, content } = homeContext();
    const last = {type:'class', title:'晚课', time:'19:00-20:40', date:'2026-09-30'};
    const tomorrow = {type:'class', title:'明日物理', time:'2026-10-01 08:20-10:00'};
    const distant = {type:'class', title:'周五英语', time:'2026-10-02 14:10-15:50'};

    // 兼容旧接口在今天仍有课时通过 next 提前返回明天课程的情况。
    context.displayUrgentEvent({next: tomorrow, upcoming: [last]});
    assert.match(content.innerHTML, /晚课/);
    assert.doesNotMatch(content.innerHTML, /明日物理/);
    context.displayUrgentEvent({current: last, next: tomorrow, upcoming: [tomorrow]});
    assert.match(content.innerHTML, /正在上课/);
    assert.doesNotMatch(content.innerHTML, /明日物理|下一节课/);

    context.displayUrgentEvent({completed: [last], next: tomorrow, upcoming: [tomorrow, distant]});
    assert.match(content.innerHTML, /明天.*明日物理/s);
    assert.doesNotMatch(content.innerHTML, /周五英语/);
    context.displayUrgentEvent({next: distant, upcoming_date: '2026-10-02', upcoming: [{title:'周五语文', time:'16:05-17:45'}]});
    assert.doesNotMatch(content.innerHTML, /周五英语|周五语文|下一节课/);
    assert.match(content.innerHTML, /今明两天暂未查到课程/);
});

test('tomorrow preview includes its exams without duplicating the two-week list', () => {
    const { context, content, examList } = homeContext();
    const next = { type:'class', title:'语文', time:'2026-10-01 08:00-09:40' };
    context.displayUrgentEvent({
        next, upcoming_date:'2026-10-01',
        upcoming:[next, {title:'英语', time:'14:00-16:00'}],
        upcoming_exams:[{title:'数学', time:'2026-10-01 10:15-12:00'}, {title:'物理', time:'2026-10-02 10:15-12:00'}],
    });
    assert.match(content.innerHTML, /今天暂无后续安排.*明天.*语文.*数学考试.*英语/s);
    assert.doesNotMatch(examList.innerHTML,/数学/);
    assert.match(examList.innerHTML,/物理/);
});

test('a live exam and overlapping classes use the earliest end for the next refresh', async () => {
    const { context, content } = homeContext();
    context.fetch = async () => ({json:async () => ({success:true,event:{current:null,next:null}})});
    const current = {title:'已下课', type:'class', time:'08:00-09:40', remaining:0};
    const exam = {title:'期中考试', time:'2026-09-30 09:00-10:30', remaining:50, seat:0};
    context.displayUrgentEvent({current, upcoming:[{...current,status:'current'}], current_exams:[exam]});
    assert.match(content.innerHTML.replace(/<[^>]*>/g, ''),/正在考试.*50 分钟后考试结束.*期中考试.*0 号座位/s);
    assert.doesNotMatch(content.innerHTML,/考试考试/);
    assert.equal(content.innerHTML.match(/已下课/g).length, 1);
    vm.runInContext('syncHomeClock()',context);
    await new Promise(resolve=>setImmediate(resolve));
    assert.doesNotMatch(content.innerHTML,/已下课/);
    assert.match(content.innerHTML,/暂无后续安排/);
});

test('completed rows are collapsed, escaped and never carry a stale countdown', () => {
    const { context, content } = homeContext();
    const ended = {type:'class', title:'<已完成>', date:'2026-09-30', time:'10:15-12:00'};
    context.displayUrgentEvent({completed:[ended, ended, {...ended,date:'2026-09-29',title:'昨天'}]});
    assert.match(content.innerHTML, /今天的安排已结束.*<details class="home-plan-history">.*已结束的安排（1）.*&lt;已完成&gt;/s);
    assert.doesNotMatch(content.innerHTML,/昨天|<已完成>|remaining|暂无后续安排/);
});
