// Render the real site with synthetic data. Do not issue a real link or touch the system clipboard.
const assert = require('node:assert/strict');
const { readFile } = require('node:fs/promises');
const { execFileSync } = require('node:child_process');
const path = require('node:path');
const { withSchedulePage } = require('./browser_schedule_actions.cjs');

const semester_start = '2026-09-07';
const schedule = {7: [{'星期': 2, '节次': 3, '节数': 2, '课程名': '数据结构', '位置': '教室 A'}]};
const sample = '课程名称,星期,开始节数,结束节数,老师,地点,周数\r\n数据结构,2,3,4,无,教室 A,7\r\n';
const exam = '【考试】08:30-10:00 大学英语,2,1,2,无,教室 B 座位 3,12\r\n';
function reply({pathname}) {
    if (pathname === '/api/study-plan') return {data: {revision: 0, first: semester_start, slots: [], entries: []}};
    return {exams: [], semester_start, data: {schedule, semester_start, exams: []}};
}

async function checkCompactDialog(page, modal) {
    const viewport = page.viewportSize();
    await page.setViewportSize({width: 320, height: 420});
    const dialog = modal.locator('.wakeup-dialog');
    for (const theme of ['workspace', 'glass', 'paper', 'garden', 'clay']) {
        for (const scheme of ['light', 'dark']) {
            const issues = await dialog.evaluate((el, {theme, scheme}) => {
                document.documentElement.dataset.uiTemplate = theme;
                document.documentElement.dataset.colorScheme = scheme;
                const errors = [];
                const bounds = el.getBoundingClientRect();
                const body = el.querySelector('.wakeup-body');
                if (body.scrollWidth > body.clientWidth + 1) errors.push('弹窗正文横向溢出');
                if (el.scrollWidth > el.clientWidth + 1 || bounds.left < -1 || bounds.right > innerWidth + 1
                    || bounds.top < -1 || bounds.bottom > innerHeight + 1) errors.push('弹窗超出屏幕');
                for (const button of el.querySelectorAll('button')) {
                    const rect = button.getBoundingClientRect();
                    if (!rect.width) continue;
                    if (rect.height < 44 || rect.left < bounds.left || rect.right > bounds.right
                        || button.scrollWidth > button.clientWidth + 1) errors.push(button.textContent.trim());
                }
                return errors;
            }, {theme, scheme});
            assert.deepEqual(issues, [], theme + '/' + scheme + ' ' + issues.join(', '));
        }
    }
    const visibleCenter = id => page.waitForFunction(id => {
        const el = document.getElementById(id);
        const rect = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
    }, id);
    // 反向循环焦点时，下载按钮也必须滚入可视区。
    await modal.locator('.modal-close').focus();
    await page.keyboard.press('Shift+Tab');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'wakeup-download');
    await visibleCenter('wakeup-download');
    // 用滚轮确认用户能上下滚动，避免 Playwright 自动滚动掩盖 overflow: hidden。
    await page.mouse.move(160, 210);
    await page.mouse.wheel(0, -800);
    await visibleCenter('wakeup-url');
    await page.mouse.wheel(0, 800);
    await visibleCenter('wakeup-download');
    for (const selector of ['#wakeup-url', '#wakeup-renew', '.modal-close']) {
        await modal.locator(selector).click({trial: true});
    }
    await page.setViewportSize(viewport);
}

async function check(page) {
    const button = page.locator('[data-schedule-action="wakeup"]');
    const modal = page.locator('#wakeup-modal');
    const generate = page.locator('#wakeup-generate');
    const renew = page.locator('#wakeup-renew');
    const input = page.locator('#wakeup-url');
    const csv = page.locator('#wakeup-download');
    const count = modal.locator('#wakeup-count');
    const toggle = page.locator('#schedule-tools-toggle');
    const controls = page.locator('.schedule-controls');
    const links = page.locator('.schedule-links');
    const range = value => modal.locator(`[name="wakeup-scope"][value="${value}"]`);
    const examHint = modal.locator('#wakeup-exam-hint');
    const notice = modal.locator('#wakeup-notice');
    const view = name => page.locator(`[data-schedule-view="${name}"]`);
    async function openTools() {
        assert.ok(await links.isHidden(), '手机课表工具默认收起');
        await toggle.click();
        await links.waitFor();
        assert.equal(await toggle.getAttribute('aria-expanded'), 'true');
    }
    async function openMobileDialog() {
        await openTools();
        await button.click();
        await modal.waitFor();
        assert.ok(await links.isHidden());
        assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
    }
    let issued = 0, fail = false, legacy = false, pending, expires_in = 300;
    const requests = [];
    await page.route('**/api/schedule/wakeup**', async route => {
        const request = route.request();
        const file = request.url().endsWith('.csv');
        assert.equal(request.method(), file ? 'GET' : 'POST');
        assert.equal(request.headers()['x-export-account'], 'student');
        assert.ok(request.headers()['x-device-id']);
        const scope = request.headers()['x-wakeup-scope'];
        assert.ok(['courses', 'all', 'exams'].includes(scope));
        requests.push([request.method(), scope]);
        const courses = Number(scope !== 'exams');
        const exams = Number(scope !== 'courses');
        const skipped = scope === 'all' ? 2 : 0;
        if (fail) return route.fulfill({status: 409, json: {success: false, message: '暂无课程，请先更新课表。'}});
        if (legacy) return route.fulfill(file ? {body: sample, contentType: 'text/csv'} : {
            json: {success: true, data: {path: '/wakeup#' + 'a'.repeat(43), expires_in, count: 1}},
        });
        if (file) return route.fulfill({
            body: (courses ? sample : sample.split('\r\n')[0] + '\r\n') + (exams ? exam : ''),
            headers: {'X-WakeUp-Course-Count': String(courses), 'X-WakeUp-Exam-Count': String(exams),
                'X-WakeUp-Skipped-Exams': String(skipped)}, contentType: 'text/csv; charset=utf-8',
        });
        const path = '/wakeup#' + String(++issued).padStart(43, 'a');
        await pending;
        return route.fulfill({json: {success: true, data: {path, expires_in, count: courses + exams,
            course_count: courses, exam_count: exams, skipped_exams: skipped,
            notice: skipped ? '2 场考试未导出，请核对考试时间。' : ''}}});
    });
    await page.evaluate(() => {
        Object.defineProperty(navigator, 'clipboard', {value: {
            writeText: async text => {
                if (window.denyCopy) throw new Error('blocked');
                window.copied = text;
            },
        }});
        switchPage('schedule', {scheduleWeek: 7});
    });
    await page.locator('.is-current .course-card').first().waitFor();
    await view('exams').click();
    assert.ok(await button.isVisible());
    await button.click();
    assert.ok(await range('exams').isChecked());
    assert.ok(await examHint.isVisible());
    assert.match(await examHint.innerText(), /新建课表/);
    legacy = true;
    await generate.click();
    await modal.locator('#wakeup-status').getByText(/无法确认导入范围/).waitFor();
    assert.ok(await input.isHidden());
    assert.equal(await page.evaluate(() => window.copied), undefined);
    await csv.click();
    await modal.locator('#wakeup-file-status').getByText(/无法确认导入范围/).waitFor();
    legacy = false;
    await page.keyboard.press('Escape');
    await view('day').click();
    assert.ok(await button.isVisible());
    await view('week').click();
    const fits = panel => panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1);
    for (const width of [1360, 769, 768, 390, 320]) {
        await page.setViewportSize({width, height: width < 400 ? 640 : 800});
        const mobile = width <= 768;
        if (mobile) {
            assert.ok(await fits(controls), width + 'px 周课表顶栏不应横向溢出');
            const week = page.locator('#schedule-content');
            const before = await week.boundingBox();
            await openTools();
            assert.deepEqual(await week.boundingBox(), before, '工具菜单展开时不应挤占周课表');
            assert.equal(await links.locator('button small:visible').count(), 3, '手机菜单应说明各项用途');
        } else {
            assert.ok(await toggle.isHidden());
        }
        assert.ok(await fits(links), '操作栏不应溢出');
        const rects = await links.locator('button').evaluateAll(items => items.map(el => el.getBoundingClientRect()));
        assert.equal(rects.length, 3);
        assert.ok(rects.every((r, i) => r.height >= 44 && r.width > 0 && r.left >= 0 && r.right <= width
            && (!i || (mobile ? r.top >= rects[i - 1].bottom : r.left >= rects[i - 1].right))), width + 'px 课表工具布局');
        await button.click();
        await modal.waitFor();
        assert.ok(await range('courses').isChecked());
        assert.ok(await examHint.isHidden());
        assert.match(await modal.locator('#wakeup-instructions').innerText(), /WakeUp.*从教务导入.*URP 系统.*顶部地址栏.*替换.*链接/);
        assert.equal(await modal.locator('a[target="_blank"]').count(), 0);
        if (mobile) assert.ok(await links.isHidden());
        assert.equal(issued, 0);
        assert.ok(await generate.evaluate(el => el === document.activeElement));
        assert.ok(await fits(modal.locator('.wakeup-dialog')));
        await page.keyboard.press('Escape');
        assert.ok(await (mobile ? toggle : button).evaluate(el => el === document.activeElement));
    }
    await view('exams').click();
    assert.ok(await toggle.isVisible() && await button.isHidden());
    await openTools();
    assert.equal(await links.locator('button:visible').count(), 2);
    assert.ok(await page.locator('[data-schedule-action="export"]').isVisible());
    assert.ok(await fits(controls), '窄屏考试工具应在同一行内完整显示');
    await button.click();
    assert.ok(await range('exams').isChecked());
    await page.keyboard.press('Escape');
    assert.ok(await toggle.evaluate(el => el === document.activeElement));
    await view('day').click();
    await openMobileDialog();
    assert.ok(await range('courses').isChecked());
    await generate.click();
    await modal.getByText(/已复制链接/).waitFor();
    const first = await input.inputValue();
    assert.equal(first, 'http://urp.test/wakeup#' + 'a'.repeat(42) + '1');
    assert.equal(await page.evaluate(() => window.copied), first);
    assert.ok(await count.isVisible());
    assert.match(await count.innerText(), /1\s*条上课安排/);
    assert.ok(await modal.locator('#wakeup-instructions').isVisible());
    assert.match(await modal.locator('#wakeup-status').innerText(), /显示课表.*导入/);
    assert.ok(await fits(modal.locator('.wakeup-dialog')));
    await checkCompactDialog(page, modal);
    await generate.click();
    assert.equal(issued, 1, '复制不应生成第二个链接');
    await page.evaluate(() => { window.denyCopy = true; });
    expires_in = 75; // 临时账号可能先于默认的 5 分钟到期
    await renew.click();
    await modal.getByText(/手动复制/).waitFor();
    assert.match(await modal.locator('#wakeup-time').innerText(), /1:15/);
    assert.notEqual(await input.inputValue(), first);
    assert.ok(await input.evaluate(el => el.selectionStart === 0 && el.selectionEnd === el.value.length));
    assert.equal(issued, 2);
    await page.clock.setFixedTime(new Date('2026-10-21T10:03:00+08:00'));
    await modal.getByText(/已过期/).waitFor();
    assert.equal(await input.inputValue(), '');
    assert.equal(await count.textContent(), '');
    assert.ok(await input.isHidden());
    assert.ok(await generate.evaluate(el => el === document.activeElement), '链接过期时焦点应离开隐藏的地址框');
    fail = true;
    await generate.click();
    await page.locator('#wakeup-status').getByText(/暂无课程/).waitFor();
    await csv.click();
    await page.locator('#wakeup-file-status').getByText(/暂无课程/).waitFor();
    fail = false;
    const [download] = await Promise.all([page.waitForEvent('download'), csv.click()]);
    assert.match(download.suggestedFilename(), /\.csv$/);
    assert.equal(await readFile(await download.path(), 'utf8'), sample);
    await modal.click({position: {x: 4, y: 4}});
    await modal.waitFor({state: 'hidden'});
    await openMobileDialog();
    assert.equal(await page.locator('#wakeup-file-status').textContent(), '');
    let release;
    pending = new Promise(resolve => { release = resolve; });
    await Promise.all([page.waitForRequest('**/api/schedule/wakeup/link'), generate.click()]);
    assert.ok(await generate.isDisabled());
    await modal.locator('.modal-close').click();
    await openMobileDialog();
    release();
    await page.evaluate(() => { window.denyCopy = false; });
    await generate.click();
    await modal.getByText(/已复制链接/).waitFor();
    assert.ok((await input.inputValue()).endsWith('4'));
    await page.keyboard.press('Escape');
    await modal.waitFor({state: 'hidden'});
    assert.equal(await input.inputValue(), '');
    assert.equal(await count.textContent(), '');
    assert.doesNotMatch(await modal.locator('#wakeup-time').textContent(), /\d+:\d{2}/);
    await openMobileDialog();
    assert.ok(await input.isHidden() && await renew.isHidden());
    assert.equal(await count.textContent(), '');
    assert.equal(await modal.locator('#wakeup-status').textContent(), '');
    await range('all').check();
    assert.ok(await examHint.isVisible());
    assert.doesNotMatch(await examHint.innerText(), /新建课表/);
    await generate.click();
    await modal.getByText(/已复制链接/).waitFor();
    assert.match(await count.innerText(), /1 条上课安排.*1 场考试/);
    assert.match(await notice.innerText(), /2 场考试未导出/);
    const [mixedFile] = await Promise.all([page.waitForEvent('download'), csv.click()]);
    assert.equal(await readFile(await mixedFile.path(), 'utf8'), sample + exam);
    assert.match(await page.locator('#wakeup-file-status').innerText(), /1 条上课安排.*1 场考试.*2 场考试未导出/);
    await range('exams').check();
    assert.ok(await input.isHidden() && await renew.isHidden());
    assert.equal(await count.textContent(), '');
    assert.equal(await notice.textContent(), '');
    assert.equal(await page.locator('#wakeup-file-status').textContent(), '');
    await generate.click();
    await modal.getByText(/已复制链接/).waitFor();
    assert.match(await count.innerText(), /1 场考试/);
    assert.doesNotMatch(await count.innerText(), /上课安排/);
    const [examFile] = await Promise.all([page.waitForEvent('download'), csv.click()]);
    assert.doesNotMatch(await readFile(await examFile.path(), 'utf8'), /数据结构/);
    assert.deepEqual(requests.slice(-4), [['POST', 'all'], ['GET', 'all'], ['POST', 'exams'], ['GET', 'exams']]);
    const copiedExam = await page.evaluate(() => window.copied);
    pending = new Promise(resolve => { release = resolve; });
    await Promise.all([page.waitForRequest('**/api/schedule/wakeup/link'), renew.click()]);
    await range('courses').check();
    release();
    assert.ok(await generate.isEnabled());
    assert.ok(await examHint.isHidden() && await input.isHidden());
    assert.equal(await page.evaluate(() => window.copied), copiedExam);
    await generate.click();
    await modal.getByText(/已复制链接/).waitFor();
    assert.deepEqual(requests.at(-1), ['POST', 'courses']);
    await page.evaluate(() => URP.store.setState({currentUsername: 'someone-else'}));
    await modal.waitFor({state: 'hidden'});
    assert.equal(await input.inputValue(), '');
    assert.equal(await count.textContent(), '');
    await checkLanding(page, first);
}

async function checkLanding(page, first) {
    const root = path.resolve(__dirname, '..');
    const [landing, schedule, expired] = JSON.parse(execFileSync(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-c', `
import json
from unittest.mock import patch
from flask import Flask
from routes.wakeup_routes import wakeup_bp
from services.wakeup_schedule import build_wakeup_rows
app = Flask(__name__)
app.register_blueprint(wakeup_bp)
app.jinja_env.globals['static_versioned'] = lambda name: '/static/' + name
client = app.test_client()
course = {'课程名': '跨学科实践与工程应用设计基础（全英文授课）', '星期': 7, '节次': 10,
          '教师': '林老师、吴老师、张老师', '位置': '仙林校区工程实验综合大楼A310-2'}
rows = build_wakeup_rows({week: [course] for week in range(1, 26, 2)})
def render(response):
    return {'body': response.text, 'status': response.status_code,
            'headers': {'Content-Security-Policy': response.headers['Content-Security-Policy']},
            'contentType': response.content_type}
with patch('routes.wakeup_routes._consume', side_effect=[rows, None]):
    def show():
        return render(client.post('/wakeup/xkAction.do?actionType=6', data={'ticket': 'a'*43}))
    print(json.dumps([render(client.get('/wakeup')), show(), show()]))
`], { cwd: root, encoding: 'utf8' }));
    let opens = 0;
    await page.route('**/wakeup', route => {
        opens++;
        return route.fulfill(landing);
    });
    const responses = [schedule, expired];
    await page.route('**/wakeup/xkAction.do*', route => route.fulfill(responses.shift()));
    await page.goto('http://urp.test/wakeup');
    const show = page.getByRole('button', { name: '显示课表' });
    assert.ok(await show.isDisabled());
    const fitsPage = () => page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1);
    assert.ok(await fitsPage(), '链接不完整时不应横向溢出');
    // 地址栏连续粘贴两个链接，同一文档中只允许提交最后一个片段。
    const latest = first.slice(0, -1) + '2';
    for (const link of [first, latest]) {
        await page.goto(link);
        await page.waitForFunction(() => !location.hash && !document.querySelector('button').disabled);
        assert.equal(await page.locator('[name=ticket]').inputValue(), '');
    }
    assert.equal(opens, 1);
    const [submit] = await Promise.all([page.waitForRequest('**/wakeup/xkAction.do*'), show.click()]);
    assert.equal(submit.method(), 'POST');
    assert.equal(submit.url(), 'http://urp.test/wakeup/xkAction.do?actionType=6');
    assert.equal(submit.postData(), 'ticket=' + 'a'.repeat(42) + '2');
    const table = page.locator('table.displayTag#user');
    await table.waitFor();
    assert.equal(await table.locator('thead th.sortable').count(), 8);
    const cells = table.locator('tbody tr').first().locator('td');
    assert.equal(await cells.count(), 8);
    // 手机端可以合并显示时间，但解析器需要分开的星期、节次、节数与空教学楼列。
    assert.deepEqual((await cells.allTextContents()).slice(3, 7), ['7', '10', '1', '']);
    for (const width of [320, 1360]) {
        await page.setViewportSize({width, height: 640});
        assert.ok(await fitsPage(), '个人课表超出页面');
        assert.ok(await cells.evaluateAll(items => [0, 1, 2, 7].every(index => {
            const cell = items[index];
            const rect = cell.getBoundingClientRect();
            return rect.width > 0 && rect.left >= 0 && rect.right <= innerWidth + 1
                && cell.scrollWidth <= cell.clientWidth + 1 && cell.scrollHeight <= cell.clientHeight + 1;
        })), width + 'px 下课程名、教师、周次与教室应完整可见');
    }
    await page.setViewportSize({width: 320, height: 480});
    await page.goto(latest);
    await show.click();
    await page.getByRole('heading', {name: /失效|过期/}).waitFor();
    assert.ok(await fitsPage(), '链接失效时不应横向溢出');
    assert.equal(await table.count(), 0);
    assert.match(await page.locator('main').innerText(), /重新生成/);
}

withSchedulePage({viewport: {width: 1360, height: 800}}, reply, check)
    .then(() => console.log('WakeUp 入口、窄屏与主题、复制与兜底、到期、CSV、换号、清理及导入页通过'))
    .catch(error => { console.error(error); process.exitCode = 1; });
