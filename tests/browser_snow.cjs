// 真实首页模板，模拟账号与接口，不连接教务系统。可用 SNOW_OUTPUT 指定截图目录。
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const path = require('node:path');
const { chromium, webkit } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
const renderedIndex = execFileSync(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('templates'), autoescape=True)
env.globals['static_versioned'] = lambda file: '/static/' + file
print(env.get_template('index.html').render(ad={'enabled': False}, chat_enabled=True))
`], { cwd: root, encoding: 'utf8' });

async function offline(route) {
    const { origin, pathname } = new URL(route.request().url());
    if (origin !== 'http://urp.test') return route.abort();
    if (pathname === '/') return route.fulfill({ contentType: 'text/html', body: renderedIndex });
    if (pathname.startsWith('/static/')) return route.fulfill({ path: path.join(root, pathname) });
    if (!pathname.startsWith('/api/')) return route.fulfill({ status: 204 });
    if (pathname.startsWith('/api/chat/')) return route.fulfill({ json: { success: true, data: {
        enabled: true, settings: { enabled: true, max_length: 500, max_lines: 12 },
        viewer: { viewer_key: 'demo', mute: { active: false } }, context: 'offline',
        messages: [], latest_id: 0, next_after_id: 0, history_version: 1,
    } } });
    const course = { title: '高等数学', location: '第一教学楼 302', time: '10:10-11:45', countdown: 580 };
    const event = { upcoming: [course, { title: '大学英语', location: '文科楼 206', time: '14:00-15:35' }] };
    const data = pathname === '/api/schedule' ? { semester_start: '2026-11-30', exams: [],
        schedule: { 1: [{ '星期': 2, '节次': 3, '节数': 2, '课程名': course.title, '位置': course.location }] } }
        : { is_member: false };
    return route.fulfill({ json: {
        success: true, bound: true, username: 'snow-test', account: 'snow-test',
        announcements: [], event, data,
    } });
}

// 透明度沿纵向累加，折算成 CSS 像素厚度。单独采样滑动路径和手指没有经过的区域。
function sample(canvas, floor) {
    return canvas.evaluate((el, floor) => {
        const rect = el.getBoundingClientRect();
        const sx = el.width / rect.width, sy = el.height / rect.height;
        const ctx = el.getContext('2d');
        const y = Math.round((floor - rect.top) * sy);
        const height = Math.round(72 * sy);
        const pixels = ctx.getImageData(0, y - height, el.width, height).data;
        let swept = 0, untouched = 0, red = 0;
        for (let i = 0; i < pixels.length; i += 4) {
            const x = (i / 4 % el.width) / sx;
            // 只取贴近地面的雪层，避开可能因下方内容让位而居中的雪人。
            if (x >= 150 && x < 220 && i / 4 / el.width >= height - 20 * sy) swept += pixels[i + 3];
            if (x >= 10 && x < 50) untouched += pixels[i + 3];
            if (pixels[i + 3] > 100 && pixels[i] > 150 && pixels[i] > pixels[i + 1] * 1.5) red++;
        }
        return { swept: swept / (255 * 70 * sx * sy), untouched: untouched / (255 * 40 * sx * sy), red };
    }, floor);
}

const balls = page => page.locator('body > button.snowball');

async function center(ball) {
    const box = await ball.boundingBox();
    assert.ok(box && box.width >= 44 && box.height >= 44, '雪球应提供至少 44px 的拖拽区域');
    return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
}

async function mergeWithTouch(page, canvas, floor, touch, capture) {
    const pair = balls(page);
    assert.equal(await pair.count(), 1, '一次连续横扫应只生成一颗雪球');
    await touch('touchStart', 165);
    for (let x = 155; x >= 95; x -= 10) await touch('touchMove', x);
    await touch('touchEnd');
    await page.clock.runFor(600);
    assert.equal(await pair.count(), 2, '在另一处积雪上横扫应生成第二颗雪球');
    await capture('snowballs');
    const first = await center(pair.first()), second = await center(pair.last());
    const before = await sample(canvas, floor);
    await touch('touchStart', first.x, first.y);
    await touch('touchMove', first.x, floor - 110);
    await page.clock.runFor(100);
    assert.ok((await center(pair.first())).y < floor - 80, '手指向上拖动时雪球应跟随');
    await touch('touchMove', second.x, second.y);
    await touch('touchEnd');
    await page.clock.runFor(800);
    assert.equal(await pair.count(), 0, '两颗雪球合成后应移除拖拽区域');
    // 首页原有自动出现的小雪人，合成后应另有一顶红帽。
    assert.ok((await sample(canvas, floor)).red > before.red + 5, '合成后应出现新的雪人');
    await capture('merged-snowman');
}

async function dragWithMouse(page, floor) {
    const ball = balls(page);
    assert.equal(await ball.count(), 0, '鼠标悬停扫雪不应生成雪球');
    await page.mouse.move(460, floor - 8);
    await page.mouse.down();
    await page.mouse.move(590, floor - 8, { steps: 10 });
    await page.mouse.up();
    await page.clock.runFor(600);
    assert.equal(await ball.count(), 1, '按住鼠标横扫应生成一颗雪球');
    const start = await center(ball);
    await page.mouse.move(start.x, start.y);
    await page.mouse.down();
    await page.mouse.move(start.x + 80, floor - 170, { steps: 8 });
    await page.clock.runFor(200);
    const lifted = await center(ball);
    assert.ok(lifted.x > start.x + 50 && lifted.y < floor - 140, '按住雪球应能沿两个方向拖拽');
    await page.mouse.up();
    // 逐帧推进物理模拟，区分重力回落和松手时瞬移到底部。
    await page.clock.runFor(80);
    assert.ok((await center(ball)).y < floor - 75, '松手后雪球应先留在空中');
    await page.clock.runFor(1400);
    const landed = await center(ball);
    assert.ok(landed.y > floor - 65 && landed.y < floor, '松手后雪球应落回地面');
    await ball.press('ArrowUp');
    assert.equal(await ball.getAttribute('aria-pressed'), 'true');
    assert.ok((await center(ball)).y < landed.y - 5);
    await ball.press('Enter');
    assert.equal(await ball.getAttribute('aria-pressed'), 'false');
}

async function sweep(page, canvas, floor, before, onSnowball) {
    const cdp = page.context().browser().browserType() === chromium ? await page.context().newCDPSession(page) : null;
    // Chromium 验证原生触摸命中与手势，WebKit 用 DOM 触摸事件验证绘制逻辑。
    const touch = (type, x, y = floor - 6) => cdp
        ? cdp.send('Input.dispatchTouchEvent', { type, touchPoints: x ? [{ x, y }] : [] })
        : page.locator('.page.active').dispatchEvent(type.toLowerCase(), {
            touches: x ? [{ identifier: 1, clientX: x, clientY: y }] : [],
        });
    await touch('touchStart', 90);
    for (let x = 100; x <= (onSnowball ? 240 : 280); x += 10) await touch('touchMove', x);
    await touch('touchEnd');
    await page.clock.fastForward(250);
    assert.equal(await page.locator('.page.active').getAttribute('id'), 'page-home', '扫雪不应切换页面');
    const after = await sample(canvas, floor);
    assert.ok(after.swept < before.swept * 0.7, `扫过处应变薄 ${before.swept} → ${after.swept}`);
    assert.ok(after.untouched > before.untouched * 0.8, '扫雪不能清空整条雪堆');
    await page.clock.fastForward(5500);
    assert.ok((await sample(canvas, floor)).swept > before.swept * .9, '雪堆应逐渐恢复');
    if (cdp) {
        if (onSnowball) await onSnowball(touch);
        else {
            const ball = balls(page).first();
            const start = await center(ball);
            const chatLink = await page.locator('#home-chat-entry').boundingBox();
            assert.ok(start.y < chatLink.y, '底栏空隙不足时，雪球应落在通栏入口上沿');
            await touch('touchStart', start.x, start.y);
            await touch('touchMove', start.x, floor - 120);
            await page.clock.runFor(100);
            assert.ok((await center(ball)).y < floor - 90, '靠近底栏的雪球应能抓起');
            await touch('touchEnd');
        }
        await cdp.detach();
    }
    await page.locator('#mobile-nav-more').tap();
    await page.locator('#page-more').waitFor();
    await page.clock.fastForward(800);
    const fresh = await sample(canvas, floor);
    assert.ok(fresh.untouched < 1 && !fresh.red, '切页后应清除积雪和雪人');
    assert.equal(await balls(page).count(), 0, '切页后不应残留可拖拽的雪球');
}

async function check(browser, mobile) {
    const viewport = mobile ? { width: 390, height: 844 } : { width: 1360, height: 860 };
    const page = await browser.newPage({ viewport, isMobile: mobile, hasTouch: mobile, timezoneId: 'UTC',
        deviceScaleFactor: mobile ? 2 : 1, serviceWorkers: 'block', reducedMotion: 'no-preference' });
    page.setDefaultTimeout(5000);
    const errors = [];
    const canvas = page.locator('body > canvas.snowfall-canvas');
    const toggle = page.locator('#appearance-dialog input[name="ui-snow"]');
    const capture = async name => {
        if (process.env.SNOW_OUTPUT) await page.screenshot({
            path: path.join(process.env.SNOW_OUTPUT, name + '.png'), animations: 'disabled', scale: 'css',
        });
    };
    try {
        page.on('pageerror', e => errors.push(e.message));
        await page.route('**/*', offline);
        // 固定首页下方的空白，避免推广条进入积雪采样区。
        await page.addInitScript(() => localStorage.setItem('urp_miniapp_notice_dismissed_v1', '1'));
        // 设备当地日期分别为 11 月和 2 月，北京时间已经进入 12 月和 3 月。
        await page.clock.install({ time: new Date(mobile ? '2026-11-30T16:30Z' : '2027-02-28T16:30Z') });
        await page.goto('http://urp.test/');
        await page.locator('#page-home').waitFor();
        assert.equal(await page.locator('html').getAttribute('data-ui-snow'), mobile ? 'on' : 'off');
        assert.equal(await page.evaluate(() => localStorage.getItem('urp_ui_snow')), null);
        if (!mobile) {
            assert.equal(await canvas.count(), 0);
            await page.locator('.appearance-trigger-header').click();
            assert.equal(await toggle.isChecked(), false);
            await toggle.press('Space');
            await canvas.waitFor();
            assert.equal(await page.evaluate(() => localStorage.getItem('urp_ui_snow')), 'on');
            await page.reload();
            await page.locator('#page-home').waitFor();
        }
        await canvas.waitFor();
        await page.locator('.home-day-plan').waitFor();
        await page.locator('.page.active').evaluate(el => Promise.all(el.getAnimations().map(a => a.finished)));
        assert.equal(await canvas.evaluate(el => getComputedStyle(el).pointerEvents), 'none');
        const floor = mobile ? (await page.locator('#mobile-bottom-nav').boundingBox()).y : viewport.height;
        await page.clock.fastForward(15000);
        assert.ok((await sample(canvas, floor)).swept < 1, '不足 30 秒不应积雪');
        const frame = () => canvas.evaluate(el => el.toDataURL());
        const first = await frame();
        await page.clock.fastForward(250);
        assert.ok(first !== await frame(), '飘雪画面应随时间变化');
        if (!mobile) {
            // 无头浏览器的标签始终可见，模拟切到后台再返回的 visibilitychange。
            const hide = hidden => page.evaluate(hidden => {
                if (hidden) {
                    Object.defineProperty(document, 'hidden', { value: true, configurable: true });
                    Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true });
                } else {
                    delete document.hidden;
                    delete document.visibilityState;
                }
                document.dispatchEvent(new Event('visibilitychange'));
            }, hidden);
            await hide(true);
            await page.clock.fastForward(360000);
            await hide(false);
            await page.clock.fastForward(250);
            assert.ok((await sample(canvas, floor)).swept < 1, '后台停留时间不计入积雪');
        }
        await page.clock.fastForward(45000);
        const minute = await sample(canvas, floor);
        if (mobile) {
            const top = (await page.locator('.home-day-plan').boundingBox()).y;
            const ledge = await sample(canvas, top + 1);
            await capture('mobile-minute');
            assert.ok(minute.swept >= 5 && ledge.swept >= 3,
                `手机停留一分钟后雪层应能与细分隔线区分，底栏中央 ${minute.swept.toFixed(1)}px，卡沿 ${ledge.swept.toFixed(1)}px`);
            await page.setViewportSize({ width: 390, height: 744 });
            // 等浏览器实际发出尺寸变化并重新绘制，避免只快进脚本时钟。
            await page.waitForFunction(() => {
                const canvas = document.querySelector('.snowfall-canvas');
                return canvas.clientHeight === innerHeight && canvas.height === canvas.clientHeight * 2;
            });
            const movedTop = (await page.locator('#mobile-bottom-nav').boundingBox()).y;
            assert.ok((await sample(canvas, movedTop)).swept >= 5, '可用高度变化后积雪要跟住底栏且不重新计时');
            await page.setViewportSize(viewport);
            await page.waitForFunction(h => document.querySelector('.snowfall-canvas').height === h * 2, viewport.height);
        }
        await page.clock.fastForward(60000);
        const partial = await sample(canvas, floor);
        assert.ok(partial.swept > minute.swept + 1 && !partial.red, '一至两分钟之间雪层继续增厚，尚无雪人');
        if (mobile) await capture('mobile-two-minutes');
        await page.clock.fastForward(75000);
        if (mobile) await capture('first-snowman');
        assert.ok((await sample(canvas, floor)).red > 5, '三分钟后雪人的红帽开始露出');
        await page.clock.fastForward(115000);
        const full = await sample(canvas, floor);
        assert.ok(full.swept > partial.swept && full.red > 5, '五分钟后应有更厚的积雪和雪人');
        await capture(mobile ? 'mobile' : 'desktop');
        if (mobile) {
            await sweep(page, canvas, floor, full, touch => mergeWithTouch(page, canvas, floor, touch, capture));
            await page.locator('#more-chat-entry').tap();
            await page.locator('#chat-composer').waitFor();
            await page.clock.fastForward(60000);
            const row = await page.locator('.chat-compose-row').boundingBox();
            await capture('chat-minute');
            const chat = await sample(canvas, floor);
            assert.ok(chat.swept >= 3 && chat.swept < floor - row.y - row.height,
                `手机聊天输入框下的空隙应有积雪，实际 ${chat.swept.toFixed(1)}px`);
            await page.locator('#mobile-nav-more').tap();
            await page.locator('#more-appearance-trigger').tap();
            assert.equal(await toggle.isChecked(), true);
            await capture('appearance');
            await page.locator('.appearance-option:has(input[value="glass"])').tap();
            await page.locator('.appearance-color-mode:has(input[value="dark"])').tap();
            await page.locator('.appearance-close').tap();
            await page.locator('#mobile-bottom-nav [data-page="home"]').tap();
            await page.locator('.home-day-plan').waitFor();
            await page.clock.fastForward(310000);
            const glassTop = (await page.locator('#mobile-bottom-nav').boundingBox()).y;
            const glass = await sample(canvas, glassTop);
            assert.ok(glass.swept > 2, '雪堆应跟随悬浮导航上沿');
            await capture('glass');
            await sweep(page, canvas, glassTop, glass);
            await page.locator('#mobile-nav-schedule').tap();
            await page.locator('.is-current .course-card').first().waitFor();
            await page.clock.fastForward(60000);
            assert.ok((await sample(canvas, glassTop)).swept >= 3, '课表底边的一分钟积雪应可见');
            await page.clock.fastForward(250000);
            const grid = await page.locator('.schedule-swipe-viewport').boundingBox();
            const onTable = await sample(canvas, grid.y + grid.height);
            assert.ok(onTable.swept < 1 && !onTable.red, '雪堆不得侵入课表横滑区');
            await capture('schedule');
            await page.locator('#mobile-nav-more').tap();
            await page.locator('#more-appearance-trigger').tap();
            await toggle.tap();
            await canvas.waitFor({ state: 'detached' });
            await capture('manual');
            assert.equal(await page.evaluate(() => localStorage.getItem('urp_ui_snow')), 'off');
            await page.reload();
            await page.locator('html[data-ui-snow="off"]').waitFor();
            assert.equal(await canvas.count(), 0);
        } else {
            await page.mouse.move(90, floor - 8);
            await page.mouse.move(240, floor - 8, { steps: 8 });
            await page.clock.fastForward(250);
            assert.ok((await sample(canvas, floor)).swept < full.swept * .7, '鼠标扫过处应变薄');
            await dragWithMouse(page, floor);
            await page.emulateMedia({ reducedMotion: 'reduce' });
            await canvas.waitFor({ state: 'detached' });
            assert.equal(await balls(page).count(), 0, '减少动态效果时必须清除雪球');
            await page.emulateMedia({ reducedMotion: 'no-preference' });
            await canvas.waitFor();
            await page.locator('.appearance-trigger-header').click();
            await page.locator('.appearance-snow-reset').click();
            await canvas.waitFor({ state: 'detached' });
            assert.equal(await toggle.isChecked(), false);
            assert.equal(await page.evaluate(() => localStorage.getItem('urp_ui_snow')), null);
        }
        assert.deepEqual(errors, []);
        console.log('PASS', browser.browserType().name(), mobile
            ? '手机冬季默认、扫雪、悬浮导航、课表与关闭' + (browser.browserType() === chromium ? '、手指拖拽与合成雪人' : '')
            : '桌面非冬季默认、鼠标拖放、回弹、键盘移动与减少动画');
    } finally { await page.close(); }
}

(async () => {
    const browser = process.env.BROWSER === 'webkit'
        ? await webkit.launch({ executablePath: process.env.WEBKIT_EXECUTABLE })
        : await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE });
    try {
        await check(browser, false);
        await check(browser, true);
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
