// 使用真实页面与本地资源。覆盖登录首屏、带临时标记的长学号、外观切换和原生深色模式。
const assert = require('node:assert/strict');
const path = require('node:path');
const playwright = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { renderedIndex } = require('./browser_schedule_actions.cjs');

const root = path.resolve(__dirname, '..');
const themes = ['workspace', 'classic', 'glass', 'paper', 'garden', 'clay'];
const username = '202625102567';
const now = new Date('2026-10-21T09:57:00+08:00');
const first = '2026-09-07';
const exams = [{week:7, day:4, time:'10:15-11:55', course:'大学英语', location:'文科楼 C102', seat:'26'}];
const schedule = {7:[
    {'星期':3, '节次':1, '节数':1, '课程名':'电子工程前沿', '位置':'A101'},
    {'星期':7, '节次':9, '节数':2, '课程名':'周末晚课', '位置':'阶梯教室'},
]};

async function setTheme(page, theme) {
    await page.evaluate(value => {
        document.documentElement.dataset.uiTemplate = value;
    }, theme);
}

// 外链 SVG 的容器即使丢失图形也有尺寸。检查实际渲染的元素，防止切换视图后出现空图标。
async function checkIcons(page, selector) {
    await page.waitForFunction(selector => {
        const icons = document.querySelectorAll(selector);
        return icons.length > 0 && [...icons].every(svg => {
            const visible = [...svg.querySelectorAll('use')].filter(icon => getComputedStyle(icon).display !== 'none');
            if (visible.length !== 1) return false;
            const { width, height } = visible[0].getBBox();
            return width > 0 && height > 0;
        });
    }, selector);
}

async function checkLogin(page) {
    await page.locator('.login-stats dd').first().waitFor();
    await checkIcons(page, '.login-brand svg, .login-features svg');
    assert.equal(await page.locator('.login-brand').getByRole('img', {name:'URP'}).count(), 1);
    const { width, height } = await page.locator('.login-brand use').evaluate(node => {
        const { width, height } = node.getBBox();
        return { width, height };
    });
    assert.ok(width > 2.5 * height, '字标应包含完整的 URP');
    for (const [width, height] of [[320,568], [390,844], [768,1024], [861,640], [1360,768]]) {
        await page.setViewportSize({width, height});
        for (const theme of themes) {
            await setTheme(page, theme);
            const errors = await page.locator('.login-page').evaluate(login => {
                const errors = [];
                const rect = sel => login.querySelector(sel).getBoundingClientRect();
                if (login.scrollWidth > innerWidth + 1) errors.push('出现横向滚动');
                if (rect('.login-brand').right > rect('.login-about').left) errors.push('品牌与说明重叠');
                if (rect('.login-submit').bottom > innerHeight) errors.push('首屏放不下登录按钮');
                if (rect('.login-footer').bottom > login.scrollHeight + 1) errors.push('无法滚动到页尾');
                const intro = rect('.login-features');
                const form = rect('.login-access');
                if (document.documentElement.dataset.uiTemplate === 'classic') {
                    if (intro.bottom > form.top + 1 || rect('.login-card').width > 479) errors.push('经典蓝应使用单列登录面板');
                } else if (innerWidth <= 860 ? form.bottom > intro.top + 1 : intro.right > form.left + 1) {
                    errors.push('登录表单与介绍位置错误');
                }
                return errors;
            });
            assert.deepEqual(errors, [], '登录页 ' + width + '/' + theme);
        }
    }
}

async function checkHeader(page) {
    await page.locator('.desktop-account').filter({hasText: '临时'}).waitFor();
    await checkIcons(page, '.desktop-brand svg, #page-home .home-shortcut-icon svg');
    assert.equal(await page.locator('#page-home .home-shortcut-icon svg').count(), 6);
    assert.ok(await page.getByRole('link', {name:/URP.*教务助手/}).isVisible());
    for (const width of [1440, 1200, 1160, 1100, 1099, 769]) {
        await page.setViewportSize({width, height: 800});
        await page.locator(width >= 1100 ? '#desktop-navigation .nav-item' : '#menu-trigger').first().waitFor();
        for (const theme of themes) {
            await setTheme(page, theme);
            const errors = await page.locator('.header').evaluate(header => {
                const errors = [];
                const elements = [...header.querySelectorAll('button, a, summary')]
                    .filter(el => el.offsetWidth && !el.closest('.desktop-menu-items'))
                    .sort((a,b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left);
                let last = 0;
                for (const item of elements) {
                    const box = item.getBoundingClientRect();
                    if (box.left < last - 1 || box.right > innerWidth || box.height < 43.5) {
                        errors.push(item.id || item.className);
                    }
                    last = box.right;
                }
                const account = header.querySelector('.desktop-account span');
                if (account.scrollWidth > account.clientWidth + 1) errors.push('临时标记被裁切');
                return errors;
            });
            assert.deepEqual(errors, [], '导航 ' + width + '/' + theme);
        }
    }
}

async function checkFooter(page) {
    const filing = page.locator('a[href="https://beian.miit.gov.cn/"]');
    assert.equal(await filing.count(), 1);
    assert.equal(await page.locator('#main-content > .site-footer').count(), 0);
    for (const [width, trigger, container] of [
        [1440, '#desktop-more-trigger', '#desktop-nav-more .desktop-menu-items'],
        [820, '#menu-trigger', '#sidebar .sidebar-nav'],
        [320, '#mobile-nav-more', '#page-more'],
    ]) {
        await page.setViewportSize({width, height: 568});
        await filing.waitFor({state: 'hidden'});
        await page.locator(trigger).click();
        await page.locator(container + ' > .site-footer:last-child a').waitFor();
        await filing.scrollIntoViewIfNeeded();
        const reachable = await filing.evaluate(link => {
            const box = link.getBoundingClientRect();
            return box.height >= 44 && document.elementFromPoint(box.left + box.width/2, box.top + box.height/2) === link;
        });
        assert.ok(reachable, width + 'px 备案号应在更多末尾且可以点击');
        if (process.env.FOOTER_OUTPUT) await page.screenshot({path: path.join(process.env.FOOTER_OUTPUT, width + '.png')});
        if (width === 320) await page.locator('#mobile-bottom-nav [data-page="home"]').click();
        else await page.keyboard.press('Escape');
        await filing.waitFor({state: 'hidden'});
    }
}

async function checkDenseWeek(page) {
    // 周末、单节和晚课同时出现时要显示十节，色标不能挤掉考试地点。
    await setTheme(page, 'workspace');
    await page.setViewportSize({width:1280, height:800});
    await page.locator('#desktop-navigation [data-page="schedule"]').click();
    assert.ok(await page.locator('.site-footer').isHidden(), '周课表继续使用全部可用高度');
    const exam = page.locator('.schedule-week-panel.is-current .schedule-exam-card');
    await exam.waitFor();
    for (const [width, height] of [[1280,800], [1440,800], [390,844]]) {
        await page.setViewportSize({width, height});
        const room = exam.getByText('文科楼 C102', {exact:true});
        await room.waitFor();
        for (const theme of ['workspace', 'classic']) {
            await setTheme(page, theme);
            const bounds = await exam.boundingBox();
            const location = await room.boundingBox();
            assert.ok(location.y + location.height <= bounds.y + bounds.height + 1, theme + '/' + width + 'px 考试地点越界');
            if (width === 390) assert.match(await exam.innerText(), /26号座/);
        }
    }
}

async function checkContrast(page, scheme, theme) {
    const failures = await page.evaluate(() => {
        const css = getComputedStyle(document.documentElement);
        const luminance = name => {
            const hex = css.getPropertyValue('--ui-' + name).trim();
            if (!/^#[0-9a-f]{6}$/i.test(hex)) throw new Error('无法读取颜色 ' + name);
            const [r, g, b] = hex.slice(1).match(/../g).map(value => {
                const n = parseInt(value, 16) / 255;
                return n <= .04045 ? n / 12.92 : ((n + .055) / 1.055) ** 2.4;
            });
            return r * .2126 + g * .7152 + b * .0722;
        };
        const pairs = [
            ['signal', 'accent-soft', 3], ['signal', 'line', 3],
            ['muted', 'canvas', 4.5], ['subtle', 'admin-canvas', 4.5],
            ['on-accent', 'accent', 4.5], ['exam-ink', 'exam-surface', 4.5],
        ];
        return pairs.filter(([text, surface, minimum]) => {
            const a = luminance(text), b = luminance(surface);
            return (Math.max(a, b) + .05) / (Math.min(a, b) + .05) < minimum;
        });
    });
    assert.deepEqual(failures, [], theme + ' 对比度 ' + scheme);
}

async function checkAppearance(page) {
    await page.setViewportSize({width: 1180, height: 800});
    await setTheme(page, 'workspace');
    const trigger = page.locator('.appearance-trigger-header');
    await trigger.click();
    const options = page.locator('.appearance-option');
    assert.equal(await options.count(), themes.length);
    for (const scheme of ['dark', 'light']) {
        await page.locator('.appearance-color-mode:has(input[value="' + scheme + '"])').click();
        await page.locator('html[data-color-scheme="' + scheme + '"]').waitFor();
        for (const theme of themes) {
            await page.locator('.appearance-option:has(input[value="' + theme + '"])').click();
            const fits = await options.evaluateAll(items => items.every(item => {
                const box = item.getBoundingClientRect();
                const radio = item.querySelector('input').getBoundingClientRect();
                return box.left >= 0 && box.right <= innerWidth && radio.right <= box.right
                    && item.scrollWidth <= item.clientWidth + 1 && item.scrollHeight <= item.clientHeight + 1;
            }));
            assert.ok(fits, '外观选择器 ' + scheme + '/' + theme);
            const [meta, canvas] = await page.evaluate(() => [
                document.querySelector('meta[name="theme-color"]').content,
                getComputedStyle(document.documentElement).getPropertyValue('--ui-canvas').trim(),
            ]);
            assert.equal(meta, canvas, '浏览器主题色应跟随画布 ' + scheme + '/' + theme);
            if (theme === 'workspace' || theme === 'classic') {
                await checkContrast(page, scheme, theme);
                const classic = theme === 'classic';
                const accent = await page.evaluate(() => getComputedStyle(document.documentElement).getPropertyValue('--ui-accent').trim());
                assert.equal(accent, classic ? (scheme === 'dark' ? '#93c5fd' : '#2055a2') : (scheme === 'dark' ? '#f1f1ef' : '#20201f'));
                const icon = await page.locator('link[rel=icon]').getAttribute('href');
                assert.equal(icon.includes('urp-classic.svg'), classic);
                assert.equal(await page.locator('.desktop-brand .classic-brand').isVisible(), classic);
                assert.equal(await page.locator('.desktop-brand .urp-logo').isVisible(), !classic);
                await checkIcons(page, '#page-home .home-shortcut-icon svg');
            }
        }
    }
    await page.locator('.appearance-option:has(input[value="classic"])').click();
    await page.keyboard.press('Escape');
    await page.locator('#appearance-dialog').waitFor({state:'hidden'});
    assert.ok(await trigger.evaluate(el => el === document.activeElement));
    assert.equal(await page.evaluate(() => localStorage.getItem('urp_ui_template')), 'classic');
    await page.reload();
    await page.locator('#page-home .home-pro-group').waitFor();
    assert.equal(await page.locator('html').getAttribute('data-ui-template'), 'classic');
    assert.equal(await page.locator('html').getAttribute('data-color-scheme'), 'light');
    await checkIcons(page, '#page-home .home-shortcut-icon svg');
    await trigger.click();
    assert.ok(await page.locator('input[name="ui-template"][value="classic"]').isChecked());
    await page.locator('.appearance-option:has(input[value="workspace"])').click();
    await page.locator('.appearance-close').click();
    assert.equal(await page.evaluate(() => localStorage.getItem('urp_ui_template')), 'workspace');
    await checkIcons(page, '.desktop-brand svg, #page-home .home-shortcut-icon svg');
}

(async () => {
    const engine = process.env.BROWSER || 'chromium';
    const browser = await playwright[engine].launch({
        executablePath: engine === 'webkit' ? process.env.WEBKIT_EXECUTABLE : undefined,
    });
    try {
        let guest = true;
        const errors = [];
        const page = await browser.newPage({reducedMotion:'reduce', locale:'zh-CN'});
        page.setDefaultTimeout(5000);
        await page.clock.setFixedTime(now);
        page.on('pageerror', error => errors.push(error.message));
        await page.route('**/*', route => {
            const {origin, pathname} = new URL(route.request().url());
            if (origin !== 'https://urp.test') return route.abort();
            if (pathname === '/') return route.fulfill({contentType:'text/html', body:renderedIndex});
            if (pathname.startsWith('/static/')) return route.fulfill({path:path.join(root, pathname)});
            const ok = data => route.fulfill({json:{success:true, ...data}});
            if (pathname === '/api/check_bind') return ok(guest ? {bound:false} :
                {bound:true, temporary:true, username, expires_at:now.getTime()/1000+600});
            if (pathname === '/api/schedule') return ok({account:username, data:{semester_start:first, schedule, exams}});
            if (pathname === '/api/exams') return ok({account:username, semester_start:first, exams});
            if (pathname === '/api/study-plan') return ok({data:{revision:0, first, slots:[], entries:[]}});
            if (pathname === '/api/site-stats') {
                return ok({data:{total_users:12345, active_users:8765, active_days:7, running_days:1255}});
            }
            return ok({data:{}, account:username, announcements:[], event:null});
        });
        await page.goto('https://urp.test/');
        assert.equal(await page.locator('html').getAttribute('data-ui-template'), 'workspace');
        await checkLogin(page);
        guest = false;
        await page.reload();
        await checkHeader(page);
        await checkFooter(page);
        await checkAppearance(page);
        await checkDenseWeek(page);
        assert.deepEqual(errors, []);
        console.log(engine, '字标与功能图标、登录首屏、长学号、顶栏、六套外观、经典蓝恢复、浏览器主题色与十节周表通过');
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
