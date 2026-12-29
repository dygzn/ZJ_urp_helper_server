// Exercise the complete SPA with offline responses matching the study API.
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const {execFileSync} = require('node:child_process');
const assert = require('node:assert/strict');
const path = require('node:path');
const root = path.resolve(__dirname, '..');
const html = execFileSync(process.env.URP_PYTHON || path.join(root, '.venv/bin/python'), ['-c', `
from jinja2 import Environment,FileSystemLoader
env=Environment(loader=FileSystemLoader('templates'),autoescape=True)
env.globals['static_versioned']=lambda file:'/static/'+file
print(env.get_template('index.html').render(ad={'enabled':False}))
`], {cwd:root, encoding:'utf8'});
const offset = (day, n) => new Date(Date.parse(day) + n*86400000).toISOString().slice(0,10);
// 首页的下一段自习固定在周六 08:20；两个页面都从同一天的 07:20 开始。
const today = '2026-09-12';
const now = new Date(today + 'T07:20:00+08:00');
const first = offset(today, -((new Date(today).getUTCDay() + 6)%7));
const periods = [[500,545],[555,600],[615,660],[670,715],[850,895],[905,950],[965,1010],[1020,1065],[1140,1185],[1195,1240]];
const name = '仙林校区 教2 201', other = '仙林校区 教2 202';
const segments = [{start:500,end:965,name},{start:965,end:1065,name:other}];
const user = 'study-offline';

(async () => {
    const browser = await chromium.launch({headless:true});
    try {
        const page = await browser.newPage({viewport:{width:1280,height:900}, reducedMotion:'reduce'});
        await page.clock.setFixedTime(now);
        page.setDefaultTimeout(5000);
        const errors = [];
        page.on('pageerror', e => errors.push(e.message));
        let revision = 0, preferences = [], examsVerified = true, scheduleVerified = true, splitDay = false;
        let classroomReads = 0;
        const changes = [];
        const examError = '考试安排未能更新，无法保证避开考试。请稍后重试。';
        const handler = route => {
            const request = route.request();
            const p = new URL(request.url()).pathname;
            if (p === '/') return route.fulfill({contentType:'text/html',body:html});
            if (p.startsWith('/static/')) return route.fulfill({path:path.join(root,p)});
            const reply = {success:true,account:user,username:user,bound:true,logged_in:true,announcements:[],
                data:{semester_start:first,schedule:{1:[{'星期':3,'节次':1,'节数':2,'课程名':'高等数学','位置':'B302'}]},exams:[]}};
            if (p === '/api/urgent_event' && preferences.length) {
                reply.event = {current_week:1,next:{type:'study',title:'自习',location:name,
                    time:offset(first,5)+' 08:20',time_range:'08:20-16:05',countdown:60}};
            }
            if (p === '/api/study-plan' || p === '/api/study-plan/preview') {
                assert.ok(request.headers()['x-device-id']);
                const payload = request.method() === 'GET' ? null : request.postDataJSON();
                const week = Number(payload?.week ?? new URL(request.url()).searchParams.get('week'));
                assert.equal(week,1);
                let slots = preferences;
                if (payload) {
                    assert.equal(payload.account,user);
                    if (!scheduleVerified) return route.fulfill({status:503,json:{
                        success:false,code:'SCHEDULE_UNVERIFIED',message:'本学期课表不完整或已变化。',
                    }});
                    if (!examsVerified) return route.fulfill({status:503,json:{
                        success:false,code:'EXAMS_UNVERIFIED',message:examError,
                    }});
                    assert.equal(payload.first,first);
                    if (payload.revision !== revision) return route.fulfill({status:409,json:{success:false,message:'计划已在其他设备更新，请刷新计划。'}});
                    if (payload.additions) {
                        assert.equal(request.method(),'PUT');
                        assert.ok(!('slots' in payload));
                        slots = [...preferences, ...payload.additions];
                    } else if (payload.change) {
                        assert.equal(request.method(),'PUT');
                        assert.ok(!('slots' in payload));
                        const {target,replacements} = payload.change;
                        const current = preferences.find(s=>s.day===target.day && s.start===target.start && s.end===target.end);
                        assert.ok(current, '只变更已明确确认的一次完整自习');
                        changes.push(payload.change);
                        slots = preferences.flatMap(s => s === current ? replacements : [s]);
                    } else if (payload.changes) {
                        assert.equal(request.method(),'PUT');
                        assert.ok(!('slots' in payload) && !('replace' in payload));
                        const {targets,replacements} = payload.changes;
                        const retained = preferences.filter(s => !targets.some(t =>
                            t.day === s.day && t.start === s.start && t.end === s.end));
                        assert.equal(preferences.length - retained.length, targets.length);
                        slots = [...retained, ...replacements];
                    } else if (Array.isArray(payload.slots)) {
                        if (request.method() === 'PUT') assert.equal(payload.replace,true);
                        slots = payload.slots;
                    } else {
                        assert.equal(request.method(),'POST');
                        // All weekday windows conflict. Only the two weekend sessions are available.
                        if (!revision) slots = [6,7].map(day=>({day,start:500,end:1065,campus:'',building:''}));
                    }
                    if (request.method() === 'PUT') {
                        preferences = slots;
                        revision++;
                    }
                }
                reply.data = {revision,slots,first,week,confirmed:revision>0,exams_verified:examsVerified,schedule_verified:scheduleVerified,
                    skipped:[{day:3,start:500,end:1065,reason:'与课程或考试冲突'}],
                    entries:slots.flatMap(slot=>slot.room ? [{...slot,week,name:slot.room}] :
                        segments.filter(s=>s.end>slot.start && s.start<slot.end).map(s=>({...s,day:slot.day,week,
                            start:Math.max(slot.start,s.start),end:Math.min(slot.end,s.end)})))};
            }
            if (p === '/api/classrooms/find') {
                const args = request.postDataJSON();
                assert.equal(args.account,user);
                assert.ok(!('minimum' in args) && !('transfer' in args));
                if (!args.weekly) assert.deepEqual([args.start,args.end],[850,1065]);
                const choice = (room,walk) => ({
                    segments:[{name:args.campus+' 教B '+room,building:'教B',start:args.start,end:args.end}],
                    reason:'与下一节课同楼，全程无需换室',busy:[[500,600],[1140,1240]],next:1140,
                    route:args.campus==='仙林校区'?'D1 宿舍 → 教B → 下节课':'',distance:walk*50,walk:args.campus==='仙林校区'?walk:null,floor:2,
                });
                const days = (args.weekly?[1,2,3,4,5,6,7]:[new Date(args.date).getUTCDay() || 7]).map(day => ({
                    day, choices: day===2?[]:[choice(201,8),choice(202,5),
                        choice('B-203',9),...Array.from({length:6},(_,i)=>choice(204+i,10))],reason:'没有可用教室',
                }));
                if (splitDay) {
                    const pieces = [[850,900],[960,1065]].map(([start,end])=>({
                        day:days[0].day,start,end,choices:days[0].choices.map(choice=>({...choice,
                            segments:[{...choice.segments[0],start,end}]}))
                    }));
                    days.splice(0,1,...pieces);
                }
                reply.data = {week:1,days,monday:first,updated_at:'2026-09-07 04:00:00'};
            }
            if (p === '/api/classrooms') {
                classroomReads++;
                assert.ok(request.headers()['x-device-id']);
                const params = new URL(request.url()).searchParams;
                assert.equal(params.get('mode'),'once');
                assert.ok(!params.has('start') && !params.has('end'));
                const period = Number(params.get('period') || 1);
                const date = params.get('date') || first;
                if (period === 10) return route.fulfill({status:503,json:{success:false,message:'暂时无法读取教室安排'}});
                const room = {campus:'仙林校区',building:'教2',covered:true};
                const rooms = [{...room,name,course:period===1,exam:period===2},
                    {...room,name:other,exam:true,course:true},
                    {...room,name:'仙林校区 教2 203',covered:false},
                    {...room,name:'仙林校区 教3 301',building:'教3'}];
                if (period === 8) {
                    for (let i=1; i<=20; i++) rooms.push({...room,name:'仙林校区 综合教学实验楼 ' + (400+i),exam:i===19});
                }
                reply.data = {date,week:1,day:1,period,first,last:offset(first,174),today,periods,total:rooms.length,
                    campus_periods:{仙林:periods, 高淳:periods.map(([a,b])=>[a-20,b-20])},
                    campuses:['仙林校区','高淳校区'],default_campus:'仙林',buildings:{'仙林校区':['教2','教3','教B'],'高淳校区':['教A']},updated_at:'2026-09-07 04:05:00',rooms};
            }
            return route.fulfill({json:reply});
        };
        await page.route('**/*',handler);
        const shot = async label => {
            if (process.env.STUDY_OUTPUT) await page.screenshot({path:path.join(process.env.STUDY_OUTPUT,label+'.png'),fullPage:true,animations:'disabled'});
            assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1),label);
        };
        await page.goto('http://urp.test/');
        await page.waitForFunction(()=>window.URP?.store.getState().currentUsername==='study-offline');
        const homeTools = page.locator('.home-feature-card');
        const moreTools = page.locator('.more-feature-grid .more-feature');
        const sharedTools = ['空教室查询','试卷共享'];
        async function openStudyFinder(tools) {
            const reads = classroomReads;
            await tools.filter({hasText:'空教室查询'}).click();
            await page.locator('#page-classrooms [data-mode=weekly]').click();
            await page.locator('.finder:not([inert]) [name=period]').waitFor();
            assert.equal(classroomReads, reads + 1, '切换自习模式无需重复加载教室');
        }
        assert.deepEqual(await homeTools.locator('strong').allTextContents(),
            ['成绩与绩点','网上选课','实验提交','一键评教',...sharedTools]);
        await openStudyFinder(homeTools);
        assert.equal(await page.locator('[data-mode=weekly]').getAttribute('aria-pressed'),'true');
        await page.click('[data-page=home]:visible');
        await page.setViewportSize({width:390,height:844});
        await homeTools.filter({hasText:'空教室查询'}).click();
        await page.locator('.study-controls:not([inert]) #study-period').waitFor();
        await page.click('#mobile-nav-more');
        assert.deepEqual(await moreTools.locator('strong').allTextContents(),
            ['考试安排','网上选课','实验提交','一键评教',...sharedTools]);
        await openStudyFinder(moreTools);
        assert.equal(await page.locator('#mobile-nav-more').getAttribute('aria-current'),'true');
        await page.click('.mobile-nav-item[data-page=home]');
        await page.setViewportSize({width:1280,height:900});
        await page.click('#desktop-nav-more summary');
        await page.click('[data-page=classrooms]:visible');
        const status = page.locator('.study-status');
        const fields = page.locator('.study-range-fields input');
        const dialog = page.locator('.study-dialog:not(.finder-dialog)');
        const query = async text => {
            await page.click('.study-query');
            await status.filter({hasText:text}).waitFor();
            assert.equal(await dialog.isVisible(),true);
        };
        const closed = async () => {
            await dialog.waitFor({state:'hidden'});
            assert.ok(await page.locator('.study-query').evaluate(el => el === document.activeElement));
        };
        await page.locator('#study-period option').last().waitFor({state:'attached'});
        assert.equal(await dialog.isVisible(),false);
        await shot('form');
        await query('共 4 间教室');
        assert.equal(await fields.first().isVisible(),false);
        assert.equal(await page.locator('#study-period option').count(),10);
        assert.match(await page.locator('#study-period option').last().innerText(),/19:55.*20:40/);
        assert.deepEqual(await page.locator('.study-alternatives small').allTextContents(),
            ['有课','有考试、有课','暂无数据','未查到安排']);
        await shot('desktop');
        await page.keyboard.press('Escape');
        await closed();
        await page.selectOption('#study-building','教2');
        assert.equal(await page.locator('#study-room-options option').count(),3);
        await page.fill('#study-room','２０１');
        await query('有课');
        assert.ok((await status.innerText()).includes(name));
        await page.click('.study-close');
        await closed();
        await page.selectOption('#study-period','2');
        assert.equal(await page.inputValue('#study-room'),'２０１');
        await query('有考试');
        assert.ok((await status.innerText()).includes(name));
        await page.mouse.click(5,5);
        await closed();
        await page.fill('#study-room','203');
        await query('暂无数据');
        await page.click('.study-close');
        await page.fill('#study-room','404');
        await query('没有匹配');
        await page.click('.study-close');
        await page.fill('#study-room',other);
        await page.selectOption('#study-period','10');
        await query('暂时无法读取教室安排');
        await page.click('.study-close');
        await page.selectOption('#study-period','2');
        await page.press('#study-room','Enter');
        await status.filter({hasText:'有考试、有课'}).waitFor();
        for(const width of [390,320]) {
            await page.setViewportSize({width,height:844});
            await shot('mobile-'+width);
        }
        await page.click('.study-close');
        await closed();
        await shot('mobile-form');
        let pendingRoute;
        const held = new Promise(resolve => { pendingRoute = resolve; });
        await page.route('**/api/classrooms?*period=9', route => pendingRoute(route), {times:1});
        await page.selectOption('#study-period','9');
        await query('正在查询');
        const delayed = await held;
        await page.click('.study-close');
        await closed();
        await delayed.abort();
        await page.selectOption('#study-building','');
        await page.selectOption('#study-period','8');
        await page.emulateMedia({colorScheme:'dark'});
        await query('共 24 间教室');
        const closePosition = await page.locator('.study-close').boundingBox();
        await page.click('.study-more');
        assert.equal(await page.locator('.study-alternatives li').count(),24);
        await page.locator('.study-alternatives li').last().scrollIntoViewIfNeeded();
        assert.deepEqual(await page.locator('.study-close').boundingBox(), closePosition);
        await shot('mobile-long');
        await page.click('.study-close');
        await closed();
        await page.emulateMedia({colorScheme:'light'});
        await page.click('[data-mode=weekly]');
        assert.equal(await page.locator('#study-period').isVisible(),false);
        const finder = page.locator('.finder-dialog');
        const best = finder.locator('.finder-rooms label').first();
        await shot('finder-320');
        assert.equal(await page.locator('.finder input[type=text]').count(),0);
        await page.selectOption('.finder [name=scope]','tomorrow');
        for (const [key,start,end] of [['all','08:20','20:40'],['am','08:20','11:55'],
            ['night','19:00','20:40'],['p4','14:10','14:55'],['pm','14:10','17:45']]) {
            await page.selectOption('.finder [name=period]',key);
            assert.equal(await page.inputValue('.finder [name=start]'),start);
            assert.equal(await page.inputValue('.finder [name=end]'),end);
        }
        await page.selectOption('.finder [name=origin]','dorm');
        await page.selectOption('.finder [name=dorm]','D1');
        assert.equal(await page.locator('.finder [name=minimum],.finder [name=transfer],.finder [name=minutes]').count(),0);
        assert.match(await page.locator('.finder [name=period] option:checked').innerText(),/下午.*14:10.*17:45/);
        await shot('finder-afternoon');
        await page.click('.finder-details summary');
        await page.selectOption('.finder [name=floor]','max2');
        await page.check('.finder [name=remember]');
        await page.click('.finder-details summary');
        await page.click('.finder-submit');
        await best.waitFor();
        const roomLabels = finder.locator('.finder-rooms label');
        assert.deepEqual(await roomLabels.allTextContents(),Array.from({length:9},(_,i)=>'教B'+(201+i)));
        assert.equal((await roomLabels.nth(2).boundingBox()).y,(await best.boundingBox()).y);
        await roomLabels.nth(2).click();
        assert.ok(await roomLabels.nth(2).locator('input').isChecked());
        await page.keyboard.press('ArrowLeft');
        assert.ok(await roomLabels.nth(1).locator('input').isChecked());
        assert.doesNotMatch(await finder.innerText(),/\d+:\d+|分钟|小时|宿舍|同楼|当天占用|调整自习时间|汇总于|下次占用/);
        assert.match(await best.innerText(),/201/);
        const firstRoom = await best.boundingBox();
        assert.ok(firstRoom.y >= 0 && firstRoom.y + firstRoom.height <= page.viewportSize().height);
        assert.equal(await finder.locator('.finder-body').evaluate(el=>el.scrollTop),0);
        await shot('recommend-320');
        assert.ok(await page.locator('.finder-body').evaluate(el=>el.scrollWidth<=el.clientWidth+1));
        await page.selectOption('.finder-sort','walk');
        assert.match(await best.innerText(),/202/);
        await page.click('.finder-save');
        await page.getByRole('heading',{name:'确认自习安排'}).waitFor();
        assert.equal(revision,0);
        await finder.locator('.finder-info summary').click();
        assert.match(await finder.locator('.finder-review').innerText(),/14:10–17:45/);
        await finder.locator('[data-time=start]').fill('14:20');
        assert.match(await finder.locator('.finder-review').innerText(),/14:20–17:45/);
        assert.equal(await finder.locator('.finder-review span').innerText(),'教B202');
        await page.click('.finder-change');
        await page.keyboard.press('Escape');
        await finder.waitFor({state:'hidden'});
        assert.ok(await page.locator('.finder-submit').evaluate(el=>el===document.activeElement));
        splitDay = true;
        await page.click('.finder-submit');
        await finder.locator('[data-skip="7-850"]').waitFor();
        assert.match(await finder.innerText(),/14:10–15:00/);
        assert.match(await finder.innerText(),/16:00–17:45/);
        await finder.locator('[data-choose="7-960"][value="1"]').check();
        await finder.locator('[data-skip="7-850"]').click();
        await finder.locator('[data-skip="7-850"]').click();
        await shot('two-gaps');
        await page.click('.finder-save');
        await page.getByRole('heading',{name:'确认自习安排'}).waitFor();
        assert.equal(await finder.locator('.finder-review').count(),2);
        assert.equal(revision,0);
        await page.click('.finder-save');
        await finder.getByRole('heading',{name:'已加入日程表'}).waitFor();
        assert.doesNotMatch(await finder.innerText(),/确认后|确认替换|保留其他|确认自习安排/);
        assert.deepEqual(preferences.map(s=>[s.day,s.start,s.end]), [[7,850,900],[7,960,1065]]);
        assert.notEqual(preferences[0].room,preferences[1].room);
        assert.equal(await finder.getByRole('button',{name:'关闭'}).count(),1);
        await shot('saved-day');
        await finder.getByRole('button',{name:'查看当天安排'}).click();
        const detail = page.locator('#course-detail-modal');
        const agenda = page.locator('#schedule-day-view .agenda-list');
        const firstSession = agenda.locator('button').filter({hasText:'201'});
        const laterSession = agenda.locator('button').filter({hasText:'202'});
        const firstReadCount = classroomReads;
        await firstSession.waitFor();
        assert.equal(await page.inputValue('#schedule-day-date'),offset(first,6));
        await firstSession.click();
        assert.doesNotMatch(await detail.innerText(),/202号|教B 202|17:45/);
        await shot('single-detail');
        await detail.locator('.study-remove').click();
        assert.match(await detail.innerText(),/14:10–15:00/);
        assert.match(await detail.innerText(),/教B 201/);
        assert.equal(await page.evaluate(()=>document.activeElement.textContent),'保留自习');
        assert.equal(await page.locator('#page-classrooms').isVisible(),false);
        await shot('single-confirm');
        await page.keyboard.press('Enter');
        assert.ok(await detail.locator('.study-remove').evaluate(el=>el===document.activeElement));
        await detail.locator('.study-remove').click();
        await page.keyboard.press('Escape');
        assert.ok(await firstSession.evaluate(el=>el===document.activeElement));
        await firstSession.click();
        await detail.locator('.study-remove').click();
        await page.mouse.click(3,3);
        await detail.waitFor({state:'hidden'});
        assert.equal(revision,1);
        assert.equal(changes.length,0);
        await firstSession.click();
        await detail.locator('.study-remove').click();
        await page.route('**/api/study-plan',route=>route.fulfill({status:503,json:{
            success:false,message:'同步失败，请重试。'}}),{times:1});
        await detail.locator('.study-confirm-remove').click();
        await detail.locator('[role=alert]').filter({hasText:'同步失败'}).waitFor();
        assert.equal(preferences.length,2);
        await shot('single-error');
        let releaseWrite;
        const waiting = new Promise(resolve=>{ releaseWrite=resolve; });
        await page.route('**/api/study-plan',route=>releaseWrite(route),{times:1});
        await detail.locator('.study-confirm-remove').click();
        const write = await waiting;
        assert.ok(await detail.locator('.study-confirm-remove').isDisabled());
        await page.keyboard.press('Escape');
        assert.ok(await detail.isVisible());
        await write.fallback();
        await detail.waitFor({state:'hidden'});
        assert.equal(changes.length,1);
        assert.deepEqual(changes[0],{target:{day:7,start:850,end:900},replacements:[]});
        await laterSession.waitFor();
        assert.equal(await firstSession.count(),0);
        assert.equal(preferences.length,1);
        assert.equal(await page.inputValue('#schedule-day-date'),offset(first,6));
        assert.ok(await page.locator('[data-agenda-day="7"][aria-pressed=true]').evaluate(el=>el===document.activeElement));
        assert.equal(classroomReads,firstReadCount,'取消不应加载整周规划或教室目录');
        await shot('cancelled-day');
        // Simulate an update from another device after opening an old card.
        await laterSession.click();
        await detail.locator('.study-remove').click();
        revision++;
        preferences[0] = {...preferences[0],start:985};
        await detail.locator('.study-confirm-remove').click();
        await detail.getByRole('button',{name:'刷新日程'}).click();
        await laterSession.filter({hasText:'16:25'}).waitFor();
        assert.equal(preferences.length,1);
        assert.equal(changes.length,1);
        // Lost response after the server commits: never offer to "keep" an already removed study.
        await laterSession.click();
        await detail.locator('.study-remove').click();
        await page.route('**/api/study-plan',route=>{
            assert.equal(route.request().method(),'PUT');
            preferences = [];
            revision++;
            return route.abort('failed');
        },{times:1});
        await detail.locator('.study-confirm-remove').click();
        await detail.getByRole('heading',{name:'保存结果待核对'}).waitFor();
        assert.doesNotMatch(await detail.innerText(),/保留自习/);
        await detail.getByRole('button',{name:'刷新日程'}).click();
        await agenda.getByText('这天没有安排').waitFor();
        assert.equal(await page.inputValue('#schedule-day-date'),offset(first,6));
        revision=0;
        preferences=[];
        splitDay=false;
        await page.click('#mobile-nav-more');
        await page.click('[data-page=classrooms]:visible');
        await page.click('[data-mode=weekly]');
        assert.equal(await page.inputValue('.finder [name=dorm]'),'D1');
        assert.equal(await page.inputValue('.finder [name=floor]'),'max2');
        await page.selectOption('.finder [name=campus]','高淳校区');
        assert.equal(await page.locator('.finder [name=dorm]').isVisible(),false);
        await page.selectOption('.finder [name=scope]','week');
        await page.click('.finder-details summary');
        await page.click('.finder [name=preferences][value=low]');
        await page.setViewportSize({width:320,height:568});
        await page.emulateMedia({colorScheme:'dark'});
        await shot('finder-expanded');
        const cta = await page.locator('.finder-submit').boundingBox();
        assert.ok(cta.y>=0 && cta.y+cta.height<=508,JSON.stringify(cta));
        await page.click('.finder-submit');
        await page.locator('.finder-expand summary').first().waitFor();
        assert.equal(await page.locator('.finder-expand summary').first().innerText(),'教B201');
        assert.ok(!/步行/.test(await finder.innerText()));
        assert.equal(await finder.locator('.finder-day').count(),7);
        await page.click('[data-skip="1"]');
        await shot('finder-week');
        const savePosition = await page.locator('.finder-save').boundingBox();
        assert.ok(savePosition.y+savePosition.height<=568);
        assert.ok(await page.locator('.finder-body').evaluate(el=>el.scrollWidth<=el.clientWidth+1));
        await page.locator('.finder-expand summary').first().click();
        await page.locator('.finder-expand[open] [data-choose][value="1"]').check();
        assert.doesNotMatch(await finder.innerText(),/\d+:\d+|分钟|小时|同楼|下次占用/);
        const existing = {day:1,start:500,end:600,campus:'仙林校区',building:'教C',room:'仙林校区 教C 301'};
        preferences = [existing];
        revision = 1;
        await page.click('.finder-save');
        await page.getByRole('heading',{name:'确认自习安排'}).waitFor();
        assert.equal(await page.locator('.finder-review').count(),5);
        await page.click('.finder-save');
        await finder.getByRole('heading',{name:'已加入日程表'}).waitFor();
        assert.ok(await finder.getByRole('button',{name:'查看周课表'}).isVisible());
        assert.equal(await finder.locator('.finder-review').count(),5);
        assert.doesNotMatch(await finder.innerText(),/教C 301|保留其他/);
        assert.deepEqual(preferences[0],existing);
        assert.equal(preferences[1].room,'高淳校区 教B 202');
        assert.equal(preferences[1].day,3);
        revision = 0;
        preferences = [];
        await page.click('.finder-close');
        await page.emulateMedia({colorScheme:'light'});
        await page.setViewportSize({width:1280,height:900});
        await page.selectOption('.finder [name=scope]','nextWeek');
        await page.route('**/api/study-plan?*',route=>{
            assert.equal(new URL(route.request().url()).searchParams.get('week'),'2');
            return route.fulfill({json:{success:true,account:user,data:{
                revision,first,week:2,slots:[],entries:[],confirmed:false}}});
        }, {times:1});
        await page.click('.finder-manage');
        await page.locator('.study-generate:enabled').waitFor();
        assert.equal(await page.inputValue('.study-week-select'),'2');
        await page.click('.study-plan-back');
        await page.selectOption('.finder [name=scope]','week');
        await page.selectOption('.finder [name=campus]','仙林校区');
        await page.click('.finder-details summary');
        await shot('finder-desktop');
        // 周三被临时考试拆成两段。先放弃整周预览，再取消周四、调整周五。
        const wed = {day:3,start:780,end:900,campus:'仙林校区',building:'教2',room:name};
        const thu = {...wed,day:4}, fri = {...wed,day:5};
        preferences = [{...wed,end:810},{...wed,start:840},thu,fri];
        revision = 1;
        await page.click('.finder-manage');
        await page.locator('.study-saved [data-remove]').nth(3).waitFor();
        await page.click('.study-generate');
        await page.click('.study-discard');
        await page.locator('.study-saved [data-remove]').nth(2).click();
        await page.locator('.study-saved [data-edit]').last().click();
        await fields.first().fill('1410');
        await fields.first().press('Enter');
        await page.click('.study-apply');
        await page.locator('.study-saved strong').filter({hasText:'14:10'}).waitFor();
        assert.equal(revision,1);
        const patch = await save(page);
        assert.deepEqual(patch.changes, {targets:[{day:4,start:780,end:900},{day:5,start:780,end:900}],
            replacements:[{...fri,start:850}]});
        assert.deepEqual(preferences,[{...wed,end:810},{...wed,start:840},{...fri,start:850}]);
        await page.click('.study-plan-back');
        preferences = [];
        revision = 0;
        await page.click('.finder-manage');
        await page.setViewportSize({width:320,height:844});
        await page.click('.study-periods summary');
        await page.locator('.study-periods select').last().selectOption('715');
        assert.equal(await fields.last().inputValue(), '11:55');
        await page.click('.study-periods summary');
        await fields.first().fill('1300');
        await fields.first().press('Enter');
        assert.equal(await fields.first().inputValue(),'13:00');
        await page.click('.study-range-presets button:first-child');
        await page.locator('.study-track input').first().press('ArrowRight');
        assert.equal(await fields.first().inputValue(), '08:25');
        await fields.first().fill('820');
        await fields.first().press('Enter');
        await fields.last().fill('1745');
        await fields.last().press('Enter');
        async function save(tab, expectedStatus = 200) {
            const [response] = await Promise.all([
                tab.waitForResponse(r => r.url().endsWith('/api/study-plan') && r.request().method() === 'PUT'),
                tab.click('.study-submit'),
            ]);
            assert.equal(response.status(),expectedStatus);
            return response.request().postDataJSON();
        }
        assert.equal(await page.locator('[data-days]:visible').count(),0);
        await page.click('.study-generate');
        await page.locator('.study-saved [data-remove]').nth(1).waitFor();
        assert.equal(await page.locator('.study-saved [data-remove]').count(),2);
        assert.equal(revision,0);
        await shot('preview');
        await page.locator('.study-saved [data-remove]').last().click();
        await page.locator('.study-saved [data-remove]').nth(1).waitFor({state:'detached'});
        assert.equal(revision,0);
        examsVerified = false;
        await save(page,503);
        await page.locator('.study-error').filter({hasText:examError}).waitFor();
        assert.equal(await page.locator('.study-saved [data-remove]').count(),1);
        assert.equal(revision,0);
        examsVerified = true;
        scheduleVerified = false;
        await save(page,503);
        await page.locator('.study-plan-note').filter({hasText:'无法核对本学期课程'}).waitFor();
        assert.equal(await page.locator('.study-saved [data-remove]').count(),1);
        assert.equal(revision,0);
        scheduleVerified = true;
        await save(page);
        assert.deepEqual(preferences.map(s=>s.day),[6]);
        await page.emulateMedia({colorScheme:'dark'});
        await page.evaluate(()=>window.scrollTo(0,0));
        await shot('weekly');
        await page.reload();
        await page.locator('#urgent-content').getByText('下一段自习',{exact:true}).waitFor();
        await page.click('#mobile-nav-schedule');
        await page.locator('.study-card').first().waitFor();
        assert.equal(await page.locator('.study-card').count(),2);
        await shot('grid');
        await page.locator('.study-card').first().click();
        await page.locator('#course-detail-modal').waitFor();
        const body = await page.locator('#course-detail-body').innerText();
        assert.ok(body.includes(name) && body.includes(other),body);
        examsVerified = false;
        await shot('transfer-detail');
        await page.click('.study-adjust');
        const editStart = detail.locator('.study-range-fields input').first();
        await editStart.waitFor();
        const campus = detail.getByRole('combobox',{name:'校区'});
        const building = detail.getByRole('combobox',{name:'教学楼'});
        assert.equal(await campus.locator('option:checked').innerText(),'全部校区');
        assert.equal(await building.locator('option:checked').innerText(),'全部教学楼');
        await campus.selectOption('高淳校区');
        await building.selectOption('教A');
        assert.equal(await detail.locator('.study-periods select').first().locator('option').count(),11);
        assert.equal(await detail.locator('.study-periods select').first().locator('option').nth(1).getAttribute('value'),'480');
        assert.equal(await editStart.inputValue(),'08:20');
        await editStart.fill('910');
        await editStart.press('Enter');
        await detail.getByRole('button',{name:'取消',exact:true}).click();
        await detail.locator('.study-adjust').click();
        assert.equal(await campus.inputValue(),'');
        assert.equal(await building.inputValue(),'');
        assert.equal(await editStart.inputValue(),'08:20');
        await shot('edit');
        await editStart.fill('905');
        await editStart.press('Enter');
        await detail.locator('.study-preview').click();
        await detail.locator('.study-detail-error').filter({hasText:examError}).waitFor();
        assert.equal(await editStart.inputValue(),'09:05');
        assert.ok(await detail.locator('.study-preview').isEnabled());
        assert.equal(preferences[0].start,500);
        examsVerified = true;
        await detail.locator('.study-preview').click();
        await detail.locator('.study-detail-room').filter({hasText:'09:05'}).waitFor();
        await shot('edit-preview');
        await detail.getByRole('button',{name:'继续修改'}).click();
        assert.equal(await editStart.inputValue(),'09:05');
        await detail.locator('.study-preview').click();
        assert.equal(preferences[0].start,500);
        await detail.locator('.study-confirm-edit').click();
        await detail.waitFor({state:'hidden'});
        assert.equal(preferences[0].start,545);
        assert.equal(preferences.length,1);
        assert.ok(await page.locator('.study-card').first().getAttribute('title').then(s=>s.includes('09:05')));
        assert.ok(await page.locator('#schedule-content').isVisible());
        await page.click('#mobile-nav-more');
        await openStudyFinder(moreTools);
        await page.click('.finder-manage');
        await page.locator('.study-saved strong').filter({hasText:'09:05'}).waitFor();
        const second = await browser.newPage({viewport:{width:1280,height:900}});
        await second.clock.setFixedTime(now);
        second.setDefaultTimeout(5000);
        second.on('pageerror', e => errors.push(e.message));
        await second.route('**/*',handler);
        await second.goto('http://urp.test/');
        await second.waitForFunction(()=>window.URP?.store.getState().currentUsername==='study-offline');
        await second.click('#desktop-nav-more summary');
        await second.click('[data-page=classrooms]:visible');
        await second.click('[data-mode=weekly]');
        await second.click('.finder-manage');
        await second.locator('.study-saved strong').filter({hasText:'09:05'}).waitFor();
        // Re-opening and generating again must not resurrect the removed Sunday.
        await second.click('.study-generate');
        await second.locator('.study-saved strong').filter({hasText:'09:05'}).waitFor();
        assert.equal(await second.locator('.study-saved [data-remove]').count(),1);
        assert.equal(revision,2);
        await page.click('.study-saved [data-remove]');
        await page.locator('.study-saved [data-remove]').waitFor({state:'detached'});
        assert.equal(preferences.length,1);
        await second.click('.study-saved [data-edit]');
        await second.locator('.study-range-fields input').first().fill('930');
        await second.locator('.study-range-fields input').first().press('Enter');
        await second.click('.study-apply');
        await second.locator('.study-saved strong').filter({hasText:'09:30'}).waitFor();
        assert.equal(preferences[0].start,545);
        await save(second);
        await save(page,409);
        assert.equal(preferences[0].start,570);
        await page.click('#mobile-nav-schedule');
        await page.locator('.study-card').last().click();
        await page.click('.study-remove');
        await detail.locator('.study-confirm-remove').waitFor();
        assert.match(await detail.innerText(),/09:30–16:05/);
        assert.match(await detail.innerText(),/16:05–17:45/);
        await shot('transfer-confirm');
        assert.equal(preferences.length,1);
        await detail.locator('.study-confirm-remove').click();
        await detail.waitFor({state:'hidden'});
        assert.deepEqual(changes.at(-1), {target:{day:6,start:570,end:1065},replacements:[]});
        assert.ok(await page.locator('#schedule-content').isVisible());
        assert.equal(await page.locator('.study-card').count(),0);
        assert.ok(await page.locator('#schedule-week-picker').evaluate(el=>el===document.activeElement));
        assert.equal(preferences.length,0);
        await page.reload();
        await page.click('#mobile-nav-schedule');
        await page.locator('.is-current .course-card').first().waitFor();
        assert.equal(await page.locator('.study-card').count(),0);
        assert.deepEqual(errors,[]);
        console.log('单节教室查询、考试占用、弹窗关闭与焦点恢复、一键预览、单次调整和取消、确认保存、跨设备同步及版本冲突保护通过');
    } finally { await browser.close(); }
})().catch(error => {console.error(error);process.exitCode=1;});
