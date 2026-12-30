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
    const picker = page.locator('#schedule-week-picker');
    const agenda = page.locator('#schedule-day-view');
    const strip = agenda.locator('.agenda-days');
    const selected = strip.locator('button[aria-pressed="true"]');
    const today = agenda.locator('#schedule-day-today');
    const date = agenda.locator('#schedule-day-date');
    const day = (w, d) => strip.locator(`button[data-agenda-week="${w}"][data-agenda-day="${d}"]`);
    const items = agenda.locator('.agenda-list .agenda-item');
    const row = name => items.filter({hasText:name});
    const waitWeek = n => page.waitForFunction(w =>
        document.getElementById('week-select').value === String(w) &&
        document.querySelector('.schedule-week-panel.is-current')?.dataset.week === String(w) &&
        !URP.store.getState().scheduleSwipeTransition, n);
    async function checkDay(w, d) {
        await waitWeek(w);
        await day(w, d).and(selected).waitFor();
        assert.equal(await selected.count(), 1);
        const {width, x} = await strip.boundingBox();
        const button = await selected.boundingBox();
        assert.ok(Math.abs(button.x + button.width/2 - x - width/2) < 1, '选中日期应吸附在中央');
        const expected = new Date(Date.parse(first) + ((w - 1) * 7 + d - 1) * 86400000);
        assert.equal(await date.inputValue(), expected.toISOString().slice(0,10));
        assert.equal(await agenda.locator('.agenda-preview').count(), 0, '日期落定后应移除临时预览');
        assert.ok(await page.locator('#course-detail-modal').isHidden(), '滑动不应触发详情');
    }
    const visibleDays = () => strip.evaluate(el => {
        const {left, right} = el.getBoundingClientRect();
        return Array.from(el.querySelectorAll('button[data-agenda-day]'))
            .filter(button => {
                const r = button.getBoundingClientRect();
                return r.left >= left - 1 && r.right <= right + 1 && !button.inert;
            })
            .map(button => [Number(button.dataset.agendaWeek), Number(button.dataset.agendaDay)]);
    });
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
    // Real touch input exercises pointer capture, native vertical scrolling and synthesized clicks.
    async function swipe(target, dx, dy = 0, {beforeRelease, cancel = false} = {}) {
        const session = await page.context().newCDPSession(page);
        const {x, y, width, height} = await target.boundingBox();
        const center = {x:x + width / 2, y:y + height / 2};
        try {
            await session.send('Input.dispatchTouchEvent', {type:'touchStart', touchPoints:[center]});
            for (const t of [0.25, 0.65, 1]) {
                await session.send('Input.dispatchTouchEvent', {type:'touchMove',
                    touchPoints:[{x:center.x + dx*t, y:center.y + dy*t}]});
            }
            if (beforeRelease) await beforeRelease();
            await session.send('Input.dispatchTouchEvent', {type:cancel ? 'touchCancel' : 'touchEnd', touchPoints:[]});
        } finally {
            await session.detach();
        }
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

    // The strip spans weeks, with the selected day in the middle.
    await checkDay(7, 3);
    assert.deepEqual(await visibleDays(), [[6,7],[7,1],[7,2],[7,3],[7,4],[7,5],[7,6]]);
    assert.ok(await page.locator('#schedule-content').isHidden());
    assert.ok(await page.locator('#update-schedule-btn').isVisible());
    const rows = await items.allTextContents();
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

    // The list advances just one day, even when starting a long swipe on a course.
    await swipe(firstCourse, -125);
    await checkDay(7, 4);
    assert.equal(await items.count(), 0);
    assert.match(await agenda.innerText(), /暂无|没有|无安排/);
    await today.tap();
    await checkDay(7, 3);
    await day(7, 2).tap();
    await checkDetail('午间口试', ['外语楼 D218','12:05','13:15','22']);
    await day(7, 5).tap();
    await day(7, 7).tap();
    await row('周末晚课').waitFor();
    assert.match(await row('周末晚课').innerText(), /19:00.*20:40/s);
    await row('跨周实践').waitFor();
    // Under reduced motion the rail follows the finger, then snaps without coasting.
    const sunday = await selected.boundingBox();
    const distance = sunday.width * 0.75;
    async function previewMonday() {
        await page.waitForFunction(x => {
            const el = document.querySelector('.agenda-days [data-agenda-week="7"][data-agenda-day="7"]');
            return el && Math.abs(el.getBoundingClientRect().x - x) < 2;
        }, sunday.x - distance);
        assert.equal(await page.evaluate(() => URP.store.getState().currentWeek), 7,
            '手指未松开时只预览，周课表仍应停留在原周次');
        const preview = agenda.locator('.agenda-preview[inert]');
        assert.match(await preview.innerText(), /00:00.*01:15.*跨周实践/s);
    }
    await swipe(selected, -distance, 0, {beforeRelease:previewMonday, cancel:true});
    await checkDay(7, 7);
    await swipe(selected, -distance, 0, {beforeRelease:previewMonday});
    await checkDay(8, 1);
    await checkDetail('跨周实践', ['23:30', '01:15']);
    assert.match(await page.locator('#schedule-date-range').innerText(), /10\/26.*11\/01/);
    await swipe(selected, distance);
    await checkDay(7, 7);
    await day(8, 1).tap();
    await checkDay(8, 1);
    await swipe(row('跨周实践'), 125);
    await checkDay(7, 7);
    await row('周末晚课').waitFor();
    await selected.focus();
    for (const [key, w, d] of [['ArrowRight',8,1], ['ArrowLeft',7,7]]) {
        await page.keyboard.press(key);
        await checkDay(w, d);
        assert.ok(await selected.evaluate(el => el === document.activeElement), '方向键跨周后焦点跟随日期');
    }
    await today.tap();
    await checkDay(7, 3);

    // With motion enabled, a quick flick travels beyond the finger's one-day displacement.
    await page.emulateMedia({reducedMotion:'no-preference'});
    await swipe(selected, -sunday.width);
    await page.waitForFunction(() => document.getElementById('schedule-day-date').value >= '2026-10-23'
        && !document.querySelector('#schedule-day-view.is-browsing'));
    const [flickWeek, flickDay] = await selected.evaluate(el =>
        [Number(el.dataset.agendaWeek), Number(el.dataset.agendaDay)]);
    assert.ok((flickWeek - 7) * 7 + flickDay >= 5, '松手后应继续惯性滑动');
    await checkDay(flickWeek, flickDay);
    // Opening the picker during a glide must cancel that glide and keep the committed week.
    await page.evaluate(() => {
        document.getElementById('schedule-next-week').click();
        if (!document.querySelector('#schedule-day-view.is-browsing')) throw Error('按天切周动画未启动');
        document.getElementById('schedule-week-picker').click();
    });
    assert.equal(await page.locator('.weeks-grid [aria-pressed="true"]').getAttribute('data-week'), String(flickWeek));
    await page.keyboard.press('Escape');
    await checkDay(flickWeek, flickDay);
    await page.emulateMedia({reducedMotion:'reduce'});
    await today.tap();
    await checkDay(7, 3);

    // Weekly controls preserve the selected weekday. Today restores the real date.
    await page.locator('#schedule-next-week').tap();
    await checkDay(8, 3);
    await row('下周研讨课').waitFor();
    assert.doesNotMatch(await agenda.innerText(), /图书馆|大学英语|大学物理实验/);
    await page.locator('#schedule-prev-week').tap();
    await checkDay(7, 3);
    await picker.tap();
    await page.locator('.weeks-grid [data-week="8"]').tap();
    await checkDay(8, 3);
    await day(8, 1).tap();
    await row('跨周实践').waitFor();
    await today.tap();
    await checkDay(7, 3);
    await row('图书馆 301').waitFor();

    // 从找教室直达另一周时，慢请求不得先展示此前停留的星期三。
    let releaseJump;
    const jumping = new Promise(resolve => { releaseJump = resolve; });
    await page.route('**/api/schedule', async route => {
        await jumping;
        await route.fallback();
    }, {times:1});
    await Promise.all([
        page.waitForRequest('**/api/schedule'),
        page.evaluate(() => switchPage('schedule', {scheduleWeek:8, scheduleDay:3})),
    ]);
    try {
        assert.equal(await date.inputValue(), '2026-10-28');
        assert.equal(await items.count(), 0);
        assert.match(await agenda.innerText(), /正在读取日程/);
    } finally {
        releaseJump();
    }
    await checkDay(8, 3);
    await row('下周研讨课').waitFor();
    await today.tap();
    await checkDay(7, 3);

    // 整学期数据还在读取时，连续切周只消费同一份响应，最终日期以最后一次点击为准。
    let releaseSchedule;
    const delayed = new Promise(resolve => { releaseSchedule = resolve; });
    const reads = [];
    const hold = async route => {
        reads.push(route.request().url());
        await delayed;
        await route.fallback();
    };
    await page.route('**/api/schedule', hold);
    await Promise.all([
        page.waitForRequest('**/api/schedule'),
        page.evaluate(() => { void refreshScheduleDisplay(7); }),
    ]);
    try {
        await page.locator('#schedule-next-week').tap();
        await page.locator('#schedule-next-week').tap();
        assert.equal(await date.inputValue(), '2026-11-04');
    } finally {
        releaseSchedule();
    }
    await checkDay(9, 3);
    assert.equal(reads.length, 1);
    await page.unroute('**/api/schedule', hold);
    await today.tap();
    await checkDay(7, 3);

    // In the weekly grid the same gesture still advances a week.
    await view('week').tap();
    await swipe(page.locator('.is-current .course-card').filter({hasText:'数据结构'}), -125);
    await waitWeek(8);
    assert.ok(await page.locator('#course-detail-modal').isHidden());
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
    assert.equal(await date.getAttribute('min'), first);
    assert.equal(await date.getAttribute('max'), '2027-02-28');
    await date.fill(first);
    await checkDay(1, 1);
    await selected.press('ArrowLeft');
    await checkDay(1, 1);
    await date.fill('2027-02-28');
    await checkDay(25, 7);
    await selected.press('ArrowRight');
    await checkDay(25, 7);
    // 快速点击下周到学期边界，不能从周三跳到周日。
    await date.fill('2027-02-17');
    await page.emulateMedia({reducedMotion:'no-preference'});
    await page.evaluate(() => {
        const next = document.getElementById('schedule-next-week');
        next.click();
        next.click();
    });
    await checkDay(25, 3);
    await page.emulateMedia({reducedMotion:'reduce'});
    await date.fill('2026-09-09');
    await checkDay(1, 3);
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
    await view('day').tap();
    await row('数据结构与算法').waitFor();
    for (const theme of ['workspace', 'classic', 'glass', 'paper', 'clay', 'garden']) {
        for (const scheme of ['light', 'dark']) {
            await page.evaluate(async ({theme, scheme}) => {
                document.documentElement.dataset.uiTemplate = theme;
                document.documentElement.dataset.colorScheme = scheme;
                // Different theme insets change the strip width. Let ResizeObserver remeasure.
                await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            }, {theme, scheme});
            assert.ok(await agenda.evaluate(el => el.scrollWidth <= el.clientWidth + 1), theme + '/' + scheme);
            assert.deepEqual(await visibleDays(), [[7,1],[7,2],[7,3],[7,4],[7,5]], theme + '/' + scheme);
            assert.ok(await picker.isVisible());
        }
    }
    const startY = (await firstCourse.boundingBox()).y;
    await swipe(row('图书馆 201'), 4, -100);
    await page.waitForFunction(y =>
        document.querySelector('.agenda-list .agenda-item').getBoundingClientRect().y < y - 10, startY);
    await checkDay(7, 3);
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
    console.log('手机日程连续日期、跨周拖动与吸附、逐日滑动、周选择器、按天排序与详情、五主题窄屏、历史与导出通过');
}

withSchedulePage({viewport:{width:390,height:844},hasTouch:true,isMobile:true},reply,checkViews)
    .catch(error => { console.error(error); process.exitCode=1; });
