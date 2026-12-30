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

// 透明度沿纵向累加，折算成 CSS 像素厚度。宽区间用于测量整体损耗，窄区间用于比较扫过和未扫过的雪。
function sample(canvas, floor) {
    return canvas.evaluate((el, floor) => {
        const rect = el.getBoundingClientRect();
        const sx = el.width / rect.width, sy = el.height / rect.height;
        const ctx = el.getContext('2d');
        const y = floor == null ? el.height : Math.round((floor - rect.top) * sy);
        const height = Math.min(el.height, Math.round(72 * sy));
        const pixels = ctx.getImageData(0, y - height, el.width, height).data;
        let swept = 0, untouched = 0, red = 0, total = 0;
        for (let i = 0; i < pixels.length; i += 4) {
            const x = (i / 4 % el.width) / sx;
            if (i / 4 / el.width >= height - 28 * sy) {
                if (x >= 150 && x < 220) swept += pixels[i + 3];
                if (x >= 10 && x < 50) untouched += pixels[i + 3];
                if (x >= rect.width * .12 && x < rect.width * .88) total += pixels[i + 3];
            }
            if (pixels[i + 3] > 100 && pixels[i] > 150 && pixels[i] > pixels[i + 1] * 1.5) red++;
        }
        return {
            swept: swept / (255 * 70 * sx * sy), untouched: untouched / (255 * 40 * sx * sy),
            average: total / (255 * .76 * el.width * sy), red,
        };
    }, floor);
}

const balls = page => page.locator('body > button.snowball');
const diameter = ball => ball.evaluate(el => parseFloat(el.style.getPropertyValue('--ball-size')));

async function center(ball) {
    const box = await ball.boundingBox();
    assert.ok(box && box.width >= 44 && box.height >= 44, '雪球应提供至少 44px 的拖拽区域');
    return { x: box.x + box.width / 2, y: box.y + box.height / 2 };
}

async function mergeWithTouch(page, canvas, floor, touch, capture) {
    const pair = balls(page);
    assert.equal(await pair.count(), 1, '一次连续横扫应只生成一颗雪球');
    // 第一颗扫过 90 到 240，第二颗从剩余积雪滚起。
    await touch('touchStart', 80);
    for (let x = 70; x >= 25; x -= 9) await touch('touchMove', x);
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

async function checkConsumption(page, canvas, floor, ledge, mobile) {
    const home = page.locator('#page-home');
    const style = await home.evaluate(el => {
        const old = el.style.minHeight;
        el.style.minHeight = '220vh';
        return old;
    });
    const consume = async (label, act) => {
        const before = (await sample(canvas, floor)).average;
        await act();
        await page.clock.runFor(400);
        const after = (await sample(canvas, floor)).average;
        assert.ok(after < before - .05 && after > 0, `${label}应消耗部分积雪 ${before} → ${after}`);
    };
    if (mobile) {
        const cdp = await page.context().newCDPSession(page);
        await consume('竖滑首页', async () => {
            const send = (type, y) => cdp.send('Input.dispatchTouchEvent', {
                type, touchPoints: y ? [{ x: 175, y }] : [],
            });
            await send('touchStart', floor - 16);
            for (let dy = 45; dy <= 270; dy += 45) await send('touchMove', floor - dy);
            await send('touchEnd');
            await page.waitForFunction(() => scrollY > 80);
        });
        await cdp.detach();
        assert.equal(await balls(page).count(), 0, '从雪堆竖滑页面不应滚出雪球');
    } else {
        await page.mouse.move(12, 400);
        await consume('点击空白处', () => page.mouse.click(12, 400));
        await consume('按键', () => page.keyboard.press('a'));
        for (const delta of [120, -120]) {
            const start = await page.evaluate(() => scrollY);
            const top = (await ledge.boundingBox()).y;
            await consume(delta > 0 ? '向下滚动' : '向上滚动', async () => {
                await page.mouse.wheel(0, delta);
                await page.waitForFunction(([y, d]) => (scrollY - y) * Math.sign(d) > 60, [start, delta]);
            });
            const distance = await page.evaluate(() => scrollY) - start;
            assert.ok(Math.abs((await ledge.boundingBox()).y - top + distance) < 2, '卡沿积雪应跟随卡片滚动');
        }
    }
    await home.evaluate((el, old) => {
        el.style.minHeight = old;
        scrollTo(0, 0);
    }, style);
    await page.waitForFunction(() => scrollY === 0);
    // 等触屏的惯性滚动和回顶事件处理完，再快进降雪恢复时间。
    await page.clock.runFor(450);
    await page.clock.fastForward(180000);
}

async function rollWithMouse(page, floor, x, distance = 130) {
    await page.mouse.move(x, floor - 8);
    await page.mouse.down();
    await page.mouse.move(x + distance, floor - 8, { steps: 10 });
    await page.mouse.up();
    await page.clock.runFor(600);
    assert.equal(await balls(page).count(), 1, '按住鼠标横扫应生成一颗雪球');
}

async function throwAtWall(page, canvas, floor) {
    const ball = balls(page);
    const start = await center(ball);
    const wall = page.viewportSize().width, y = Math.round(floor / 2);
    // 碎片中心不透明，普通飘雪半透明。沿墙分两段采样，避开地面及雪人。
    const fragments = top => canvas.evaluate((el, top) => {
        const pixels = el.getContext('2d').getImageData(el.width - 240, top, 240, 160).data;
        let count = 0;
        for (let i = 3; i < pixels.length; i += 4) if (pixels[i] === 255) count++;
        return count;
    }, top);
    await page.mouse.move(start.x, start.y);
    await page.mouse.down();
    await page.mouse.move(wall - 410, y);
    await page.clock.runFor(160);
    await page.mouse.move(wall - 40, y);
    await page.mouse.up();
    await page.clock.runFor(140);
    assert.equal(await ball.count(), 0, '用力横甩的雪球应在撞墙时碎裂');
    assert.ok(await fragments(y - 100) > 12, '墙边应出现碎雪');
    await page.clock.runFor(550);
    assert.ok(await fragments(y + 60) > 12, '碎雪应从撞墙处向下飘落');
}

async function dragWithMouse(page, canvas, floor) {
    const ball = balls(page);
    assert.equal(await ball.count(), 0, '鼠标悬停扫雪不应生成雪球');
    await rollWithMouse(page, floor, 460, 45);
    const start = await center(ball);
    await page.mouse.move(start.x, start.y);
    await page.mouse.down();
    const size = await diameter(ball);
    await page.mouse.move(start.x + 130, floor - 8, { steps: 10 });
    assert.ok(await diameter(ball) > size + 1, '鼠标拖着落地雪球滚过新雪应变大');
    await page.mouse.move(start.x + 80, floor - 170, { steps: 8 });
    await page.clock.runFor(200);
    const lifted = await center(ball);
    assert.ok(lifted.x > start.x + 50 && lifted.y < floor - 140, '按住雪球应能沿两个方向拖拽');
    await page.mouse.up();
    // 逐帧推进物理模拟，区分重力回落和松手时瞬移到底部。
    await page.clock.runFor(80);
    assert.ok((await center(ball)).y < floor - 75, '松手后雪球应先留在空中');
    let lowest = lifted.y, rebound = 0;
    for (let i = 0; i < 16; i++) {
        await page.clock.runFor(48);
        const { y } = await center(ball);
        lowest = Math.max(lowest, y);
        rebound = Math.max(rebound, lowest - y);
    }
    assert.ok(rebound > 4, '低处松手后雪球应触地回弹');
    await page.clock.runFor(650);
    const landed = await center(ball);
    assert.ok(landed.y > floor - 65 && landed.y < floor, '松手后雪球应落回地面');
    await ball.press('ArrowUp');
    assert.equal(await ball.getAttribute('aria-pressed'), 'true');
    assert.ok((await center(ball)).y < landed.y - 5);
    await ball.press('Enter');
    assert.equal(await ball.getAttribute('aria-pressed'), 'false');

    // 对准鼠标先前扫空的区域。在高处停稳后再松手，排除拖动速度对撞击的影响。
    await page.clock.runFor(600);
    const resting = await center(ball);
    await page.mouse.move(resting.x, resting.y);
    await page.mouse.down();
    await page.mouse.move(185, floor - 510, { steps: 8 });
    await page.clock.runFor(250);
    assert.ok((await center(ball)).y < floor - 495, '应能把地面的雪球重新提到高处');
    const before = await sample(canvas, floor);
    await page.mouse.up();
    await page.clock.runFor(200);
    assert.equal(await ball.count(), 1, '高处松手时雪球还在空中');
    await page.clock.runFor(1700);
    assert.equal(await ball.count(), 0, '高处落下的雪球应在撞击后碎裂');
    const after = await sample(canvas, floor);
    assert.ok(after.swept > before.swept + .5, `碎雪应堆回落点 ${before.swept} → ${after.swept}`);
    await rollWithMouse(page, floor, 820);
    await throwAtWall(page, canvas, floor);
    await rollWithMouse(page, floor, 1060);
}

async function sweep(page, canvas, floor, before, onSnowball) {
    const cdp = page.context().browser().browserType() === chromium ? await page.context().newCDPSession(page) : null;
    // Chromium 验证原生触摸命中与手势，WebKit 用 DOM 触摸事件验证绘制逻辑。
    const touch = (type, x, y = floor - 6) => cdp
        ? cdp.send('Input.dispatchTouchEvent', { type, touchPoints: x ? [{ x, y }] : [] })
        : page.locator('.page.active').dispatchEvent(type.toLowerCase(), {
            touches: x ? [{ identifier: 1, clientX: x, clientY: y }] : [],
        });
    const grow = cdp && !onSnowball;
    const startX = grow ? 140 : 90;
    await touch('touchStart', startX);
    for (let x = startX + 10; x <= (grow ? 190 : 240); x += 10) await touch('touchMove', x);
    await touch('touchEnd');
    await page.clock.runFor(800);
    if (grow) {
        const ball = balls(page);
        const start = await center(ball), size = await diameter(ball);
        await touch('touchStart', start.x, start.y);
        for (let x = 200; x <= 260; x += 10) await touch('touchMove', x, floor - 8);
        assert.ok(await diameter(ball) > size + 1, '手指拖着落地雪球滚过新雪应变大');
        await page.clock.runFor(200);
        await touch('touchEnd');
        await page.clock.runFor(600);
    }
    assert.equal(await page.locator('.page.active').getAttribute('id'), 'page-home', '扫雪不应切换页面');
    const after = await sample(canvas, floor);
    assert.ok(after.swept < before.swept * 0.7, `扫过处应变薄 ${before.swept} → ${after.swept}`);
    assert.ok(after.untouched > before.untouched * 0.8, `扫雪不能清空整条雪堆 ${before.untouched} → ${after.untouched}`);
    await page.clock.fastForward(5500);
    const recovering = await sample(canvas, floor);
    assert.ok(recovering.swept < before.swept * .5, '扫开五秒后仍应留有明显缺口');
    if (cdp) {
        if (onSnowball) await onSnowball(touch);
        else {
            const ball = balls(page).first();
            const start = await center(ball);
            await touch('touchStart', start.x, start.y);
            await touch('touchMove', start.x, floor - 120);
            await page.clock.runFor(200);
            assert.ok((await center(ball)).y < floor - 90, '靠近底栏的雪球应能抓起');
            await touch('touchEnd');
            await page.clock.runFor(1200);
            assert.equal(await balls(page).count(), 1, '低处松开手指后应仍有雪球');
        }
        await cdp.detach();
    }
    const count = await balls(page).count();
    const previous = await sample(canvas, floor);
    await page.locator('#mobile-nav-more').tap();
    await page.locator('#page-more').waitFor();
    await page.clock.fastForward(800);
    const next = await sample(canvas, floor);
    assert.ok(next.average > previous.average * .8 && next.swept < before.swept * .5, '切页应保留雪堆和扫开的缺口');
    assert.ok(next.red > previous.red * .85, '切页应保留已有雪人及合成雪人');
    assert.equal(await balls(page).count(), count, '切页后应保留可拖拽的雪球');
    await page.clock.fastForward(120000);
    assert.ok((await sample(canvas, floor)).swept > recovering.swept + 2, '持续降雪应逐步填回缺口');
}

async function checkScheduleGestures(page) {
    await page.locator('.is-current .course-card').first().tap();
    await page.locator('#course-detail-modal.active').waitFor();
    await page.keyboard.press('Escape');
    await page.locator('#course-detail-modal').waitFor({ state: 'hidden' });
    if (page.context().browser().browserType() !== chromium) return;
    const grid = await page.locator('.schedule-swipe-viewport').boundingBox();
    const cdp = await page.context().newCDPSession(page);
    const week = Number(await page.locator('#week-select').inputValue());
    for (const ratio of [.85, .7, .5, .3]) {
        await cdp.send('Input.dispatchTouchEvent', {
            type: ratio === .85 ? 'touchStart' : 'touchMove',
            touchPoints: [{ x: grid.x + grid.width * ratio, y: grid.y + grid.height - 8 }],
        });
    }
    await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
    await cdp.detach();
    await page.clock.runFor(650);
    assert.equal(Number(await page.locator('#week-select').inputValue()), week + 1, '满雪时横滑课表底部仍可换周');
}

async function check(browser, mobile) {
    const viewport = mobile ? { width: 390, height: 844 } : { width: 1360, height: 860 };
    const page = await browser.newPage({ viewport, isMobile: mobile, hasTouch: mobile, timezoneId: 'UTC',
        deviceScaleFactor: mobile ? 2 : 1, serviceWorkers: 'block', reducedMotion: 'no-preference' });
    page.setDefaultTimeout(5000);
    const errors = [];
    const canvas = page.locator('body > canvas.snowfall-canvas');
    const ledge = page.locator('#page-home canvas.snowfall-ledge');
    const toggle = page.locator('#appearance-dialog input[name="ui-snow"]');
    const capture = async name => {
        if (process.env.SNOW_OUTPUT) await page.screenshot({
            path: path.join(process.env.SNOW_OUTPUT, name + '.png'), animations: 'disabled', scale: 'css',
        });
    };
    try {
        page.on('pageerror', e => errors.push(e.message));
        await page.route('**/*', offline);
        // 两个浏览器都使用已收起推广条的首页。
        await page.addInitScript(() => localStorage.setItem('urp_miniapp_notice_dismissed_v1', '1'));
        // 设备当地日期分别为 11 月和 2 月，北京时间已经进入 12 月和 3 月。
        await page.clock.install({ time: new Date(mobile ? '2026-11-30T16:30Z' : '2027-02-28T16:30Z') });
        await page.goto('http://urp.test/');
        await page.locator('#page-home').waitFor();
        const filing = page.locator('a[href="https://beian.miit.gov.cn/"]');
        assert.equal(await filing.count(), 1);
        assert.ok(await filing.isHidden(), '首页不展示备案号');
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
        await page.clock.fastForward(5000);
        const early = await sample(canvas, floor);
        await page.clock.fastForward(10000);
        const fifteen = await sample(canvas, floor);
        assert.ok(early.average > .18 && fifteen.average > early.average + .2,
            `前几秒就应逐渐积雪 ${early.average} → ${fifteen.average}`);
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
            assert.ok(Math.abs((await sample(canvas, floor)).average - fifteen.average) < .5, '后台停留时间不计入积雪');
            await page.locator('.appearance-trigger-header').click();
            await page.clock.fastForward(360000);
            await page.locator('.appearance-close').click();
            await page.clock.fastForward(250);
            assert.ok(Math.abs((await sample(canvas, floor)).average - fifteen.average) < .6, '外观弹窗打开时应暂停积雪');
        }
        await page.clock.fastForward(15000);
        const thirty = await sample(canvas, floor);
        assert.ok(thirty.average > fifteen.average + .2, '十五至三十秒积雪应继续增厚');
        const nav = page.locator(mobile ? '#mobile-bottom-nav' : '#desktop-navigation');
        for (const name of [mobile ? 'more' : 'schedule', 'home']) {
            await nav.locator(`[data-page="${name}"]`).click();
            await page.locator(`#page-${name}.active`).waitFor();
            await page.clock.fastForward(500);
            const switched = await sample(canvas, floor);
            assert.ok(switched.average > thirty.average * .75 && switched.average < thirty.average + 1 && !switched.red,
                `早期切换栏目应保留薄雪 ${thirty.average} → ${switched.average}`);
        }
        await page.locator('.home-day-plan').waitFor();
        await page.locator('.page.active').evaluate(el => Promise.all(el.getAnimations().map(a => a.finished)));
        await page.clock.fastForward(29000);
        const minute = await sample(canvas, floor);
        assert.ok(minute.average > thirty.average + .2, '三十秒至一分钟积雪应继续增厚');
        if (mobile) {
            const card = await sample(ledge);
            assert.equal(await ledge.evaluate(el => getComputedStyle(el).pointerEvents), 'none');
            const top = (await page.locator('.home-day-plan').boundingBox()).y;
            const box = await ledge.boundingBox();
            assert.ok(Math.abs(box.y + box.height - top) < 4, '积雪画布底边应贴近首页日程卡上沿');
            await capture('mobile-minute');
            assert.ok(minute.swept >= 5 && card.average >= 3,
                `手机停留一分钟后雪层应能与细分隔线区分，底栏中央 ${minute.swept.toFixed(1)}px，卡沿 ${card.average.toFixed(1)}px`);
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
        const fullLedge = await sample(ledge);
        await page.clock.fastForward(600000);
        const later = await sample(canvas, floor);
        const laterLedge = await sample(ledge);
        assert.ok(Math.abs(later.average - full.average) < .2 && Math.abs(laterLedge.average - fullLedge.average) < .2,
            '五分钟后再等十分钟，地面和卡沿的积雪都应保持在上限');
        await capture(mobile ? 'mobile' : 'desktop');
        if (!mobile || browser.browserType() === chromium) await checkConsumption(page, canvas, floor, ledge, mobile);
        if (mobile) {
            await sweep(page, canvas, floor, full, touch => mergeWithTouch(page, canvas, floor, touch, capture));
            await page.locator('#page-more > .site-footer:last-child a').waitFor();
            await page.locator('#more-chat-entry').tap();
            await page.locator('#chat-composer').waitFor();
            assert.ok(await filing.isHidden(), '离开更多后备案号不能留在页面上');
            await page.clock.fastForward(60000);
            await capture('chat-minute');
            assert.ok((await sample(canvas, floor)).swept >= 3, '聊天页底部应能积雪');
            await page.locator('#chat-content').tap();
            assert.equal(await page.evaluate(() => document.activeElement.id), 'chat-content', '积雪下仍可点按聊天输入框');
            await page.locator('#chat-content').blur();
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
            assert.ok(await filing.isHidden(), '课表不展示备案号');
            await page.clock.fastForward(60000);
            assert.ok((await sample(canvas, glassTop)).swept >= 3, '课表底边的一分钟积雪应可见');
            await page.clock.fastForward(250000);
            await capture('schedule');
            await checkScheduleGestures(page);
            await page.locator('#mobile-nav-more').tap();
            await page.locator('#more-appearance-trigger').tap();
            await toggle.tap();
            await canvas.waitFor({ state: 'detached' });
            assert.equal(await balls(page).count(), 0, '禁用特效后应清除雪球');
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
            await dragWithMouse(page, canvas, floor);
            await page.emulateMedia({ reducedMotion: 'reduce' });
            await canvas.waitFor({ state: 'detached' });
            assert.equal(await balls(page).count(), 0, '减少动态效果时必须清除雪球');
            await page.emulateMedia({ reducedMotion: 'no-preference' });
            await canvas.waitFor();
            await page.clock.fastForward(310000);
            await rollWithMouse(page, floor, 460);
            await page.evaluate(() => window.URP.auth.openLogin());
            await page.locator('#login-modal.active').waitFor();
            await page.clock.fastForward(800);
            assert.equal(await balls(page).count(), 0, '返回登录页应清除雪球');
            const reset = await sample(canvas, floor);
            assert.ok(reset.average < 2 && !reset.red, '登录页不应继承上一会话的积雪和雪人');
            await page.reload();
            await page.locator('#page-home').waitFor();
            await page.locator('.appearance-trigger-header').click();
            await page.locator('.appearance-snow-reset').click();
            await canvas.waitFor({ state: 'detached' });
            assert.equal(await toggle.isChecked(), false);
            assert.equal(await page.evaluate(() => localStorage.getItem('urp_ui_snow')), null);
        }
        assert.deepEqual(errors, []);
        console.log('PASS', browser.browserType().name(), mobile
            ? '手机冬季默认、扫雪、切页保留、悬浮导航、课表与关闭' + (browser.browserType() === chromium ? '、竖滑、换周、滚大雪球与合成雪人' : '')
            : '桌面非冬季默认、渐进积雪、操作耗雪、滚大雪球、回弹、摔碎、撞墙落雪、键盘移动与减少动画');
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
