// 使用真实模板及浏览器模块，只向本机响应替身提交。覆盖选退课的异常和核对路径。
const assert = require('node:assert/strict');
const path = require('node:path');
const playwright = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {renderedIndex} = require('./browser_schedule_actions.cjs');
const root = path.resolve(__dirname, '..');
const item = {course_id:'AA', course_name:'测试课程', course_seq:'02', kc_id:'AA_02', selectable:true,
    droppable:true, drop_href:'xkAction.do?actionType=10&kcId=AA', schedules:[], extra:{}};
const selected = {verified:true, total_count:1, sections:[{title:'选中课程', courses:[item]}]};
const list = {available:true, courses:[item], submit:{pre_action_type:'2', action_type:'9'},
    pagination:{current_page:1, total_pages:2, action_type:'2', can_jump:true},
    filter_form:{fields:[{name:'kch', label:'课程号', type:'text', value:''}]}};

async function check(browser, width, colorScheme) {
    const page = await browser.newPage({viewport:{width,height:870}, colorScheme,
        reducedMotion:'reduce', serviceWorkers:'block'});
    page.setDefaultTimeout(5500);
    const errors = [], writes = [];
    let reads = 0;
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => localStorage.setItem('urp_miniapp_notice_dismissed_v1','1'));
    await page.route('**/*', route => {
        const request = route.request(), url = new URL(request.url()), endpoint = url.pathname;
        if (url.origin !== 'http://urp.test') return route.abort();
        if (endpoint === '/') return route.fulfill({contentType:'text/html', body:renderedIndex});
        if (endpoint.startsWith('/static/')) return route.fulfill({path:path.join(root, endpoint)});
        const reply = (data, status=200) => route.fulfill({json:data, status});
        if (endpoint.startsWith('/api/course_selection/')) {
            assert.equal(request.headers()['x-academic-account'], 'student');
            const action = endpoint.split('/').at(-1);
            if (action === 'overview') return reply({success:true, data:list});
            if (action === 'filter') {
                const {page:current, form_values:fields} = request.postDataJSON();
                assert.equal(fields.kch, 'AA');
                return reply({success:true, data:{...list,pagination:{...list.pagination,current_page:current || 1}}});
            }
            if (action === 'selected') {
                if (++reads === 1) return reply({success:false,message:'已选课程暂不可用'});
                return reply({success:true,data:selected});
            }
            writes.push(request.postDataJSON());
            if (action === 'submit') return reply({success:false,message:'服务器错误，请稍后重试'}, 500);
            if (action === 'drop') return route.abort('connectionreset');
        }
        return reply({success:true, bound:true, username:'student', account:'student', announcements:[],
            data:{is_member:true,member_type:'basic'}, event:{upcoming:[], upcoming_exams:[], current_week:7}});
    });
    await page.goto('http://urp.test/');
    await page.locator('.home-feature-card[onclick*="course-selection"]').click();
    const feedback = page.locator('#cs-feedback');
    await page.locator('#cs-server-filter > summary').click();
    await page.locator('#cs-server-filter-form input[name="kch"]').fill('AA');
    await page.getByRole('button',{name:'下一页',exact:true}).click();
    await page.waitForFunction(() => document.querySelector('#cs-pagination button:last-child').disabled
        && !document.querySelector('#cs-refresh-btn').disabled);
    await page.locator('#cs-course-list input[type="checkbox"]').check();
    await page.locator('#cs-submit-btn').click();
    await page.locator('#ui-confirm-confirm').click();
    await feedback.getByText(/核对/).first().waitFor();
    assert.equal(writes.length,1);
    assert.equal(writes[0].page,2);
    assert.equal(writes[0].form_values.kch,'AA');
    assert.equal(await page.locator('#cs-submit-btn').isDisabled(),true);
    await feedback.getByRole('button',{name:'查看已选课程'}).click();
    await feedback.getByText('已选课程暂不可用').waitFor();
    assert.equal(await page.locator('#cs-submit-btn').isDisabled(),true);
    await page.locator('#cs-refresh-btn').click();
    const drop = page.locator('#cs-selected-content .cs-drop-btn');
    await drop.click();
    await page.locator('#ui-confirm-confirm').click();
    await feedback.getByText(/核对/).first().waitFor();
    assert.equal(writes.length,2);
    assert.equal(writes[1].course_seq,'02');
    assert.equal(await drop.isDisabled(),true);
    await feedback.getByRole('button',{name:'刷新已选课程'}).click();
    await page.waitForFunction(() => !document.querySelector('#cs-selected-content .cs-drop-btn')?.disabled
        && !document.querySelector('#cs-refresh-btn').disabled);
    assert.equal(reads,3);
    assert.equal(writes.length,2);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth+1),true);
    assert.deepEqual(errors,[]);
    await page.close();
}

(async () => {
    const engine = process.env.BROWSER || 'chromium';
    const browser = await playwright[engine].launch({headless:true,
        executablePath:engine==='webkit' ? process.env.WEBKIT_EXECUTABLE : undefined});
    try {
        await check(browser,1360,'light');
        await check(browser,390,'dark');
        console.log(engine, '筛选翻页、选课异常、核对失败与恢复、课序号、退课断线防重通过');
    } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
