// Real page and module graph, intercepted APIs only; no school or payment traffic.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { renderedIndex: html } = require('./browser_schedule_actions.cjs');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');
const root = process.env.URP_TEST_ROOT || path.resolve(__dirname, '..');
const output = process.env.EVALUATION_OUTPUT || path.join(root, 'artifacts/evaluation-text-preview');
const markup = '<img src=x onerror="window.evaluationInjected=true">';
const message = `评估完成，保留 <课程> & "说明" ${markup}`;
const courses = [{ '未评课程': `面向复杂工程问题的跨学科课程设计与综合实践 ${markup} & "项目"`,
    '教师': `联合授课教师与校外实践指导教师 ${markup}`, wjbm: 'offline-form', bpr: 'offline-teacher', pgnr: 'offline-course', oper: 'wjShow' }];

(async () => {
    fs.mkdirSync(output, { recursive: true });
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        for (const theme of ['workspace', 'classic', 'glass', 'paper', 'garden', 'clay']) {
            for (const scheme of ['light', 'dark']) {
                const width = scheme === 'light' ? 1440 : theme === 'workspace' ? 320 : 390;
                const context = await browser.newContext({ colorScheme: scheme,
                    reducedMotion: 'reduce', viewport: { width, height: 900 } });
                await context.addInitScript(theme => {
                    localStorage.setItem('urp_ui_template', theme);
                    localStorage.setItem('device_id', 'offline-evaluation-device');
                }, theme);
                const posts = [], errors = [], evaluationVersions = [], reads = [];
                let result = { success: true, has_courses: true, courses };
                let holdQuery, holdSubmit, releaseQuery, releaseSubmit;
                await context.route('**/*', async route => {
                    const request = route.request();
                    const url = new URL(request.url());
                    const pathname = url.pathname;
                    if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
                    if (pathname.startsWith('/static/')) {
                        if (pathname === '/static/js/modules/evaluation.js') evaluationVersions.push(url.searchParams.get('v'));
                        return route.fulfill({ path: root + pathname });
                    }
                    if (pathname === '/api/check_login_status' || pathname === '/api/unevaluated_courses') reads.push(pathname);
                    if (pathname === '/api/unevaluated_courses') {
                        if (holdQuery) await new Promise(resolve => { releaseQuery = resolve; });
                        return route.fulfill({ json: result });
                    }
                    if (pathname === '/api/evaluation') {
                        posts.push(request.postDataJSON());
                        if (holdSubmit) await new Promise(resolve => { releaseSubmit = resolve; });
                        return route.fulfill({ json: { success: true, message } });
                    }
                    const fixtures = {
                        '/api/check_bind': { success: true, bound: true, username: 'offline-preview' },
                        '/api/check_login_status': { success: true, logged_in: true },
                        '/api/member/status': { success: true, data: { is_member: true, member_type: 'basic' } },
                    };
                    return route.fulfill({ json: fixtures[pathname] || {
                        success: true, announcements: [], unread_count: 0, event: { current: null, upcoming: [] }, data: {},
                    } });
                });
                const page = await context.newPage();
                page.on('pageerror', error => errors.push(error.message));
                await page.goto('http://urp.test/');
                await page.waitForFunction(() => window.URP?.store.getState().currentUsername === 'offline-preview');
                await page.evaluate(() => switchPage('evaluation'));
                const evaluation = page.locator('#page-evaluation');
                const intro = evaluation.locator('.evaluation-intro');
                const resultNode = page.locator('#evaluation-result');
                const query = page.getByRole('button', { name: '查询待评课程', exact: true });
                const oneClick = page.getByRole('button', { name: '一键评教', exact: true });
                const modal = page.locator('#ui-confirm-modal');
                const confirm = page.locator('#ui-confirm-confirm');
                const shot = name => page.screenshot({ path: path.join(output, `${theme}-${scheme}-${width}-${name}.png`), fullPage: true, animations: 'disabled' });
                const assertSafe = async () => {
                    // The status icon is an SVG. Only text is allowed inside the fields returned by the API.
                    assert.equal(await resultNode.locator('img, iframe, script, [onerror], [onload]').count(), 0);
                    assert.equal(await resultNode.locator(':is(.evaluation-course-name, .evaluation-course-teacher, .evaluation-success-message) > *').count(), 0);
                    assert.equal(await page.evaluate(() => Boolean(window.evaluationInjected)), false);
                    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false);
                };
                const assertMessage = async state => {
                    const field = evaluation.locator(`.result-${state} .evaluation-success-message`);
                    await field.waitFor();
                    assert.equal(await field.textContent(), message);
                    assert.ok(await intro.isHidden());
                    await assertSafe();
                };
                await intro.waitFor();
                const icon = intro.locator('svg.evaluation-list-icon');
                const original = intro.locator('.classic-evaluation');
                if (theme === 'classic') {
                    await original.waitFor();
                    await page.waitForFunction(() => document.querySelector('.classic-evaluation').naturalWidth > 0);
                    assert.ok(await icon.isHidden());
                } else {
                    await icon.waitFor();
                    assert.equal(await icon.getAttribute('aria-hidden'), 'true');
                    await page.waitForFunction(() => document.querySelector('.evaluation-list-icon use')?.getBBox().width > 0);
                    assert.ok(await original.isHidden());
                }
                assert.ok(await query.isVisible());
                assert.ok(await oneClick.isVisible());
                assert.match(await evaluation.innerText(), /默认好评[\s\S]*不可撤销/);
                assert.equal(await resultNode.textContent(), '');
                await assertSafe();
                await shot('initial');
                await oneClick.click();
                await modal.waitFor({ state: 'visible' });
                assert.match(await modal.innerText(), /默认好评.*不可撤销/);
                await page.keyboard.press('Escape');
                await modal.waitFor({ state: 'hidden' });
                assert.ok(await oneClick.evaluate(el => el === document.activeElement));
                assert.ok(await intro.isVisible());
                assert.deepEqual(reads, []);
                assert.deepEqual(posts, []);
                holdQuery = true;
                await query.click();
                await resultNode.getByText('正在查询未评估课程...', { exact: true }).waitFor();
                assert.ok(await intro.isHidden());
                await shot('loading');
                assert.ok(releaseQuery);
                holdQuery = false; releaseQuery();
                await resultNode.locator('.evaluation-course').waitFor();
                assert.ok(await intro.isHidden());
                assert.deepEqual(reads, ['/api/check_login_status', '/api/unevaluated_courses']);
                assert.deepEqual(posts, []);
                const summary = await resultNode.locator('.evaluation-courses-title').innerText();
                assert.match(summary, new RegExp(`共\\s*${courses.length}\\s*项`));
                assert.match(summary, /默认好评.*不可撤销/);
                assert.equal(await resultNode.locator('.evaluation-course-name').textContent(), courses[0]['未评课程']);
                assert.equal(await resultNode.locator('.evaluation-course-teacher').textContent(), `教师: ${courses[0]['教师']}`);
                await assertSafe();
                await shot('courses');
                const complete = page.getByRole('button', { name: '完成评估', exact: true });
                for (const dismiss of ['cancel', 'escape', 'backdrop']) {
                    await complete.click();
                    await modal.waitFor({ state: 'visible' });
                    assert.equal(posts.length, 0);
                    assert.equal(await page.locator('#ui-confirm-cancel').evaluate(el => el === document.activeElement), true);
                    if (dismiss === 'cancel') await page.locator('#ui-confirm-cancel').click();
                    if (dismiss === 'escape') await page.keyboard.press('Escape');
                    if (dismiss === 'backdrop') await modal.click({ position: { x: 4, y: 4 } });
                    await modal.waitFor({ state: 'hidden' });
                    assert.equal(await complete.evaluate(el => el === document.activeElement), true);
                    assert.equal(posts.length, 0);
                }
                await complete.focus();
                await page.keyboard.press('Enter');
                await modal.waitFor({ state: 'visible' });
                await page.keyboard.press('Shift+Tab');
                assert.equal(await confirm.evaluate(el => el === document.activeElement), true);
                await shot('confirmation');
                holdSubmit = true;
                await confirm.click();
                await resultNode.getByText('正在提交评教...', { exact: true }).waitFor();
                assert.ok(await query.isDisabled());
                assert.ok(await oneClick.isDisabled());
                await page.evaluate(() => {
                    document.getElementById('one-click-eval-btn').click();
                    document.getElementById('do-eval-btn').click();
                });
                assert.ok(await modal.isHidden());
                await shot('submitting');
                assert.ok(releaseSubmit);
                holdSubmit = false; releaseSubmit();
                await assertMessage('success');
                assert.deepEqual(posts, [{ courses }]);
                assert.ok(await query.isEnabled());
                assert.ok(await oneClick.isEnabled());
                await shot('success');
                result = { success: false, message };
                await query.click();
                await evaluation.locator('.result-error').waitFor();
                assert.equal(await resultNode.textContent(), message);
                assert.equal(await resultNode.locator(':scope > *').count(), 0);
                await assertSafe();
                await shot('error');
                result = { success: true, has_courses: false, message };
                await query.click();
                await assertMessage('empty');
                await shot('empty');
                result = { success: true, has_courses: true, courses };
                await oneClick.click();
                await modal.waitFor({ state: 'visible' });
                await confirm.click();
                await assertMessage('success');
                // Compatibility entry still previews and submits unchanged raw values.
                holdSubmit = true; releaseSubmit = null;
                await page.evaluate(() => { window.evaluationWork = doFullEvaluation(); });
                await resultNode.locator('.evaluation-course-preview').waitFor();
                assert.equal(await resultNode.locator('.evaluation-course-name').textContent(), courses[0]['未评课程']);
                await assertSafe();
                await shot('preview');
                assert.ok(releaseSubmit);
                holdSubmit = false; releaseSubmit();
                await page.evaluate(() => window.evaluationWork);
                await assertSafe();
                assert.ok(await oneClick.isEnabled());
                assert.ok(await query.isEnabled());
                const readCount = reads.length;
                await page.evaluate(() => { switchPage('home'); switchPage('evaluation'); });
                await intro.waitFor();
                assert.equal(await resultNode.textContent(), '');
                assert.equal(reads.length, readCount);
                assert.deepEqual(posts, [{ courses }, { courses }, { courses }]);
                if (width === 320) {
                    await page.setViewportSize({ width, height: 568 });
                    for (const question of await evaluation.locator('summary').all()) {
                        await question.focus();
                        await page.keyboard.press('Enter');
                        assert.ok(await question.evaluate(el => el.parentElement.open));
                    }
                    const longList = Array.from({ length: 24 }, (_, index) => ({
                        未评课程: '软件工程课程设计', 教师: `任课教师 ${index + 1}`
                    }));
                    result = { success: true, has_courses: true, courses: longList };
                    for (const submit of [complete, oneClick]) {
                        await query.click();
                        await complete.waitFor();
                        assert.equal(await resultNode.locator('.evaluation-course').count(), longList.length);
                        await submit.click();
                        await confirm.click();
                        await assertMessage('success');
                        assert.ok(await resultNode.evaluate(el => el === document.activeElement));
                        const box = await resultNode.boundingBox();
                        assert.ok(box.y >= 0 && box.y + box.height <= 568 - 64, '收起长列表后，评教结果应在底栏上方可见');
                        assert.deepEqual(posts.at(-1), { courses: longList });
                    }
                    assert.equal(posts.length, 5);
                }
                assert.equal(evaluationVersions.length, 1);
                assert.ok(evaluationVersions[0], '教评脚本应携带独立版本号');
                assert.deepEqual(errors, []);
                console.log(`PASS ${theme}/${scheme}/${width}: initial state, literal text, loading/empty/error, confirmation, three submission paths, raw payload, focus, re-entry, no script errors`);
                await context.close();
            }
        }
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
