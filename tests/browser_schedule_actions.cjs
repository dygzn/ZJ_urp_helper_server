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

(async () => {
    const browser = await chromium.launch({headless:true});
    try {
        const page = await browser.newPage({viewport:{width:1360,height:840},reducedMotion:'reduce'});
        page.setDefaultTimeout(4000);
        const errors = [], posts = [];
        let exams = [], fail = false, release;

        const schedule = { 4: [{ '星期': 1, '节次': 1, '节数': 2, '课程名':'高等数学', '位置':'A301' }] };
        const exam = { week:4, day:2, time:'10:20-11:50', course:'大学英语', location:'B202', seat:'12' };
        page.on('pageerror', error => errors.push(error.message));
        await page.route('**/*', async route => {
            const req = route.request(), url = new URL(req.url());
            if (url.pathname === '/') return route.fulfill({contentType:'text/html', body:html});
            if (url.pathname.startsWith('/static/')) return route.fulfill({path:path.join(root, url.pathname)});
            if (url.pathname === '/api/study-plan') return route.fulfill({json:{
                success:true, account:'student', data:{revision:0,first:'2026-09-07',slots:[],entries:[]}
            }});
            if (url.pathname.startsWith('/api/update_')) {
                posts.push([req.method(), url.pathname]);
                assert.ok(req.headers()['x-device-id']);
                if (url.pathname === '/api/update_exams') {
                    await new Promise(resolve => { release = resolve; });
                    if (fail) return route.fulfill({json:{success:false,message:'考试安排暂不可用'}});
                    exams = exams.length ? [] : [exam];
                }
            }
            const semester_start = '2026-09-07';
            return route.fulfill({json:{success:true,bound:true,username:'student',account:'student',announcements:[],
                event:null,exams,semester_start,data:{schedule,semester_start,exams}}});
        });
        await page.goto('http://urp.test/');
        await page.locator('#page-home').waitFor();
        await page.evaluate(() => switchPage('schedule', {scheduleWeek:4}));
        await page.locator('.is-current .course-card').first().waitFor();
        assert.equal(await page.evaluate(() => typeof window.addScheduleCourse), 'undefined');
        const card = page.locator('.is-current .course-card').first();
        await card.click({delay: 450});
        const detail = page.locator('#course-detail-modal');
        await detail.waitFor();
        assert.match(await detail.innerText(), /高等数学/);
        assert.doesNotMatch(await detail.innerText(), /编辑课程|修改时间|删除课程|恢复教务时间/);
        await page.keyboard.press('Escape');
        await detail.waitFor({state:'hidden'});
        await page.locator('.is-current [data-schedule-column-day="3"]').dblclick();
        assert.equal(await page.locator('.schedule-course-draft, #schedule-course-editor, .schedule-course-drag-preview').count(), 0);
        const desktop = page.locator('#schedule-more');
        const summary = desktop.locator('summary');
        const sheet = page.locator('#schedule-action-menu');
        const capture = async name => {
            if (process.env.MENU_OUTPUT) await page.screenshot({path:path.join(process.env.MENU_OUTPUT, name+'.png')});
        };
        await summary.click();
        await capture('desktop');
        const labels = ['更新课表', '更新考试', '考试安排', '导出课表/考试', '历年课表'];
        assert.deepEqual(await desktop.locator('button').allTextContents(), labels);
        for (const theme of ['workspace', 'glass', 'paper', 'garden', 'clay']) {
            for (const scheme of ['light', 'dark']) {
                await page.evaluate(({theme, scheme}) => {
                    document.documentElement.dataset.uiTemplate = theme;
                    document.documentElement.dataset.colorScheme = scheme;
                }, {theme, scheme});
                const colors = await desktop.locator('button').evaluateAll(buttons => buttons.map(b => getComputedStyle(b).color));
                assert.equal(new Set(colors).size, 1, theme + '/' + scheme);
            }
        }
        await page.evaluate(() => {
            document.documentElement.dataset.uiTemplate = 'workspace';
            document.documentElement.dataset.colorScheme = 'light';
        });
        const examCard = page.locator('.is-current .schedule-exam-card');
        const update = page.locator('#schedule-update-exams');
        const startUpdate = async button => {
            await Promise.all([page.waitForRequest('**/api/update_exams'), button.click()]);
        };
        const releaseUpdate = async () => {
            await page.waitForFunction(() => document.getElementById('schedule-update-exams').disabled);
            assert.ok(release);
            release();
            release = null;
            await page.waitForFunction(() => !document.getElementById('schedule-update-exams').disabled);
        };
        await startUpdate(update);
        assert.equal(await update.isDisabled(), true);
        await page.evaluate(() => { void updateExamsData(); });
        await releaseUpdate();
        await examCard.waitFor();
        assert.match(await examCard.innerText(), /大学英语/);
        assert.equal(await page.inputValue('#week-select'), '4');
        assert.deepEqual(posts, [['POST', '/api/update_exams']]);

        await summary.click();
        await page.click('#update-schedule-btn');
        await page.waitForFunction(() => !document.getElementById('update-schedule-btn').disabled);
        assert.equal(await page.inputValue('#week-select'), '4');
        assert.equal(posts[1][1], '/api/update_schedule');

        await page.setViewportSize({width:820,height:900});
        await page.locator('#schedule-mobile-more').click();
        await sheet.waitFor();
        assert.deepEqual(await sheet.locator('[data-schedule-command]').allTextContents(), labels);
        await page.locator('.ui-toast').waitFor({state:'hidden', timeout:5000});
        await capture('tablet');
        await page.keyboard.press('Escape');
        await page.setViewportSize({width:390,height:844});
        const quick = page.locator('#schedule-quick-action');
        await quick.click();
        await sheet.waitFor();
        assert.deepEqual(await sheet.locator('[data-schedule-command]').allTextContents(), labels);
        await capture('mobile');
        await sheet.getByText('考试安排', {exact:true}).click();
        await page.locator('#exams-modal .exam-card').waitFor();
        await page.keyboard.press('Escape');
        assert.equal(await page.evaluate(() => document.activeElement.id), 'schedule-quick-action');

        fail = true;
        await quick.click();
        await startUpdate(sheet.getByText('更新考试', {exact:true}));
        await releaseUpdate();
        await page.getByText('考试安排暂不可用', {exact:true}).waitFor();
        assert.equal(await examCard.isVisible(), true);

        fail = false;
        await page.click('#mobile-nav-schedule');
        await startUpdate(sheet.getByText('更新考试', {exact:true}));
        await releaseUpdate();
        assert.equal(await examCard.count(), 0);
        assert.equal(await page.inputValue('#week-select'), '4');
        assert.equal(posts.length, 4);

        // Opening the dialog after a confirmed empty update must not POST again.
        await quick.click();
        await sheet.getByText('考试安排', {exact:true}).click();
        await page.locator('#exams-content').getByText('暂无考试安排').waitFor();
        assert.equal(posts.length, 4);
        await startUpdate(page.locator('#update-exams-btn'));
        await releaseUpdate();
        await page.locator('#exams-modal .exam-card').waitFor();
        await page.keyboard.press('Escape');
        assert.equal(await examCard.isVisible(), true);
        assert.equal(posts.length, 5);

        await page.setViewportSize({width:320,height:568});
        await page.evaluate(() => {
            document.documentElement.dataset.uiTemplate = 'glass';
            document.documentElement.dataset.colorScheme = 'dark';
        });
        await quick.click();
        await sheet.waitFor();
        assert.equal(await sheet.evaluate(el => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight), true);
        await capture('narrow');
        await page.keyboard.press('Escape');
        assert.deepEqual(errors, []);
        console.log('桌面和手机课表菜单、更新防重、保留周次、失败保留与空考试清理通过');
    } finally { await browser.close(); }
})().catch(error => {console.error(error);process.exitCode=1;});
