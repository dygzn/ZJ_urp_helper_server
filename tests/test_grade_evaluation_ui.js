const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { readAppSource } = require('./helpers/app-source');
const { installApi } = require('./helpers/browser-api');

const EVAL_ERROR = {
    success: false,
    code: 'EVALUATION_REQUIRED',
    message: '教学评估尚未完成，暂时无法查看成绩。请先在本站“教学评估”或学校教务系统完成评估，再重新查询。',
};

function createGradesHarness() {
    const nodes = new Map();
    const getNode = id => {
        if (!nodes.has(id)) {
            nodes.set(id, {
                id,
                style: {},
                hidden: false,
                textContent: '',
                innerHTML: '',
                isConnected: true,
                classList: {
                    add() {},
                    remove() {},
                    toggle() {},
                    contains() { return false; },
                },
                setAttribute() {},
                removeAttribute() {},
                getAttribute() { return null; },
                focus() {},
            });
        }
        return nodes.get(id);
    };
    const document = {
        activeElement: null,
        addEventListener() {},
        querySelectorAll() { return []; },
        getElementById: getNode,
    };
    const localStorage = {
        getItem(key) { return key === 'device_id' ? 'eval-test-device' : null; },
        setItem() {},
        removeItem() {},
    };
    const context = vm.createContext({ document, localStorage, window: {}, console, TextEncoder });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/schedule-layout.js'), 'utf8'), context);
    installApi(context);
    vm.runInContext(readAppSource(), context);
    context.checkLoginStatus = async () => {};
    context.openUiModal = () => {};
    const closedModals = [];
    context.closeUiModal = modal => { if (modal?.id) closedModals.push(modal.id); };
    const shortcuts = [];
    context.openHomeShortcut = pageName => { shortcuts.push(pageName); };
    return { context, nodes, closedModals, shortcuts };
}

function assertCleanNoticeCopy(html) {
    assert.match(html, /class="grade-eval-notice/);
    assert.match(html, /前往教学评估/);
    assert.match(html, /重新查询/);
    assert.doesNotMatch(html, /\u00b7|—/);
}

test('grades dashboard shows unified evaluation notice without noisy makeup loading or empty state', async () => {
    const { context, nodes } = createGradesHarness();
    let resolveMakeup;
    const makeupPending = new Promise(resolve => { resolveMakeup = resolve; });
    context.fetch = async url => {
        if (url.endsWith('/api/grades/latest_summary')) return { json: async () => EVAL_ERROR };
        if (url.endsWith('/api/grades/gpa')) return { json: async () => EVAL_ERROR };
        if (url.endsWith('/api/grades/latest_makeup')) return makeupPending;
        throw new Error(`unexpected request: ${url}`);
    };

    const loadPromise = context.gradesLoadDashboard();
    await new Promise(resolve => setImmediate(resolve));

    const midHtml = nodes.get('grades-content').innerHTML;
    assertCleanNoticeCopy(midHtml);
    assert.doesNotMatch(midHtml, /正在查询补考|暂未发现补考/);

    resolveMakeup({ json: async () => ({ success: true, latest_session: null, latest_published: null }) });
    await loadPromise;

    const finalHtml = nodes.get('grades-content').innerHTML;
    assertCleanNoticeCopy(finalHtml);
    assert.doesNotMatch(finalHtml, /暂未发现补考|补考成绩暂时无法查询/);
});

test('partial dashboard evaluation block keeps main grades while naming blocked sections', () => {
    const { context, nodes } = createGradesHarness();
    context.renderGradesDashboard(
        {
            success: true,
            semester: '2026-2027学年第一学期',
            passed: [{ course: '数据结构', credit: '4', score: '92' }],
            failed: { current: [], past: [] },
        },
        EVAL_ERROR,
        {
            success: true,
            latest_session: { period: '2026-2027-1', label: '2026-2027学年秋学期', status: 'error' },
            latest_published: null,
            errors: [{ session: '2026秋学期补考', code: 'EVALUATION_REQUIRED', message: EVAL_ERROR.message }],
        }
    );

    const html = nodes.get('grades-content').innerHTML;
    assertCleanNoticeCopy(html);
    assert.match(html, /部分成绩需完成教学评估后查看/);
    assert.match(html, /学分绩点和补考成绩/);
    assert.match(html, /数据结构/);
    assert.doesNotMatch(html, /补考查询失败/);
});

test('secondary grade views, pickers, retry action and evaluation jump work consistently', async () => {
    const { context, nodes, closedModals, shortcuts } = createGradesHarness();
    let blocked = true;
    const requestedUrls = [];
    context.fetch = async url => {
        requestedUrls.push(url);
        if (blocked) return { json: async () => EVAL_ERROR };
        if (url.includes('/api/grades/by_semester')) {
            return { json: async () => ({ success: true, grades: [{ course: '离散数学', credit: '3', score: '88' }] }) };
        }
        if (url.endsWith('/api/grades/semesters')) {
            return { json: async () => ({ success: true, semesters: ['2026-2027学年第一学期'] }) };
        }
        if (url.endsWith('/api/grades/exam_sessions')) {
            return { json: async () => ({ success: true, semesters: [{ value: '2026', text: '2026秋' }], exams: [] }) };
        }
        return {
            json: async () => ({
                success: true,
                grades: [{ course: '操作系统', credit: '4', score: '90' }],
                current: [{ course: '高等数学', credit: '5', score: '55', exam_time: '20260110' }],
                past: [],
                gpa: { '学分绩点': '3.60', '学期绩点明细': [] },
            }),
        };
    };

    for (const runQuery of [
        () => context.gradesShowCurrentSemester(),
        () => context.gradesLoadFailed(),
        () => context.gradesLoadGpa(),
        () => context.examPickExam('2026-1', 'ks1', '期末考试'),
    ]) {
        await runQuery();
        assertCleanNoticeCopy(nodes.get('grades-content').innerHTML);
    }

    await context.gradesPickSemester('2026-2027学年第一学期');
    assertCleanNoticeCopy(nodes.get('grades-content').innerHTML);
    blocked = false;
    await context.gradesRetryEvaluationBlockedQuery('main');
    assert.match(nodes.get('grades-content').innerHTML, /离散数学/);

    blocked = true;
    await context.gradesShowSemesterPicker();
    assertCleanNoticeCopy(nodes.get('semester-picker-list').innerHTML);
    blocked = false;
    await context.gradesRetryEvaluationBlockedQuery('picker');
    assert.match(nodes.get('semester-picker-list').innerHTML, /2026-2027学年第一学期/);

    blocked = true;
    vm.runInContext('state._examSessions = null;', context);
    await context.gradesShowExamPicker();
    assertCleanNoticeCopy(nodes.get('exam-picker-body').innerHTML);

    context.gradesGoToEvaluation();
    assert.deepEqual(shortcuts, ['evaluation']);
    assert.ok(closedModals.includes('semester-picker-modal'));
    assert.ok(closedModals.includes('exam-picker-modal'));
    assert.ok(requestedUrls.some(url => url.includes('/api/grades/by_semester?semester=')));
});

test('miniprogram grades page presents clean evaluation state and non-truncated toast', async () => {
    const toasts = [];
    let page;
    let app;
    let blocked = true;
    const request = async options => {
        if (options.path === '/api/wechat/account') {
            return { success: true, bound: true, username: '2415108118' };
        }
        if (blocked) {
            throw {
                statusCode: 409,
                message: EVAL_ERROR.message,
                data: EVAL_ERROR,
            };
        }
        if (options.path === '/api/wechat/grades/latest_summary') {
            return { success: true, semester: '2026秋', passed: [{ course: '概率论', score: 91 }], failed: { current: [], past: [] } };
        }
        return { success: true, grades: [{ course: '概率论', score: 91 }] };
    };
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../miniprogram/app.js'), 'utf8'), {
        App: definition => { app = definition; },
        require: mod => mod.endsWith('auth.js') ? { ensureSession: async () => ({}), clearSession() {} } : request,
    });
    vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../miniprogram/pages/grades/index.js'), 'utf8'), {
        getApp: () => app,
        Page: definition => { page = definition; },
        require: mod => mod.endsWith('auth.js')
            ? { ensureSession: async () => ({}) }
            : mod.endsWith('request.js') ? request : require('../miniprogram/utils/format.js'),
        wx: {
            showToast: options => toasts.push(options.title),
            stopPullDownRefresh() {},
            navigateTo() {},
            switchTab() {},
        },
    });
    page.setData = patch => Object.assign(page.data, patch);

    await page.loadGrades();
    assert.equal(page.data.evaluationRequired, true);
    assert.equal(page.data.errorMessage, EVAL_ERROR.message);
    assert.deepEqual(toasts, ['请先完成教学评估']);

    blocked = false;
    await page.loadGrades();
    assert.equal(page.data.evaluationRequired, false);
    assert.equal(page.data.errorMessage, '');
    assert.equal(page.data.currentGrades[0].course, '概率论');
});

test('exam picker keeps all semesters and searches sessions directly across terms', async () => {
    const { context, nodes } = createGradesHarness();
    const semesters = Array.from({ length: 33 }, (_, i) => ({
        value: String(1993 + i), text: `${1993 + i} 学年秋季`,
    }));
    const exams = [
        { jxzxjh: '1993', ksbh: 'first', name: '补考' },
        { jxzxjh: '2025', ksbh: 'second', name: '补考 <东校区>' },
        { jxzxjh: '2025', ksbh: 'third', name: '期末考试' },
    ];
    context.fetch = async () => ({ json: async () => ({ success: true, semesters, exams }) });
    const search = context.document.getElementById('exam-picker-search');
    let update;
    search.value = '';
    search.addEventListener = (type, handler) => { if (type === 'input') update = handler; };
    await context.gradesShowExamPicker();
    const options = nodes.get('exam-picker-options');
    const initial = options.innerHTML;
    assert.equal((initial.match(/class="semester-option-btn exam-semester"/g) || []).length, 33);
    assert.match(initial, /2025 学年秋季<\/span><small>2 场/);
    assert.match(initial, /1994 学年秋季<\/span><small>0 场/);
    search.value = '补考';
    update();
    assert.match(options.innerHTML, /data-exam-id="first"/);
    assert.match(options.innerHTML, /data-exam-id="second"/);
    assert.doesNotMatch(options.innerHTML, /third/);
    search.value = '2025 补考';
    update();
    assert.match(options.innerHTML, /data-semester-id="2025" data-exam-id="second"/);
    assert.match(options.innerHTML, /补考 &lt;东校区&gt;/);
    assert.match(options.innerHTML, /onclick="examPickExam/);
    assert.doesNotMatch(options.innerHTML, /first|third/);
    search.value = '不存在';
    update();
    assert.equal(options.innerHTML, '');
    assert.match(nodes.get('exam-picker-count').textContent, /没有匹配/);
    search.value = '';
    update();
    assert.equal(options.innerHTML, initial);

    let focused;
    const button = semesterId => ({ dataset: { semesterId }, focus() { focused = this; } });
    const back = button('1993');
    const oldest = button('1993');
    const body = nodes.get('exam-picker-body');
    body.querySelector = () => back;
    context.examPickSemester('1993', '1993 学年秋季');
    assert.equal(focused, back);
    assert.match(options.innerHTML, /data-exam-id="first"/);
    assert.doesNotMatch(options.innerHTML, /second|third/);
    search.value = '2025 补考';
    update();
    assert.match(options.innerHTML, /data-exam-id="second"/);
    context.document.querySelector = () => back;
    context.document.querySelectorAll = () => [button('2025'), oldest];
    context.examBackToSemesters();
    assert.equal(focused, oldest);
});

test('exam results distinguish an empty session, unpublished scores and a published zero', async () => {
    const { context, nodes } = createGradesHarness();
    const grades = [];
    context.fetch = async () => ({ json: async () => ({ success: true, grades }) });
    const show = async () => {
        await context.examPickExam('term', 'exam', '秋季期末');
        return nodes.get('grades-content').innerHTML;
    };
    assert.match(await show(), /该场次没有课程记录.*换个场次/);
    grades.push({ course: '程序设计', score: '', credit: '3' });
    assert.match(await show(), /1 门课程均暂未发布成绩/);
    grades.push({ course: '英语', score: 0, credit: '2' });
    const result = await show();
    assert.match(result, /已发布 1 门，待发布 1 门/);
    assert.match(result, /score-low">0</);
    assert.match(result, /data-term="term"/);
});

test('semester picker prioritizes recent terms and results hide overview metrics', async () => {
    const { context, nodes } = createGradesHarness();
    context.fetch = async () => ({ json: async () => ({
        success: true, semesters: ['2024-2025学年秋', '2025-2026学年秋', '2025-2026学年春'],
    }) });
    await context.gradesShowSemesterPicker();
    const html = nodes.get('semester-picker-list').innerHTML;
    assert.ok(html.indexOf('2025-2026学年春') < html.indexOf('2025-2026学年秋'));
    assert.ok(html.indexOf('2025-2026学年秋') < html.indexOf('2024-2025学年秋'));
    context.renderGradesDashboard({ semester: '2025-2026学年春' }, {}, null);
    assert.equal(nodes.get('grades-overview').hidden, false);
    context.gradesShowResult('学分绩点');
    assert.equal(nodes.get('grades-overview').hidden, true);
});

const savedGrade = time => ({ success: true, stale: true, cached_at: `2026-12-20T${time}:00+08:00` });

test('grade dashboard identifies each historical source and retries only the selected section', async () => {
    const { context, nodes } = createGradesHarness();
    const calls = [];
    const payloads = {
        latest_summary: { ...savedGrade('02:35'), semester: '2026-2027-1', passed: [{ course: '离散数学', score: '65' }] },
        gpa: { ...savedGrade('03:25'), gpa: { 学分绩点: '3.7' } },
        latest_makeup: { ...savedGrade('04:15'), latest_session: { status: 'published' },
            latest_published: { results: [{ course: '大学英语', score: '85' }] } },
    };
    context.fetch = async url => {
        const key = url.split('/').pop();
        calls.push(key);
        return { json: async () => payloads[key] };
    };
    await context.gradesLoadDashboard();
    const panel = nodes.get('grades-content');
    assert.match(panel.innerHTML, /及格成绩和不及格记录.*历史数据.*2026-12-20 02:35/);
    assert.match(panel.innerHTML, /学分绩点.*历史数据.*03:25/);
    assert.match(panel.innerHTML, /补考成绩.*历史数据.*04:15/);
    payloads.latest_summary = { success: false, message: '连接失败' };
    await context.gradesRetrySection('summary');
    assert.equal(calls.length, 4);
    assert.equal(calls[3], 'latest_summary');
    assert.match(panel.innerHTML, /连接失败/);
    assert.match(panel.innerHTML, /大学英语/);
    assert.match(panel.innerHTML, /总体绩点.*3\.7/);
    assert.doesNotMatch(panel.innerHTML, /离散数学/);
    assert.equal(nodes.get('grades-overview').hidden, true);
    payloads.gpa = { success: true, gpa: { 学分绩点: '3.9' } };
    await context.gradesRetrySection('gpa');
    assert.match(panel.innerHTML, /3\.9/);
    assert.doesNotMatch(panel.innerHTML, /03:25/);
    vm.runInContext('state.academicCacheGeneration++', context);
    await context.gradesRetrySection('summary');
    assert.equal(calls.length, 5);
});

test('secondary views and pickers label saved responses and reject blocked history', async () => {
    const { context, nodes } = createGradesHarness();
    let data = savedGrade('05:38');
    context.fetch = async () => ({ json: async () => data });
    for (const query of [
        () => context.gradesPickSemester('秋季'),
        () => context.gradesLoadGpa(),
        () => context.examPickExam('term', 'exam', '期末考试'),
        () => context.gradesShowCurrentSemester(),
        () => context.gradesLoadFailed(),
    ]) {
        await query();
        assert.match(nodes.get('grades-content').innerHTML, /历史数据.*05:38/);
    }
    await context.gradesShowSemesterPicker();
    assert.match(nodes.get('semester-picker-list').innerHTML, /学期列表.*05:38/);
    await context.gradesShowExamPicker();
    assert.match(nodes.get('exam-picker-body').innerHTML, /考试场次.*05:38/);
    data = { ...savedGrade('05:38'), code: EVAL_ERROR.code, grades: [{ course: '受限课程' }] };
    await context.gradesRetryEvaluationBlockedQuery('picker');
    assertCleanNoticeCopy(nodes.get('exam-picker-body').innerHTML);
    await context.gradesShowCurrentSemester();
    assertCleanNoticeCopy(nodes.get('grades-content').innerHTML);
    assert.doesNotMatch(nodes.get('grades-content').innerHTML, /受限课程|历史数据/);
});

test('makeup failure keeps section heading and GPA retry shows in-place loading while summary failed', async () => {
    const { context, nodes } = createGradesHarness();
    let resolveGpaRetry;
    let gpaAttempt = 0;
    context.fetch = async url => {
        if (url.endsWith('/api/grades/latest_summary')) {
            return { json: async () => ({ success: false, message: '主成绩暂不可用' }) };
        }
        if (url.endsWith('/api/grades/gpa')) {
            gpaAttempt++;
            if (gpaAttempt === 1) return { json: async () => ({ success: false, message: '绩点超时' }) };
            return new Promise(resolve => {
                resolveGpaRetry = () => resolve({ json: async () => ({ success: true, gpa: { 学分绩点: '3.95' } }) });
            });
        }
        if (url.endsWith('/api/grades/latest_makeup')) {
            return { json: async () => ({ success: false, message: '补考超时' }) };
        }
        throw new Error(`unexpected: ${url}`);
    };
    await context.gradesLoadDashboard();
    const panel = nodes.get('grades-content');
    assert.match(panel.innerHTML, /<section class="makeup-summary"><h3>补考成绩<\/h3>[\s\S]*补考超时[\s\S]*aria-label="重新查询补考成绩"/);
    assert.match(panel.innerHTML, /aria-label="重新查询学分绩点"/);
    assert.doesNotMatch(panel.innerHTML, /\u00b7/);

    const retryPromise = context.gradesRetrySection('gpa');
    assert.match(panel.innerHTML, /正在重新查询学分绩点/);
    resolveGpaRetry();
    await retryPromise;
    assert.match(panel.innerHTML, /总体绩点.*3\.95/);
    assert.match(panel.innerHTML, /主成绩暂不可用/);
    assert.match(panel.innerHTML, /补考超时/);
});

test('retrying summary does not falsely display makeup loading when makeup already settled stale', async () => {
    const { context, nodes } = createGradesHarness();
    let resolveSummaryRetry;
    let summaryAttempt = 0;
    context.fetch = async url => {
        if (url.endsWith('/api/grades/latest_summary')) {
            summaryAttempt++;
            if (summaryAttempt === 1) {
                return { json: async () => ({ ...savedGrade('02:35'), semester: '2026-2027-1', passed: [{ course: '线代', score: '80' }] }) };
            }
            return new Promise(resolve => {
                resolveSummaryRetry = () => resolve({ json: async () => ({ success: true, semester: '2026-2027-1', passed: [{ course: '线代', score: '82' }] }) });
            });
        }
        if (url.endsWith('/api/grades/gpa')) return { json: async () => ({ success: true, gpa: { 学分绩点: '3.6' } }) };
        if (url.endsWith('/api/grades/latest_makeup')) {
            return { json: async () => ({ ...savedGrade('02:35'), latest_session: { status: 'published' }, latest_published: { results: [{ course: '英语', score: '78' }] } }) };
        }
        throw new Error(`unexpected: ${url}`);
    };
    await context.gradesLoadDashboard();
    const retryPromise = context.gradesRetrySection('summary');
    assert.doesNotMatch(nodes.get('grades-content').innerHTML, /正在查询补考场次与成绩/);
    resolveSummaryRetry();
    await retryPromise;
    assert.match(nodes.get('grades-content').innerHTML, /线代.*82/);
    assert.match(nodes.get('grades-content').innerHTML, /补考成绩.*历史数据/);
    context.openGradeRecords('makeup');
    assert.match(nodes.get('grade-record-body').innerHTML, /英语.*78/);
});

test('grades holiday notice stays hidden until non-member free state is confirmed and hides for members or locked config', async () => {
    const { context, nodes } = createGradesHarness();
    const notice = context.document.getElementById('grades-holiday-notice');
    notice.hidden = true;

    let resolveMemberStatus;
    let memberStatusCalls = 0;
    let memberStatusPayload = {
        success: true,
        data: { is_member: false, is_expired: false, grades_require_member: false },
    };
    let gradeSummaryPayload = {
        success: true,
        semester: '2026-2027学年第一学期',
        passed: [{ course: '高等数学', credit: '5', score: '89' }],
        failed: { current: [], past: [] },
    };

    context.fetch = async url => {
        if (url.endsWith('/api/member/status')) {
            memberStatusCalls++;
            if (resolveMemberStatus) {
                return new Promise(resolve => {
                    const done = resolveMemberStatus;
                    resolveMemberStatus = null;
                    done(payload => resolve({ json: async () => payload }));
                });
            }
            return { json: async () => memberStatusPayload };
        }
        if (url.endsWith('/api/grades/latest_summary')) return { json: async () => gradeSummaryPayload };
        if (url.endsWith('/api/grades/gpa')) return { json: async () => ({ success: true, gpa: { 学分绩点: '3.7' } }) };
        if (url.endsWith('/api/grades/latest_makeup')) return { json: async () => ({ success: true, latest_session: null, latest_published: null }) };
        throw new Error(`unexpected: ${url}`);
    };

    const remountGrades = () => {
        context.unmountGrades();
        vm.runInContext("pageResources('grades').activate();", context);
        context.mountGrades();
    };

    // Guest state: never shown.
    vm.runInContext("isGuestMode = true; currentUsername = null; currentMemberStatus = null;", context);
    context.syncGradesHolidayNotice();
    assert.equal(notice.hidden, true);

    // 1) Non-member + free mode: hidden while member status is in flight (no flicker), visible once confirmed.
    let releasePendingStatus;
    resolveMemberStatus = responder => { releasePendingStatus = responder; };
    vm.runInContext("isGuestMode = false; currentUsername = '2415100001'; currentMemberStatus = null;", context);
    context.mountGrades();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(memberStatusCalls, 1);
    assert.equal(notice.hidden, true);

    releasePendingStatus(memberStatusPayload);
    await new Promise(resolve => setTimeout(resolve, 15));
    assert.equal(notice.hidden, false);

    // 2) Active member: hidden immediately on account switch, during load, and after status resolves.
    vm.runInContext("rememberBoundUsername('2415100002', { syncStorage: false }); currentUsername = '2415100002'; isGuestMode = false;", context);
    assert.equal(notice.hidden, true);
    memberStatusPayload = {
        success: true,
        data: { is_member: true, member_type: 'basic', grades_require_member: false },
    };
    remountGrades();
    assert.equal(notice.hidden, true);
    await new Promise(resolve => setTimeout(resolve, 15));
    assert.equal(memberStatusCalls, 2);
    assert.equal(vm.runInContext('currentMemberStatus?.is_member', context), true);
    assert.equal(notice.hidden, true);

    // 3a) Non-member when backend turns on grades_require_member (reported by /api/member/status): hidden.
    vm.runInContext("rememberBoundUsername('2415100003', { syncStorage: false }); currentUsername = '2415100003'; isGuestMode = false;", context);
    memberStatusPayload = {
        success: true,
        data: { is_member: false, is_expired: true, grades_require_member: true },
    };
    remountGrades();
    await new Promise(resolve => setTimeout(resolve, 15));
    assert.equal(memberStatusCalls, 3);
    assert.equal(vm.runInContext('currentMemberStatus?.grades_require_member', context), true);
    assert.equal(notice.hidden, true);

    // 3b) Non-member was viewing free mode, then backend enables grades_require_member mid-session and grade API returns require_member: hides immediately.
    memberStatusPayload = {
        success: true,
        data: { is_member: false, is_expired: false, grades_require_member: false },
    };
    vm.runInContext("rememberBoundUsername('2415100004', { syncStorage: false }); currentUsername = '2415100004'; isGuestMode = false;", context);
    remountGrades();
    await new Promise(resolve => setTimeout(resolve, 15));
    assert.equal(memberStatusCalls, 4);
    assert.equal(notice.hidden, false);

    gradeSummaryPayload = {
        success: false,
        require_member: 'basic',
        message: '此功能需要基础会员，请前往会员购买页面开通',
    };
    await context.gradesLoadDashboard();
    assert.equal(notice.hidden, true);
    assert.match(nodes.get('grades-content').innerHTML, /此功能需要基础会员/);

    // Re-querying after a membership purchase must not reuse the previously free status.
    memberStatusPayload = { success: true, data: { is_member: true, grades_require_member: true } };
    gradeSummaryPayload = { success: true, semester: '2026秋', passed: [] };
    await context.gradesLoadDashboard();
    assert.equal(memberStatusCalls, 6);
    assert.equal(notice.hidden, true);
});

test('免费提示只跟随明确的免费状态和正常返回的最新成绩，不与错误或历史数据并列', async () => {
    const { context } = createGradesHarness();
    context.currentUsername = 'student';
    const notice = context.document.getElementById('grades-holiday-notice');
    const free = {is_member:false, grades_require_member:false};
    const current = {success:true, semester:'2026-2027-1', passed:[]};
    let member = free, summary = current, makeup = {success:true};
    context.fetch = async url => {
        if (url.endsWith('/api/member/status')) return {json:async () => ({success:true,data:member})};
        if (url.endsWith('/latest_summary')) return {json:async () => summary};
        if (url.endsWith('/latest_makeup')) return {json:async () => makeup};
        return {json:async () => ({success:true, gpa:{}, grades:[]})};
    };
    await context.mountGrades();
    assert.equal(notice.hidden, false);
    for (member of [null, {is_member:false}, {...free,invalid_expiry:true}]) {
        await context.gradesLoadDashboard();
        assert.equal(notice.hidden, true);
    }
    member = free;
    for (summary of [EVAL_ERROR, {...current, stale:true}, {success:false}, {...current, semester:''}]) {
        await context.gradesLoadDashboard();
        assert.equal(notice.hidden, true);
    }
    summary = current;
    for (makeup of [EVAL_ERROR, {success:true,stale:true}, {success:true,errors:[{message:'场次读取失败'}]}]) {
        await context.gradesLoadDashboard();
        assert.equal(notice.hidden, true);
    }
    makeup = {success:true};
    await context.gradesLoadDashboard('2025-2026-2');
    assert.equal(notice.hidden, true);
    await context.gradesLoadDashboard();
    assert.equal(notice.hidden, false);
    context.unmountGrades();
    assert.equal(notice.hidden, true);
});

test('账号提醒在临时登录和禁用存储时使用独立的内存记录', () => {
    const { context } = createGradesHarness();
    const saved = new Map();
    context.localStorage.getItem = key => saved.get(key);
    context.localStorage.setItem = (key, value) => saved.set(key, value);
    context.setNoticeDismissal('notice', 'first');
    context.temporarySessionExpiresAt = Date.now() + 600000;
    assert.ok(!context.getNoticeDismissal('notice'));
    context.setNoticeDismissal('notice', 'second');
    assert.equal(context.getNoticeDismissal('notice'), 'second');
    assert.equal(saved.get('notice'), 'first');
    context.temporarySessionExpiresAt = null;
    assert.equal(context.getNoticeDismissal('notice'), 'first');
    context.localStorage.setItem = () => { throw new Error('storage unavailable'); };
    context.setNoticeDismissal('notice', 'third');
    assert.equal(context.getNoticeDismissal('notice'), 'third');
});
