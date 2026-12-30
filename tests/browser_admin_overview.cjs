// 真实模板、原生脚本和样式。只在内存返回固定的模拟快照，拒绝所有非测试域名和写入。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium, webkit } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'templates/admin.html'), 'utf8')
    .replace(/{{\s*static_versioned\('([^']+)'\)\s*}}/g, (_, file) => '/static/' + file);
const date = '2026-12-27', generated_at = date + 'T15:30:00+08:00';
const day = n => '2026-12-' + String(n).padStart(2,'0');
const samples = [12,16,15,18,20,14,24,16,23,19,28,17,22,21,18];
const daily = samples.map((count,i) => ({date:day(i+13),count}));
const grades = [[2026,1136,164],[2025,958,207],[2024,825,152],[2023,551,101],[null,12,1]];
const growth = {date, generated_at, total:3482,daily:[{date:'2026-10-15',count:3199}, ...daily],
    membership_rates:{grades:grades.map(([grade,users,members])=>({grade,users,members}))},
    membership_growth:{current:625,previous:610,baseline_date:'2026-12-20',rate:2.46,delta:15}};
const amounts = {amount:'72.00',after_rewards:'63.80',rewards:'3.00',commission:'5.20',orders:21,payers:19,first_payers:12,repeat_payers:7,unknown_payers:0,
    average:'3.43',basic:{orders:18,amount:'54.00'},advanced:{orders:3,amount:'18.00'}};
const summary = {date, generated_at, tasks:{feedback:1,reports:1,withdrawals:1,withdrawal_amount:'24.00',papers:2,reported_papers:1},
    payments:{today:amounts,week:{...amounts,amount:'486.00',orders:142,average:'3.42',payers:136,
            first_payers:80,repeat_payers:56,commission:'52.20',rewards:'13.00',after_rewards:'420.80'},
        month:{...amounts,amount:'1736.00',commission:'160.50',rewards:'55.00',after_rewards:'1520.50'},undated_orders:0,
        previous_week:{amount:'336.00',after_rewards:'310.00'},
        closed_week:{amount:'438.00',after_rewards:'378.00'},
        daily:daily.slice(0,14).map(({date},i)=>({date,amount:[18,60,36,39,57,60,66,24,45,54,90,75,51,99][i]+'.00',
            after_rewards:[16,49,34,38,54,56,63,21,40,45,78,63,45,86][i]+'.00'}))},
    membership_week:{expired:7,grants:3,revokes:1,grant_activations:2,paid_activations:21,active_revokes:1,delta:15}};
const results = {
    'users':growth,
    'overview':{data:summary},
    'activity/today':{data:{date,active_users:412,sources:{web:284,miniprogram:152,app:37,unknown:4},
        weekly:{active_users:1276,active_days:7},daily:daily.slice(0,14).map((d,i)=>({...d,count:i<3?null:d.count*47}))}},
    'members/expiry':{data:{active:628,expired:953,unbound:3,invalid:0,generated_at,
        durations:[7,30,90,180,365,null].map((max_days,i)=>({max_days,count:[42,83,168,180,122,33][i]})),
        months:[{month:'2026-12',count:26},{month:'2027-01',count:99},{month:'2027-02',count:503}]}},
    'feedback':{feedbacks:[
        {id:2,username:'B',content:'旧反馈',create_time:day(25),replies:[],needs_reply:false},
        {id:1,username:'A',content:'期末考试地点还没更新',create_time:day(24),needs_reply:true,
            replies:[{id:3,username:'A',create_time:generated_at,content:'请问有新消息吗？'}]}]},
    'withdrawals':{data:['pending','approved'].map((status,i)=>({id:i+1,username:'25•••••18',real_name:'模拟姓名',
        alipay_account:'account-for-offline-testing-only',amount:'24.00',available_after:'36.00',status,create_time:generated_at}))},
    'commission_stats':{data:{users:[],summary:{}}},
    'ad_stats':{data:{total_impressions:100,total_clicks:10,total_copies:2,total_dismissals:9,copy_usernames:['模拟账号'],
        daily:daily.slice(-14).map(({date},i)=>({date,impressions:2,clicks:1,copies:0,dismissals:i?0:1}))}},
    'advertisement':{data:{enabled:false,title:'校内活动'}},
    'wechat/bindings':{data:[{username:'25•••••18',bind_time:generated_at,openid:'offline'}],total:1,page:1},
    'members':{data:{username:'25•••••18',membership:null,user_exists:true,recent_orders:[{
        order_no:'SIMULATED-ORDER-12345678901234567890',amount:'3.00',member_type:'basic',status:'paid',pay_time:'2026-12-26T16:30:00Z',create_time:day(26)}]}},
    'chat/settings':{data:{sensitive_words:[],enabled:true,settings_version:1}},
    'config':{config:{semester_start:'2026-09-07'}},
    'announcements':{announcements:[]},
    'service-status':{data:{status_text:'空闲'}},
    'revenue_forecast':{data:{status:'ended',end_date:'2027-02-01'}},
};

async function check(browser, width, scheme, theme, full) {
    const height = width === 320 ? 640 : width === 390 ? 844 : 900;
    const context = await browser.newContext({colorScheme:scheme,viewport:{width,height},reducedMotion:'reduce',
        isMobile: width <= 430, hasTouch: width <= 430});
    try {
        const page = await context.newPage();
        const errors = [], requests = [];
        let offline = false, stress = false;
        page.setDefaultTimeout(15000);
        page.on('pageerror',e=>errors.push(e.message));
        await page.addInitScript(theme=>{
            localStorage.setItem('urp_ui_template',theme);
            sessionStorage.setItem('admin_key','demo');
        },theme);
        await page.route('**/*', route => {
            const req=route.request(), url=new URL(req.url());
            if(url.origin!=='https://admin.test') return route.abort();
            if(url.pathname==='/') return route.fulfill({contentType:'text/html',body:html});
            if(url.pathname.startsWith('/static/')) return route.fulfill({path:root+url.pathname});
            if(!url.pathname.startsWith('/api/admin/')) return route.abort();
            const key=url.pathname.slice(11);
            assert.equal(req.headers()['x-admin-key'],'demo');
            assert.equal(req.method(),'GET',key);
            requests.push(key);
            if(key==='activity/today') assert.equal(url.searchParams.get('history'),'1');
            if(key==='withdrawals') {
                const status=url.searchParams.get('status');
                assert.equal(status,requests.filter(name=>name==='withdrawals').length===1?'pending':'all');
                assert.equal(url.searchParams.get('page_size'),'20');
                assert.equal(url.searchParams.has('cursor'),false);
                const data=results.withdrawals.data.filter(r=>status==='all'||r.status===status);
                return route.fulfill({json:{success:true,data,total:data.length,cursor:'start',next:null,page_size:20}});
            }
            if(key==='papers') {
                const reported = width === 390;
                assert.equal(url.searchParams.get('status'),reported ? 'reported' : 'pending');
                return route.fulfill({json:{success:true,data:{items:[],page:1,page_size:12,total:0,
                    pending_count:reported ? 0 : 2,reported_count:1}}});
            }
            if(stress && key==='overview') {
                const edge=structuredClone(summary);
                edge.payments.today.amount='123456.78';
                edge.payments.today.after_rewards='-12345.67';
                edge.payments.daily[13].after_rewards='-3.00';
                edge.payments.closed_week.after_rewards='289.00';
                edge.tasks.papers=12345;
                edge.tasks.reported_papers=123;
                return route.fulfill({json:{success:true,data:edge}});
            }
            if(offline && key==='overview') return route.fulfill({status:503,json:{success:false}});
            if(width===390 && key==='overview') return route.fulfill({json:{success:true,data:{...summary,tasks:{...summary.tasks,papers:0}}}});
            if(key==='urp-routing') return route.fulfill({status:503,json:{success:false}});
            return route.fulfill({json:{success:true,...(results[key] || {data:{items:[],has_more:false}})}});
        });
        const shot=async name=>{
            if(!process.env.ADMIN_SHOTS) return;
            fs.mkdirSync(process.env.ADMIN_SHOTS,{recursive:true});
            await page.screenshot({path:path.join(process.env.ADMIN_SHOTS,`${width}-${theme}-${scheme}-${name}.png`),fullPage:width > 900,animations:'disabled'});
        };
        const fit=async name=>{
            const overflow=await page.evaluate(()=>({
                width:document.documentElement.scrollWidth-innerWidth,
                texts:[...document.querySelectorAll('.admin-main-nav button,.admin-views button,.today-stat,.overview-tasks button,.trend-legend,.grade-report-table,.report-heading,.section-header')].filter(n=>n.offsetWidth && n.scrollWidth>n.clientWidth+2).map(n=>n.outerHTML.slice(0,80))
            }));
            if(overflow.width>1 || overflow.texts.length) await shot('error-'+name);
            assert.deepEqual(overflow,{width:0,texts:[]},`${name} ${width} / ${theme} ${JSON.stringify(overflow)}`);
            assert.deepEqual(errors,[]);
        };
        const click=selector=>page.locator(selector).click();
        const open=async id=>{
            await click('#tab-'+id+'-button');
            await page.locator('#tab-'+id).waitFor();
        };
        const back=async id=>{
            await click('.tab-content.active .admin-return');
            await page.locator('#tab-users:not([aria-busy])').waitFor();
            assert.equal(await page.evaluate(()=>document.activeElement.dataset.openView),id);
        };
        await page.goto('https://admin.test/');
        await page.locator('#today-new-count').filter({hasText:'18'}).waitFor();
        await page.locator('#tab-users:not([aria-busy])').waitFor();
        assert.deepEqual(await page.locator('.tab-btn').evaluateAll(nodes=>nodes.map(b=>b.getAttribute('aria-label'))),
            ['概览','用户与会员','内容与互动','财务','系统设置']);
        assert.equal(await page.locator('.admin-main-nav .tab-btn:visible').count(),5);
        assert.equal(await page.locator('#today-paid-amount').textContent(),'¥72.00');
        assert.equal(await page.locator('#today-active-count').textContent(),'412');
        assert.equal(await page.locator('#today-after-amount').textContent(),'¥63.80');
        assert.match(await page.locator('#income-trend').innerText(),/多 ¥68.00/);
        assert.match(await page.locator('#users-list').innerText(),/多 27 人/);
        assert.deepEqual(requests.slice().sort(),['activity/today','auth','overview','users']);
        assert.equal(await page.locator('#task-papers').innerText(),width===390 ? '待审 0 份' : '待审 2 份');
        assert.equal(await page.locator('#task-reported-papers').innerText(),'举报 1 份');
        await fit('home'); await shot('home');
        if(width <= 900){
            const dock = await page.locator('#admin-nav').boundingBox();
            assert.equal(Math.round(dock.y+dock.height), height, '底栏应贴合视口');
            if (width===390) {
                const queue=await page.locator('.overview-tasks').boundingBox();
                assert.ok(queue.y+queue.height<=dock.y, '390px 首屏待办入口应完全可见');
            }
            await page.evaluate(()=>window.scrollTo(0,document.body.scrollHeight));
            const tasks=await page.locator('.overview-tasks').boundingBox();
            assert.ok(tasks.y+tasks.height<=dock.y+1,'末尾操作不能被导航遮挡');
            if (width > 760) await shot('income');
            await page.evaluate(()=>window.scrollTo(0,0));
        }
        const primary = await page.locator('.overview-metrics .today-stat').evaluateAll(metrics =>
            metrics.map(el=>({top:el.offsetTop,height:el.querySelector('dd').offsetHeight})));
        assert.equal(new Set(primary.map(entry=>entry.top)).size, width <= 760 ? 2 : 1);
        assert.ok(primary.every(entry=>entry.height < 47), '普通金额与账号数不应换行');
        if(width<=760) {
            assert.equal(await page.locator('.phone-series button[aria-pressed=true]').count(),1);
            assert.equal(await page.locator('#income-detail').isVisible(),false);
            await click('[data-revenue=after_rewards]');
            assert.equal(await page.locator('#audience-detail').isVisible(),false);
            await shot('income');
            await page.setViewportSize({width:1160,height:900});
            await page.locator('#audience-detail').waitFor();
            assert.equal(await page.locator('.panel-head .desk-switch [aria-pressed=true]').count(),2);
            await page.setViewportSize({width,height});
            await page.locator('.phone-series').waitFor();
            assert.equal(await page.locator('.phone-series [aria-pressed=true]').getAttribute('data-revenue'),'after_rewards');
        }
        const point=page.locator('#income-detail .plot-day').first();
        // 鼠标停在最后一天时，方向键仍应只显示当前焦点日的提示。
        if (width === 1440) await page.locator('#income-detail .plot-day').last().hover();
        await point.focus();
        await point.press('ArrowRight');
        await page.locator('#income-detail .plot-day:nth-child(2) .plot-tip').waitFor();
        assert.equal(await page.locator('#income-detail .plot-tip:visible').count(), 1);
        await shot('plot-tip');
        await page.keyboard.press('Escape');
        await page.locator('#income-detail .plot-day:nth-child(2) .plot-tip').waitFor({state:'hidden'});
        assert.equal(await page.locator('#income-detail .plot-tip:visible').count(), 0);
        await click('[data-revenue=amount]');
        assert.match(await page.locator('#income-trend').innerText(),/多 ¥102.00/);
        assert.match(await page.locator('#income-note').textContent(),/未扣返佣/);
        await click('[data-metric=growth]');
        await click('#users-list summary');await fit('daily');
        await click('#users-list summary');
        await click('[data-revenue=after_rewards]');
        assert.match(await page.locator('#income-note').textContent(),/已扣记账返佣/);
        await click('[data-metric=activity]');
        assert.match(await page.locator('#activity-history').innerHTML(), /未采集/);
        await fit('activity'); await shot('activity');
        assert.equal(requests.length,4);
        await open('accounts');await open('expiry');
        await page.locator('#tab-expiry:not([aria-busy])').waitFor();
        await fit('expiry');await shot('expiry');
        await page.locator('#expiry-view').selectOption('months');
        assert.match(await page.locator('#expiry-report').innerText(), /2027-01/);
        assert.match(await page.locator('#expiry-report').innerText(),/628/);
        await open('users');
        await page.locator('#tab-users:not([aria-busy])').waitFor();
        await click('[data-metric=growth]');
        if (width === 1440) await click('[data-revenue=amount]');
        await click('[data-open-view=grades]');
        await page.locator('#tab-grades:not([aria-busy])').waitFor();
        await page.locator('#grade-sort').selectOption('rate');
        assert.match(await page.locator('.grade-report-table tbody tr').first().innerText(),/2025/);
        await fit('grades'); await shot('grades');
        if (width === 1440) {
            await page.setViewportSize({width:390,height:844});
            await page.waitForFunction(() => document.querySelector('.phone-series').children.length === 4);
        }
        await back('grades');
        if (width === 1440) {
            await page.setViewportSize({width,height});
            await page.locator('#income-detail').waitFor();
            await click('[data-open-view=payments]');
            await page.setViewportSize({width:390,height:844});
            await page.waitForFunction(() => document.querySelector('.phone-series').children.length === 4);
            await back('payments');
            await page.setViewportSize({width,height});
            await page.locator('#audience-detail').waitFor();
        }
        await click('[data-open-view=feedback]');
        await page.locator('.announcement-card').first().waitFor();
        assert.equal(await page.locator('#feedback-list .announcement-card').count(),1);
        await page.locator('#feedback-filter').selectOption('all');
        assert.match(await page.locator('#feedback-list .announcement-card').first().innerText(), /期末考试/);
        await fit('feedback');await shot('feedback');await back('feedback');
        await click('[data-open-view=withdrawals]');
        await page.locator('#withdrawals-list tbody').waitFor();
        assert.equal(await page.locator('#withdrawal-filter').inputValue(),'pending');
        assert.ok(await page.locator('#tab-finance .admin-return').evaluate(node=>node===document.activeElement));
        assert.equal(await page.locator('#withdrawals-list tbody tr').count(),1);
        await page.locator('#withdrawal-filter').selectOption('all');
        await page.locator('#withdrawals-list tbody tr').nth(1).waitFor();
        assert.equal(await page.locator('#withdrawals-list tbody tr').count(),2);
        await fit('withdrawals');await shot('withdrawals');await back('withdrawals');
        await click('[data-open-view=chat]');
        assert.equal(await page.locator('#admin-chat-report-status').inputValue(),'pending');
        await fit('chat'); await back('chat');
        await click('[data-open-view=papers]');
        await page.locator('#admin-paper-status').filter({hasText:'暂无'}).waitFor();
        assert.equal(await page.locator('.paper-filters [aria-pressed=true]').getAttribute('data-status'),
            width===390 ? 'reported' : 'pending');
        assert.ok(await page.locator('#tab-content .admin-return').evaluate(node=>node===document.activeElement));
        await fit('papers'); await back('papers');
        await click('[data-revenue=after_rewards]');
        await click('[data-open-view=payments]');
        await click('[data-period=week]');
        assert.equal(await page.locator('[data-period][aria-pressed=true].active').getAttribute('data-period'), 'week');
        assert.match(await page.locator('#paid-report').innerText(), /486\.00/);
        await fit('finance');await shot('finance');await back('payments');
        if(full){
            await open('accounts');
            await page.locator('#grant-username').fill('25•••••18');
            await page.locator('#grant-username').press('Enter');
            await page.locator('#account-wechat button').waitFor();
            await click('#member-history summary');await fit('lookup');await shot('lookup');
            assert.match(await page.locator('#member-history').innerText(),/SIMULATED-ORDER/);
            assert.match(await page.locator('#member-history').innerText(),/12.27.*00:30:00/);
            await click('#account-wechat button');
            await page.locator('.wechat-binding-card').waitFor();
            assert.equal(await page.locator('#wechat-username-filter').inputValue(),'25•••••18');
            await fit('wechat');await shot('wechat');
            await open('permissions');
            await page.locator('#grades-member-required:enabled').waitFor();
            await fit('permissions');await shot('permissions');
            await open('content'); await open('ad-stats');await page.locator('#ad-save:enabled').waitFor();
            await page.getByText('最近 14 天 · 关闭 1 次',{exact:true}).waitFor();
            await page.locator('#ad-title').fill('保留中的草稿');
            await fit('ad');await shot('ad');await open('announcements');await fit('announcements');
            await open('ad-stats');assert.equal(await page.locator('#ad-title').inputValue(),'保留中的草稿');
            await open('finance');await open('commission');await fit('commission');await open('forecast');await fit('forecast');
            await open('system');
            for(const view of ['config','semester','service-status','advanced']) {await open(view);await fit(view);await shot(view);}
            await page.locator('#tab-system-button').press('Home');
            await page.locator('#tab-users:not([aria-busy])').waitFor();
            assert.equal(await page.locator('.tab-btn[aria-selected=true]').getAttribute('data-tab'),'users');
            stress=true;
            await click('#tab-users .section-header .icon-btn');
            await page.locator('#tab-users:not([aria-busy])').waitFor();
            assert.equal(await page.locator('#today-after-amount').textContent(),'−¥12,345.67');
            await fit('long-figures');
            await shot('long-figures');
            await page.locator('#income-trend .negative').waitFor({state:'attached'});
            stress=false;
            offline=true;
            await click('#tab-users .section-header .icon-btn');await page.locator('#tab-users:not([aria-busy])').waitFor();
            assert.equal(await page.locator('#today-paid-amount').textContent(),'暂不可用');
            assert.equal(await page.locator('#task-papers').innerText(),'待审 未知');
            assert.equal(await page.locator('#task-reported-papers').innerText(),'举报 未知');
            assert.equal(await page.locator('#today-active-count').textContent(),'412');
            await fit('partial'); await shot('partial');
        }
        assert.deepEqual(errors,[]);
        console.log('PASS',width,scheme,theme,full?'all views':'overview');
    } finally { await context.close(); }
}

(async()=>{
    const browser = process.env.ADMIN_WEBKIT ? await webkit.launch({ executablePath: process.env.WEBKIT_EXECUTABLE }) : await chromium.launch({channel:'chrome',headless:true});
    try {
        for(const args of [[390,'light','workspace',true],[1440,'light','workspace',true],[320,'dark','glass',true],
            [390,'dark','classic',false],[1440,'light','classic',false],
            [768,'dark','paper',false],[900,'light','garden',false],[901,'light','workspace',false],[1024,'dark','clay',false],[1100,'light','workspace',true]]){
            await check(browser,...args);
        }
    } finally {await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
