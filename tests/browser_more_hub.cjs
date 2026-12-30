// Exercise production markup with optional features on and off. All network requests stay local.
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const path = require('node:path');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const root = path.resolve(__dirname,'..');
const username = '2024000036';
const clock = new Date('2026-10-21T09:57:00+08:00');
const themes = {workspace:'清晰工作台',classic:'经典蓝',glass:'液态玻璃',paper:'纸间书桌',garden:'苔庭',clay:'陶土'};
const news = [
    {id:1, title:'上周公告', content:'已读公告正文', is_read:true, create_time:'2026-10-15T12:00:00+08:00'},
    {id:3, title:'期中考试安排与考场变化 <重要> 请各年级同学认真核对考试时间及考场', content:'最新公告正文', is_read:false, create_time:'2026-10-20T12:00:00+08:00'},
    {id:2, title:'自习室临时开放', content:'自习室开放时间', is_read:false, create_time:'2026-10-18T12:00:00+08:00'},
];
const rooms = {
    date:'2026-10-21', today:'2026-10-21', week:7, day:3, period:1, first:'2026-09-07', last:'2027-02-28',
    periods:[[500,545],[555,600],[615,660],[670,715],[850,895],[905,950],[965,1010],[1020,1065],[1140,1185],[1195,1240]],
    total:1, campuses:['仙林校区'],default_campus:'仙林',buildings:{'仙林校区':['教2']},updated_at:'2026-10-21 04:05:00',
    rooms:[{name:'仙林校区 教2 202',campus:'仙林校区',building:'教2',covered:true}],
};

function render(chat,member) {
    return execFileSync(process.env.URP_PYTHON || path.join(root,'.venv/bin/python'), ['-c', `
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('templates'), autoescape=True)
env.globals['static_versioned'] = lambda file: '/static/' + file
print(env.get_template('index.html').render(ad={'enabled': False},
    chat_enabled=${chat ? 'True':'False'}, member_page_enabled=${member ? 'True':'False'},
    member_summary='开通后可使用网上选课、实验提交和一键评教'))
`], {cwd:root,encoding:'utf8'});
}

async function withMore(browser, {chat=false,member=true,admin=false,temporary=false,status={is_member:false}}, test) {
    const html = render(chat,member);
    const page = await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true,
        // Expiry always uses Beijing time, even on a device with another timezone.
        timezoneId:temporary ? 'UTC' : 'Asia/Shanghai',locale:'zh-CN',reducedMotion:'reduce',serviceWorkers:'block'});
    try {
        const errors = [],writes = [];
        page.setDefaultTimeout(4500);
        await page.clock.setFixedTime(clock);
        page.on('pageerror',e=>errors.push(e.message));
        await page.route('**/*', route => {
            const request = route.request();
            const {origin,pathname} = new URL(request.url());
            if (origin !== 'http://urp.test') return route.abort();
            if (pathname === '/') return route.fulfill({contentType:'text/html',body:html});
            if (pathname.startsWith('/static/')) return route.fulfill({path:path.join(root,pathname)});
            if (!pathname.startsWith('/api/')) return route.fulfill({status:204});
            const ok = data => route.fulfill({json:{success:true,account:username,...data}});
            // Bound sessions attempt a referral lookup via POST during startup.
            if (pathname === '/api/invitation/link') return ok({success:false});
            if (request.method() !== 'GET') {
                writes.push(pathname);
                // Only the simulated read receipts are accepted. No account mutation or submission.
                return ok({success:/^\/api\/announcements\/\d+\/read$/.test(pathname)});
            }
            // 聊天开启时模拟新版合并摘要，关闭时仍覆盖旧服务端的全量回退。
            const announcement_summary = chat && request.headers()['x-announcement-summary'] === '1'
                ? {success:true, unread_count:2, preview:{id:news[1].id, title:news[1].title}} : undefined;
            switch (pathname) {
            case '/api/check_bind':
                return ok({bound:true,username,temporary,expires_at:clock.getTime()/1000+600,show_admin_entry:admin});
            case '/api/urgent_event': return ok({event:null});
            case '/api/announcements': return ok(announcement_summary ? {announcement_summary} : {announcements:news});
            case '/api/member/status': return ok({data:status});
            case '/api/member/orders': return ok({orders:[]});
            case '/api/chat/unread': return ok({data:{enabled:true,viewer_key:'demo-user',latest_id:2}, announcement_summary});
            case '/api/chat/bootstrap': return ok({data:{
                settings:{enabled:true,max_length:500,max_lines:12},viewer:{viewer_key:'demo-user',mute:{active:false}},
                context:'offline',messages:[],next_after_id:2,latest_id:2,history_version:1,
            }});
            case '/api/chat/messages': return ok({data:{messages:[],history_version:1}});
            case '/api/classrooms': return ok({data:rooms});
            case '/api/papers': return ok({data:{items:[],total:0,page:1,page_size:12}});
            case '/api/lab/status': return ok({student_id:username,password_bound:false});
            case '/api/feedback': return ok({my_feedbacks:[],public_feedbacks:[]});
            case '/api/exams': return ok({semester_start:rooms.first,exams:[
                {week:7,day:3,time:'16:30-18:00',course:'大学英语',location:'文科楼 C102',seat:'26'},
            ]});
            default: return ok({success:false,message:'离线示例暂不可用'});
            }
        });
        await page.goto('http://urp.test/');
        await page.waitForFunction(() => window.URP?.store.getState().currentMemberStatus !== null);
        await page.locator('#mobile-nav-more').tap();
        const more = page.locator('#page-more');
        await more.waitFor();
        assert.equal(await page.locator('#mobile-nav-more').getAttribute('aria-current'),'true');
        await test(page,more,writes);
        assert.deepEqual(writes.filter(url => !/^\/api\/announcements\/\d+\/read$/.test(url)),[]);
        assert.deepEqual(errors,[]);
    } finally { await page.close(); }
}

async function escape(page, modal, opener) {
    await page.keyboard.press('Escape');
    await modal.waitFor({state:'hidden'});
    await page.waitForFunction(el => el === document.activeElement, await opener.elementHandle());
}

async function checkLayout(page, more) {
    const look = more.locator('#more-appearance-trigger');
    const picker = page.locator('#appearance-dialog');
    for (const [theme, label] of Object.entries(themes)) {
        for (const scheme of ['light','dark']) {
            await look.click();
            await picker.locator('label.appearance-option').filter({hasText:label}).click();
            await picker.locator('label.appearance-color-mode').filter({hasText:scheme==='dark'?'暗':'明'}).click();
            await escape(page,picker,look);
            assert.equal(await page.locator('html').getAttribute('data-ui-template'),theme);
            assert.equal(await page.locator('html').getAttribute('data-color-scheme'),scheme);
            assert.match(await look.locator('.mh-chosen').textContent(),new RegExp(label));
            for (const [width,height] of [[320,568],[390,844],[768,1024]]) {
                await page.setViewportSize({width,height});
                const issues = await more.evaluate(root => {
                    const errors = [];
                    if (document.documentElement.scrollWidth > innerWidth+1) errors.push('横向溢出');
                    const boxes = [];
                    for (const element of root.querySelectorAll('a,button')) {
                        const rect = element.getBoundingClientRect();
                        if (!rect.width || !rect.height) continue;
                        const name = element.id || element.textContent.trim().slice(0,12);
                        if (rect.left < -1 || rect.right > innerWidth+1 || element.scrollWidth > element.clientWidth+1) {
                            errors.push(name+' 超出边界');
                        }
                        if (rect.height < 43.5) errors.push(name+' 点击高度 '+rect.height);
                        for (const prev of boxes) {
                            if (Math.min(rect.bottom,prev.rect.bottom) - Math.max(rect.top,prev.rect.top)>1
                                && Math.min(rect.right,prev.rect.right) - Math.max(rect.left,prev.rect.left)>1) {
                                errors.push(name+' 与 '+prev.name+' 重叠');
                            }
                        }
                        boxes.push({name,rect});
                    }
                    const tools = [...root.querySelectorAll('.more-feature-grid .more-feature')].map(el=>el.getBoundingClientRect());
                    if (tools.length!==6 || tools.slice(0,4).some(r=>Math.abs(r.top-tools[0].top)>1)
                        || tools[4].top<tools[0].bottom-1 || Math.abs(tools[5].top-tools[4].top)>1) {
                        errors.push('工具未按 4+2 排列');
                    }
                    return errors;
                });
                assert.deepEqual(issues,[],theme+'/'+scheme+' '+width+'px '+issues.join(', '));
                if (process.env.MORE_OUTPUT) await page.screenshot({path:path.join(process.env.MORE_OUTPUT,
                    [theme,scheme,width].join('-')+'.png'),fullPage:true,animations:'disabled'});
            }
        }
    }
    await page.setViewportSize({width:390,height:844});
}

async function checkAccount(page, more, temporary) {
    const name = more.locator('#more-account-name');
    const toggle = more.locator('#more-account-toggle');
    const manage = more.locator('#more-account-manage');
    const modal = page.locator('#more-account-modal');
    const rebind = modal.locator('#more-account-rebind');
    const label = temporary ? /临时登录.*10:07.*到期/ : /长期登录|本机已绑定/;
    const masked = await name.innerText();
    assert.match(masked, /[•*·●]/);
    assert.ok(!masked.includes(username));
    assert.equal(await toggle.getAttribute('aria-pressed'),'false');
    assert.ok(!(await toggle.getAttribute('aria-label') || '').includes(username));
    assert.ok(!(await more.innerText()).includes(username));
    assert.match(await more.innerText(),label);
    await toggle.tap();
    assert.equal(await name.innerText(),username);
    assert.equal(await toggle.getAttribute('aria-pressed'),'true');
    await manage.click();
    await modal.waitFor();
    assert.equal(await modal.locator('#more-account-detail').innerText(),username);
    await modal.locator('#more-account-close').click();
    await toggle.tap();
    assert.equal(await name.innerText(),masked);
    await toggle.tap();
    await page.locator('#mobile-bottom-nav [data-page="home"]').tap();
    await page.locator('#page-home').waitFor();
    await page.locator('#mobile-nav-more').tap();
    assert.equal(await name.innerText(),masked,'离开更多后应重新遮挡学号');
    assert.equal(await toggle.getAttribute('aria-pressed'),'false');
    await manage.click();
    await modal.waitFor();
    assert.match(await modal.innerText(),label);
    assert.equal(await modal.locator('#more-account-detail').innerText(),masked);
    if (temporary) assert.match(await rebind.innerText(),/退出本次登录/);
    assert.ok(!(await modal.innerText()).includes(username),'默认不展示完整学号');
    await escape(page,modal,manage);
    await manage.click();
    await rebind.click();
    const confirm = page.locator('#ui-confirm-modal');
    await confirm.waitFor();
    assert.equal(await confirm.locator('#ui-confirm-title').innerText(),temporary ? '退出本次登录' : '更换绑定账号');
    assert.ok(!await modal.isVisible());
    await confirm.locator('#ui-confirm-cancel').click();
    await confirm.waitFor({state:'hidden'});
    await modal.waitFor();
    assert.ok(await rebind.evaluate(el=>el===document.activeElement));
    await escape(page,modal,manage);
    assert.equal(await name.innerText(),masked);
    assert.ok(await more.isVisible());
}

async function checkAnnouncements(page, more, writes) {
    const requests = [];
    const collect = request => {
        const path = new URL(request.url()).pathname;
        if (['/api/chat/unread', '/api/announcements'].includes(path)) {
            requests.push([path, request.headers()['x-announcement-summary']]);
        }
    };
    page.on('request', collect);
    await page.evaluate(() => URP.announcements.loadAnnouncementIndicator());
    assert.deepEqual(requests, [['/api/chat/unread', '1']]);
    assert.equal(await page.evaluate(() => URP.store.getState().announcementItems.length), 0);
    const trigger = more.locator('#announcement-trigger');
    const preview = trigger.locator('.mh-preview');
    const count = trigger.locator('.mh-count');
    const modal = page.locator('#announcement-dialog');
    await count.filter({hasText:'2'}).waitFor();
    assert.ok(await preview.isVisible());
    assert.equal((await preview.textContent()).trim(),news[1].title);
    assert.deepEqual(writes,[]);
    await trigger.click();
    await modal.getByText('最新公告正文').waitFor();
    page.off('request', collect);
    assert.deepEqual(requests[1], ['/api/announcements', undefined]);
    assert.equal(await modal.locator('#announcement-next').innerText(), '下一条未读');
    await count.filter({hasText:'1'}).waitFor();
    await escape(page,modal,trigger);
    assert.equal((await preview.textContent()).trim(),news[2].title);
    assert.match(await page.locator('#mobile-nav-more').getAttribute('aria-label'),/1 条未读公告/);
    await trigger.click();
    await modal.getByText('自习室开放时间').waitFor();
    await count.waitFor({state:'hidden'});
    await modal.locator('#announcement-previous').click();
    await modal.getByText('最新公告正文').waitFor();
    await modal.locator('#announcement-next').click();
    await modal.getByText('自习室开放时间').waitFor();
    await escape(page,modal,trigger);
    assert.deepEqual(writes,['/api/announcements/3/read','/api/announcements/2/read']);
    assert.doesNotMatch(await page.locator('#mobile-nav-more').getAttribute('aria-label'),/未读公告/);
    assert.match(await page.locator('#mobile-nav-more').getAttribute('aria-label'),/聊天室有新消息/);
    // The announcement button is reparented across the phone/tablet breakpoint.
    await page.setViewportSize({width:820,height:900});
    await page.locator('.header #announcement-trigger').waitFor({state:'attached'});
    assert.equal(await page.locator('#announcement-trigger').getAttribute('aria-describedby'),null);
    await page.setViewportSize({width:390,height:844});
    await trigger.waitFor();
    assert.equal(await trigger.getAttribute('aria-describedby'),'mobile-announcement-preview');
}

async function checkTools(page, more) {
    const tools = more.locator('.more-feature-grid .more-feature');
    assert.deepEqual(await tools.locator('strong').allInnerTexts(),
        ['考试安排','网上选课','实验提交','一键评教','空教室查询','试卷共享']);
    for (const name of ['classrooms','papers']) {
        assert.equal(await more.locator('[data-page="'+name+'"]').count(),1);
    }
    await tools.first().click();
    await page.locator('#exams-content').getByText('大学英语').waitFor();
    await escape(page,page.locator('#exams-modal'),tools.first());
    for (const [i,destination] of ['course-selection','lab','evaluation','classrooms','papers'].entries()) {
        await tools.nth(i+1).click();
        await page.locator('#page-'+destination+'.active').waitFor();
        if (i===3) await page.locator('.study-controls:not([inert]) #study-period').waitFor();
        if (i===4) await page.locator('#papers-status').filter({hasText:'还没有已发布的试卷'}).waitFor();
        await page.locator('#mobile-nav-more').click();
        await more.waitFor();
    }
    for (const [selector,destination] of [['#more-chat-entry','chat'],['[data-page="feedback"]','feedback'],['#more-member-strip','member']]) {
        await more.locator(selector).click();
        await page.locator('#page-'+destination+'.active').waitFor();
        if (destination==='chat') await page.locator('#chat-back').click();
        else await page.locator('#mobile-nav-more').click();
        await more.waitFor();
    }
}

async function checkAccess(page,more) {
    const mini = more.locator('#more-miniapp-trigger');
    await mini.click();
    await page.locator('#miniapp-dialog').waitFor();
    await escape(page,page.locator('#miniapp-dialog'),mini);
    const install = more.locator('[data-install]');
    await install.click();
    await page.locator('.install-guide').waitFor();
    await escape(page,page.locator('.install-guide'),install);
    await page.evaluate(() => window.dispatchEvent(new Event('appinstalled')));
    assert.ok(await install.isHidden());
    assert.ok(await mini.isVisible());
}

// 让旧请求在新内容之后返回，验证只读预览不会覆盖更新的状态。
async function checkLateResponses(page, more, writes) {
    function holdOnce(url, data) {
        let release, started;
        const pending = new Promise(resolve => { release = resolve; });
        const ready = new Promise(resolve => { started = resolve; });
        const installed = page.route(url, async route => {
            started();
            await pending;
            await route.fulfill({json:{success:true, ...data}});
        }, {times:1});
        return {installed, ready, release};
    }
    const member = holdOnce('**/api/member/status', {data:{is_member:false}});
    await member.installed;
    const preview = page.evaluate(() => URP.home.loadHomeMemberPreview());
    await member.ready;
    await page.evaluate(() => {
        URP.store.setState({currentMemberStatus:{is_member:true,member_type:'advanced',expire_time:'2028-01-02'}});
        URP.store.setState({currentMemberStatus:null});
    });
    member.release();
    await preview;
    assert.match(await more.locator('#more-member-strip').innerText(), /支持版.*2028-01-02/s);
    assert.equal(await more.locator('.home-feature-badge:visible').count(),0);

    const trigger = more.locator('#announcement-trigger');
    const dialog = page.locator('#announcement-dialog');
    await page.evaluate(() => URP.announcements.loadAnnouncementIndicator());
    const cancelled = holdOnce('**/api/announcements',{announcements:news});
    await cancelled.installed;
    const opening = page.evaluate(() => URP.announcements.openAnnouncementDialog());
    await cancelled.ready;
    await escape(page,dialog,trigger);
    cancelled.release();
    await opening;
    assert.deepEqual(writes, [], '在公告正文返回前关闭不应标为已读');

    const previous = holdOnce('**/api/announcements',{announcements:[news[0]]});
    await previous.installed;
    const poll = page.evaluate(() => URP.announcements.loadAnnouncementIndicator());
    await previous.ready;
    await trigger.click();
    await trigger.locator('.mh-count').filter({hasText:'1 条未读'}).waitFor();
    await escape(page,dialog,trigger);
    previous.release();
    await poll;
    assert.equal(await trigger.locator('.mh-preview').textContent(),news[2].title);
    assert.deepEqual(writes, ['/api/announcements/3/read']);
    const toggle = more.locator('#more-account-toggle');
    await toggle.click();
    await page.evaluate(() => window.dispatchEvent(new Event('pagehide')));
    assert.equal(await toggle.getAttribute('aria-pressed'),'false');
    assert.ok(!(await more.innerText()).includes(username));
}

(async () => {
    const browser = await chromium.launch({headless:true});
    try {
        await withMore(browser,{},checkLateResponses);
        await withMore(browser, {chat:true,admin:true,status:{is_member:true,member_type:'basic',expire_time:'2027-06-19 23:59:59'}},
            async (page,more,writes) => {
                const admin = more.locator('[data-admin-entry]');
                assert.ok(await admin.isVisible());
                assert.equal(await admin.getAttribute('href'),'/admin');
                assert.ok(await more.locator('#more-chat-entry').isVisible());
                await more.locator('#more-chat-entry .mh-chatstatus').waitFor();
                assert.equal(await more.locator('#more-account-member').innerText(),'基础会员');
                assert.match(await more.locator('#more-member-expiry').innerText(),/2027-06-19/);
                assert.equal(await more.locator('#more-member-strip-title').innerText(),'续费与邀请');
                assert.equal(await more.locator('.home-feature-badge:visible').count(),0);
                await checkAccount(page,more,false);
                await checkLayout(page,more);
                await checkAnnouncements(page,more,writes);
                await checkAccess(page,more);
                await checkTools(page,more);
            });
        await withMore(browser, {},async (page,more) => {
            assert.equal(await more.locator('#more-account-member').innerText(),'普通用户');
            assert.match(await more.locator('#more-member-expiry').innerText(),/3\s*元.*180\s*天/);
            assert.equal(await more.locator('.home-feature-badge:visible').count(),3);
        });
        await withMore(browser, {temporary:true,status:{is_member:false,is_expired:true,expire_time:'2026-09-20'}},
            async (page,more) => {
                assert.ok(await more.locator('[data-admin-entry]').isHidden());
                assert.equal(await more.locator('#more-chat-entry').count(),0);
                assert.match(await more.locator('#more-member-strip').innerText(),/到期/);
                assert.equal(await more.locator('.home-feature-badge:visible').count(),3);
                await checkAccount(page,more,true);
            });
        // 旧配置即使关闭了充值页，各入口也应照常可用。
        await withMore(browser, {member:false}, async (page,more) => {
            assert.ok(await more.locator('#more-member-strip').isVisible());
            assert.equal(await more.locator('.home-feature-badge:visible').count(),3);
            await more.locator('#more-account-manage').click();
            await page.locator('#more-account-modal').waitFor();
            await page.locator('#more-account-modal').getByText('查看会员权益').click();
            await page.locator('#page-member.active #member-buy').waitFor();
        });
        console.log('更多页通过账号隐私、换绑取消、配置开关、公告、外观、安装、工具导航与六套主题明暗布局验证');
    } finally {await browser.close();}
})().catch(error => {console.error(error);process.exitCode=1;});
