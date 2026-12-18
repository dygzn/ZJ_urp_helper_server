const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { execFileSync } = require('node:child_process');
const assert = require('node:assert/strict');
const path = require('node:path');
const root = path.resolve(__dirname, '..');
const html = execFileSync(process.env.URP_PYTHON || root + '/.venv/bin/python',
    [root + '/tests/helpers/render-template.py', 'index.html'], {encoding:'utf8'});

(async () => {
    const browser = await chromium.launch();
    try {
        for (const [width, userAgent] of [[320,'iPhone MicroMessenger'], [360,'Android MicroMessenger'], [390,'Android'], [1440,'Desktop']]) {
            const page = await browser.newPage({viewport:{width,height:800},userAgent});
            page.setDefaultTimeout(3000);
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
            const guide = page.locator('.install-guide');
            await page.locator('#home-page-heading').waitFor({state:'attached'});
            if (width === 360) {
                const loginTip = page.locator('#login-modal.active .wechat-tip');
                await loginTip.locator('[data-install]').click();
                assert.match(await guide.innerText(), /在浏览器打开/);
                await guide.locator('form button').click();
                await loginTip.locator('[data-dismiss-tip]').click();
                assert(!await loginTip.isVisible());
                await page.close();
                continue;
            }
            assert.equal(await tip.isVisible(), width === 320);
            assert.equal(await home.isVisible(), width === 390);
            assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
            if (width === 320) {
                await tip.locator('[data-install]').click();
                assert.match(await guide.innerText(), /Safari/);
                await page.keyboard.press('Escape');
                assert(await tip.locator('[data-install]').evaluate(el => el === document.activeElement));
                await tip.locator('[data-dismiss-tip]').click();
                await page.reload();
                assert(!await tip.isVisible());
                await page.click('#mobile-nav-more');
                await page.click('.more-row[data-install]');
                assert(await guide.isVisible());
                await page.mouse.click(2,2);
                assert(!await guide.isVisible());
            } else if (width === 390) {
                await page.evaluate(() => {
                    const event = new Event('beforeinstallprompt',{cancelable:true});
                    event.prompt = () => { window.prompted = true; };
                    dispatchEvent(event);
                });
                await home.click();
                assert(await page.evaluate(() => window.prompted));
                await home.click();
                assert.match(await guide.innerText(), /安装应用/);
                await page.evaluate(() => dispatchEvent(new Event('appinstalled')));
                assert(!await home.isVisible());
            }
            await page.close();
        }
    } finally { await browser.close(); }
})();
