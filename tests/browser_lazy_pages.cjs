// No application server or real accounts. All requests, including imports, are intercepted.
const assert = require('node:assert/strict');
const path = require('node:path');
const playwright = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { renderedIndex } = require('./browser_schedule_actions.cjs');
const root = path.resolve(__dirname, '..');
const deferred = ['lab', 'lab-report-pdf', 'lab-reports', 'course-selection', 'classrooms',
    'study-range', 'study-finder', 'study-results'].map(file => file + '.js');
const gradeAssets = ['grades.js', 'grade-alerts.js', 'grade-trend.js', 'notices.js', 'grades.css', 'grade-picker.css',
    'grade-workspace.css', 'grade-trend.css'];
const feedbackAssets = ['feedback.js', 'feedback-inbox.js', 'feedback.css'];
const pageStyles = ['lab.css', 'course-selection.css', 'study.css', 'study-finder.css', 'papers.css'];
const rooms = {
    date:'2026-10-21', today:'2026-10-21', period:1, first:'2026-09-07', last:'2027-02-28',
    periods:Array.from({length:10}, (_, i) => [500+i*60, 545+i*60]),
    total:0, campuses:['仙林校区'], default_campus:'仙林', buildings:{}, rooms:[],
};

async function check(browser) {
    const page = await browser.newPage({serviceWorkers:'block', reducedMotion:'reduce'});
    page.setDefaultTimeout(5000);
    const errors = [], requests = [];
    const count = name => requests.filter(item => item === name).length;
    const imports = () => requests.filter(item => deferred.includes(item));
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => {
        const { origin, pathname } = new URL(route.request().url());
        if (origin !== 'http://urp.test') return route.abort();
        if (pathname === '/') return route.fulfill({ contentType:'text/html', body:renderedIndex });
        if (pathname.startsWith('/static/')) {
            requests.push(path.basename(pathname));
            return route.fulfill({path:path.join(root, pathname)});
        }
        requests.push(pathname);
        const basic = {success:true, bound:true, username:'student', account:'student', announcements:[], event:null};
        const mock = {
            '/api/lab/status':{student_id:'student', password_bound:false},
            '/api/course_selection/overview':{data:{available:false, message:'选课暂未开放'}},
            '/api/classrooms':{data:rooms},
            '/api/grades/latest_summary':{semester:'2026秋',passed:[{course:'离线测试课',credit:'3',score:'95'}],
                failed:{current:[],past:[]}},
            '/api/grades/gpa':{gpa:{学分绩点:'3.8'}},
            '/api/grades/latest_makeup':{latest_session:null,latest_published:null},
            '/api/member/status':{data:{is_member:true,member_type:'basic',expire_time:'2030-12-01T00:00:00'}},
            '/api/member/orders':{data:[]},
            '/api/feedback/unread':{feedback_summary:{success:true,account:'student',unread_count:0,latest_reply_id:0}},
            '/api/grade-alerts':{ok:true,state:'off'},
        };
        return route.fulfill({json:{...basic, ...mock[pathname]}});
    });
    const home = () => page.waitForFunction(() => window.URP?.store.getState().currentPage === 'home');
    await page.goto('http://urp.test/');
    await home();
    assert.deepEqual(imports(), []);
    const cold = () => requests.filter(item => [...gradeAssets, ...pageStyles, 'chat.js', 'member.js',
        'evaluation.js', ...feedbackAssets].includes(item));
    assert.deepEqual(cold(), [], '首页不请求成绩和未访问页面的脚本与样式');
    assert.equal(await page.evaluate(() => {
        URP.lab.resetLabState();
        return typeof loadLabPage === 'function' && typeof URP.lab.initializeLab === 'function'
            && typeof submitSelectedCourses === 'function' && typeof URP.courseSelection.dropSelectedCourse === 'function'
            && gradesScoreClass('92') === 'score-high' && URP.grades.gradesScoreClass('59') === 'score-low';
    }), true);
    // 通过实际模块入口检查首次进入前的同步接口，覆盖访客与已绑定账号。
    for (const guest of [false,true]) {
        assert.equal(await page.evaluate(isGuestMode => {
            URP.store.setState({isGuestMode});
            const rows = [{course:'<课程>',score:0,credit:0}];
            const retry = document.createElement('div');
            let retried = false;
            renderRetryState(retry, '<重试>', () => { retried = true; });
            retry.querySelector('button').click();
            URP.feedback.displayFeedbackList([{id:42,content:'<反馈>'}], []);
            toggleReplyBox(42);
            return gradesCurrentSemesterGpa({'学分绩点':3.5}) === 3.5
                && URP.grades.gradesCurrentSemesterGpa({semester_details:[{'学年学期':'2026秋','学分绩点':3.5}]}, '2026秋') === 3.5
                && [gradesBuildSimpleTable(rows), gradesBuildFailedTable(rows), gradesBuildLatestSummary({passed:rows}),
                    gradesBuildMakeupTable(rows)].every(s => typeof s === 'string' && s.includes('&lt;课程&gt;'))
                && typeof gradesBuildMakeupSummary() === 'string' && typeof gradesBuildEvaluationNotice() === 'string'
                && formatFeedbackContent('<x>') === '&lt;x&gt;' && formatFeedbackTime('bad') === ''
                && retried && retry.querySelector('p').textContent === '<重试>'
                && !document.getElementById('reply-box-42').hidden
                && URP.feedback.buildFeedbackCard({id:1,content:'<test>'}).includes('&lt;test&gt;');
        }, guest), true);
    }
    for (const name of ['lab', 'course-selection', 'classrooms', 'grades', 'papers', 'member', 'evaluation', 'feedback']) {
        await page.evaluate(key => switchPage(key), name);
        await page.locator('#page-' + name + ' [data-page-access-gate] button').waitFor();
    }
    await page.evaluate(() => { URP.store.setState({isGuestMode:false}); switchPage('home'); });
    assert.deepEqual(imports(), []);
    assert.deepEqual(cold(), [], '访客权限门不触发延迟资源');

    await page.evaluate(() => switchPage('member'));
    await page.locator('#member-status-card .member-term').waitFor();
    assert.deepEqual(requests.filter(item => feedbackAssets.includes(item)), [], '会员页复用重试控件，无需下载反馈详情');

    // 收件箱仍在下载时离页、换号，旧入口不能读取反馈或确认已读。
    let allowInbox;
    const inboxGate = new Promise(resolve => { allowInbox = resolve; });
    await page.route('**/feedback-inbox.js*', async route => { await inboxGate; await route.fallback(); }, {times:1});
    await Promise.all([page.waitForRequest('**/feedback-inbox.js*'),
        page.evaluate(() => openHomeShortcut('feedback', {showReplies:true}))]);
    await page.locator('#page-feedback > .loading').waitFor();
    assert.ok(await page.locator('#feedback-form').isHidden());
    await page.evaluate(() => { switchPage('home'); switchPage('feedback'); URP.store.setState({currentUsername:'other'}); });
    allowInbox();
    await page.locator('#page-feedback > .error-message').filter({hasText:'账号已切换'}).waitFor();
    assert.deepEqual(requests.filter(item => item.startsWith('/api/feedback')), []);
    await page.evaluate(() => {
        URP.store.setState({currentUsername:'student'});
        openHomeShortcut('feedback', {showReplies:true});
    });
    await page.locator('#feedback-inbox-status').getByText('没有未读回复了。').waitFor();
    await page.locator('#feedback-list-content .feedback-empty').waitFor();
    assert.equal(count('/api/feedback'), 1);
    assert.equal(count('/api/feedback/unread'), 1);
    await page.evaluate(() => switchPage('home'));
    assert.equal(await page.locator('#feedback-inbox-status').textContent(), '');
    for (const asset of feedbackAssets) assert.equal(count(asset), 1, asset);

    // CSS 未加载时不展示无样式控件。换号或离页后，不得再发起上个账号的查询。
    let allowStyle;
    const cssGate = new Promise(resolve => { allowStyle = resolve; });
    await page.route('**/grade-workspace.css*', async route => { await cssGate; await route.fallback(); }, {times:1});
    await Promise.all([page.waitForRequest('**/grade-workspace.css*'), page.evaluate(() => switchPage('grades'))]);
    await page.locator('#page-grades > .loading').waitFor();
    assert.ok(await page.locator('#grades-one-click').isHidden());
    await page.evaluate(() => { switchPage('home'); switchPage('grades'); URP.store.setState({currentUsername:'other'}); });
    allowStyle();
    await page.locator('#page-grades > .error-message').filter({hasText:'账号已切换'}).waitFor();
    assert.equal(count('/api/grades/latest_summary'), 0);
    await page.evaluate(() => { URP.store.setState({currentUsername:'student'}); switchPage('home'); });
    await page.locator('.home-feature-card', {hasText:'成绩与绩点'}).click();
    await page.locator('#grades-content').getByText('离线测试课').waitFor();
    assert.equal(count('/api/grades/latest_summary'), 1);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'grades-page-title');
    await page.evaluate(() => switchPage('home'));
    await page.click('#desktop-navigation [data-page=grades]');
    await page.locator('#grades-content').getByText('离线测试课').waitFor();
    for (const asset of gradeAssets) assert.equal(count(asset), 1, asset);
    await page.evaluate(() => switchPage('home'));

    // Hold a dependency while two visits share a single module fetch.
    let unblock;
    const gate = new Promise(resolve => { unblock = resolve; });
    await page.route('**/lab-reports.js*', async route => { await gate; await route.fallback(); });
    await Promise.all([
        page.waitForRequest('**/lab-reports.js*'),
        page.locator('#desktop-navigation [data-page="lab"]').click(),
    ]);
    await page.locator('#page-lab > .loading').waitFor();
    assert.ok(await page.locator('#page-lab .lab-wrap').isHidden());
    await page.evaluate(() => { void loadLabPage(); switchPage('home'); openHomeShortcut('lab'); });
    unblock();
    await page.locator('#lab-connection').waitFor();
    assert.equal(count('/api/lab/status'), 1);
    assert.equal(await page.evaluate(() => document.activeElement === document.querySelector('#page-lab h2')), true);
    assert.deepEqual(imports().sort(), deferred.slice(0, 3).sort());

    // Changing identity while an import is in flight invalidates the mount.
    let resume;
    const held = new Promise(resolve => { resume = resolve; });
    await page.route('**/course-selection.js*', async route => { await held; await route.fallback(); });
    await page.evaluate(() => switchPage('home'));
    await Promise.all([
        page.waitForRequest('**/course-selection.js*'),
        page.locator('.home-feature-grid button', {hasText:'网上选课'}).click(),
    ]);
    await page.evaluate(() => URP.store.setState({currentUsername:'other'}));
    resume();
    await page.locator('#page-course-selection > .error-message').filter({hasText:'账号已切换'}).waitFor();
    assert.equal(count('/api/course_selection/overview'), 0);
    await page.evaluate(() => { URP.store.setState({currentUsername:'student'}); switchPage('course-selection'); });
    await page.locator('#cs-feedback').getByText('选课暂未开放').waitFor();
    assert.equal(count('/api/course_selection/overview'), 1);

    await page.setViewportSize({width:390, height:844});
    await page.locator('#mobile-nav-more').click();
    await page.locator('#page-more .more-feature', {hasText:'空教室查询'}).click();
    await page.locator('#page-classrooms [data-mode=weekly]').click();
    await page.locator('.finder:not([inert]) [name="period"]').waitFor();
    assert.equal(count('/api/classrooms'), 1);
    await page.evaluate(() => { switchPage('home'); switchPage('classrooms'); });
    await page.locator('.study-controls:not([inert]) #study-period').waitFor();
    assert.equal(count('/api/classrooms'), 2);
    assert.deepEqual(imports().sort(), [...deferred].sort());
    for (const name of pageStyles.filter(name => name !== 'papers.css')) assert.equal(count(name), 1, name);
    assert.equal(count('papers.css'), 0);

    await page.reload();
    await home();
    await page.route('**/grade-picker.css*', route => route.abort(), {times:1});
    await page.evaluate(() => switchPage('grades'));
    await page.locator('#page-grades').getByRole('button', {name:'重新加载网页'}).waitFor();
    assert.equal(count('/api/grades/latest_summary'), 2);
    const priorStyles = gradeAssets.filter(key => key.endsWith('.css')).map(key => [key, count(key)]);
    await page.evaluate(() => { switchPage('home'); switchPage('grades'); });
    await page.locator('#grades-content').getByText('离线测试课').waitFor();
    for (const [name, n] of priorStyles) {
        assert.equal(count(name), n + Number(name === 'grade-picker.css'), '只重试失败的样式 ' + name);
    }

    // A failed child import may stay in the browser's module map until reload.
    await page.reload();
    await home();
    await page.route('**/lab-reports.js*', route => route.abort(), {times:1});
    await page.evaluate(() => switchPage('lab'));
    await page.locator('#page-lab').getByRole('button', {name:'重新加载网页'}).click();
    await home();
    await page.evaluate(() => switchPage('lab'));
    await page.locator('#lab-connection').waitFor();
    assert.equal(count('/api/lab/status'), 2);

    // A tab opened before the report switch shipped can fetch the newer lazy module.
    // The old document has the status nav, but no kind picker or filter wrapper.
    await page.reload();
    await home();
    await page.evaluate(() => {
        const tabs = document.getElementById('lab-tabs');
        tabs.closest('.lx-filters').replaceWith(tabs);
        switchPage('lab');
    });
    await page.locator('#lab-connection').waitFor();
    await page.locator('#lab-query:enabled').waitFor();
    assert.equal(count('/api/lab/status'), 3);
    await page.evaluate(() => { switchPage('home'); switchPage('lab'); });
    await page.locator('#lab-query:enabled').waitFor();
    assert.equal(count('/api/lab/status'), 4);
    assert.equal(await page.locator('#lab-kinds').count(), 1);
    // 键盘聚焦只预取资源，不会在点击前查成绩、会员或出分提醒。
    await page.reload();
    await home();
    const entry = page.locator('.home-feature-card[data-preload-page=grades]');
    const beforeFocus = [count('/api/grades/latest_summary'), count('/api/grade-alerts')];
    await Promise.all([page.waitForResponse('**/grade-alerts.js*'), entry.focus()]);
    assert.deepEqual([count('/api/grades/latest_summary'), count('/api/grade-alerts')], beforeFocus);
    await entry.press('Enter');
    await page.locator('#grades-content').getByText('离线测试课').waitFor();
    assert.equal(count('/api/grades/latest_summary'), beforeFocus[0] + 1);
    assert.deepEqual(errors, []);
}

(async () => {
    const engine = process.env.BROWSER || 'chromium';
    const browser = await playwright[engine].launch({headless:true,
        executablePath:engine === 'webkit' ? process.env.WEBKIT_EXECUTABLE : undefined});
    try {
        await check(browser);
        console.log('PASS: deferred imports, account and navigation guards, focus, entry points and reload');
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
