const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/index.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => `/static/${file}`)
    .replace(/{%[\s\S]*?%}/g, '')
    .replace(/{{[\s\S]*?}}/g, '');
const output = path.join(root, 'artifacts/grade-eval-preview');

const evalRequired = {
    success: false,
    code: 'EVALUATION_REQUIRED',
    message: '教学评估尚未完成，暂时无法查看成绩。请先在本站“教学评估”或学校教务系统完成评估，再重新查询。',
};
const term = '2026-2027学年第一学期';
const unlockedFixtures = {
    '/api/grades/latest_summary': {
        success: true,
        semester: term,
        passed: [{ course: '数据结构与算法', credit: '4', score: '93' }],
        failed: { current: [], past: [] },
    },
    '/api/grades/gpa': {
        success: true,
        gpa: {
            '学分绩点': '3.82',
            '学位绩点': '3.90',
            '加权学分学位绩点': '3.86',
            '学期绩点明细': [{ '学年学期': term, '学分绩点': '3.82', '总学分': '4' }],
        },
    },
    '/api/grades/latest_makeup': {
        success: true,
        latest_session: null,
        latest_published: null,
    },
};

(async () => {
    fs.mkdirSync(output, { recursive: true });
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        const matrix = [
            [1440, 900, 'workspace', false],
            [390, 844, 'workspace', false],
            [320, 568, 'workspace', true],
            [390, 844, 'glass', false],
            [390, 844, 'paper', false],
            [390, 844, 'garden', true],
            [390, 844, 'clay', false],
        ];
        for (const [width, height, theme, dark] of matrix) {
            const context = await browser.newContext({
                viewport: { width, height },
                colorScheme: dark ? 'dark' : 'light',
                reducedMotion: 'reduce',
            });
            await context.addInitScript(({ theme, scheme }) => {
                localStorage.setItem('urp_ui_template', theme);
                localStorage.setItem('urp_ui_color_mode', scheme);
                localStorage.setItem('device_id', 'offline-eval-grade-device');
            }, { theme, scheme: dark ? 'dark' : 'light' });

            let evaluationCompleted = false;
            await context.route('**/*', async route => {
                const pathname = new URL(route.request().url()).pathname;
                if (pathname === '/') return route.fulfill({ contentType: 'text/html; charset=utf-8', body: html });
                if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
                if (pathname === '/api/check_bind') {
                    return route.fulfill({ json: { success: true, bound: true, username: '2415108118' } });
                }
                if (pathname === '/api/check_login_status') {
                    return route.fulfill({ json: { success: true, logged_in: true } });
                }
                if (pathname === '/api/member/status') {
                    return route.fulfill({ json: { success: true, data: { is_member: true, member_type: 'basic' } } });
                }
                if (pathname.startsWith('/api/grades/')) {
                    if (!evaluationCompleted) return route.fulfill({ json: evalRequired });
                    return route.fulfill({ json: unlockedFixtures[pathname] || { success: true, grades: [], semesters: [term] } });
                }
                return route.fulfill({ json: { success: true, announcements: [], unread_count: 0, event: null, data: {} } });
            });

            const page = await context.newPage();
            const errors = [];
            page.on('pageerror', error => errors.push(error.message));

            await page.goto('http://urp.test/');
            await page.waitForFunction(() => window.URP?.store.getState().currentUsername === '2415108118');
            await page.evaluate(() => switchPage('grades'));

            const notice = page.locator('#grades-content .grade-eval-notice');
            await notice.waitFor({ state: 'visible' });

            const text = await page.locator('#grades-content').innerText();
            assert.match(text, /教学评估尚未完成/);
            assert.doesNotMatch(text, /正在查询补考|暂未发现补考|\u00b7|—/);

            const metrics = await notice.evaluate(el => {
                const buttons = Array.from(el.querySelectorAll('button')).map(btn => {
                    const rect = btn.getBoundingClientRect();
                    return { text: btn.textContent.trim(), height: rect.height, right: rect.right };
                });
                return {
                    overflow: document.documentElement.scrollWidth > innerWidth + 1,
                    buttons,
                };
            });
            assert.equal(metrics.overflow, false, `no horizontal overflow for ${theme} ${width}px`);
            for (const btn of metrics.buttons) {
                assert.ok(btn.height >= 44, `${btn.text} touch target >= 44px (${btn.height})`);
                assert.ok(btn.right <= width + 1, `${btn.text} fits viewport (${btn.right} <= ${width})`);
            }

            await page.screenshot({
                path: path.join(output, `${theme}-${dark ? 'dark' : 'light'}-${width}-grades-eval.png`),
                fullPage: true,
                animations: 'disabled',
            });

            // Open semester picker modal while blocked, verify notice & jump to evaluation
            await page.locator('#grades-query-summary').click();
            await page.locator('#grades-query-menu [data-grade-query="semester"]').click();
            const pickerNotice = page.locator('#semester-picker-list .grade-eval-notice');
            await pickerNotice.waitFor({ state: 'visible' });

            if (theme === 'workspace' && width === 390) {
                await page.screenshot({
                    path: path.join(output, `workspace-light-390-picker-eval.png`),
                    animations: 'disabled',
                });
            }

            await pickerNotice.getByRole('button', { name: '前往教学评估', exact: true }).click();
            await page.waitForFunction(() => document.getElementById('page-evaluation')?.classList.contains('active'));
            assert.equal(await page.locator('#semester-picker-modal').isVisible(), false);

            // Switch back to grades, simulate completing evaluation, and test in-place retry
            await page.evaluate(() => switchPage('grades'));
            await notice.waitFor({ state: 'visible' });
            evaluationCompleted = true;
            await notice.getByRole('button', { name: '重新查询', exact: true }).click();
            await page.locator('#grades-content').getByText('数据结构与算法').waitFor();
            assert.equal(await page.locator('#grades-kpi-gpa').innerText(), '3.82');

            assert.deepEqual(errors, []);
            console.log(`PASS ${theme} (${dark ? 'dark' : 'light'}) ${width}px: notice layout, 44px targets, picker modal jump, in-place retry`);
            await context.close();
        }
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
