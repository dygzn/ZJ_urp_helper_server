const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const { installApi } = require('./helpers/browser-api');
const { readAppSource } = require('./helpers/app-source');

const version = 'a'.repeat(64);
const changed = 'b'.repeat(64);
const schedule = { success: true, account: 'demo', version,
    data: { schedule: { '1': [{ 课程名: '数学' }] }, exams: [], schedule_cached: true } };
const exams = { success: true, account: 'demo', version: changed, exams: [{ seat: '13' }] };
const hit = { success: true, account: 'demo', version, unchanged: true };

function page() {
    const calls = [];
    const replies = [];
    const context = vm.createContext({
        window: {}, console, structuredClone, localStorage: { getItem: () => 'test-device' },
        document: { addEventListener() {}, getElementById: () => ({ style: {} }) },
        async fetch(url, options) {
            calls.push([url, options.headers.get('X-Calendar-Version')]);
            const reply = replies.shift();
            assert.ok(reply, 'unexpected calendar request');
            return { json: async () => reply };
        },
    });
    installApi(context);
    const run = source => vm.runInContext(source, context);
    run(readAppSource(['schedule', 'exams']));
    run(`state.currentUsername = 'demo'; currentSemesterStartValue = () => '2026-09-07';
        displaySchedule = () => {}; displayExams = () => {}; resetScheduleDisplay = () => {};`);
    return { calls, replies, run };
}

test('remount rechecks the account, isolated copies survive UI changes and switches between views', async () => {
    const { calls, replies, run } = page();
    replies.push(schedule, exams, hit, { ...hit, version: changed });
    await run('refreshScheduleDisplay(1)');
    await run('loadExams()');
    run('state.cachedSchedule[1][0].课程名 = "修改"; state.cachedExams[0].seat = "修改"');
    await run('refreshScheduleDisplay(1)');
    await run('loadExams()');
    assert.equal(run('state.cachedSchedule[1][0].课程名'), '数学');
    assert.equal(run('state.cachedExams[0].seat'), '13');
    assert.deepEqual(calls, [
        ['/api/schedule', '1'], ['/api/exams', '1'], ['/api/schedule', version], ['/api/exams', changed],
    ]);
});

test('bound generation, logout, temporary sessions and explicit updates cannot use a previous snapshot', async () => {
    const { calls, replies, run } = page();
    replies.push(exams, exams, exams, exams, exams, exams, exams);
    await run('loadExams()');
    await run('state.academicCacheGeneration++; loadExams()');
    await run('state.currentUsername = null; state.currentUsername = "demo"; loadExams()');
    await run('state.temporarySessionExpiresAt = Date.now() + 10000; loadExams()');
    await run('state.temporarySessionExpiresAt = null; loadExams()');
    await run('loadExams(true)');
    await run('loadExams()');
    assert.deepEqual(calls.map(([, token]) => token), ['1', '1', '1', null, '1', null, '1']);
});

test('mismatched confirmation retries a full read once, failed and legacy responses never become hits', async () => {
    const { calls, replies, run } = page();
    replies.push(schedule, { ...hit, account: 'other' }, { ...schedule, version: undefined },
        schedule, { success: false, message: '绑定已失效' }, schedule);
    await run('refreshScheduleDisplay(1)');
    await run('refreshScheduleDisplay(1)');
    await run('refreshScheduleDisplay(1)');
    await run('refreshScheduleDisplay(1)');
    assert.equal(run('state.cachedSchedule'), null);
    await run('refreshScheduleDisplay(1)');
    assert.deepEqual(calls.map(([, token]) => token), ['1', version, null, '1', version, '1']);
});

test('late response after a binding change cannot seed the new session', async () => {
    const { calls, replies, run } = page();
    let release;
    replies.push(new Promise(resolve => { release = resolve; }), exams);
    const pending = run('loadExams()');
    run('state.academicCacheGeneration++');
    release(exams);
    await pending;
    assert.equal(run('state.cachedExams'), null);
    await run('loadExams()');
    assert.deepEqual(calls.map(([, token]) => token), ['1', '1']);
});
