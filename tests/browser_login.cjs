// Exercise the real template and JS without school credentials or network access.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
const render = requireMember => execFileSync(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('templates'), autoescape=True)
env.globals['static_versioned'] = lambda file: '/static/' + file
print(env.get_template('index.html').render(ad={'enabled': False}, grades_require_member=${requireMember ? 'True' : 'False'}))
`], { cwd: root, encoding: 'utf8' });

(async () => {
    const browser = await chromium.launch({ headless: true });
    try {
        const context = await browser.newContext({ viewport: { width: 390, height: 844 }, reducedMotion: 'reduce' });
        const page = await context.newPage();
        page.setDefaultTimeout(5000);
        const errors = [], logins = [];
        page.on('pageerror', error => errors.push(error.message));
        let html = render(false);
        let bound = false;
        let boundUser = null;
        let holdLogin = false;
        let releaseLogin;
        let holdUnbind = false;
        let releaseUnbind;
        let offlineMode = false;
        let release;
        const checking = new Promise(resolve => { release = resolve; });
        let checks = 0;
        await context.route('**/*', async route => {
            const req = route.request();
            const url = new URL(req.url());
            const send = fields => route.fulfill({ json: { success: true, ...fields } });
            if (url.pathname === '/') return route.fulfill({ contentType: 'text/html', body: html });
            if (url.pathname.startsWith('/static/')) return route.fulfill({ path: path.join(root, url.pathname) });
            if (url.pathname === '/api/site-stats') {
                return send({data: {total_users: 12345, active_users: 1200, active_days: 7, running_days: 300}});
            }
            if (url.pathname === '/api/check_bind') {
                checks++;
                await checking;
                return send({
                    bound: Boolean(boundUser), username: boundUser,
                    temporary: Boolean(boundUser && !bound), expires_at: Date.now() / 1000 + 600,
                });
            }
            if (url.pathname === '/api/invitation/link') {
                return send({ data: { has_link: true, invite_url: `http://urp.test/?invite=own-${boundUser || 'student'}` } });
            }
            if (url.pathname === '/api/login') {
                assert.ok(req.headers()['x-device-id']);
                const payload = req.postDataJSON();
                logins.push(payload);
                if (holdLogin) await new Promise(resolve => { releaseLogin = resolve; });
                if (payload.password === 'wrong') return send({ success: false, message: '密码错误，请重试' });
                bound = payload.bind_account;
                boundUser = payload.username;
                return send({
                    bound,
                    temporary: !bound,
                    username: payload.username,
                    expires_at: Date.now() / 1000 + 600,
                    ...(offlineMode ? { offline: true, message: '已登录教务助手。教务系统暂不可用，实时查询和更新请稍后重试。' } : {}),
                });
            }
            if (url.pathname === '/api/request_rebind') {
                if (holdUnbind) await new Promise(resolve => { releaseUnbind = resolve; });
                bound = false;
                boundUser = null;
            }
            return send({ data: {}, announcements: [], event: null });
        });
        const login = page.locator('#login-modal');
        const submit = page.locator('#login-form [type=submit]');
        const nav = page.locator('#mobile-bottom-nav');
        await page.goto('http://urp.test/?invite=test-token');
        assert.equal(await nav.isVisible(), false);
        assert.equal(await login.isVisible(), false);
        release();
        await login.waitFor();
        await login.locator('.login-stats').waitFor();
        assert.deepEqual(await login.locator('.login-stats dd').allTextContents(), ['12,345', '1,200', '300']);
        assert.match(await login.innerText(), /限时免费/);
        assert.equal(await page.locator('#main-content').isVisible(), false);
        assert.equal(await nav.isVisible(), false);
        assert.equal(await page.locator('#bind-account').isChecked(), false);
        assert.equal(await page.locator('#bind-account').getAttribute('autocomplete'), 'off');
        assert.equal(await page.evaluate(() => document.activeElement?.id), 'login-modal-title');
        assert.equal(await page.locator('#login-modal-title').evaluate(el => getComputedStyle(el).outlineStyle), 'none');
        for (const [width, height] of [[320,568], [390,844], [1360,840]]) {
            await page.setViewportSize({ width, height });
            for (const theme of ['workspace','glass','paper','garden','clay']) {
                for (const scheme of ['light','dark']) {
                    const metrics = await page.evaluate(({theme, scheme}) => {
                        document.documentElement.dataset.uiTemplate = theme;
                        document.documentElement.dataset.colorScheme = scheme;
                        const parse = str => {
                            const m = str.match(/[\d.]+/g).map(Number);
                            return { r: m[0], g: m[1], b: m[2], a: m[3] ?? 1 };
                        };
                        const blend = (fg, bg) => ({
                            r: fg.r * fg.a + bg.r * (1 - fg.a),
                            g: fg.g * fg.a + bg.g * (1 - fg.a),
                            b: fg.b * fg.a + bg.b * (1 - fg.a),
                            a: 1,
                        });
                        const lum = c => {
                            const lin = v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
                            return 0.2126 * lin(c.r) + 0.7152 * lin(c.g) + 0.0722 * lin(c.b);
                        };
                        const rootBg = parse(getComputedStyle(document.documentElement).backgroundColor);
                        const pageBg = blend(parse(getComputedStyle(document.querySelector('.login-page')).backgroundColor), rootBg);
                        const cardBg = blend(parse(getComputedStyle(document.querySelector('.login-card')).backgroundColor), pageBg);
                        const descFg = parse(getComputedStyle(document.querySelector('.login-features li span')).color);
                        const l1 = lum(descFg), l2 = lum(cardBg);
                        const el = document.getElementById('login-modal');
                        return {
                            fits: el.scrollWidth <= el.clientWidth,
                            contrast: (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05),
                        };
                    }, {theme, scheme});
                    assert.ok(metrics.fits, `overflow on ${width}/${theme}/${scheme}`);
                    assert.ok(metrics.contrast >= 4.5, `low contrast ${metrics.contrast} on ${width}/${theme}/${scheme}`);
                    if (process.env.LOGIN_OUTPUT && (theme === 'workspace' || (width === 390 && theme === 'glass'))) {
                        await page.screenshot({ path: path.join(process.env.LOGIN_OUTPUT, `${width}-${theme}-${scheme}.png`) });
                    }
                }
            }
        }
        await page.setViewportSize({ width: 390, height: 844 });
        await page.evaluate(() => {
            document.documentElement.dataset.uiTemplate = 'workspace';
            document.documentElement.dataset.colorScheme = 'light';
            document.getElementById('login-modal-title').focus();
        });
        await page.keyboard.press('Shift+Tab');
        assert.equal(await page.locator('.login-about').evaluate(el => document.activeElement === el && getComputedStyle(el).outlineStyle === 'solid'), true);
        await page.evaluate(() => {
            const bind = document.getElementById('bind-account');
            bind.checked = true;
            window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
        });
        assert.match(await page.locator('#login-session-note').innerText(), /加密保存密码/);
        await page.uncheck('#bind-account');
        assert.match(await page.locator('#login-session-note').innerText(), /默认临时登录/);
        await page.fill('#username', 'student');
        await page.fill('#password', 'wrong');
        await page.click('#login-reveal');
        assert.equal(await page.getAttribute('#password', 'type'), 'text');
        for (const trigger of await login.locator('[data-login-info]').all()) {
            await trigger.click();
            await page.locator('.login-info.active').waitFor();
            await page.keyboard.press('Escape');
            assert.equal(await trigger.evaluate(el => document.activeElement === el), true);
            assert.equal(await page.inputValue('#password'), 'wrong');
        }
        await page.keyboard.press('Escape');
        assert.equal(await login.isVisible(), true);
        await submit.click();
        await page.getByText('密码错误，请重试').waitFor();
        assert.equal(await page.locator('#login-form [aria-invalid="true"]').count(), 2);
        for (const failure of ['network', 'service']) {
            await page.route('**/api/login', route => failure === 'network'
                ? route.abort('failed')
                : route.fulfill({ status: 503, json: { success: false, message: '教务服务暂不可用' } }), { times: 1 });
            await submit.click();
            await page.locator('#login-error', { hasText: failure === 'network' ? '网络连接失败' : '教务服务暂不可用' }).waitFor();
            assert.equal(await page.locator('#login-form [aria-invalid="true"]').count(), 0);
            assert.equal(await page.inputValue('#password'), 'wrong');
        }
        const other = await context.newPage();
        other.setDefaultTimeout(5000);
        other.on('pageerror', error => errors.push(error.message));
        await other.goto('http://urp.test/?invite=external');
        await other.locator('#login-modal.active').waitFor();
        await page.fill('#password', 'test');
        holdLogin = true;
        const pendingSubmit = submit.click();
        await page.waitForFunction(() => document.getElementById('bind-account').disabled && document.querySelector('#login-form [type=submit]').disabled);
        holdLogin = false;
        releaseLogin();
        await pendingSubmit;
        await nav.waitFor();
        assert.equal(await login.isVisible(), false);
        assert.equal(await page.locator('#bind-account').isDisabled(), false);
        assert.equal(await page.inputValue('#password'), '');
        assert.equal(await page.getAttribute('#password', 'type'), 'password');
        assert.equal(logins[1].bind_account, false);
        assert.equal(logins[1].invitation_token, null);
        await other.locator('#mobile-bottom-nav').waitFor();
        assert.equal(await other.locator('#sidebar-username').textContent(), 'student · 临时');
        assert.equal(await other.evaluate(() => localStorage.getItem('urp_bound_username')), null);
        await page.click('#mobile-nav-more');
        await page.click('#more-account-rebind');
        await page.click('#ui-confirm-confirm');
        await login.waitFor();
        await other.locator('#login-modal.active').waitFor();
        await page.fill('#username', 'student');
        await page.fill('#password', 'test');
        await page.check('#bind-account');
        offlineMode = true;
        await submit.click();
        await nav.waitFor();
        await page.locator('.ui-toast').getByText(/教务系统暂不可用/).waitFor();
        offlineMode = false;
        assert.equal(logins[2].bind_account, true);
        assert.equal(logins[2].invitation_token, 'test-token');
        await page.waitForFunction(() => window.location.search.includes('invite=own-student'));
        await other.waitForFunction(() => window.location.search === '?invite=own-student');
        await other.evaluate(() => {
            switchPage('feedback');
            document.getElementById('new-feedback-content').value = '其他标签页的私密草稿';
        });
        const beforeRebind = checks;
        await page.evaluate(() => {
            switchPage('feedback');
            document.getElementById('new-feedback-content').value = '上一账号未提交的私密反馈草稿';
        });
        await page.click('#mobile-nav-more');
        await page.click('#more-account-rebind');
        await page.click('#ui-confirm-confirm');
        await login.waitFor();
        assert.equal(await page.evaluate(() => window.location.search), '');
        assert.equal(await page.inputValue('#new-feedback-content'), '');
        await other.locator('#login-modal.active').waitFor();
        assert.equal(await other.inputValue('#new-feedback-content'), '');
        assert.equal(await other.evaluate(() => window.location.search), '?invite=external');
        assert.equal(await other.evaluate(() => sessionStorage.getItem('own_invitation_token')), null);
        assert.equal(await other.evaluate(() => URP.store.getState().currentUsername), null);
        await page.fill('#username', 'student2');
        await page.fill('#password', 'test');
        await page.check('#bind-account');
        await submit.click();
        await nav.waitFor();
        assert.equal(logins[3].username, 'student2');
        assert.equal(logins[3].invitation_token, '');
        await other.waitForFunction(() => window.location.search === '?invite=own-student2');
        assert.equal(await other.evaluate(() => URP.store.getState().currentUsername), 'student2');
        assert.equal(checks, beforeRebind + 3);
        await other.close();
        await page.reload();
        await nav.waitFor();
        assert.equal(await login.isVisible(), false);
        html = render(true);
        bound = false;
        boundUser = null;
        // Simulate a frozen page that missed the storage event while in the back/forward cache.
        await page.evaluate(() => {
            localStorage.setItem('urp_chat_session_change', 'missed-change');
            window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }));
        });
        await login.waitFor();
        assert.equal(await page.evaluate(() => window.location.search), '');
        assert.doesNotMatch(await login.innerText(), /限时免费/);
        assert.match(await login.innerText(), /会员可查/);

        // The server can still commit a login even if a different tab signs in first.
        const racer = await context.newPage();
        racer.setDefaultTimeout(5000);
        racer.on('pageerror', error => errors.push(error.message));
        await racer.goto('http://urp.test/');
        await racer.locator('#login-modal.active').waitFor();
        const beforeRace = checks;
        await page.fill('#username', 'last');
        await page.fill('#password', 'test');
        await page.check('#bind-account');
        holdLogin = true;
        await Promise.all([page.waitForRequest('**/api/login'), submit.click()]);
        holdLogin = false;
        await racer.fill('#username', 'first');
        await racer.fill('#password', 'test');
        await racer.check('#bind-account');
        await racer.click('#login-form [type=submit]');
        await racer.waitForFunction(() => window.location.search === '?invite=own-first');
        await page.waitForFunction(() => document.body.dataset.authView === 'checking');
        assert.equal(await login.isVisible(), false);
        assert.equal(checks, beforeRace);
        releaseLogin();
        for (const tab of [page, racer]) {
            await tab.waitForFunction(() => window.location.search === '?invite=own-last');
            assert.equal(await tab.evaluate(() => URP.store.getState().currentUsername), 'last');
        }
        assert.equal(checks, beforeRace + 2);
        // A pending unbind must also finish before the tab restores server state.
        for (const tab of [page, racer]) {
            await tab.click('#mobile-nav-more');
            await tab.click('#more-account-rebind');
        }
        holdUnbind = true;
        await Promise.all([page.waitForRequest('**/api/request_rebind'), page.click('#ui-confirm-confirm')]);
        holdUnbind = false;
        await racer.click('#ui-confirm-confirm');
        await racer.locator('#login-modal.active').waitFor();
        await page.waitForFunction(() => document.body.dataset.authView === 'checking');
        assert.equal(await nav.isVisible(), false);
        assert.equal(checks, beforeRace + 3);
        const previousMarker = await racer.evaluate(() => localStorage.getItem('urp_chat_session_change'));
        const restored = racer.waitForResponse('**/api/check_bind');
        releaseUnbind();
        await login.waitFor();
        await restored;
        await racer.locator('#login-modal.active').waitFor();
        assert.notEqual(await racer.evaluate(() => localStorage.getItem('urp_chat_session_change')), previousMarker);
        assert.equal(checks, beforeRace + 5);
        assert.deepEqual(errors, []);
        console.log('登录页、说明与焦点、密码显隐、失败重试、临时会话、多标签页换绑、邀请、会话恢复、成绩权限检查通过');
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
