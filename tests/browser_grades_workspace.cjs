// Exercise the Jinja template and real app modules with offline-only grade fixtures.
const assert = require('node:assert/strict');
const { withSchedulePage } = require('./browser_schedule_actions.cjs');

const latest = '2026-2027学年第一学期';
const previous = '2025-2026学年第二学期';
const other = '2025-2026学年第一学期';
const passed = [
    {course:'数据结构与算法', credit:'3', score:'88'},
    {course:'学术写作与信息检索', credit:'1.5', score:'优秀'},
    {course:'数学建模', credit:'2', score:100},
    {course:'大学英语', credit:'2', score:'76.5'},
];
const failed = {
    current:[{course:'线性代数', credit:'3', score:'56', exam_time:'20260623'}],
    past:[{course:'高等数学', credit:'4', score:'52', exam_time:'20250110'}],
};
const gradeData = {
    latest_summary:{semester:latest, passed, failed},
    semesters:{semesters:[other,latest,previous]},
    failed,
    gpa:{gpa:{
        '学分绩点':'3.38', '学位绩点':'3.46', '加权学分学位绩点':'3.42',
        '学期绩点明细':[
            {'学年学期':latest, '学分绩点':'3.61', '学位绩点':'3.70', '总学分':'8.5'},
            {'学年学期':previous, '学分绩点':'3.19', '学位绩点':'3.28', '总学分':'2'},
        ],
    }},
    exam_sessions:{
        semesters:[{text:previous,value:'2025-2026-2-1'},{text:latest,value:'2026-2027-1-1'}],
        exams:[
            {jxzxjh:'2026-2027-1-1', ksbh:'a', name:'仙林校区期末考试'},
            {jxzxjh:'2026-2027-1-1', ksbh:'b', name:'鼓楼校区期末考试'},
            {jxzxjh:'2025-2026-2-1', ksbh:'c', name:'鼓楼校区春季补考'},
        ],
    },
    latest_makeup:{
        latest_session:{label:latest, status:'pending', pending_count:1,
            pending_results:[{course:'工程制图',credit:2,score:'',sessions:['仙林校区补考']}]},
        latest_published:{label:previous,results:[
            {course:'补考课程', credit:'3', score:'68', sessions:['鼓楼校区春季补考']},
        ]},
    },
    current:{success:false,message:'本学期成绩查询未开放'},
};
const examScores = {
    a:[
        {course:'实际零分', credit:2, score:0},
        {course:'待发布课程', credit:3, score:''},
        {course:'计算机专业基础理论与综合应用设计实践（双语教学）',credit:4,score:'95'},
    ],
    b:[],
    c:[{course:'春季补考课程',credit:'2',score:'67'}],
};
const requests = [];
async function reply(url, request) {
    if (url.pathname === '/api/member/status') return {data:{is_member:true,member_type:'basic'}};
    if (url.pathname === '/api/grade-alerts') {
        assert.equal(request.method(), 'GET');
        return {ok:true,state:'off',masked_email:'',include_scores:false,message:''};
    }
    if (!url.pathname.startsWith('/api/grades/')) return;
    assert.equal(request.method(), 'GET');
    assert.ok(request.headers()['x-device-id']);
    const query = url.pathname.split('/').at(-1);
    const params = Object.fromEntries(url.searchParams);
    requests.push({query,...params});
    if (query === 'by_semester') {
        if (params.semester === latest) return {semester:latest, grades:passed};
        return {semester:params.semester, grades:[{course:params.semester === previous ? '上学期课程' : '早期课程',credit:'2',score:'82'}]};
    }
    if (query === 'exam_scores') return {grades:examScores[params.ksbh]};
    return gradeData[query] || {success:false,message:'未预期的查询 '+query};
}

async function check(page) {
    const grades = page.locator('#page-grades');
    const content = grades.locator('#grades-content');
    const view = name => grades.locator(`.gw-nav [data-grade-query="${name}"]`);
    const link = name => grades.locator(`.gw-links [data-grade-query="${name}"]`);
    const term = grades.locator('.gw-term');
    const sort = content.locator('.gw-sort');
    const table = content.locator('.gw-table');
    const scores = () => table.locator('tbody tr td:last-child').allInnerTexts();
    const gpa = grades.locator('#grades-kpi-gpa');
    const credits = grades.locator('#grades-kpi-credits');
    const record = page.locator('#grade-record-modal');
    const semesterPicker = page.locator('#semester-picker-modal');
    const sessions = page.locator('#exam-picker-modal');
    const alertButton = grades.locator('#grade-alerts-trigger');
    const requestsFor = query => requests.filter(call => call.query === query);

    async function dismiss(modal,trigger) {
        await page.keyboard.press('Escape');
        await modal.waitFor({state:'hidden'});
        assert.ok(await trigger.evaluate(el => el === document.activeElement), '关闭后应恢复焦点');
    }
    async function fits(scope) {
        const overflow = await scope.evaluate(root => {
            const errors = [];
            if (document.documentElement.scrollWidth > innerWidth + 1) errors.push('页面横向溢出');
            for (const el of root.querySelectorAll('table, th, td, button, input, .gw-nav')) {
                if (!el.clientWidth) continue;
                const rect = el.getBoundingClientRect();
                if (rect.left < -1 || rect.right > innerWidth + 1 || el.scrollWidth > el.clientWidth + 1) {
                    errors.push(el.tagName+' '+el.textContent.trim().slice(0,32));
                }
            }
            return errors;
        });
        assert.deepEqual(overflow, [], '内容应能完整显示 '+page.viewportSize().width+'px: '+overflow);
    }
    async function checkTerm(name,points,total) {
        await table.getByText(name,{exact:true}).waitFor();
        await gpa.filter({hasText:points}).waitFor();
        assert.equal((await gpa.innerText()).trim(),points);
        assert.equal((await credits.innerText()).trim(),total);
        assert.equal(await view('summary').getAttribute('aria-pressed'),'true');
    }

    await page.locator('#mobile-bottom-nav [data-page="grades"]').tap();
    await checkTerm('数据结构与算法','3.61','8.5');
    assert.deepEqual(await scores(), ['88','优秀','100','76.5']);
    assert.equal(await grades.locator('#grades-kpi-count').innerText(),'4');
    assert.ok((await term.innerText()).includes(latest));
    assert.equal(requestsFor('current').length,0);
    assert.equal(requestsFor('exam_scores').length,0);
    for (const theme of ['workspace','classic','glass','paper','garden','clay']) {
        for (const scheme of ['light','dark']) {
            await page.evaluate(({theme,scheme}) => {
                document.documentElement.dataset.uiTemplate = theme;
                document.documentElement.dataset.colorScheme = scheme;
            }, {theme,scheme});
            for (const [width,height] of [[320,568],[390,844],[1360,840]]) {
                await page.setViewportSize({width,height});
                await fits(grades);
            }
        }
    }
    await page.setViewportSize({width:390,height:844});

    // 避免 iOS 把表头的文本箭头渲染成彩色表情，点图标也应能排序。
    const sortIcon = sort.locator('svg[aria-hidden="true"]');
    assert.equal((await sort.textContent()).trim(), '成绩');
    const strengths = () => sortIcon.locator('path').evaluateAll(paths =>
        paths.map(path => Number(getComputedStyle(path).opacity)));
    assert.deepEqual(await strengths(), [1, 1]);
    // Numeric sorting, text last, then restore the published order without querying again.
    const queries = requestsFor('latest_summary').length;
    for (const [order, expected] of [
        ['descending',['100','88','76.5','优秀']],
        ['ascending',['76.5','88','100','优秀']],
        ['none',['88','优秀','100','76.5']],
    ]) {
        await sortIcon.tap();
        assert.equal(await table.locator('th[aria-sort]').getAttribute('aria-sort'),order);
        const [up, down] = await strengths();
        assert.ok(order === 'descending' ? down > up : order === 'ascending' ? up > down : up === down);
        assert.deepEqual(await scores(),expected);
    }
    assert.equal(requestsFor('latest_summary').length,queries);
    await alertButton.click();
    await page.locator('#grade-alerts-modal').waitFor();
    await dismiss(page.locator('#grade-alerts-modal'),alertButton);

    const risk = grades.locator('.gw-risk');
    await risk.click();
    await record.getByText('线性代数',{exact:true}).waitFor();
    assert.match(await record.innerText(),/56/);
    assert.match(await record.innerText(),/高等数学/);
    assert.match(await record.innerText(),/52/);
    await fits(record);
    await record.locator('[data-record-action="makeup"]').click();
    await record.getByText('补考课程',{exact:true}).waitFor();
    await record.locator('[data-record-action="failed"]').click();
    await record.getByText('线性代数',{exact:true}).waitFor();
    await dismiss(record,risk);
    await link('makeup').click();
    await record.getByText('补考课程',{exact:true}).waitFor();
    for (const text of [latest,previous,'工程制图','鼓楼校区春季补考','68']) {
        assert.ok((await record.innerText()).includes(text),'补考弹窗缺少 '+text);
    }
    await fits(record);
    await dismiss(record,link('makeup'));
    await link('current').click();
    await content.getByText(/本学期成绩查询未开放/).first().waitFor();
    await grades.locator('#grades-result-back').click();
    await checkTerm('数据结构与算法','3.61','8.5');
    assert.ok(await link('current').evaluate(el => document.activeElement === el));

    // Selecting a historical term must recalculate both KPIs and keep reload scoped to it.
    await term.click();
    const options = semesterPicker.locator('#semester-picker-list button');
    await options.first().waitFor();
    const labels = await options.allInnerTexts();
    assert.deepEqual(labels.map(text => [latest,previous,other].find(t => text.includes(t))),[latest,previous,other]);
    await options.filter({hasText:other}).click();
    await checkTerm('早期课程','-','2'); // No per-term GPA, never substitute cumulative GPA.
    await term.click();
    await options.filter({hasText:previous}).click();
    await checkTerm('上学期课程','3.19','2');
    await Promise.all([page.waitForRequest('**/api/grades/by_semester?*'),grades.locator('.gw-reload').click()]);
    await checkTerm('上学期课程','3.19','2');
    assert.equal(requestsFor('by_semester').at(-1).semester,previous);
    await view('gpa').click();
    await content.locator('[data-gpa-term]').first().waitFor();
    assert.match(await content.innerText(),/累计学分绩点\s*3\.38/);
    assert.match(await content.innerText(),/3\.46/);
    assert.match(await content.innerText(),/3\.42/);
    await content.locator('[data-gpa-term]').filter({hasText:'3.61'}).click();
    await content.locator('[data-gpa-courses]').click();
    await checkTerm('数据结构与算法','3.61','8.5');

    // Never guess an exam session when two campuses published separate results.
    await view('exam').click();
    await content.getByText('仙林校区期末考试',{exact:true}).waitFor();
    assert.equal(requestsFor('exam_scores').length,0);
    await content.getByText('仙林校区期末考试',{exact:true}).click();
    await table.getByText('实际零分').waitFor();
    assert.deepEqual(await scores(),['0','暂未发布','95']);
    assert.match(await content.innerText(),/已发布\s*2\s*门.*待发布\s*1\s*门/s);
    await sort.click();
    assert.deepEqual(await scores(),['95','0','暂未发布']);
    const pendingAlert = grades.locator('#grades-alert-link');
    await pendingAlert.click();
    await page.locator('#grade-alerts-modal').waitFor();
    await dismiss(page.locator('#grade-alerts-modal'),pendingAlert);
    await page.setViewportSize({width:320,height:568});
    await fits(grades);
    await content.locator('.gw-session').click();
    await sessions.getByText('鼓楼校区期末考试',{exact:true}).click();
    await content.getByText(/没有课程记录|暂无.*课程/).first().waitFor();
    await content.locator('.gw-session').click();
    await sessions.locator('input[type="search"]').fill('2025 鼓楼 补考');
    await sessions.getByText('鼓楼校区春季补考',{exact:true}).click();
    await table.getByText('春季补考课程',{exact:true}).waitFor();
    assert.deepEqual(requestsFor('exam_scores').map(q => [q.jxzxjh,q.ksbh]),
        [['2026-2027-1-1','a'],['2026-2027-1-1','b'],['2025-2026-2-1','c']]);
    await view('gpa').click();
    await content.locator('[data-gpa-term]').first().waitFor();
    await view('exam').click();
    await table.getByText('春季补考课程',{exact:true}).waitFor();
    await fits(grades);
    await view('gpa').click();
    await content.locator('[data-gpa-term]').filter({hasText:'3.61'}).click();
    await view('exam').click();
    await content.getByText('仙林校区期末考试',{exact:true}).waitFor();
    assert.doesNotMatch(await content.innerText(), /春季补考课程/);
    assert.equal(requestsFor('exam_scores').length, 4, '切换学期后不得继续查询上个学期的场次');

    // Changing the active account clears course, modal and session data together.
    await link('makeup').click();
    await record.getByText('补考课程',{exact:true}).waitFor();
    await page.evaluate(() => {
        URP.store.setState({currentUsername:'another-student'});
        URP.auth.rememberBoundUsername('another-student', {syncStorage:false});
    });
    assert.ok(await record.isHidden());
    assert.doesNotMatch(await record.textContent(),/补考课程|工程制图/);
    assert.doesNotMatch(await content.textContent(),/春季补考课程|仙林校区期末考试/);
    assert.equal(await page.evaluate(() => URP.store.getState()._examSessions),null);
    console.log('成绩页通过学期与绩点联动、数字与文字排序、场次切换、零分与待发布、未通过和补考、提醒及六套主题明暗布局验证');
}

const mobile = {viewport:{width:390,height:844},hasTouch:true};

async function checkFreeNotice() {
    let username = 'notice-student-a';
    let semester = latest;
    let expired = true;
    await withSchedulePage(mobile, (url, request) => {
        if (url.pathname === '/api/check_bind') return {username};
        if (url.pathname === '/api/member/status') {
            return {data:{is_member:false, is_expired:expired, grades_require_member:false}};
        }
        if (url.pathname === '/api/grades/latest_summary') return {semester, passed, failed};
        return reply(url, request);
    }, async page => {
        const notice = page.locator('#grades-holiday-notice');
        const close = notice.getByRole('button', {name:/关闭免费查分提示/});
        const enter = async () => {
            await page.locator('#mobile-bottom-nav [data-page="grades"]').tap();
            await page.locator('#grades-content .gw-table').waitFor();
            await page.locator('#grades-reload:enabled').waitFor();
        };
        await enter();
        await notice.waitFor();
        assert.match(await notice.innerText(), /会员已到期，当前仍可免费查分/);
        for (const width of [1360, 320]) {
            await page.setViewportSize({width, height:800});
            await page.emulateMedia({colorScheme:width === 320 ? 'dark' : 'light'});
            assert.ok(await notice.evaluate(el => el.scrollWidth <= el.clientWidth
                && document.documentElement.scrollWidth <= innerWidth));
            assert.ok((await close.boundingBox()).height >= 44);
            if (process.env.GRADE_SCREENSHOTS) {
                await page.screenshot({path:process.env.GRADE_SCREENSHOTS + '/notice-' + width + '.png'});
            }
        }
        await close.focus();
        await page.keyboard.press('Enter');
        assert.ok(await notice.isHidden());
        assert.equal(await page.evaluate(() => document.activeElement.id), 'grades-one-click');
        const saved = await page.evaluate(() => Object.entries(localStorage).filter(([key]) => key.startsWith('urp_grade_free_notice:')));
        assert.equal(saved.length, 1);
        assert.doesNotMatch(JSON.stringify(saved), /notice-student|数据结构/);
        await page.reload();
        await enter();
        assert.ok(await notice.isHidden());
        username = 'notice-student-b';
        expired = false;
        await page.reload();
        await enter();
        await notice.waitFor();
        assert.match(await notice.innerText(), /当前可免费查分/);
        assert.doesNotMatch(await notice.innerText(), /已到期/);
        await close.click();
        semester = '2026-2027学年第二学期';
        await page.locator('#grades-reload').click();
        await notice.waitFor();
        await page.locator('#grades-gpa-quick').click();
        assert.ok(await notice.isHidden());
    });
}

async function checkRecordRefresh() {
    let pulls = 0;
    await withSchedulePage(mobile, async (url,request) => {
        if (url.pathname === '/api/grades/failed') {
            pulls++;
            return {current:[], past:[...failed.past,...failed.current]};
        }
        return reply(url,request);
    }, async page => {
        await page.locator('#mobile-bottom-nav [data-page="grades"]').tap();
        const risk = page.locator('.gw-risk');
        const count = page.locator('#grades-kpi-failed');
        const modal = page.locator('#grade-record-modal');
        await count.filter({hasText:'1'}).waitFor();
        await risk.click();
        await modal.getByText('线性代数',{exact:true}).waitFor();
        await modal.locator('[data-record-action="reload"]').click();
        await count.filter({hasText:'0'}).waitFor();
        assert.equal(pulls,1);
        assert.match(await modal.innerText(),/已通过\s*2\s*门/);
        assert.ok(await modal.evaluate(el => el.contains(document.activeElement)), '重新查询后焦点应留在记录弹窗');
        await page.keyboard.press('Escape');
        await modal.waitFor({state:'hidden'});
        assert.ok(await risk.evaluate(el => el === document.activeElement));
        assert.equal(await count.innerText(),'0');
        await risk.click();
        assert.match(await modal.innerText(),/已通过\s*2\s*门/);
        assert.equal(pulls,1,'重新打开不应再次发起查询');
    });
}

async function checkDelayedMakeup() {
    let release, pulls = 0;
    const hold = () => new Promise(resolve => { release = resolve; });
    let pending = hold();
    await withSchedulePage(mobile, async (url,request) => {
        if (url.pathname !== '/api/grades/latest_makeup') return reply(url,request);
        const run = ++pulls;
        await pending;
        return {latest_session:{label:latest,status:'published'},latest_published:{label:latest,results:[
            {course:'补考第'+run+'次查询',score:'85',credit:'3',sessions:['仙林补考']},
        ]}};
    }, async page => {
        const trigger = page.locator('.gw-links [data-grade-query="makeup"]');
        const modal = page.locator('#grade-record-modal');
        for (const run of [1,2]) {
            if (run === 2) pending = hold();
            const action = run === 1 ? page.locator('#mobile-bottom-nav [data-page="grades"]') : page.locator('.gw-reload');
            await Promise.all([page.waitForRequest('**/api/grades/latest_makeup'),action.click()]);
            await page.locator('.gw-table').getByText('数学建模').waitFor();
            try {
                await trigger.click();
                await modal.waitFor();
                assert.equal(pulls,run,'详情不应另发补考请求');
                assert.doesNotMatch(await modal.innerText(),/补考第\d+次查询/);
            } finally { release(); }
            await modal.getByText('补考第'+run+'次查询',{exact:true}).waitFor();
            assert.equal(pulls,run,'待返回时打开补考详情必须复用原请求');
            await page.keyboard.press('Escape');
            await modal.waitFor({state:'hidden'});
            assert.ok(await trigger.evaluate(el => el === document.activeElement));
            assert.ok(await page.locator('.gw-table').getByText('数学建模').isVisible());
        }
    });
}

async function checkFailedExamSession() {
    const selected = [];
    await withSchedulePage(mobile, async (url,request) => {
        if (url.pathname === '/api/grades/exam_sessions') {
            // The session and course APIs often describe the same semester differently.
            const {semesters, exams} = gradeData.exam_sessions;
            return {semesters:[{...semesters[0],text:'2025-2026学年春(两学期)'},semesters[1]],exams};
        }
        if (url.pathname === '/api/grades/exam_scores') {
            const session = url.searchParams.get('ksbh');
            selected.push(session);
            if (session === 'a') return {success:false, message:'当前校区暂不可用'};
        }
        return reply(url,request);
    }, async page => {
        await page.locator('#mobile-bottom-nav [data-page="grades"]').tap();
        const content = page.locator('#grades-content');
        await content.getByText('数学建模').waitFor();
        await page.locator('.gw-nav [data-grade-query="exam"]').click();
        await content.getByText('仙林校区期末考试',{exact:true}).click();
        await content.getByText(/当前校区暂不可用/).first().waitFor();
        await content.locator('.gw-session').click();
        const picker = page.locator('#exam-picker-modal');
        await picker.locator('input[type="search"]').fill('2025 鼓楼 补考');
        await picker.getByText('鼓楼校区春季补考',{exact:true}).click();
        await content.getByText('春季补考课程',{exact:true}).waitFor();
        assert.deepEqual(selected,['a','c']);
        assert.doesNotMatch(await content.innerText(),/当前校区暂不可用/);
        await page.locator('.gw-nav [data-grade-query="summary"]').click();
        await content.getByText('上学期课程',{exact:true}).waitFor();
        assert.equal(await page.locator('.gw-term').innerText(),previous);
        assert.equal(await page.locator('#grades-kpi-gpa').innerText(),'3.19');
    });
}

async function checkIndependentRecords() {
    let failedCalls = 0;
    const saved = {stale:true, cached_at:'2026-10-19T08:25:00+08:00'};
    await withSchedulePage(mobile, async (url,request) => {
        if (url.pathname === '/api/grades/latest_summary') return {success:false,message:'最新学期暂不可用'};
        if (url.pathname === '/api/grades/failed') return ++failedCalls === 1 ? {...failed,...saved} : failed;
        return reply(url,request);
    }, async page => {
        await page.locator('#mobile-bottom-nav [data-page="grades"]').tap();
        await page.locator('#grades-content').getByText(/最新学期暂不可用/).waitFor();
        assert.ok(await page.locator('#grades-overview').isHidden());
        const risk = page.locator('#grades-risk');
        const modal = page.locator('#grade-record-modal');
        await risk.click();
        await modal.getByText('线性代数',{exact:true}).waitFor();
        assert.match(await modal.innerText(),/历史数据.*2026-10-19 08:25/);
        await page.keyboard.press('Escape');
        assert.match(await risk.innerText(),/历史记录/);
        await risk.click();
        await modal.locator('[data-retry-scope="record"]').click();
        await modal.getByText('线性代数',{exact:true}).waitFor();
        assert.equal(failedCalls,2);
        assert.doesNotMatch(await modal.innerText(),/历史数据/);
    });
}

async function checkEvaluationAndPickerRace() {
    let release;
    const pending = new Promise(resolve => { release = resolve; });
    const blocked = {success:false,code:'EVALUATION_REQUIRED'};
    await withSchedulePage(mobile, async (url,request) => {
        if (url.pathname === '/api/grades/latest_summary') return blocked;
        if (url.pathname === '/api/grades/latest_makeup') return {
            ...gradeData.latest_makeup, stale:true, cached_at:'2026-10-20T07:00:00+08:00',
        };
        if (url.pathname === '/api/grades/exam_sessions') await pending;
        return reply(url,request);
    }, async page => {
        await page.locator('#mobile-bottom-nav [data-page="grades"]').tap();
        await page.locator('#grades-content .grade-eval-notice').waitFor();
        await Promise.all([page.waitForRequest('**/api/grades/exam_sessions'), page.locator('#grades-exam-tab').click()]);
        try {
            assert.ok(await page.locator('.gw-term').isDisabled(), '读取中不可并发打开第二个场次列表');
        } finally { release(); }
        await page.locator('.gw-session-picker button').first().waitFor();
        await page.locator('#grades-makeup-button').click();
        const modal = page.locator('#grade-record-modal');
        await modal.locator('.grade-eval-notice').waitFor();
        assert.doesNotMatch(await modal.innerText(),/补考课程|工程制图|历史数据/);
    });
}

(async () => {
    if (!process.argv.includes('--recovery')) await withSchedulePage(mobile,reply,check);
    const recovery = await Promise.allSettled([checkRecordRefresh(),checkDelayedMakeup(),checkFailedExamSession()]);
    const errors = recovery.filter(result => result.status === 'rejected').map(result => result.reason);
    if (errors.length) throw new AggregateError(errors,'成绩查询恢复验证失败');
    await checkIndependentRecords();
    await checkEvaluationAndPickerRace();
    await checkFreeNotice();
    console.log('记录重新查询、补考在途复用、失败后切换场次及跨学期恢复通过');
})().catch(error => {console.error(error);process.exitCode=1;});
