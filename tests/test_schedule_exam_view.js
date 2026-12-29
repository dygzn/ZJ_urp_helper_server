const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { installApi } = require('./helpers/browser-api');
const { readDomainSource } = require('./helpers/app-source');

function setup() {
    const list = { innerHTML: '', replaceChildren() { this.innerHTML = ''; } };
    const status = { classList: { toggle() {} } };
    const refresh = new EventTarget();
    const view = Object.assign(new EventTarget(), {
        hidden: true, replaceChildren() { list.replaceChildren(); },
        querySelector(selector) {
            return { '.schedule-exam-list': list, '.schedule-exam-status': status, '[data-exam-refresh]': refresh }[selector];
        },
    });
    const nodes = { 'schedule-exam-view': view, 'exams-content': {} };
    const context = vm.createContext({
        document: { addEventListener() {}, getElementById: id => nodes[id] },
        window: {}, console, TextEncoder, localStorage: { getItem: () => 'device' },
        currentSemesterStartValue: () => '2026-09-07',
        loadSchedule() {}, showUiToast() {},
    });
    installApi(context);
    const run = source => vm.runInContext(source, context);
    for (const file of ['calendar-export', 'schedule-layout']) {
        run(fs.readFileSync(path.join(__dirname, '../static/js', file + '.js'), 'utf8'));
    }
    run(readDomainSource('exams'));
    run(`getCalendarChinaToday = () => '2026-10-21'; state.currentPage = 'schedule'`);
    return { run, list, status, view, context };
}

test('exam tab orders upcoming, unscheduled and past exams without changing shared indexes', () => {
    const { run, list } = setup();
    run(`state.cachedSchedule = {};
        state.cachedScheduleExams = [
            { course:'过去', week:1, day:1, time:'12:00-13:00' },
            { course:'明天', week:7, day:4, time:'08:00-10:00' },
            { course:'未排期', location:'<教室>' },
            { course:'今日', week:7, day:3, time:'16:30-18:00', seat:'0' }
        ];
        setScheduleExamVisible(true);`);
    assert.match(list.innerHTML, /data-exam-index="3"[\s\S]*今天考试[\s\S]*今日[\s\S]*0 号座位[\s\S]*明天[\s\S]*未排期[\s\S]*过去/);
    assert.match(list.innerHTML, /&lt;教室&gt;/);
    assert.equal(run('state.cachedScheduleExams[0].course'), '过去');
    run('state.academicCacheGeneration++');
    assert.doesNotMatch(list.innerHTML, /今日/);
});

test('an empty exam tab only reads the cache and never triggers a school update', async () => {
    const { run, status, context } = setup();
    const requests = [];
    context.fetch = async (url, options) => {
        requests.push([url, options.method || 'GET']);
        return { json: async () => ({ success: true, exams: [] }) };
    };
    await run('setScheduleExamVisible(true)');
    assert.deepEqual(requests, [['/api/exams', 'GET']]);
    assert.equal(status.textContent, '暂无考试安排');
});

test('standalone exam dialog reuses a verified empty list but explicit updates still reach the school', async () => {
    const {run, context} = setup();
    const calls = [];
    context.fetch = async (url, options) => {
        calls.push([url, options.method || 'GET']);
        return {json:async () => ({success:true, exams:[], empty_verified:true})};
    };
    await run("state.currentPage = 'home'; mountExams()");
    assert.deepEqual(calls, [['/api/exams', 'GET']]);
    assert.equal(context.document.getElementById('exams-content').innerHTML.includes('暂无考试安排'), true);
    await run('updateExamsData()');
    assert.deepEqual(calls.slice(1), [['/api/update_exams', 'POST'], ['/api/exams', 'GET']]);
});

test('missing and legacy empty lists still fetch once, stale semesters require a manual update', async () => {
    for (const first of [{empty_verified:false}, {}, {cache_stale:true}]) {
        const {run, context} = setup();
        const calls = [];
        context.fetch = async url => {
            calls.push(url);
            return {json:async () => ({success:true, exams:[], ...(calls.length === 1 ? first : {empty_verified:true})})};
        };
        await run("state.currentPage = 'more'; mountExams()");
        assert.deepEqual(calls, first.cache_stale
            ? ['/api/exams'] : ['/api/exams', '/api/update_exams', '/api/exams']);
    }
});

test('unverified empty read after a successful POST preserves prior exams and never loops', async () => {
    for (const result of [{empty_verified:false}, {}, {empty_verified:true}]) {
        const {run, context} = setup();
        const calls = [], notices = [];
        context.showUiToast = (message, type) => notices.push(type);
        context.fetch = async url => {
            calls.push(url);
            return {json:async () => ({success:true, exams:[], ...result})};
        };
        await run(`state.currentPage = 'home'; state.uiModalState.activeModal = {id:'exams-modal'};
            state.cachedScheduleExams = state.cachedExams = [{course:'原考试'}]; updateExamsData()`);
        assert.deepEqual(calls, ['/api/update_exams','/api/exams']);
        const failed = result.empty_verified === false;
        assert.deepEqual(notices, [failed ? 'error' : 'success']);
        assert.equal(run('state.cachedExams.length'), failed ? 1 : 0);
        assert.equal(run('state.cachedScheduleExams.length'), failed ? 1 : 0);
        if (failed) assert.match(context.document.getElementById('exams-content').innerHTML, /原考试/);
    }
});

test('a late inline response cannot replace the schedule after leaving the tab', async () => {
    const { run, context, view } = setup();
    let reply;
    context.fetch = () => new Promise(resolve => { reply = resolve; });
    const pending = run('setScheduleExamVisible(true)');
    run('setScheduleExamVisible(false)');
    reply({ json: async () => ({ success: true, exams: [{ course: '旧列表' }] }) });
    await pending;
    assert.equal(view.hidden, true);
    assert.equal(run('state.cachedScheduleExams.length'), 0);
});
