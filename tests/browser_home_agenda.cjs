// Production Jinja template and modules, with all requests served by local fixtures.
// The shared harness pins Beijing time to Wednesday 2026-10-21 09:57.
const assert = require('node:assert/strict');
const { withSchedulePage } = require('./browser_schedule_actions.cjs');
const today = '2026-10-21';
const first = '2026-09-07';
const instant = (clock,date=today) => date + 'T' + clock + ':00+08:00';
const minutesLeft = iso => (Date.parse(iso) - Date.parse(instant('09:57'))) / 60000;

function activity(title, location, from, to, type = 'class', date = today) {
    const start_at = instant(from,date), end_at = instant(to,date);
    const countdown = Math.max(0, minutesLeft(start_at));
    const remaining = Math.max(0, minutesLeft(end_at));
    return {
        type, title, location, time:from+'-'+to, start_at, end_at, countdown, remaining,
        week:7, day:new Date(date).getUTCDay() || 7, date,
        status:countdown ? 'upcoming' : remaining ? 'current' : 'completed',
    };
}
function examination(title, location, seat, from, to, date = today) {
    const item = activity(title,location,from,to,'exam',date);
    return {...item, seat, time_range:item.time, time:item.date+' '+item.time};
}
function nextActivity(item) {
    return {...item, time_range:item.time, time:item.date+' '+item.time.slice(0,5)};
}
const lecture = activity('数据结构与算法','明德楼 A302','10:15','11:55');
const lab = activity('大学物理实验','实验楼 B205','14:10','15:50');
const study = activity('自习','图书馆 301','19:00','20:30','study');
const exam = examination('大学英语','文科楼 C102','26','16:30','18:00');
const future = examination('线性代数','明德楼 A201','15','09:00','11:00','2026-10-23');
const normal = {
    current:null, current_exams:[], completed:[], next:nextActivity(lecture), upcoming:[lecture,lab,study],
    upcoming_exams:[exam,future], upcoming_label:'今日安排', upcoming_date:today, current_week:7,
    schedule_cached_at:instant('08:02'), exams_cached_at:instant('08:30'), is_freshman:false,
};
let event = normal, failure = false;
let member = {is_member:false};
const requests = [];
async function reply({pathname}, request) {
    requests.push(pathname);
    if (pathname === '/api/urgent_event') {
        assert.ok(request.headers()['x-device-id']);
        return failure ? {success:false,message:'安排读取失败'} : {event};
    }
    if (pathname === '/api/member/status') return {data:member};
    if (pathname === '/api/schedule') return {data:{semester_start:first, schedule:{7:[
        {'星期':3, '节次':3, '节数':2, '课程名':lecture.title, '位置':lecture.location},
    ]}, exams:[]}};
    if (pathname === '/api/study-plan') return {data:{revision:0, first, entries:[], slots:[]}};
    if (pathname === '/api/exams') return {semester_start:first, exams:[
        {week:7, day:5, time:'09:00-11:00', course:future.title, location:future.location, seat:future.seat},
    ]};
}

async function checkLayout(page, width, height) {
    await page.setViewportSize({width,height});
    const failures = await page.locator('#page-home').evaluate(home => {
        const errors = [];
        const box = selector => home.querySelector(selector).getBoundingClientRect();
        const plan = box('.home-day-plan'), tools = box('.home-feature-grid'), exams = box('#home-exams');
        if (document.documentElement.scrollWidth > innerWidth + 1) errors.push('页面横向溢出');
        if (innerWidth >= 1100) {
            if (plan.right > tools.left + 1 || exams.right > tools.left + 1) errors.push('桌面日程与工具区重叠');
            if (Math.abs(plan.top - tools.top) > 1) errors.push('日程与常用工具未对齐');
            if (box('.refresh-btn').right > plan.right + 1) errors.push('刷新提醒应在日程上方');
        } else {
            if (plan.bottom > tools.top + 1 || tools.bottom > exams.top + 1) errors.push('日程、工具和考试顺序错误');
        }
        const icons = [...home.querySelectorAll('.home-feature-card .home-shortcut-icon')];
        if (innerWidth <= 768) {
            for (const icon of icons) {
                const tile = icon.closest('button').getBoundingClientRect();
                const glyph = icon.getBoundingClientRect();
                if (Math.abs((tile.left + tile.right - glyph.left - glyph.right) / 2) > 1) {
                    errors.push('工具图标偏离中心');
                }
            }
        }
        const elements = home.querySelectorAll('.home-plan-row, .home-plan-row *, .home-feature-card, #home-member-banner, #home-exams-list li');
        for (const el of elements) {
            if (!el.clientWidth) continue;
            if (el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1) {
                errors.push(el.className + ' 内容溢出 ' + el.textContent.trim());
            }
        }
        const rows = [...home.querySelectorAll('.home-plan-row')].map(el => el.getBoundingClientRect());
        if (rows.some((rect,i) => !rect.height || (i && rect.top < rows[i-1].bottom - 1))) errors.push('日程重叠或不可见');
        return errors;
    });
    assert.deepEqual(failures, [], width + 'px: ' + failures.join(', '));
}

async function checkHome(page) {
    const home = page.locator('#page-home');
    const rows = home.locator('#urgent-content .home-day-plan .home-plan-row');
    const list = home.locator('#home-exams-list');
    const banner = home.locator('#home-member-banner');
    const refresh = home.locator('.refresh-btn');
    const status = home.locator('#home-refresh-status');
    async function reload() {
        await Promise.all([page.waitForResponse('**/api/urgent_event'),refresh.click()]);
        await home.locator('.refresh-btn[aria-busy="false"]').waitFor();
    }
    async function checkNormal() {
        await rows.first().waitFor();
        assert.deepEqual(await rows.evaluateAll(items => items.map(el => el.dataset.kind)), ['class','class','exam','study']);
        const contents = await rows.allTextContents();
        for (const [i,item] of [lecture,lab,exam,study].entries()) {
            for (const text of [item.title, item.location, ...item.time.split(' ').at(-1).split('-')]) {
                assert.ok(contents[i].includes(text), '第 '+(i+1)+' 项缺少 '+text);
            }
        }
        assert.ok(contents[2].includes(exam.seat));
        assert.match(await home.locator('#next-remaining').innerText(), /18\s*分钟/);
        assert.equal(await list.locator('li').count(), 1);
        assert.match(await list.innerText(), /线性代数.*A201.*15/s);
        assert.doesNotMatch(await list.innerText(), /大学英语/);
        assert.match(await home.locator('#home-today-date').innerText(), /10月21日.*三.*第\s*7\s*周/);
        assert.match(await home.locator('#home-source').innerText(), /08:02.*08:30/s);
        assert.deepEqual(await home.locator('.home-feature-card strong').allTextContents(),
            ['成绩与绩点','网上选课','实验提交','一键评教','空教室查询','试卷共享']);
        assert.equal(await home.locator('.home-feature-card[onclick*="classrooms"]').count(), 1);
    }

    await checkNormal();
    await banner.getByText('开通会员').waitFor();
    assert.equal(await home.locator('.home-feature-badge:visible').count(), 4);
    const before = requests.filter(p => p === '/api/urgent_event').length;
    for (const theme of ['workspace','classic','glass','paper','garden','clay']) {
        for (const scheme of ['light','dark']) {
            await page.evaluate(({theme,scheme}) => {
                document.documentElement.dataset.uiTemplate = theme;
                document.documentElement.dataset.colorScheme = scheme;
            }, {theme,scheme});
            await checkLayout(page, 320, 568);
            await checkLayout(page, 390, 844);
            await checkLayout(page, 820, 900);
            await checkLayout(page, 1360, 860);
        }
    }
    assert.equal(requests.filter(p => p === '/api/urgent_event').length, before);
    await page.setViewportSize({width:390,height:844});
    await page.evaluate(() => {
        document.documentElement.dataset.uiTemplate = 'workspace';
        document.documentElement.dataset.colorScheme = 'light';
    });
    failure = true;
    await reload();
    assert.match(await status.innerText(), /刷新失败.*安排读取失败/s);
    await checkNormal();
    failure = false;
    member = {is_member:true,member_type:'basic',expire_time:'2027-04-19 23:59:59'};
    const current = activity('高等数学','理科楼 401','08:20','10:00');
    event = {...normal,current,upcoming:[current,...normal.upcoming]};
    await reload();
    assert.ok(await status.isHidden());
    assert.equal(await rows.count(), 5);
    assert.match(await rows.first().innerText(), /高等数学/);
    assert.match(await home.locator('#current-remaining').innerText(), /3\s*分钟/);
    assert.deepEqual(await home.locator('#home-course-progress').evaluate(el => [el.max,el.value]), [100,97]);
    await home.locator('#home-member-expiry').waitFor();
    assert.match(await banner.innerText(), /生效中.*2027-04-19/s);
    assert.equal(await home.locator('.home-feature-badge:visible').count(), 0);

    // Successive study slots have the same title but different rooms and a single transfer clock.
    const firstRoom = activity('自习','图书馆 201','08:20','10:00','study');
    const secondRoom = activity('自习','图书馆 202','10:00','11:55','study');
    event = {...normal,current:firstRoom,next:nextActivity(secondRoom),upcoming:[firstRoom,secondRoom],upcoming_exams:[]};
    await reload();
    assert.equal(await rows.count(), 2);
    assert.match(await rows.first().textContent(), /图书馆 201/);
    assert.match(await rows.last().textContent(), /图书馆 202/);
    assert.match(await home.locator('#urgent-content').innerText(), /换教室/);
    assert.equal(await home.locator('#next-remaining').count(), 0);
    assert.ok(await home.locator('#home-exams').isHidden());
    assert.ok(await home.locator('#home-source').getByRole('button',{name:/全部考试/}).isVisible());

    // A distant exam from both next and upcoming_exams belongs only in the two-week list.
    event = {...normal, next:future, upcoming:[], upcoming_date:null, upcoming_exams:[future]};
    await reload();
    assert.equal(await rows.count(), 0);
    assert.match(await home.locator('#urgent-content').innerText(), /今明两天暂无安排/);
    assert.ok(await home.locator('#urgent-content').getByRole('button',{name:'查看课表'}).isVisible());
    assert.equal(await list.locator('li').count(), 1);
    assert.match(await list.innerText(), /线性代数.*15/s);

    // A same-day exam may be both "next" and the first item of upcoming_exams.
    const longExam = examination('计算机科学与技术综合课程设计（理论部分）',
        '第二教学楼 <A座> 东区阶梯教室 301','26','10:00','12:00');
    event = {...normal,next:longExam,upcoming:[lab,study],upcoming_exams:[longExam,future]};
    await reload();
    assert.equal(await rows.count(), 3);
    assert.equal(await rows.first().getAttribute('data-kind'), 'exam');
    assert.ok((await rows.first().innerText()).includes(longExam.location));
    assert.equal(await list.locator('li').count(), 1);
    await checkLayout(page,320,568);
    await checkLayout(page,1100,740);

    const allExams = home.locator('#home-exams').getByRole('button',{name:/全部考试/});
    await allExams.click();
    await page.locator('#exams-modal .exam-card').waitFor();
    await page.keyboard.press('Escape');
    await page.locator('#exams-modal').waitFor({state:'hidden'});
    assert.ok(await allExams.evaluate(el => el === document.activeElement));
    assert.ok(await home.isVisible());

    event = {...normal, current_exams:[examination('听力考试','听力室 101','15','09:30','10:00')],
        completed:[activity('早读','自习室 101','07:00','07:30')]};
    await reload();
    assert.match(await rows.first().innerText(), /正在考试.*听力考试/s);
    const history = home.locator('.home-plan-history');
    assert.ok(await history.getByText('早读').isHidden());
    await history.locator('summary').click();
    await history.getByText('早读').waitFor();
    await reload();
    assert.ok(await history.getByText('早读').isVisible(), '刷新后保留展开状态');

    // Leaving and returning remounts the clock, data and account preview.
    await page.setViewportSize({width:390,height:844});
    await home.locator('#home-source').getByRole('button',{name:/查看课表/}).click();
    await page.locator('#page-schedule .is-current .course-card').first().waitFor();
    event = normal;
    member = {is_member:false,is_expired:true,expire_time:'2026-10-10 23:59:59'};
    await page.locator('#mobile-bottom-nav [data-page="home"]').tap();
    await checkNormal();
    await banner.getByText('立即续费').waitFor();
    assert.match(await banner.innerText(), /2026-10-10/);
    assert.ok(await home.locator('#home-member-expiry').isHidden());
    assert.equal(await home.locator('#current-remaining').count(), 0);
    assert.deepEqual(requests.filter(p => p.startsWith('/api/update_') || p === '/api/check_login_status'), []);
    console.log('首页日程排序与去重、进度、刷新失败保留、会员状态、切页和六套主题明暗布局通过');
}

withSchedulePage({viewport:{width:390,height:844},hasTouch:true}, reply, checkHome)
    .catch(error => { console.error(error); process.exitCode=1; });
