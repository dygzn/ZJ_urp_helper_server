// Offline smoke test for the production template and SPA. No Flask process or real accounts.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium, webkit } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { renderedIndex } = require('./browser_schedule_actions.cjs');
const root = path.resolve(__dirname, '..');
const date = '2026-10-20T09:40:00+08:00';
const paper = {
    id:3, title:'高等数学期末试题 A 卷', year:2024, course:'高等数学', published_at:date,
    size:236701, download_name:'高等数学期末试题 A 卷.pdf',
};
const long = {...paper, id:4, title:'<img src=X onerror=alert(1)>' + '长试卷名称'.repeat(14), course:'x'.repeat(60)};
const personal = ['pending','published','removed','rejected','withdrawn'].map((status, i) => ({
    ...paper, id:10+i, status, created_at:date, original_name:'filename'.repeat(20)+'.pdf',
    reason: i === 3 ? '<b>含学号，请脱敏</b>' : null,
}));
const pdf = {name:'期中试题.pdf', mimeType:'application/pdf', buffer:Buffer.from('%PDF-1.4\n%%EOF')};
const image = {name:'第1页.png', mimeType:'image/png',
    buffer:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII=', 'base64')};

async function check(browser) {
    const page = await browser.newPage({serviceWorkers:'block',reducedMotion:'reduce'});
    page.setDefaultTimeout(5000);
    const errors = [], imports = [], posts = [], requests = [];
    page.on('pageerror', e => errors.push(e.message));
    let fail = true, hold, brokenDownload = false, paused = false;
    await page.route('**/*', async route => {
        const req = route.request();
        const {origin,pathname,searchParams} = new URL(req.url());
        if (origin !== 'http://urp.test') return route.abort();
        // WebKit also routes in-memory Blob URLs used to decode selected images.
        if (req.url().startsWith('blob:')) return route.continue();
        if (pathname === '/') return route.fulfill({contentType:'text/html', body:renderedIndex});
        if (pathname.startsWith('/static/')) {
            imports.push(path.basename(pathname));
            return route.fulfill({path:path.join(root,pathname)});
        }
        const ok = data => route.fulfill({json:{success:true,data}});
        const error = message => route.fulfill({status:409,json:{success:false,message}});
        if (!pathname.startsWith('/api/papers')) {
            return route.fulfill({json:{success:true,username:'学生',bound:true,announcements:[],event:null}});
        }
        requests.push(req);
        if (req.method() === 'POST') {
            posts.push(req);
            if (hold) await hold;
            if (fail) return error('请勿重复上传 <b>文件</b>');
            return ok(null);
        }
        if (pathname.endsWith('/download')) {
            if (brokenDownload) return error('已撤回');
            return route.fulfill({contentType:'application/pdf',body:pdf.buffer,
                headers:{'Content-Disposition':"attachment; filename=paper.pdf; filename*=UTF-8''"+encodeURIComponent('更名后的试卷.pdf')}});
        }
        const number = Number(searchParams.get('page'));
        const q = searchParams.get('q');
        if (q === '慢请求') await hold;
        if (fail) return error('读取失败');
        const items = pathname.endsWith('/mine') ? personal : q ? [] : number === 1 ? [paper,long] : [long];
        return ok({items,total:pathname.endsWith('/mine') || q ? items.length : 13,page:number,page_size:12,
            upload_paused:paused});
    });
    const el = name => page.locator('#papers-' + name);
    const row = el('list').locator('li').first();
    const click = name => el(name).click();
    const capture = async name => {
        if (process.env.PAPERS_OUTPUT) await page.screenshot({path:path.join(process.env.PAPERS_OUTPUT, name+'.png')});
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
        const overflow = await page.locator('.papers button,.papers-modal button,.papers-panel,.papers-form,.papers-fields,.papers-list li').evaluateAll(nodes =>
            nodes.filter(n => n.getClientRects().length && (n.scrollWidth > n.clientWidth+1 || n.getBoundingClientRect().height < 43)).map(n => n.id || n.className));
        assert.deepEqual(overflow, []);
    };
    const focus = async name => assert.equal(await el(name).evaluate(node => node === document.activeElement), true, name);
    const enter = async () => {
        await page.locator('#desktop-nav-more summary').click();
        await page.locator('#desktop-nav-more [data-page="papers"]').click();
        await page.locator('#desktop-nav-more.has-active-child').waitFor();
    };
    await page.goto('http://urp.test/');
    await page.locator('#page-home').waitFor();
    await page.evaluate(() => { URP.store.setState({isGuestMode:true}); switchPage('papers'); });
    await page.locator('#page-papers [data-page-access-gate] button').waitFor();
    await page.evaluate(() => { URP.store.setState({isGuestMode:false}); switchPage('home'); });
    assert.equal(imports.includes('papers.js'), false);
    assert.equal(requests.length, 0);
    await page.locator('#page-home .home-feature-card').filter({hasText:'试卷共享'}).click();
    await el('retry').waitFor();
    assert.equal(await el('status').innerText(),'读取失败');
    await focus('heading');
    fail = false;
    await click('retry');
    await row.waitFor();
    await page.locator('#desktop-navigation [data-page="home"]').click();
    await enter();
    await row.waitFor();
    assert.equal(await el('list').locator('img').count(),0);
    const layers = await page.evaluate(() => {
        const sheet = Array.from(document.styleSheets).find(item => item.href?.endsWith('/papers.css'));
        return Array.from(sheet.cssRules, rule => rule.name);
    });
    assert.deepEqual(layers,['components.workspace','components.appearance','utilities']);
    await capture('papers-desktop');
    paused = true;
    await click('refresh');
    await el('paused').waitFor();
    assert.ok(await el('upload').isDisabled());
    assert.ok(await row.getByText('下载').isEnabled());
    paused = false;
    await click('refresh');
    await el('paused').waitFor({state:'hidden'});
    assert.ok(await el('upload').isEnabled());
    await click('next');
    await page.getByText('2 / 2').waitFor();
    assert.equal(await el('next').isDisabled(),true);
    await click('prev');
    await page.getByText('1 / 2').waitFor();
    await el('query').fill('期末 & 2019');
    await el('query').press('Enter');
    await el('status').filter({hasText:'没有找到'}).waitFor();
    assert.equal(new URL(requests.at(-1).url()).searchParams.get('q'),'期末 & 2019');
    await el('query').fill('');
    await row.waitFor();
    const [download] = await Promise.all([page.waitForEvent('download'),row.getByText('下载').click()]);
    assert.equal(download.suggestedFilename(),'更名后的试卷.pdf');
    brokenDownload = true;
    await row.getByText('下载').click();
    await row.getByText('已撤回').waitFor();
    await row.getByText('举报').click();
    await el('reason').fill('  ');
    await click('submit');
    await focus('reason');
    await el('reason').fill(' 含姓名 ');
    await click('submit');
    await el('modal').waitFor({state:'hidden'});
    await row.getByText('已向管理员提交举报。').waitFor();
    assert.equal(await row.getByText('举报',{exact:true}).evaluate(n => n === document.activeElement),true);
    assert.equal(posts.at(-1).url(),'http://urp.test/api/papers/3/report');
    assert.deepEqual(posts.at(-1).postDataJSON(),{reason:'含姓名'});
    await click('upload');
    await focus('close');
    await page.keyboard.press('Shift+Tab');
    await focus('cancel');
    await page.keyboard.press('Tab');
    await focus('close');
    await capture('papers-upload');
    await page.keyboard.press('Escape');
    await focus('upload');
    await click('upload');
    await page.mouse.click(8,8);
    await focus('upload');
    await click('upload');
    await el('file').setInputFiles([pdf,image]);
    await el('file-status').filter({hasText:'不能混用'}).waitFor();
    await el('file').setInputFiles({...pdf,buffer:Buffer.from('<html>')});
    await el('file-status').filter({hasText:'有效的 PDF'}).waitFor();
    await el('file').setInputFiles(pdf);
    await el('file-status').filter({hasText:pdf.name}).waitFor();
    assert.match(await el('file-status').innerText(), /1 KB$/);
    assert.equal(await el('title').inputValue(),'期中试题');
    await el('course').fill(' 计算机组成原理 ');
    await el('year').fill('1899');
    const before = posts.length;
    await click('submit');
    await focus('confirmed');
    await el('confirmed').check();
    await click('submit');
    await focus('year');
    assert.equal(posts.length,before);
    await el('title').fill(' 期中 A 卷.pdf ');
    await el('year').fill('2024');
    fail = true;
    await click('submit');
    await el('message').filter({hasText:'请勿重复上传'}).waitFor();
    assert.equal(await el('message').locator('b').count(),0);
    assert.equal(await el('title').inputValue(),' 期中 A 卷.pdf ');
    fail = false;
    let release;
    hold = new Promise(resolve => {release = resolve;});
    await click('submit');
    assert.ok(await el('submit').isDisabled());
    await page.keyboard.press('Escape');
    assert.ok(await el('modal').isVisible());
    release();
    await el('modal').waitFor({state:'hidden'});
    await row.getByText('待审核').waitFor();
    assert.equal(posts.length, before+2);
    const upload = async () => new Response(posts.at(-1).postDataBuffer(),{
        headers:{'Content-Type':posts.at(-1).headers()['content-type']},
    }).formData();
    const body = await upload();
    assert.equal(body.get('title'),'期中 A 卷');
    assert.equal(body.get('course'),'计算机组成原理');
    assert.equal(body.get('year'),'2024');
    assert.equal(body.get('confirmed'),'1');
    assert.equal(body.get('file').name,pdf.name);
    assert.equal(await el('list').getByText('撤回',{exact:true}).count(),2);
    assert.equal(await el('list').locator('b').count(),0);
    await el('list').getByText('重新上传',{exact:true}).click();
    assert.equal(await el('course').inputValue(),paper.course);
    assert.equal(await el('title').inputValue(),paper.title);
    assert.equal(await el('year').inputValue(),String(paper.year));
    assert.equal(await el('confirmed').isChecked(),false);
    assert.equal(await el('submit').isDisabled(),true);
    await el('file').setInputFiles(pdf);
    await el('file-status').filter({hasText:pdf.name}).waitFor();
    assert.equal(await el('title').inputValue(),paper.title);
    assert.equal(await el('context').locator('b').count(),0);
    await click('cancel');
    await row.getByText('撤回').click();
    await focus('cancel');
    await click('cancel');
    assert.equal(await row.getByText('撤回',{exact:true}).evaluate(n => n === document.activeElement),true);
    assert.equal(posts.length,before+2);
    await row.getByText('撤回').click();
    await click('submit');
    await el('modal').waitFor({state:'hidden'});
    assert.equal(posts.at(-1).url(),'http://urp.test/api/papers/10/withdraw');
    assert.deepEqual(posts.at(-1).postDataJSON(),{});
    await page.setViewportSize({width:900,height:780});
    await page.locator('#menu-trigger').click();
    await page.locator('#sidebar [data-page="papers"]').click();
    await row.waitFor();
    await page.setViewportSize({width:320,height:650});
    await page.emulateMedia({colorScheme:'dark'});
    await page.locator('#mobile-nav-more').click();
    await page.locator('#page-more [data-page="papers"]').click();
    await row.waitFor();
    assert.equal(await page.locator('#mobile-nav-more').getAttribute('aria-current'),'true');
    await capture('papers-mobile');
    await click('mine');
    await row.getByText('待审核').waitFor();
    await capture('papers-mine');
    await click('upload');
    await capture('papers-mobile-upload');
    await el('file').setInputFiles([image,{...image,name:'第2页.png'}]);
    await el('check').waitFor();
    assert.match(await el('file-status').innerText(), /\d+ KB$/);
    const preview = await el('check').evaluate(async link => {
        const response = await fetch(link.href);
        return {name:link.download, pdf:await response.text()};
    });
    assert.match(preview.pdf,/^%PDF-1\.4[\s\S]*\/Count 2/);
    await el('course').fill('微积分');
    await el('confirmed').check();
    await click('submit');
    await el('modal').waitFor({state:'hidden'});
    const converted = (await upload()).get('file');
    assert.equal(converted.type,'application/pdf');
    assert.equal(converted.name,preview.name);
    // WebKit's route interception omits binary file bodies for multipart fields.
    if (!process.env.PAPERS_WEBKIT_EXECUTABLE) assert.equal(await converted.text(),preview.pdf);
    for (const theme of ['classic','glass','paper','garden','clay','workspace']) {
        await page.evaluate(value => {
            localStorage.setItem('urp_ui_template', value);
            window.dispatchEvent(new StorageEvent('storage',{key:'urp_ui_template'}));
        },theme);
        assert.equal(await page.locator('html').getAttribute('data-ui-template'),theme);
        for (const colorScheme of ['light','dark']) {
            await page.emulateMedia({colorScheme});
            const emphasis = node => {
                const css = getComputedStyle(node);
                return [css.boxShadow, css.borderColor];
            };
            assert.notDeepEqual(await el('mine').evaluate(emphasis), await el('public').evaluate(emphasis));
            await capture('papers-' + theme + '-' + colorScheme);
            await click('upload');
            await capture('papers-' + theme + '-' + colorScheme + '-modal');
            await click('close');
        }
    }
    hold = new Promise(resolve => {release = resolve;});
    await el('query').fill('慢请求');
    await Promise.all([page.waitForRequest(r => new URL(r.url()).searchParams.get('q') === '慢请求'),el('query').press('Enter')]);
    await el('status').getByText('正在读取试卷…').waitFor();
    await click('public');
    await row.waitFor();
    release();
    await click('mine');
    await row.getByText('待审核').waitFor();
    await click('upload');
    await el('file').setInputFiles(pdf);
    await el('file-status').filter({hasText:pdf.name}).waitFor();
    await page.evaluate(() => URP.store.setState({currentUsername:'other'}));
    await el('modal').waitFor({state:'hidden'});
    assert.equal(await el('title').inputValue(),'');
    assert.equal(await el('list').textContent(),'');
    assert.ok(requests.every(r => r.headers()['x-device-id'] && r.headers()['x-paper-account'] === encodeURIComponent('学生')));
    assert.deepEqual(errors,[]);
}

(async () => {
    const browser = process.env.PAPERS_WEBKIT_EXECUTABLE
        ? await webkit.launch({headless:true, executablePath:process.env.PAPERS_WEBKIT_EXECUTABLE})
        : await chromium.launch({headless:true});
    try {
        await check(browser);
        console.log('PASS: papers navigation, searches, PDFs, downloads, reports, withdrawal, stale requests and identity changes');
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
