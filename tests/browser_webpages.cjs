// 真实模板、上传、发布和读取。只在回环地址启动测试蓝图，使用临时 SQLite 和模拟登录。
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const path = require('node:path');
const { createInterface } = require('node:readline');
const playwright = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
const engine = process.env.BROWSER || 'chromium';

async function withSite(check) {
    const server = spawn(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-u', '-c', `
import logging, os, sys, threading
from flask import render_template
from werkzeug.serving import make_server
from tests.test_webpages import WebpageTests
from auth import require_admin

case = WebpageTests()
try:
    case.setUp()
    app = case.app
    app.root_path = os.getcwd()
    app.jinja_env.globals['static_versioned'] = lambda filename: '/static/' + filename
    app.add_url_rule('/', 'index', lambda: render_template('index.html', ad={'enabled': False}))
    app.add_url_rule('/admin', 'admin', lambda: render_template('admin.html'))
    app.add_url_rule('/api/admin/auth', 'auth', require_admin(lambda: {'success': True}))
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    with make_server('127.0.0.1', 0, app, threaded=True) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        print('http://127.0.0.1:' + str(httpd.server_port))
        sys.stdin.read()
        httpd.shutdown()
finally:
    case.doCleanups()
`], {cwd:root, stdio:['pipe','pipe','inherit']});
    const finished = once(server, 'exit');
    const lines = createInterface({input:server.stdout});
    try {
        const [origin] = await Promise.race([once(lines, 'line'), finished]);
        assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/);
        await check(origin);
    } finally {
        lines.close();
        server.stdin.end();
        await finished;
    }
}

const sample = `<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>颜色选择</title>
<script type="application/json">{"result":"你选中了银杏叶"}</script>
<style>
    body { margin:0; background:#edf5ef; display:grid; min-height:100dvh; place-items:center;
           color:#153e31; text-align:center; font:16px system-ui; }
    button { color:white; background:#246348; font:inherit; padding:12px 32px; border:0; border-radius:12px; }
    h1 { font-size:28px; }
</style></head>
<body><form><h1>选一片叶子</h1><p id="result">点击下方按钮查看结果</p><button>查看结果</button></form>
<script>
    document.querySelector('form').onsubmit = event => {
        event.preventDefault();
        document.querySelector('p').textContent = JSON.parse(document.scripts[0].textContent).result;
    };
</script></body></html>`;
const file = (html, name = '颜色选择.html') => ({name, mimeType:'text/html', buffer:Buffer.from(html)});

async function checkCategories(admin, page, field, paths, capture) {
    await admin.setViewportSize({width:1280, height:840});
    await page.setViewportSize({width:1280, height:820});
    await page.emulateMedia({colorScheme:'light'});
    const examples = [
        ['other', '其他', '社团活动日历', '本月的校园活动与开放日。'],
        ['tool', '实用工具', '专注计时器', '自选时长，安排自习和休息。'],
        ['quiz', '趣味测试', '自习选座小测', '回答三个问题，挑一个适合你的自习座位。'],
        ['game', '小游戏', '方块接力', '看看能连续接住多少个方块。'],
        ['scenery', '观景', '湖畔日落', '在湖边看天空从金黄变成淡紫。'],
        ['scenery', '观景', '林间听雨', '看看雨滴落在树叶上的样子。'],
    ];
    const adminRow = name => field('list').locator('tbody tr').filter({hasText:name});
    const rowAction = (title, name) => adminRow(title).getByRole('button', {name, exact:true});
    for (const [category, label, title, description] of examples) {
        await field('add').click();
        assert.equal(await field('category').inputValue(), '', '新建不得沿用上次分类');
        await field('category').selectOption(category);
        await field('file').setInputFiles(file('<h1>' + title + '</h1>', title + '.html'));
        await field('description').fill(description);
        assert.equal(await field('category').inputValue(), category);
        await field('submit').click();
        await adminRow(title).getByText(label, {exact:true}).waitFor();
        if (category === 'other') continue;
        await rowAction(title, '发布').click();
        await rowAction(title, '下架').waitFor();
    }
    const filters = page.locator('#webpages-filters');
    const filter = name => filters.getByRole('button', {name, exact:true});
    const rows = page.locator('#webpages-list button:visible');
    const refresh = page.locator('#webpages-refresh');
    const viewer = page.locator('#webpage-viewer');
    await refresh.click();
    await filters.waitFor();
    assert.deepEqual(await filters.locator('button').allTextContents(), ['全部','观景','小游戏','趣味测试','实用工具']);
    assert.equal(await rows.count(), 5);
    await rowAction('社团活动日历', '发布').click();
    await rowAction('社团活动日历', '下架').waitFor();
    await refresh.click();
    await filter('其他').waitFor();
    assert.equal(await rows.count(), 6);
    await capture(admin, 'category-admin');
    await capture(page, 'category-desktop');
    const reads = () => paths.filter(p => p.startsWith('/api/webpages')).length;
    // 切分类时可以继续看原列表，但不能取消刷新或掩盖失败。
    let releaseList;
    const listReady = new Promise(resolve => { releaseList = resolve; });
    await page.route('**/api/webpages', async route => {
        const response = await route.fetch();
        await listReady;
        await route.fulfill({response});
    }, {times:1});
    await Promise.all([page.waitForRequest('**/api/webpages'), refresh.click()]);
    await filter('小游戏').press('Enter');
    assert.equal(await rows.count(), 1);
    assert.ok(await refresh.isDisabled());
    releaseList();
    await page.locator('#webpages-refresh:enabled').waitFor();
    assert.ok(await filter('小游戏').evaluate(button => button === document.activeElement));
    assert.equal(await rows.count(), 1);
    await page.route('**/api/webpages', route => route.fulfill({
        status:503, json:{success:false, message:'刷新失败，请稍后重试。'},
    }), {times:1});
    await refresh.click();
    const retry = page.locator('#webpages-retry');
    await retry.waitFor();
    await filter('观景').click();
    assert.equal(await rows.count(), 2);
    assert.ok(await retry.isVisible());
    assert.match(await page.locator('#webpages-status').textContent(), /刷新失败/);
    await retry.click();
    await page.locator('#webpages-refresh:enabled').waitFor();
    assert.equal(await rows.count(), 2);
    assert.ok(await retry.isHidden());
    const before = reads();
    for (const [, name, title] of examples) {
        await filter(name).click();
        assert.equal(await filter(name).getAttribute('aria-pressed'), 'true');
        assert.equal(await rows.count(), name === '观景' ? 2 : 1);
        assert.ok(await rows.filter({hasText:title}).isVisible());
    }
    assert.equal(reads(), before, '切换分类不读取列表或网页正文');
    let releaseDetail;
    const detailReady = new Promise(resolve => { releaseDetail = resolve; });
    await page.route('**/api/webpages/*', async route => {
        await detailReady;
        await route.fulfill({json:{success:true,data:{title:'旧内容',html:'<h1>旧内容</h1>'}}});
    }, {times:1});
    await Promise.all([page.waitForRequest('**/api/webpages/*'), rows.first().click()]);
    await filter('小游戏').click();
    releaseDetail();
    await page.locator('#webpages-refresh:enabled').waitFor();
    await filter('观景').click();
    await rows.first().filter({hasText:'打开'}).waitFor();
    assert.equal(await viewer.isVisible(), false);
    await rows.filter({hasText:'湖畔日落'}).click();
    await page.frameLocator('#webpage-viewer iframe').getByText('湖畔日落').waitFor();
    await page.goBack();
    await viewer.waitFor({state:'hidden'});
    assert.equal(await filter('观景').getAttribute('aria-pressed'), 'true');
    assert.ok(await rows.filter({hasText:'湖畔日落'}).evaluate(button => button === document.activeElement));
    await refresh.click();
    await page.locator('#webpages-refresh:enabled').waitFor();
    assert.equal(await filter('观景').getAttribute('aria-pressed'), 'true');
    assert.equal(await rows.count(), 2);
    await filter('全部').click();
    for (const width of [390, 320, 360]) {
        await page.setViewportSize({width, height:844});
        await page.emulateMedia({colorScheme:width === 320 ? 'dark' : 'light'});
        await capture(page, 'category-' + width);
        assert.ok(await filters.locator('button').evaluateAll(buttons => buttons.every(b =>
            b.clientWidth >= 44 && b.clientHeight >= 44 && b.scrollWidth <= b.clientWidth + 1)));
    }
    await filter('小游戏').tap();
    await capture(page, 'category-game');
    await rowAction('方块接力', '编辑').click();
    assert.equal(await field('category').inputValue(), 'game');
    await field('category').selectOption('other');
    await field('submit').click();
    await adminRow('方块接力').getByText('其他', {exact:true}).waitFor();
    await rowAction('方块接力', '下架').waitFor();
    await refresh.click();
    await filter('小游戏').waitFor({state:'detached'});
    assert.equal(await filter('全部').getAttribute('aria-pressed'), 'true');
    assert.equal(await rows.count(), 6);
    await filter('其他').click();
    assert.equal(await rows.count(), 2);
    assert.ok(await rows.filter({hasText:'方块接力'}).isVisible());
}

async function check(origin) {
    const browser = await playwright[engine].launch({headless:true,
        executablePath:engine === 'webkit' ? process.env.WEBKIT_EXECUTABLE : undefined});
    try {
        const context = await browser.newContext({locale:'zh-CN', reducedMotion:'reduce', hasTouch:true});
        context.setDefaultTimeout(6500);
        const errors = [], paths = [];
        context.on('page', page => page.on('pageerror', e => errors.push(e.message)));
        await context.route('**/*', route => {
            const url = new URL(route.request().url());
            if (url.origin !== origin) return route.abort();
            paths.push(url.pathname);
            if (!url.pathname.startsWith('/api/') || /^\/api\/(admin\/)?webpages\b/.test(url.pathname)
                || url.pathname === '/api/admin/auth') return route.continue();
            return route.fulfill({json:{success:!url.pathname.startsWith('/api/admin/'), bound:true,
                account:'student', username:'student', announcements:[], event:null}});
        });
        const capture = async (page, name) => {
            assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), true, name);
            if (process.env.WEBPAGES_OUTPUT) await page.screenshot({
                path:path.join(process.env.WEBPAGES_OUTPUT, engine + '-' + name + '.png'), animations:'disabled'});
        };
        const admin = await context.newPage();
        await admin.goto(origin + '/admin');
        await admin.locator('#admin-key').fill('test-webpage-key');
        await admin.locator('#admin-login-form button[type=submit]').click();
        await admin.click('#tab-content-button');
        await admin.click('#tab-webpages-button');
        const field = key => admin.locator('#admin-webpage-' + key);
        const action = name => field('list').getByRole('button', {name, exact:true});
        await field('status').filter({hasText:'暂无网页'}).waitFor();
        await field('add').click();
        await field('file').setInputFiles(file(sample));
        assert.equal(await field('title').inputValue(), '颜色选择');
        await field('description').fill('点开试试，你会选到哪片叶子？');
        await field('submit').click();
        await field('message').filter({hasText:'分类'}).waitFor();
        assert.ok(await field('category').evaluate(el => el === document.activeElement));
        assert.deepEqual(await field('category').locator('option').allTextContents(),
            ['请选择分类','观景','小游戏','趣味测试','实用工具','其他']);
        await field('category').selectOption('quiz');
        assert.equal(await field('message').textContent(), '');
        const categoryRect = await field('category').boundingBox();
        const titleRect = await field('title').boundingBox();
        assert.ok(categoryRect.height >= 44 && Math.abs(categoryRect.y - titleRect.y) < 1);
        await capture(admin, 'upload');
        await field('submit').click();
        await action('预览').waitFor();
        await capture(admin, 'draft');
        await action('预览').click();
        const preview = admin.frameLocator('#admin-webpage-frame iframe');
        await preview.locator('button').click();
        assert.equal(await preview.locator('p').innerText(), '你选中了银杏叶');
        assert.equal(await field('preview-status').innerText(), '');
        await capture(admin, 'preview');
        await preview.locator('body').evaluate((body, origin) => {
            const image = new Image();
            image.src = origin + '/external-image.png';
            body.append(image);
        }, origin);
        await field('preview-status').filter({hasText:'未能加载或运行'}).waitFor();
        assert.equal(paths.includes('/external-image.png'), false);
        await field('back').click();
        assert.ok(await action('预览').evaluate(button => document.activeElement === button));
        assert.equal(await admin.locator('iframe').count(), 0);
        await action('预览').click();
        await preview.locator('body').evaluate(body => {
            const image = new Image();
            image.src = 'missing-local-image.png';
            body.append(image);
        });
        await field('preview-status').filter({hasText:'未能加载或运行'}).waitFor();
        await preview.locator('button').press('Escape');
        await action('预览').waitFor();

        const page = await context.newPage();
        await page.addInitScript(() => {
            if (window === window.top) localStorage.setItem('device_id', 'student-device');
        });
        await page.goto(origin);
        await page.locator('#page-home').waitFor();
        assert.equal(await page.locator('#page-home [data-page=webpages], #mobile-bottom-nav [data-page=webpages]').count(),0);
        await page.evaluate(() => { URP.store.setState({isGuestMode:true}); switchPage('webpages'); });
        await page.locator('#page-webpages [data-page-access-gate] button').waitFor();
        assert.ok(!paths.some(p => p === '/api/webpages' || p.endsWith('/webpages.js') || p.endsWith('/webpages.css')));
        await page.evaluate(() => { URP.store.setState({isGuestMode:false}); switchPage('home'); });
        await page.click('#desktop-nav-more summary');
        let allowStyle;
        const styleReady = new Promise(resolve => { allowStyle = resolve; });
        await page.route('**/webpages.css*', async route => {
            await styleReady;
            await route.fulfill({path:path.join(root, 'static/css/webpages.css')});
        }, {times:1});
        await page.click('#desktop-nav-more [data-page=webpages]');
        await page.locator('#page-webpages > .loading').waitFor();
        assert.equal(await page.locator('#webpages-refresh').isVisible(), false);
        assert.equal(paths.includes('/api/webpages'), false);
        allowStyle();
        await page.locator('#desktop-nav-more.has-active-child').waitFor();
        const status = page.locator('#webpages-status');
        const open = page.locator('#webpages-list button');
        const refresh = page.locator('#webpages-refresh');
        const home = page.locator('.webpage-home');
        const viewer = page.locator('#webpage-viewer');
        const frame = page.frameLocator('#webpage-viewer iframe');
        await status.filter({hasText:'暂时没有'}).waitFor();
        await action('发布').click();
        await action('下架').waitFor();
        await capture(admin, 'published');
        await page.route('**/api/webpages', route => route.fulfill({
            status:503, json:{success:false, message:'暂时无法读取网页列表。'},
        }), {times:1});
        await refresh.click();
        await status.filter({hasText:'暂时无法读取'}).waitFor();
        await page.locator('#webpages-retry').click();
        await open.waitFor();
        assert.match(await open.innerText(), /颜色选择/);
        assert.equal(await open.locator('.webpages-category').innerText(), '趣味测试');
        assert.equal(await page.locator('#webpages-filters').isVisible(), false);
        await capture(page, 'desktop-list');
        await open.click();
        await frame.locator('button').click();
        assert.equal(await frame.locator('p').innerText(), '你选中了银杏叶');
        assert.equal(await page.title(), '颜色选择');
        const verifyFrame = async () => {
            const bounds = await page.locator('#webpage-viewer iframe').boundingBox();
            assert.deepEqual(bounds, {x:0, y:0, ...page.viewportSize()});
            assert.equal(await frame.locator('body').evaluate(() => window.origin), 'null');
            assert.equal(await frame.locator('body').evaluate(() => document.referrer), '');
            assert.equal(await page.locator('#webpage-viewer iframe').getAttribute('sandbox'), 'allow-scripts allow-forms');
        };
        await verifyFrame();
        const isolation = await frame.locator('body').evaluate(async (_, origin) => {
            let storage;
            try { storage = localStorage.length; } catch (error) { storage = error.name; }
            const network = await fetch(origin + '/webpage-probe').then(() => true, () => false);
            return {storage, network};
        }, origin);
        assert.deepEqual(isolation, {storage:'SecurityError', network:false});
        assert.equal(paths.includes('/webpage-probe'), false);
        await capture(page, 'desktop-viewer');
        await page.goBack();
        await viewer.waitFor({state:'hidden'});
        assert.ok(await open.evaluate(el => el === document.activeElement));
        assert.equal(await viewer.locator('iframe').count(), 0);
        await page.goForward();
        await frame.locator('button').waitFor();
        await frame.locator('body').evaluate(() => location.hash = 'result');
        await home.click();
        await page.locator('#page-home.active').waitFor();
        assert.equal(await viewer.locator('iframe').count(), 0);

        await page.setViewportSize({width:390,height:844});
        await page.locator('#mobile-nav-more').tap();
        const more = page.locator('#page-more .mh-access [data-page=webpages]');
        await more.waitFor();
        await capture(page, 'mobile-more');
        await more.tap();
        await open.waitFor();
        assert.equal(await page.locator('#mobile-nav-more').getAttribute('aria-current'), 'true');
        await capture(page, 'mobile-list');
        await open.tap();
        await frame.locator('button').tap();
        await page.keyboard.press('Escape');
        await viewer.waitFor({state:'hidden'});
        assert.ok(await open.evaluate(el => el === document.activeElement));
        await open.click();
        await frame.locator('button').waitFor();
        await verifyFrame();
        await capture(page, 'mobile-viewer');
        const before = await home.boundingBox();
        await page.mouse.move(before.x + 15, before.y + 15);
        await page.mouse.down();
        await page.mouse.move(320, 780, {steps:10});
        await page.mouse.up();
        assert.ok((await home.boundingBox()).y > 700);
        await home.tap();
        await page.locator('#page-home.active').waitFor();

        await admin.setViewportSize({width:320,height:650});
        await action('编辑').click();
        await field('title').fill('<b>标题</b>' + '测'.repeat(45));
        await field('description').fill('<em>简介</em>' + '长内容'.repeat(60));
        await capture(admin, 'mobile-form');
        await field('submit').click();
        await action('下架').waitFor();
        await field('list').getByText(/<b>标题/).waitFor();
        await capture(admin, 'admin-mobile-list');
        await page.setViewportSize({width:320,height:640});
        await page.emulateMedia({colorScheme:'dark'});
        await page.locator('#mobile-nav-more').click();
        await more.click();
        await open.waitFor();
        assert.equal(await open.locator('b,em').count(), 0);
        assert.match(await open.innerText(), /<b>标题/);
        await capture(page, 'long-list');
        await open.click();
        await frame.locator('button').waitFor();
        assert.equal(await frame.locator('body').evaluate(() => matchMedia('(prefers-color-scheme: dark)').matches), true);
        await home.press('Escape');
        await viewer.waitFor({state:'hidden'});
        const markers = [];
        for (let attempt = 0; attempt < 2; ++attempt) {
            await open.click();
            await frame.locator('button').waitFor();
            markers.push(await page.evaluate(() => history.state.webpage));
            await frame.locator('body').evaluate(() => location.hash = 'result');
            await home.tap();
            await page.locator('#mobile-nav-more').tap();
            await more.tap();
            await open.waitFor();
        }
        assert.notEqual(markers[0], markers[1]);

        // 在途详情不应在换号后重新显示或执行，已经打开的 iframe 也必须随离页销毁。
        let release;
        const gate = new Promise(resolve => { release = resolve; });
        await page.route('**/api/webpages/1', async route => {
            await gate;
            await route.fulfill({json:{success:true,data:{id:1,title:'过期响应',html:sample}}});
        }, {times:1});
        await Promise.all([page.waitForRequest('**/api/webpages/1'), open.click()]);
        await page.evaluate(() => URP.store.setState({currentUsername:'other'}));
        release();
        await status.filter({hasText:'账号已切换'}).waitFor();
        assert.equal(await viewer.locator('iframe').count(), 0);
        await page.evaluate(() => { URP.store.setState({currentUsername:'student'}); switchPage('webpages'); });
        await open.click();
        await frame.locator('button').waitFor();
        await page.evaluate(() => switchPage('webpages'));
        await open.waitFor();
        assert.equal(await viewer.locator('iframe').count(), 0);
        await action('下架').click();
        await action('发布').waitFor();
        await open.click();
        await status.filter({hasText:'下架'}).waitFor();
        assert.equal(await viewer.isVisible(), false);
        await refresh.click();
        await status.filter({hasText:'暂时没有'}).waitFor();
        await action('删除').click();
        await admin.keyboard.press('Escape');
        await field('modal').waitFor({state:'hidden'});
        await action('删除').click();
        await field('submit').click();
        await field('status').filter({hasText:'暂无网页'}).waitFor();
        await checkCategories(admin, page, field, paths, capture);
        assert.deepEqual(errors, []);
        console.log('PASS', engine, '分类上传、编辑、筛选、预览、发布、全窗口打开、返回、移动端、下架及删除');
    } finally {
        await browser.close();
    }
}

withSite(check).catch(error => { console.error(error); process.exitCode = 1; });
