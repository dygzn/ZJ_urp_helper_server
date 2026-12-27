const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => '/static/' + file);
const snapshot = {
    as_of: '2026-12-21T16:14:00+08:00', end_date: '2027-02-01', status: 'active',
    growth_plan: 650, growth_added: 0, growth_start: '2026-12-21 16:14', price_orders: 262, price_days: 7,
    vacation: '2027-01-16', before_break: 350, during_break: 300,
    remaining: 2063.43, price: 3.03, people: 681, assumption: '假设 1 月中旬起查成绩需要会员。',
    groups: {
        renewal: { base: 952, paid: 147, rate: 55, eligible: 797, remaining: 377 },
        old_free: { base: 1812, paid: 83, rate: 9, eligible: 1707, remaining: 80 },
        new: { base: 611, paid: 129, rate: 28, eligible: 474, remaining: 42 },
        future: { base: 650, paid: 0, rate: 28, eligible: 650, remaining: 182 },
    },
};

async function check(browser, width, colorScheme) {
    const page = await browser.newPage({ viewport: { width, height: 940 }, colorScheme });
    page.setDefaultTimeout(3500);
    await page.clock.install();
    let calls = 0, users = 0;
    const errors = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.route('**/*', route => {
        const url = new URL(route.request().url());
        if (url.origin !== 'https://urp.test') return route.abort();
        if (url.pathname === '/admin') return route.fulfill({ contentType: 'text/html', body: html });
        if (url.pathname.startsWith('/static/')) return route.fulfill({ path: root + url.pathname });
        if (url.pathname === '/api/admin/revenue_forecast') {
            assert.equal(route.request().headers()['x-admin-key'], 'offline');
            calls++;
            if (calls === 3) return route.fulfill({ status: 503 });
            const status = calls === 4 ? 'empty' : calls === 5 ? 'ended' : 'active';
            const data = { ...snapshot, status };
            if (calls === 2) Object.assign(data, { price: 3, remaining: 2043 });
            return route.fulfill({ json: { success: true, data } });
        }
        if (url.pathname === '/api/admin/users') users++;
        return route.fulfill({ json: { success: true, total: 3252, daily: [] } });
    });
    await page.addInitScript(() => sessionStorage.setItem('admin_key', 'offline'));
    await page.goto('https://urp.test/admin');
    await page.locator('#tab-finance-button').click();
    assert.equal(calls, 0);
    await page.locator('#tab-forecast-button').click();
    const panel = page.locator('.revenue-forecast');
    await panel.getByText(/2,063/).waitFor();
    await panel.locator('summary').press('Enter');
    await panel.getByText(/952 人 × 55%.*377 人/).waitFor();
    await panel.getByText(/近 7 天.*262 笔.*3\.03 元/).waitFor();
    await panel.getByText(/放假前预计新增 350 人.*假期预计新增 300 人/).waitFor();
    assert.ok(await panel.evaluate(el => el.scrollWidth <= el.clientWidth));
    if (process.env.FORECAST_SCREENSHOTS) {
        await panel.screenshot({ path: path.join(process.env.FORECAST_SCREENSHOTS, width + '.png') });
    }
    await page.clock.fastForward(61000);
    await panel.getByText(/2,043/).waitFor();
    assert.equal(users, 1);
    assert.ok(await panel.locator('details').evaluate(el => el.open));
    await page.locator('#tab-payments-button').click();
    await page.clock.fastForward(90000);
    assert.equal(calls, 2);
    await page.locator('#tab-forecast-button').click();
    await panel.getByText(/预测暂不可用/).waitFor();
    assert.equal(await panel.locator('strong').isVisible(), false);
    await page.locator('#tab-finance [data-refresh-view]').click();
    await panel.getByText(/暂无符合条件的用户/).waitFor();
    await page.clock.fastForward(61000);
    await panel.getByText(/预测期已结束/).waitFor();
    await page.clock.fastForward(90000);
    assert.equal(calls, 5);
    assert.deepEqual(errors, []);
    await page.close();
}

(async () => {
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        await check(browser, 1440, 'light');
        await check(browser, 360, 'dark');
        console.log('收入预测桌面和手机检查通过');
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
