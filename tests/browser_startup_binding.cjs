// 只使用拦截的页面与接口。延迟脚本，验证首屏并行加载、换号及恢复。
const assert = require('node:assert/strict');
const path = require('node:path');
const playwright = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {renderedIndex} = require('./browser_schedule_actions.cjs');
const root = path.resolve(__dirname,'..');

async function check(browser, scenario) {
    const page = await browser.newPage({serviceWorkers:'block', viewport:{width:1360,height:860},
        reducedMotion:'reduce'});
    page.setDefaultTimeout(5500);
    const errors = [], requests = [], bindings = [], gates = new Map();
    page.on('pageerror', e=>errors.push(e.message));
    const hold = file => {
        const work = Promise.withResolvers();
        gates.set(file,work.promise);
        return work.resolve;
    };
    const lateApi = scenario === 'slow-api-script';
    const prerender = scenario === 'prerender';
    const unblock = hold(lateApi ? 'api.js' : 'main.js');
    let broken = scenario === 'script-error';
    await page.addInitScript(prerender => {
        if (prerender) Object.defineProperty(document,'prerendering',{value:true,configurable:true});
        localStorage.setItem('device_id','initial');
        localStorage.setItem('urp_miniapp_notice_dismissed_v1','1');
    },prerender);
    await page.route('**/*', async route => {
        const req = route.request(), url = new URL(req.url()), pathname = url.pathname;
        if (url.origin !== 'http://urp.test') return route.abort();
        if (pathname === '/') return route.fulfill({contentType:'text/html',body:renderedIndex});
        if (pathname.startsWith('/static/')) {
            const file = path.basename(pathname);
            requests.push(file);
            if (file === 'api.js' && broken) {
                broken = false;
                return route.abort();
            }
            await gates.get(file);
            return route.fulfill({path:path.join(root,pathname)});
        }
        requests.push(pathname);
        const data = {success:true,announcements:[],data:{},event:{upcoming:[],upcoming_exams:[]}};
        if (pathname === '/api/check_bind') {
            bindings.push(req.headers()['x-device-id']);
            if (scenario === 'offline') return route.abort('connectionfailed');
            if (scenario === 'guest') return route.fulfill({json:{success:true,bound:false}});
            if (scenario === 'expired') Object.assign(data,{temporary:true,expires_at:1});
            Object.assign(data,{bound:true,username:bindings.length === 1 ? 'first' : 'new'});
        }
        if (pathname === '/api/announcements') {
            data.announcement_summary = {success:true,unread_count:0,preview:null};
        }
        if (pathname === '/api/schedule') {
            Object.assign(data, {account:'first',data:{semester_start:'2026-09-07',schedule:{},exams:[]}});
        }
        return route.fulfill({json:data});
    });
    const home = () => page.waitForFunction(()=>window.URP?.store.getState().currentPage === 'home');
    const apiRequested = lateApi && page.waitForRequest('**/static/js/api.js');
    const checkFinished = !lateApi && !prerender && !broken && page.waitForEvent(
        scenario === 'offline' ? 'requestfailed' : 'requestfinished',
        req => new URL(req.url()).pathname === '/api/check_bind');
    try {
        await page.goto('http://urp.test/', {waitUntil:'commit'});
        if (lateApi) {
            await apiRequested;
            assert.equal(bindings.length,0);
        } else if (checkFinished) {
            // 挂起 main.js 时直接观察网络事件，避免依赖内核何时发布 Resource Timing。
            await checkFinished;
            assert.equal(bindings.length,1);
            assert.ok(!requests.includes('/api/urgent_event'));
            if (scenario === 'new-device') await page.evaluate(()=>localStorage.setItem('device_id','new-device'));
            if (scenario === 'switch') await page.evaluate(()=>localStorage.setItem('urp_chat_session_change','new'));
        }
        unblock();
        await page.waitForLoadState('load');
        if (prerender) {
            assert.equal(bindings.length,0);
            await page.evaluate(()=>{
                Object.defineProperty(document,'prerendering',{value:false});
                document.dispatchEvent(new Event('prerenderingchange'));
            });
        }
        if (scenario === 'script-error') {
            const retry = page.locator('.login-pending button');
            await retry.waitFor();
            assert.equal(bindings.length,0);
            await retry.click();
        }
        const changed = ['new-device','switch'].includes(scenario);
        if (['guest','offline','expired'].includes(scenario)) {
            await page.locator('#login-modal').waitFor();
            assert.ok(!requests.includes('/api/urgent_event'));
            if (scenario==='expired') assert.match(await page.locator('#login-error').innerText(),/过期/);
        } else {
            await home();
            assert.equal(await page.locator('#sidebar-username').textContent(), changed ? 'new':'first');
            assert.equal(await page.locator('.login-pending').isVisible(),false);
        }
        const expected = ['initial'];
        if (changed || scenario === 'expired') expected.push(scenario === 'new-device' ? 'new-device' : 'initial');
        assert.deepEqual(bindings, expected);
        await page.waitForLoadState('networkidle');
        assert.equal(requests.filter(f=>f==='/api/announcements').length,1);
        if (scenario === 'bound') {
            const styles=['study-grid.css','study-range.css','schedule-grid.css','schedule-views.css',
                'schedule-exams.css','schedule-export.css'];
            assert.deepEqual(requests.filter(f=>styles.includes(f)),[]);
            const show = hold('schedule-views.css');
            const nav=page.locator('#desktop-navigation [data-page="schedule"]');
            await Promise.all([page.waitForRequest('**/schedule-views.css*'), nav.focus()]);
            assert.ok(!requests.includes('/api/schedule'));
            await nav.press('Enter');
            await page.locator('#page-schedule > .loading').waitFor();
            assert.ok(await page.locator('.schedule-workbench').isHidden());
            await page.evaluate(()=>switchPage('home'));
            show();
            await page.waitForLoadState('networkidle');
            assert.ok(!requests.includes('/api/schedule'));
            await Promise.all([page.waitForResponse('**/api/schedule'), nav.click()]);
            for (const style of styles) assert.equal(requests.filter(f=>f===style).length,1,style);
        }
        assert.deepEqual(errors,[]);
    } finally {
        unblock();
        if (checkFinished) await checkFinished.catch(()=>{});
        await page.close();
    }
}

(async()=>{
    const engine=process.env.BROWSER || 'chromium';
    const browser=await playwright[engine].launch({headless:true,
        executablePath:engine==='webkit'?process.env.WEBKIT_EXECUTABLE:undefined});
    try {
        for(const scenario of ['bound','switch','new-device','guest','slow-api-script','script-error','offline','expired','prerender']) {
            await check(browser,scenario);
            console.log('PASS',engine,scenario);
        }
    } finally { await browser.close(); }
})().catch(error=>{console.error(error);process.exitCode=1;});
