// No application server or real accounts. All requests, including imports, are intercepted.
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const { renderedIndex } = require('./browser_schedule_actions.cjs');
const root = path.resolve(__dirname, '..');
const deferred = ['lab', 'lab-report-pdf', 'lab-reports', 'course-selection', 'classrooms',
    'study-range', 'study-finder', 'study-results'].map(file => file + '.js');
const rooms = {
    date:'2026-10-21', today:'2026-10-21', period:1, first:'2026-09-07', last:'2027-02-28',
    periods:Array.from({length:10}, (_, i) => [500+i*60, 545+i*60]),
    total:0, campuses:['仙林校区'], default_campus:'仙林', buildings:{}, rooms:[],
};

async function check(browser) {
    const page = await browser.newPage({serviceWorkers:'block', reducedMotion:'reduce'});
    page.setDefaultTimeout(5000);
    const errors = [], requests = [];
    const count = name => requests.filter(item => item === name).length;
    const imports = () => requests.filter(item => deferred.includes(item));
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => {
        const { origin, pathname } = new URL(route.request().url());
        if (origin !== 'http://urp.test') return route.abort();
        if (pathname === '/') return route.fulfill({ contentType:'text/html', body:renderedIndex });
        if (pathname.startsWith('/static/')) {
            requests.push(path.basename(pathname));
            return route.fulfill({path:path.join(root, pathname)});
        }
        requests.push(pathname);
        const basic = {success:true, bound:true, username:'student', account:'student', announcements:[], event:null};
        const mock = {
            '/api/lab/status':{student_id:'student', password_bound:false},
            '/api/course_selection/overview':{data:{available:false, message:'选课暂未开放'}},
            '/api/classrooms':{data:rooms},
        };
        return route.fulfill({json:{...basic, ...mock[pathname]}});
    });
    const home = () => page.waitForFunction(() => window.URP?.store.getState().currentPage === 'home');
    await page.goto('http://urp.test/');
    await home();
    assert.deepEqual(imports(), []);
    assert.equal(await page.evaluate(() => {
        URP.lab.resetLabState();
        return typeof loadLabPage === 'function' && typeof URP.lab.initializeLab === 'function'
            && typeof submitSelectedCourses === 'function' && typeof URP.courseSelection.dropSelectedCourse === 'function'
            && gradesScoreClass('92') === 'score-high' && URP.grades.gradesScoreClass('59') === 'score-low';
    }), true);
    await page.evaluate(() => URP.store.setState({isGuestMode:true}));
    for (const name of ['lab', 'course-selection', 'classrooms']) {
        await page.evaluate(key => switchPage(key), name);
        await page.locator('#page-' + name + ' [data-page-access-gate] button').waitFor();
    }
    await page.evaluate(() => { URP.store.setState({isGuestMode:false}); switchPage('home'); });
    assert.deepEqual(imports(), []);

    // Hold a dependency while two visits share a single module fetch.
    let unblock;
    const gate = new Promise(resolve => { unblock = resolve; });
    await page.route('**/lab-reports.js*', async route => { await gate; await route.fallback(); });
    await Promise.all([
        page.waitForRequest('**/lab-reports.js*'),
        page.locator('#desktop-navigation [data-page="lab"]').click(),
    ]);
    await page.locator('#page-lab > .loading').waitFor();
    assert.ok(await page.locator('#page-lab .lab-wrap').isHidden());
    await page.evaluate(() => { void loadLabPage(); switchPage('home'); openHomeShortcut('lab'); });
    unblock();
    await page.locator('#lab-connection').waitFor();
    assert.equal(count('/api/lab/status'), 1);
    assert.equal(await page.evaluate(() => document.activeElement === document.querySelector('#page-lab h2')), true);
    assert.deepEqual(imports().sort(), deferred.slice(0, 3).sort());

    // Changing identity while an import is in flight invalidates the mount.
    let resume;
    const held = new Promise(resolve => { resume = resolve; });
    await page.route('**/course-selection.js*', async route => { await held; await route.fallback(); });
    await page.evaluate(() => switchPage('home'));
    await Promise.all([
        page.waitForRequest('**/course-selection.js*'),
        page.locator('.home-feature-grid button', {hasText:'网上选课'}).click(),
    ]);
    await page.evaluate(() => URP.store.setState({currentUsername:'other'}));
    resume();
    await page.locator('#page-course-selection > .error-message').filter({hasText:'账号已切换'}).waitFor();
    assert.equal(count('/api/course_selection/overview'), 0);
    await page.evaluate(() => { URP.store.setState({currentUsername:'student'}); switchPage('course-selection'); });
    await page.locator('#cs-feedback').getByText('选课暂未开放').waitFor();
    assert.equal(count('/api/course_selection/overview'), 1);

    await page.setViewportSize({width:390, height:844});
    await page.locator('#mobile-nav-more').click();
    await page.locator('#page-more .more-feature', {hasText:'空教室查询'}).click();
    await page.locator('#page-classrooms [data-mode=weekly]').click();
    await page.locator('.finder:not([inert]) [name="period"]').waitFor();
    assert.equal(count('/api/classrooms'), 1);
    await page.evaluate(() => { switchPage('home'); switchPage('classrooms'); });
    await page.locator('.study-controls:not([inert]) #study-period').waitFor();
    assert.equal(count('/api/classrooms'), 2);
    assert.deepEqual(imports().sort(), [...deferred].sort());

    // A failed child import may stay in the browser's module map until reload.
    await page.reload();
    await home();
    await page.route('**/lab-reports.js*', route => route.abort(), {times:1});
    await page.evaluate(() => switchPage('lab'));
    await page.locator('#page-lab').getByRole('button', {name:'重新加载网页'}).click();
    await home();
    await page.evaluate(() => switchPage('lab'));
    await page.locator('#lab-connection').waitFor();
    assert.equal(count('/api/lab/status'), 2);

    // A tab opened before the report switch shipped can fetch the newer lazy module.
    // The old document has the status nav, but no kind picker or filter wrapper.
    await page.reload();
    await home();
    await page.evaluate(() => {
        const tabs = document.getElementById('lab-tabs');
        tabs.closest('.lx-filters').replaceWith(tabs);
        switchPage('lab');
    });
    await page.locator('#lab-connection').waitFor();
    await page.locator('#lab-query:enabled').waitFor();
    assert.equal(count('/api/lab/status'), 3);
    await page.evaluate(() => { switchPage('home'); switchPage('lab'); });
    await page.locator('#lab-query:enabled').waitFor();
    assert.equal(count('/api/lab/status'), 4);
    assert.equal(await page.locator('#lab-kinds').count(), 1);
    assert.deepEqual(errors, []);
}

(async () => {
    const browser = await chromium.launch({headless:true});
    try {
        await check(browser);
        console.log('PASS: deferred imports, account and navigation guards, focus, entry points and reload');
    } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
