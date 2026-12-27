const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { renderedIndex: html } = require('./browser_schedule_actions.cjs');
const assert = require('node:assert/strict');
const path = require('node:path');
const root = path.resolve(__dirname, '..');

(async () => {
    const browser = await chromium.launch();
    try {
        for (const [width, userAgent] of [[320,'iPhone MicroMessenger'], [360,'Android MicroMessenger'], [390,'Android'], [1440,'Desktop'], [1280,'Desktop']]) {
            const page = await browser.newPage({viewport:{width,height:800},userAgent, colorScheme:width === 320 ? 'dark' : 'light'});
            page.setDefaultTimeout(3000);
            if (width === 1280) {
                await page.addInitScript(() => {
                    const match = window.matchMedia.bind(window);
                    const mode = Object.assign(new EventTarget(), { matches:true });
                    window.matchMedia = query => query === '(display-mode: standalone)' ? mode : match(query);
                });
            }
            await page.route('**/*', route => {
                const url = new URL(route.request().url());
                if (width === 360 && url.pathname === '/api/check_bind') return route.fulfill({json:{success:true,bound:false}});
                if (url.pathname === '/') return route.fulfill({contentType:'text/html',body:html});
                if (url.pathname.startsWith('/static/')) return route.fulfill({path:root + url.pathname});
                return route.fulfill({json:{success:true,bound:true,logged_in:true,username:'offline',data:{},announcements:[],exams:[]}});
            });
            await page.goto('https://urp.test/');
            const tip = page.locator('#page-home .wechat-tip');
            const home = page.locator('[data-home-install]');
            const mini = page.locator('#miniapp-notice');
            const guide = page.locator('.install-guide');
            const ready = () => page.locator('#more-miniapp-trigger:enabled').waitFor({state:'attached'});
            await ready();
            assert.equal(await mini.evaluate(el => !el.hidden), width === 1440);
            if (width === 360) {
                const loginTip = page.locator('#login-modal.active .wechat-tip');
                assert.match(await loginTip.locator('p').innerText(), /右上角.*在浏览器打开/);
                await loginTip.locator('[data-install]').click();
                assert.match(await guide.innerText(), /在浏览器打开/);
                await guide.locator('form button').click();
                await loginTip.locator('[data-dismiss-tip]').click();
                assert(!await loginTip.isVisible());
                assert(await tip.evaluate(el => el.hidden));
                assert(await mini.evaluate(el => el.hidden));
                await page.close();
                continue;
            }
            assert.equal(await tip.isVisible(), width === 320);
            assert.equal(await home.isVisible(), width === 390);
            assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
            if (width === 320) {
                assert.match(await tip.locator('p').innerText(), /右上角.*Safari/);
                await tip.locator('[data-install]').click();
                assert.match(await guide.innerText(), /Safari/);
                await page.keyboard.press('Escape');
                assert(await tip.locator('[data-install]').evaluate(el => el === document.activeElement));
                await tip.locator('[data-dismiss-tip]').click();
                assert(!await mini.isVisible());
                assert(await page.locator('#home-page-heading').evaluate(el => el === document.activeElement));
                await page.reload();
                await ready();
                assert(!await tip.isVisible());
                assert(!await mini.isVisible());
                await page.click('#mobile-nav-more');
                await page.click('.more-row[data-install]');
                assert(await guide.isVisible());
                await page.mouse.click(2,2);
                assert(!await guide.isVisible());
                await page.click('#more-miniapp-trigger');
                await page.locator('#miniapp-dialog').waitFor();
                await page.keyboard.press('Escape');
                assert(await page.locator('#more-miniapp-trigger').evaluate(el => el === document.activeElement));
            } else if (width === 390) {
                await page.evaluate(() => {
                    const event = new Event('beforeinstallprompt',{cancelable:true});
                    event.prompt = () => { window.prompted = true; };
                    dispatchEvent(event);
                });
                await home.click();
                assert(await page.evaluate(() => window.prompted));
                assert(!await mini.isVisible());
                await home.click();
                assert.match(await guide.innerText(), /安装应用/);
                await page.evaluate(() => dispatchEvent(new Event('appinstalled')));
                assert(!await home.isVisible());
                assert(!await guide.isVisible());
                assert(!await mini.isVisible());
            } else if (width === 1440) {
                await page.focus('#miniapp-notice-open');
                await page.evaluate(() => dispatchEvent(new Event('beforeinstallprompt')));
                assert(!await mini.isVisible());
                assert(await page.locator('#home-page-heading').evaluate(el => el === document.activeElement));
                assert.equal(await page.evaluate(() => localStorage.getItem('urp_miniapp_notice_dismissed_v1')), null);
                await page.reload();
                await ready();
                assert(await mini.isVisible());
                await page.evaluate(() => dispatchEvent(new Event('appinstalled')));
                assert(!await mini.isVisible());
            } else if (width === 1280) {
                await page.evaluate(() => {
                    const mode = matchMedia('(display-mode: standalone)');
                    mode.matches = false;
                    mode.dispatchEvent(new Event('change'));
                });
                assert(await mini.isVisible());
                await page.click('#miniapp-notice-dismiss');
                await page.evaluate(() => matchMedia('(display-mode: standalone)').dispatchEvent(new Event('change')));
                assert(!await mini.isVisible());
            }
            await page.close();
        }
    } finally { await browser.close(); }
})();
