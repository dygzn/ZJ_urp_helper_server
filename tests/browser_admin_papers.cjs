// PLAYWRIGHT_MODULE=... node tests/browser_admin_papers.cjs。所有后端请求由本地虚拟数据应答。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium, webkit } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => '/static/' + file);
const injected = '<img src=x onerror="window.pwned=1">';
const created_at = '2026-11-12T15:17:22+08:00';
const paper = {
    id: 41, status: 'pending', title: '高等数学（上）期末试卷 A 卷', course: '高等数学', year: 2024, size: 1272452,
    version: 8, created_at, original_name: '高数A卷.pdf', download_name: '高数期末.pdf',
    username: '2410000012', report_count: 0, reports: [],
};
const long = { ...paper, id: 42, title: '大学英语'.repeat(16) + injected, original_name: 'x'.repeat(110) + injected, course: injected };
const reported = {
    ...paper, id: 54, status: 'published', report_count: 7,
    reports: Array.from({length: 5}, () => ({created_at, reason: '第 2 页有姓名。' + injected})),
};

async function run(browser, width, colorScheme) {
    const context = await browser.newContext({ viewport: {width, height: 830}, colorScheme });
    await context.addInitScript(() => sessionStorage.setItem('admin_key', 'dummy'));
    const writes = [], failures = [];
    let failed = true, conflict = false, delayList = false, delayWrite = false;
    let release, submitted, allowWrite;
    await context.route('**/*', async route => {
        const request = route.request(), url = new URL(request.url());
        if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: html});
        if (url.pathname.startsWith('/static/')) return route.fulfill({path: root + url.pathname});
        if (url.pathname === '/api/admin/auth') return route.fulfill({json: {success: true}});
        if (!url.pathname.startsWith('/api/admin/papers')) return route.fulfill({json: {success: false}});
        assert.equal(request.headers()['x-admin-key'], 'dummy');
        assert.ok(!request.url().includes('dummy'));
        if (url.pathname.endsWith('/download')) {
            if (failed) {
                failed = false;
                return route.fulfill({status: 503, json: {success: false, message: '文件暂时不可用'}});
            }
            return route.fulfill({contentType: 'application/pdf', body: '%PDF-1.7\n%%EOF'});
        }
        if (url.pathname.endsWith('/review')) {
            assert.equal(request.method(), 'POST');
            writes.push(request.postDataJSON());
            if (conflict) {
                conflict = false;
                return route.fulfill({status: 409, json: {success: false, message: '试卷已变化，请刷新。'}});
            }
            if (delayWrite) {
                submitted();
                await new Promise(resolve => { allowWrite = resolve; });
                delayWrite = false;
            }
            return route.fulfill({json: {success: true, data: paper}});
        }
        const { status, q, page } = Object.fromEntries(url.searchParams);
        if (delayList) {
            delayList = false;
            await new Promise(resolve => { release = resolve; });
        }
        if (q === '失败') return route.fulfill({status: 503, json: {success: false, message: '稍后再试'}});
        let items = {
            pending: [paper, long], published: [{...paper, status}], reported: [reported],
            rejected: [{...long, status, reason: injected}], withdrawn: [{...long, status}],
        }[status] || [];
        if (q === '空') items = [];
        if (page === '2') items = [{...paper, title: '第十三份'}];
        return route.fulfill({json: {success: true, data: {
            items, total: q === '分页' ? 13 : items.length, page: Number(page), page_size: 12,
            pending_count: 2, reported_count: 1,
            used_bytes: 7 * 1048576, limit_bytes: 5120 * 1048576,
        }}});
    });

    const page = await context.newPage();
    page.setDefaultTimeout(4500);
    page.on('pageerror', error => failures.push(error.message));
    const view = page.locator('#tab-papers'), modal = page.locator('#admin-paper-modal');
    const control = name => page.locator('#admin-paper-' + name);
    const filter = status => view.locator('[data-status="' + status + '"]').click();
    const rows = view.locator('tbody button');
    const shot = async name => {
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), true, name);
        assert.equal(await page.locator('#tab-papers img, #admin-paper-modal img').count(), 0);
        if (await modal.isVisible()) {
            assert.equal(await modal.locator('.paper-body').evaluate(el => el.scrollWidth <= el.clientWidth + 1), true, name);
        }
        if (process.env.PAPER_SCREENSHOTS) {
            await page.screenshot({ animations: 'disabled', path: path.join(process.env.PAPER_SCREENSHOTS, width + '-' + name + '.png') });
        }
    };
    const search = async text => {
        await control('query').fill(text);
        await control('query').press('Enter');
    };
    const confirm = async () => {
        await control('confirm').click();
        await modal.waitFor({state: 'hidden'});
    };
    await page.goto('http://urp.test/');
    await page.locator('#tab-content-button').click();
    await page.locator('#tab-papers-button').click();
    await rows.first().waitFor();
    assert.equal(await control('pending').textContent(), '2');
    assert.equal(await control('reported').textContent(), '1');
    assert.equal(await control('capacity').textContent(), '试卷已用 7.0 MB / 5.00 GB');
    await shot('list');
    await rows.nth(1).click();
    await shot('long');
    await page.keyboard.press('Escape');
    assert.ok(await rows.nth(1).evaluate(el => el === document.activeElement));
    await rows.first().click();
    await shot('review');
    await page.mouse.click(3, 3);
    await modal.waitFor({state: 'hidden'});
    await rows.first().click();
    await control('download').click();
    await modal.getByText('文件暂时不可用').waitFor();
    const download = page.waitForEvent('download');
    await control('download').click();
    assert.equal((await download).suggestedFilename(), paper.download_name);
    await control('year').fill('1899');
    await control('confirm').click();
    assert.equal(writes.length, 0);
    await control('year').fill('');
    await control('title').fill(' 新试卷.PDF ');
    await control('course').fill('数学（一）');
    delayWrite = true;
    const pending = new Promise(resolve => { submitted = resolve; });
    await control('confirm').click();
    await pending;
    await page.keyboard.press('Escape');
    assert.ok(await modal.isVisible() && await control('confirm').isDisabled());
    allowWrite();
    await modal.waitFor({state: 'hidden'});
    assert.deepEqual(writes, [{action: 'publish', version: 8, title: '新试卷', year: null, course: '数学（一）'}]);
    await rows.first().click();
    await control('negative').click();
    await shot('reject');
    await control('confirm').click();
    assert.equal(writes.length, 1);
    await control('cancel').click();
    assert.ok(await control('title').isVisible());
    await control('negative').click();
    await control('reason').fill('试卷缺页');
    await confirm();
    assert.deepEqual(writes.at(-1), {action: 'reject', reason: '试卷缺页', version: 8});
    await filter('published');
    await rows.first().click();
    conflict = true;
    await control('confirm').click();
    await modal.getByText('试卷已变化，请刷新。').waitFor();
    assert.ok(await control('confirm').isDisabled());
    await control('reload').click();
    await rows.first().click();
    await control('title').fill('更名');
    await confirm();
    assert.deepEqual(writes.at(-1), {action: 'edit', title: '更名', year: 2024, course: paper.course, version: 8});
    await filter('reported');
    await rows.first().click();
    await shot('reports');
    page.once('dialog', async dialog => {
        assert.match(dialog.message(), /5 条举报/);
        await dialog.accept();
    });
    await control('dismiss').click();
    await modal.waitFor({state: 'hidden'});
    assert.deepEqual(writes.at(-1), {action: 'dismiss_reports', version: 8});
    await rows.first().click();
    await control('negative').click();
    await control('reason').fill('含隐私');
    await confirm();
    assert.deepEqual(writes.at(-1), {action: 'remove', version: 8, reason: '含隐私'});
    await filter('rejected');
    await view.getByText('文件已清除').waitFor();
    assert.equal(await rows.count(), 0);
    await shot('closed');
    await filter('pending');
    await search('分页');
    await control('next').click();
    await view.getByText('第十三份').waitFor();
    await control('prev').click();
    await rows.first().waitFor();
    await search('空');
    await view.getByText(/没有匹配/).waitFor();
    await search('失败');
    await view.getByText('稍后再试').waitFor();
    delayList = true;
    const listStart = page.waitForRequest(req => req.url().includes('status=pending') && req.url().endsWith('q='));
    await search('');
    await listStart;
    await view.getByText('加载中…').waitFor();
    await filter('reported');
    await view.getByText('核查举报').waitFor();
    release();
    await page.locator('#tab-chat-button').click();
    assert.equal(await control('list').textContent(), '');
    assert.equal(await control('capacity').textContent(), '');
    assert.equal(await control('title').inputValue(), '');
    await page.locator('#tab-papers-button').click();
    await view.getByText('审核试卷').first().waitFor();
    assert.equal(await page.evaluate(() => Boolean(window.pwned)), false);
    assert.deepEqual(failures, []);
    await context.close();
    console.log(width, colorScheme, '通过');
}

(async () => {
    const browser = process.env.PAPERS_WEBKIT_EXECUTABLE
        ? await webkit.launch({headless: true, executablePath: process.env.PAPERS_WEBKIT_EXECUTABLE})
        : await chromium.launch({channel: 'chrome', headless: true});
    try {
        await run(browser, 1366, 'light');
        await run(browser, 320, 'dark');
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
