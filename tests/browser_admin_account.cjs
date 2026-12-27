const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => `/static/${file}`)
    .replace(/{%[\s\S]*?%}|{{[\s\S]*?}}/g, '');
const origin = 'https://urp-admin.test';
const device = 'offline-browser-device';
const key = 'offline-admin-key';

async function openTab(page, name) {
    const group = name === 'wechat' ? 'accounts' : 'content';
    const tab = page.locator(`#tab-${name}-button`);
    if (!await tab.isVisible()) {
        await page.locator(`#tab-${group}-button`).click();
        if (await tab.getAttribute('aria-pressed') === 'true') return;
    }
    await tab.click();
}

async function checkLogin(browser, width, colorScheme, keepDevice) {
    const context = await browser.newContext({ viewport: { width, height: 900 }, colorScheme });
    try {
        let authorized = true;
        let denied = false;
        const requests = [];
        const errors = [];
        await context.route('**/*', route => {
            const req = route.request();
            const url = new URL(req.url());
            if (url.origin !== origin) return route.abort();
            const pathname = url.pathname;
            if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: '<title>主页</title>' });
            if (pathname === '/admin') return route.fulfill({ contentType: 'text/html', body: html });
            if (pathname.startsWith('/static/')) return route.fulfill({ path: root + pathname });
            if (!pathname.startsWith('/api/admin/')) return route.fulfill({ status: 404 });

            const headers = req.headers();
            const id = headers['x-device-id'];
            const adminKey = headers['x-admin-key'];
            requests.push({ pathname, id, adminKey, method: req.method() });
            if (!(authorized && id === device) && adminKey !== key) {
                return route.fulfill({ status: 403, json: { success: false, message: '无管理权限' } });
            }
            if (pathname === '/api/admin/feedback') {
                return route.fulfill({
                    status: 403,
                    headers: denied ? { 'X-Admin-Auth': 'denied' } : {},
                    json: { success: false, message: '操作暂不可用' },
                });
            }
            const replies = {
                '/api/admin/auth': {},
                '/api/admin/users': { total: 0, daily: [] },
                '/api/admin/wechat/bindings': { page: 1, total: 0, data: [] },
                '/api/admin/advertisement': { data: { enabled: false } },
                '/api/admin/ad_stats': { data: {} },
                '/api/admin/chat/settings': { data: { sensitive_words: [], settings_version: 1 } },
            };
            const result = replies[pathname] || { data: { items: [], has_more: false } };
            return route.fulfill({ json: { success: true, ...result } });
        });

        const home = await context.newPage();
        await home.goto(origin);
        await home.evaluate(id => localStorage.setItem('device_id', id), device);
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        page.on('pageerror', error => errors.push(error.message));
        await page.goto(origin + '/admin');
        await page.locator('#all-user-count').filter({ hasText: '累计绑定 0' }).waitFor();
        assert.equal(await page.locator('#admin-key').isVisible(), false);
        assert.equal(await page.evaluate(() => sessionStorage.getItem('admin_key')), null);
        assert.equal(requests[0].pathname, '/api/admin/auth');
        assert.ok(requests.some(r => r.pathname === '/api/admin/users'));

        await openTab(page, 'wechat');
        await page.getByText('暂无微信绑定', { exact: true }).waitFor();
        await openTab(page, 'ad-stats');
        await page.locator('#ad-save').click();
        await page.getByText('已保存，刷新首页即可看到最新设置。', { exact: true }).waitFor();
        assert.ok(requests.some(r => r.method === 'PUT' && r.pathname === '/api/admin/advertisement'));
        await openTab(page, 'chat');
        await page.locator('#admin-chat-settings fieldset:enabled').waitFor();
        assert.ok(requests.some(r => r.pathname === '/api/admin/chat/settings'));
        for (const req of requests) {
            assert.equal(req.id, device, req.pathname);
            assert.equal(req.adminKey, undefined, req.pathname);
        }

        // 真实的跨标签页 storage 事件，同一设备更换主账号。
        authorized = false;
        await home.evaluate(() => localStorage.setItem('urp_chat_session_change', 'changed'));
        await page.getByText('首页登录状态已变化，请刷新后重新验证。').waitFor();
        assert.equal(await page.locator('#admin-panel').isVisible(), false);
        assert.equal(await page.locator('#admin-key').evaluate(el => el === document.activeElement), true);
        if (!keepDevice) await home.evaluate(() => localStorage.removeItem('device_id'));
        requests.length = 0;
        await page.goto(origin + '/admin');
        await page.locator('#admin-key').fill(key);
        assert.equal(await page.locator('#admin-panel').isVisible(), false);
        if (keepDevice) assert.ok(requests.some(r => r.pathname === '/api/admin/auth' && r.id === device));
        assert.ok(requests.every(r => r.pathname === '/api/admin/auth'));
        requests.length = 0;
        await page.locator('#admin-login-form button[type="submit"]').click();
        await page.locator('#all-user-count').filter({ hasText: '累计绑定 0' }).waitFor();
        assert.equal(requests[0].pathname, '/api/admin/auth');
        assert.ok(requests.some(r => r.pathname === '/api/admin/users'));
        for (const req of requests) {
            assert.equal(req.adminKey, key, req.pathname);
            assert.equal(req.id, undefined, req.pathname);
        }
        // 普通业务拒绝不能使管理员掉线。鉴权被撤销后必须丢弃原工作区及缓存的密钥。
        await openTab(page, 'feedback');
        await page.locator('#feedback-list').getByText('加载失败').waitFor();
        assert.equal(await page.locator('#admin-panel').isVisible(), true);
        denied = true;
        await openTab(page, 'feedback');
        await page.getByText('管理权限已失效，请重新登录。').waitFor();
        assert.equal(await page.evaluate(() => sessionStorage.getItem('admin_key')), null);
        assert.equal(await page.locator('#admin-panel').isVisible(), false);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
        assert.deepEqual(errors, []);
    } finally {
        await context.close();
    }
}

async function checkAdminEntry(browser) {
    const homeHtml = require('node:child_process').execFileSync(
        process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('templates'), autoescape=True)
env.globals['static_versioned'] = lambda file: '/static/' + file
print(env.get_template('index.html').render(ad={'enabled': False}, member_page_enabled=False))
`], { cwd: root, encoding: 'utf8' });
    const context = await browser.newContext({ reducedMotion: 'reduce' });
    try {
        let owner = false;
        let adminRequests = 0;
        const errors = [];
        await context.route('**/*', route => {
            const url = new URL(route.request().url());
            if (url.origin !== origin) return route.abort();
            if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: homeHtml });
            if (url.pathname === '/admin') return route.fulfill({ contentType: 'text/html', body: html });
            if (url.pathname.startsWith('/static/')) return route.fulfill({ path: root + url.pathname });
            if (url.pathname.startsWith('/api/admin/')) adminRequests++;
            if (url.pathname === '/api/check_bind') {
                return route.fulfill({ json: { success: true, bound: true,
                    username: owner ? 'test-owner' : 'student', ...(owner ? { show_admin_entry: true } : {}) } });
            }
            return route.fulfill({ json: { success: true, data: {}, announcements: [], event: null } });
        });
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        page.on('pageerror', error => errors.push(error.message));
        for (const [width, trigger, container] of [
            [1440, '#desktop-nav-more summary', '#desktop-nav-more'],
            [900, '#menu-trigger', '#sidebar'],
            [390, '#mobile-nav-more', '#page-more'],
        ]) {
            await page.setViewportSize({ width, height: 844 });
            for (owner of [false, true]) {
                const before = adminRequests;
                await page.goto(origin);
                await page.locator('#page-home.active').waitFor();
                await page.locator(trigger).click();
                const entry = page.locator(container + ' [data-admin-entry]');
                assert.equal(await entry.isVisible(), owner);
                assert.equal(adminRequests, before);
                if (!owner) continue;
                assert.equal(await entry.getAttribute('href'), '/admin');
                await entry.focus();
                await page.keyboard.press('Enter');
                await page.waitForURL(origin + '/admin');
                await page.locator('#admin-panel').waitFor();
            }
        }
        assert.deepEqual(errors, []);
    } finally {
        await context.close();
    }
}

(async () => {
    const browser = await chromium.launch({ channel: 'chrome', headless: true });
    try {
        await checkAdminEntry(browser);
        await checkLogin(browser, 1440, 'light', false);
        await checkLogin(browser, 390, 'dark', true);
        console.log('后台账号免密与密钥登录检查通过');
    } finally {
        await browser.close();
    }
})().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
