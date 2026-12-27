// Exercise the real SPA with deterministic, offline data. Run with Playwright available.
const assert = require('node:assert/strict');
const { withSchedulePage } = require('./browser_schedule_actions.cjs');

const first = '2026-09-07';
const schedule = {
    1: [{'课程名':'新生讲座', start_at:'2026-09-09T10:00:00+08:00', end_at:'2026-09-09T11:00:00+08:00'}],
    7: [
        {'星期':3, '节次':5, '节数':2, '课程名':'大学物理实验', '位置':'实验楼 B205'},
        {'星期':3, '节次':3, '节数':2, '课程名':'数据结构与算法', '位置':'明德楼 A302', '教师':'陈老师'},
        {'课程名':'午间讲座', '位置':'报告厅 <甲>', start_at:'2026-10-21T12:10:00+08:00', end_at:'2026-10-21T12:45:00+08:00'},
        {'星期':7, '节次':9, '节数':2, '课程名':'周末晚课', '位置':'阶梯教室'},
        {'课程名':'跨周实践', start_at:'2026-10-25T23:30:00+08:00', end_at:'2026-10-26T01:15:00+08:00'},
    ],
    8: [{'星期':3, '节次':1, '节数':1, '课程名':'下周研讨课', '位置':'A101'}],
};
const exams = [
    {week:1, day:3, time:'15:30-16:45', course:'入学考试'},
    {week:7, day:3, time:'16:30-18:00', course:'大学英语', location:'文科楼 C102', seat:'26'},
    {week:7, day:2, time:'12:05-13:15', course:'午间口试', location:'外语楼 D218', seat:'22'},
    {time:'时间待定', course:'工程制图', location:'地点待定'},
];
const entries = [
    {week:7, day:3, start:780, end:835, name:'图书馆 201'},
    {week:7, day:3, start:1140, end:1230, name:'图书馆 301'},
];
const writes = [];
let scheduleStale = false;
let releaseStudy;
const firstStudy = new Promise(resolve => { releaseStudy = resolve; });
async function reply(url, request) {
    if (request.method() !== 'GET') writes.push([request.method(),url.pathname]);
    switch (url.pathname) {
    case '/api/schedule':
        return {data:{semester_start:first, schedule, exams, study_entries:entries, cache_stale:scheduleStale, exams_cache_stale:false}};
    case '/api/exams':
        return {semester_start:first, exams};
    case '/api/study-plan': {
        const week = Number(url.searchParams.get('week'));
        if (week === 7) await firstStudy;
        return {data:{revision:2, first, week, slots:[], entries:entries.filter(item => item.week === week)}};
    }
    case '/api/historical_schedule':
        return {data:{semester:'2025-2', semesters:[{value:'2025-2', label:'2025 学年第二学期'}],
            courses:[{'课程名':'历史课程', '星期':3, '节次':1, '节数':2, '位置':'D104'}]}};
    }
}

async function checkViews(page) {
    const view = name => page.locator(`#page-schedule [data-schedule-view="${name}"]`);
    const week = page.locator('#week-select');
    const back = page.locator('#schedule-this-week');
    const agenda = page.locator('#schedule-day-view');
    const day = n => agenda.locator(`[data-agenda-day="${n}"]`);
    const row = name => agenda.locator('[data-course-id]').filter({hasText:name});
    const waitWeek = n => page.waitForFunction(w =>
        document.getElementById('week-select').value === String(w) &&
        document.querySelector('.schedule-week-panel.is-current')?.dataset.week === String(w) &&
        !URP.store.getState().scheduleSwipeTransition, n);
    async function closeModal(id, trigger) {
        await page.keyboard.press('Escape');
        await page.locator(id).waitFor({state:'hidden'});
        assert.ok(await trigger.evaluate(el => el === document.activeElement), '关闭后应恢复入口焦点');
    }
    async function checkDetail(name, content) {
        const trigger = row(name);
        await trigger.click();
        const modal = page.locator('#course-detail-modal');
        await modal.waitFor();
        for (const value of content) assert.ok((await modal.innerText()).includes(value), name + '缺少' + value);
        await closeModal('#course-detail-modal', trigger);
    }
    // Starting a horizontal swipe on a lesson must not trigger its detail action.
    async function swipeLeft(target) {
        const session = await page.context().newCDPSession(page);
        const {x, y, width, height} = await target.boundingBox();
        const center = {x:x + width / 2, y:y + height / 2};
        await session.send('Input.dispatchTouchEvent', {type:'touchStart', touchPoints:[center]});
        for (const dx of [35, 80, 125]) {
            await session.send('Input.dispatchTouchEvent', {type:'touchMove', touchPoints:[{...center, x:center.x-dx}]});
        }
        await session.send('Input.dispatchTouchEvent', {type:'touchEnd', touchPoints:[]});
        await session.detach();
        await waitWeek(8);
        assert.ok(await page.locator('#course-detail-modal').isHidden());
    }

    await page.locator('#mobile-nav-schedule').tap();
    await waitWeek(7);
    assert.ok(await back.isHidden());
    assert.equal(await week.locator('option').count(), 25);

    // A late study response must not break the return focus of an already open course.
    await page.locator('.is-current [data-schedule-day="3"]').tap();
    const firstCourse = row('数据结构与算法');
    await firstCourse.click();
    await page.locator('#course-detail-modal').waitFor();
    releaseStudy();
    await row('图书馆 301').waitFor();
    await closeModal('#course-detail-modal', firstCourse);

    // Date headers lead to all seven days, including weekends and events outside period rows.
    assert.equal(await agenda.locator('[data-agenda-day]').count(), 7);
    assert.ok(await page.locator('#schedule-content').isHidden());
    assert.ok(await page.locator('#update-schedule-btn').isVisible());
    const rows = await agenda.locator('[data-course-id]').allTextContents();
    const order = ['数据结构与算法','午间讲座','图书馆 201','大学物理实验','大学英语','图书馆 301'];
    assert.equal(rows.length, order.length);
    order.forEach((name,i) => assert.ok(rows[i].includes(name), JSON.stringify(rows)));
    assert.match(rows[0], /10:15.*11:55/s);
    assert.match(rows[4], /16:30.*18:00/s);
    assert.ok(rows[4].includes('26'));
    assert.ok(rows[1].includes('报告厅 <甲>'));
    await checkDetail('数据结构与算法', ['陈老师','明德楼 A302','10:15','11:55']);
    await checkDetail('大学英语', ['文科楼 C102','16:30','18:00','26']);
    await checkDetail('图书馆 201', ['调整这次自习','取消这次自习','13:00','13:55']);

    await day(2).tap();
    await checkDetail('午间口试', ['外语楼 D218','12:05','13:15','22']);
    await day(7).tap();
    await row('周末晚课').waitFor();
    assert.match(await row('周末晚课').innerText(), /19:00.*20:40/s);
    await row('跨周实践').waitFor();
    await day(4).tap();
    assert.equal(await agenda.locator('[data-course-id]').count(), 0);
    assert.match(await agenda.innerText(), /暂无|没有|无安排/);
    await day(3).tap();
    await page.locator('#schedule-next-week').tap();
    await waitWeek(8);
    await row('下周研讨课').waitFor();
    assert.doesNotMatch(await agenda.innerText(), /图书馆|大学英语|大学物理实验/);
    await day(1).tap();
    await row('跨周实践').waitFor();
    await back.tap();
    await waitWeek(7);
    await row('图书馆 301').waitFor();

    await swipeLeft(firstCourse);
    await row('下周研讨课').waitFor();
    await back.tap();
    await waitWeek(7);
    await view('week').tap();
    await swipeLeft(page.locator('.is-current .course-card').filter({hasText:'数据结构'}));
    await back.tap();
    await waitWeek(7);

    // Preserve the selected week when switching between local views and the exam list.
    await page.locator('#schedule-prev-week').tap();
    await waitWeek(6);
    await view('exams').tap();
    const inline = page.locator('#schedule-exam-view');
    await inline.getByText(/大学英语/).first().waitFor();
    await inline.getByText('工程制图').tap();
    await page.locator('#course-detail-modal').waitFor();
    assert.ok(await page.locator('#course-detail-day').isHidden());
    await page.keyboard.press('Escape');
    await view('week').tap();
    await waitWeek(6);
    await view('exams').tap();
    await inline.getByText('大学英语').tap();
    await page.locator('#course-detail-day').tap();
    await waitWeek(7);
    await row('大学英语').waitFor();
    await view('week').tap();
    const picker = page.locator('#schedule-week-picker');
    await picker.tap();
    await page.keyboard.press('Escape');
    assert.ok(await picker.evaluate(el => el === document.activeElement));
    await picker.tap();
    await page.locator('.weeks-grid [data-week="1"]').tap();
    await waitWeek(1);
    assert.ok(await page.locator('#schedule-prev-week').isDisabled());
    await view('day').tap();
    assert.equal(await row('新生讲座').count(), 1);
    assert.equal(await row('入学考试').count(), 1);
    await view('week').tap();
    await picker.tap();
    await page.locator('.weeks-grid [data-week="25"]').tap();
    await waitWeek(25);
    assert.ok(await page.locator('#schedule-next-week').isDisabled());
    await page.locator('.schedule-empty-week').waitFor();
    // Explicit navigation wins over a still-settling swipe.
    await page.emulateMedia({reducedMotion:'no-preference'});
    await page.evaluate(() => {
        document.getElementById('schedule-prev-week').click();
        if (!URP.store.getState().scheduleSwipeTransition) throw Error('切周动画未启动');
        document.getElementById('schedule-this-week').click();
        finishScheduleSwipeTransition();
    });
    await waitWeek(7);
    await page.emulateMedia({reducedMotion:'reduce'});
    await page.locator('#schedule-prev-week').tap();
    await waitWeek(6);
    await back.tap();
    await waitWeek(7);

    // 手机按天视图通过顶部更多打开工具，关闭后回到可见入口。
    await page.setViewportSize({width:320,height:568});
    await page.evaluate(() => {
        document.documentElement.dataset.uiTemplate = 'garden';
        document.documentElement.dataset.colorScheme = 'dark';
    });
    await view('day').tap();
    await row('数据结构与算法').waitFor();
    assert.ok(await agenda.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    const tools = page.locator('#schedule-tools-toggle');
    const history = page.locator('[data-schedule-action="history"]');
    await tools.tap();
    await history.tap();
    await page.locator('#historical-schedule-body').getByText('历史课程').waitFor();
    await closeModal('#historical-schedule-modal', tools);
    assert.ok(await history.isHidden());
    const exportAction = page.locator('[data-schedule-action="export"]');
    await tools.tap();
    await exportAction.tap();
    const modal = page.locator('#calendar-export-modal');
    await modal.waitFor();
    assert.match(await modal.innerText(), /课表.*自习.*考试/s);
    await closeModal('#calendar-export-modal', tools);
    assert.ok(await agenda.isVisible());
    scheduleStale = true;
    await page.evaluate(() => refreshScheduleDisplay(7));
    await view('exams').tap();
    await inline.getByText('大学英语').waitFor();
    await view('day').tap();
    await row('大学英语').waitFor();
    assert.equal(await row('数据结构与算法').count(), 0);
    assert.deepEqual(writes.filter(([,url]) => /^\/api\/(update_|study-plan)/.test(url)), [],
        '查看、切周与导出不应修改教务数据或自习计划');
    console.log('手机日程切周、按天排序、精确时段、考试与自习详情、周末跨周、历史与导出通过');
}

withSchedulePage({viewport:{width:390,height:844},hasTouch:true,isMobile:true},reply,checkViews)
    .catch(error => { console.error(error); process.exitCode=1; });
