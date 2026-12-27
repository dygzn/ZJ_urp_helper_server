// Render the production template, intercepting all school and app requests.
const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { execFileSync } = require('node:child_process');
const path = require('node:path');
const root = path.resolve(__dirname, '..');
const html = execFileSync(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('templates'), autoescape=True)
env.globals['static_versioned'] = lambda file: '/static/' + file
print(env.get_template('index.html').render(ad={'enabled': False}))
`], { cwd: root, encoding: 'utf8' });

async function withSchedulePage(options, reply, test) {
    const browser = await chromium.launch({headless:true});
    try {
        const page = await browser.newPage({reducedMotion:'reduce', ...options});
        await page.clock.setFixedTime(new Date('2026-10-21T09:57:00+08:00')); // 第 7 周，周三
        page.setDefaultTimeout(4500);
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        await page.route('**/*', async route => {
            const request = route.request(), url = new URL(request.url());
            if (url.pathname === '/') return route.fulfill({contentType:'text/html', body:html});
            if (url.pathname.startsWith('/static/')) return route.fulfill({path:path.join(root, url.pathname)});
            const mock = await reply(url, request);
            const basic = {success:true, bound:true, username:'student', account:'student', announcements:[], event:null};
            return route.fulfill({json:{...basic, ...mock}});
        });
        await page.goto('http://urp.test/');
        await page.locator('#page-home').waitFor();
        await test(page);
        assert.deepEqual(errors, []);
    } finally { await browser.close(); }
}
module.exports = {withSchedulePage, renderedIndex:html};

async function checkActions() {
    const schedule = {4: [{'星期':1, '节次':1, '节数':2, '课程名':'高等数学', '位置':'A301'}]};
    const exam = {week:4, day:2, time:'10:20-11:50', course:'大学英语', location:'B202', seat:'12'};
    const semester_start = '2026-09-07';
    const posts = [];
    let exams = [{...exam, course:'上次考试'}], fail = false, hold;

    async function reply({pathname}, request) {
        if (pathname === '/api/study-plan') return {data:{revision:0, first:semester_start, slots:[], entries:[]}};
        if (pathname.startsWith('/api/update_')) {
            posts.push([request.method(), pathname]);
            assert.ok(request.headers()['x-device-id']);
            if (pathname === '/api/update_exams') {
                await hold;
                if (fail) return {success:false, message:'考试安排暂不可用'};
                exams = exams[0]?.course === exam.course ? [] : [exam];
            }
        }
        return {exams, semester_start, data:{schedule, semester_start, exams}};
    }

    await withSchedulePage({viewport:{width:1360,height:840}}, reply, async page => {
        await page.evaluate(() => switchPage('schedule', {scheduleWeek:4}));
        const card = page.locator('.is-current .course-card').first();
        await card.waitFor();
        assert.equal(await page.evaluate(() => typeof window.addScheduleCourse), 'undefined');
        await card.click({delay:450});
        const detail = page.locator('#course-detail-modal');
        await detail.waitFor();
        assert.match(await detail.innerText(), /高等数学/);
        assert.doesNotMatch(await detail.innerText(), /编辑课程|修改时间|删除课程|恢复教务时间/);
        await page.keyboard.press('Escape');
        await detail.waitFor({state:'hidden'});
        await page.locator('.is-current [data-schedule-column-day="3"]').dblclick();
        assert.equal(await page.locator('.schedule-course-draft, #schedule-course-editor, .schedule-course-drag-preview').count(), 0);

        const view = name => page.locator(`#page-schedule [data-schedule-view="${name}"]`);
        const update = page.locator('#schedule-update-exams');
        const updateSchedule = page.locator('#update-schedule-btn');
        const examCard = page.locator('.is-current .schedule-exam-card');
        const inline = page.locator('#schedule-exam-view');
        const capture = async name => {
            if (process.env.MENU_OUTPUT) await page.screenshot({path:path.join(process.env.MENU_OUTPUT, name+'.png')});
        };
        const assertWeekActions = async () => {
            const mobile = page.viewportSize().width <= 768;
            const toggle = page.locator('#schedule-tools-toggle');
            const links = page.locator('#schedule-tools-list');
            for (const control of [view('week'),view('day'),view('exams'),updateSchedule]) {
                assert.ok(await control.isVisible(), await control.textContent());
            }
            assert.ok(await update.isHidden());
            assert.equal(await toggle.isVisible(), mobile);
            assert.equal(await links.isHidden(), mobile);
            if (mobile) {
                await toggle.click();
                assert.ok(await links.locator('button').first().evaluate(el => el === document.activeElement));
            }
            for (const action of ['wakeup', 'export', 'history']) {
                assert.ok(await links.locator(`[data-schedule-action="${action}"]`).isVisible(), action);
            }
            if (mobile) {
                await page.keyboard.press('Escape');
                assert.ok(await links.isHidden());
                assert.ok(await toggle.evaluate(el => el === document.activeElement));
                await toggle.click();
                await view('week').click();
                assert.ok(await links.isHidden(), '点菜单外收起，不切换视图');
            }
        };
        await assertWeekActions();
        await capture('desktop');
        for (const theme of ['workspace', 'glass', 'paper', 'garden', 'clay']) {
            for (const scheme of ['light', 'dark']) {
                await page.evaluate(({theme, scheme}) => {
                    document.documentElement.dataset.uiTemplate = theme;
                    document.documentElement.dataset.colorScheme = scheme;
                }, {theme, scheme});
                const colors = await page.locator('#page-schedule [data-schedule-view]').evaluateAll(buttons =>
                    buttons.map(b => getComputedStyle(b).color));
                assert.equal(colors[1], colors[2], theme + '/' + scheme);
                assert.notEqual(colors[0], colors[1], '当前视图应清晰高亮 ' + theme + '/' + scheme);
            }
        }
        await page.evaluate(() => {
            document.documentElement.dataset.uiTemplate = 'workspace';
            document.documentElement.dataset.colorScheme = 'light';
        });

        // Both the inline action and the modal must share an in-flight request.
        async function updateExams(button) {
            let release;
            hold = new Promise(resolve => { release = resolve; });
            await Promise.all([page.waitForRequest('**/api/update_exams'), button.click()]);
            assert.ok(await update.isDisabled());
            assert.ok(await page.locator('#update-exams-btn').isDisabled());
            await page.evaluate(() => { void updateExamsData(); });
            release();
            await page.waitForFunction(() => !document.getElementById('schedule-update-exams').disabled);
        }
        await view('exams').click();
        await inline.getByText(/上次考试/).first().waitFor();
        assert.ok(await updateSchedule.isHidden());
        assert.ok(await page.locator('#week-select').isHidden());
        assert.deepEqual(posts, []);
        await updateExams(update);
        await inline.getByText(/大学英语/).first().waitFor();
        assert.doesNotMatch(await inline.innerText(), /上次考试/);
        await view('week').click();
        await examCard.waitFor();
        assert.match(await examCard.innerText(), /大学英语/);
        assert.equal(await page.inputValue('#week-select'), '4');
        assert.deepEqual(posts, [['POST', '/api/update_exams']]);

        await updateSchedule.click();
        await page.waitForFunction(() => !document.getElementById('update-schedule-btn').disabled);
        assert.equal(await page.inputValue('#week-select'), '4');
        assert.deepEqual(posts[1], ['POST', '/api/update_schedule']);

        await page.setViewportSize({width:820,height:900});
        await assertWeekActions();
        await capture('tablet');
        await page.setViewportSize({width:390,height:844});
        await assertWeekActions();
        await capture('mobile');
        await view('day').click();
        for (const theme of ['workspace', 'glass', 'paper', 'garden', 'clay']) {
            const geometry = await page.evaluate(theme => {
                document.documentElement.dataset.uiTemplate = theme;
                const box = selector => document.querySelector(selector).getBoundingClientRect();
                return [box('.schedule-status-bar-background').bottom, box('#page-schedule').top];
            }, theme);
            assert.equal(geometry[0], geometry[1], theme + ' 日程表应紧接系统安全区');
            assert.ok(await page.locator('#schedule-week-picker').isVisible());
        }
        await page.evaluate(() => { document.documentElement.dataset.uiTemplate = 'workspace'; });
        await view('exams').click();
        await inline.getByText(/大学英语/).first().waitFor();
        assert.ok(await page.locator('#exams-modal').isHidden());

        fail = true;
        await updateExams(update);
        await page.locator('#ui-toast-region').getByText(/考试安排暂不可用/).waitFor();
        assert.match(await inline.innerText(), /大学英语/);
        await view('week').click();
        assert.ok(await examCard.isVisible());

        fail = false;
        await view('exams').click();
        await updateExams(update);
        assert.doesNotMatch(await inline.innerText(), /大学英语/);
        await view('week').click();
        assert.equal(await examCard.count(), 0);
        assert.equal(await page.inputValue('#week-select'), '4');
        assert.equal(posts.length, 4);

        // Opening the dialog after a confirmed empty update must not POST again.
        await view('week').focus();
        await page.evaluate(() => openScheduleExams());
        await page.locator('#exams-content').getByText('暂无考试安排').waitFor();
        assert.equal(posts.length, 4);
        await updateExams(page.locator('#update-exams-btn'));
        await page.locator('#exams-modal .exam-card').waitFor();
        await page.keyboard.press('Escape');
        await page.locator('#exams-modal').waitFor({state:'hidden'});
        assert.equal(await view('week').evaluate(el => el === document.activeElement), true);
        assert.ok(await examCard.isVisible());
        assert.equal(posts.length, 5);

        await page.setViewportSize({width:320,height:568});
        await page.evaluate(() => {
            document.documentElement.dataset.uiTemplate = 'glass';
            document.documentElement.dataset.colorScheme = 'dark';
        });
        await assertWeekActions();
        await view('exams').click();
        await inline.getByText(/大学英语/).first().waitFor();
        assert.ok(await inline.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
        await capture('narrow');
        console.log('桌面和手机日程入口、考试内联与弹窗、更新防重、保留周次、失败保留与空考试清理通过');
    });
}
if (require.main === module) checkActions().catch(error => {console.error(error);process.exitCode=1;});
