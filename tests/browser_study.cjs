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
const today = new Date(Date.now() + 8*3600000).toISOString().slice(0,10);
const first = offset(today, -((new Date(today).getUTCDay() + 6)%7));
const periods = [[500,545],[555,600],[615,660],[670,715],[850,895],[905,950],[965,1010],[1020,1065],[1140,1185],[1195,1240]];
const name = '仙林校区 教2 201', other = '仙林校区 教2 202';
const segments = [{start:500,end:965,name},{start:965,end:1065,name:other}];
const user = 'study-offline';

(async () => {
    const browser = await chromium.launch({headless:true});
    try {
        const page = await browser.newPage({viewport:{width:1280,height:900}, reducedMotion:'reduce'});
        page.setDefaultTimeout(5000);
        const errors = [];
        page.on('pageerror', e => errors.push(e.message));
        let revision = 0, preferences = [];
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
                    assert.equal(payload.first,first);
                    if (payload.revision !== revision) return route.fulfill({status:409,json:{success:false,message:'计划已在其他设备更新，请刷新计划。'}});
                    if (Array.isArray(payload.slots)) {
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
                reply.data = {revision,slots,first,week,confirmed:revision>0,
                    skipped:[{day:3,start:500,end:1065,reason:'与课程或考试冲突'}],
                    entries:slots.flatMap(slot=>segments.map((s,i)=>({...s,day:slot.day,week,
                        start: i===0?slot.start:s.start,end:i===1?slot.end:s.end})))};
            }
            if (p === '/api/classrooms/study') {
                assert.ok(request.headers()['x-device-id']);
                const {start=500,end=600,date=first,slots,week} = request.postDataJSON();
                const moving = start===500 && end===1065;
                reply.data = slots ? {entries: slots.flatMap(slot => segments.map(s => ({...s,day:slot.day}))),week} :
                    {date,week:1,day:1,start,end,first,last:offset(first,174),today,periods,total:2,
                    campuses:['仙林校区'],buildings:{'仙林校区':['教2']},updated_at:'2026-09-07 04:05:00',
                    reason:moving?'按楼栋、楼层和房号估算':'与上一节课同一教室',conflict:false,
                    rooms:moving?[]:[{name,next:965},{name:other,next:null}],segments:moving?segments:[{name,start,end}]};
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
        await page.click('#desktop-nav-more summary');
        await page.click('[data-page=classrooms]:visible');
        await page.locator('.study-stop').waitFor();
        await shot('desktop');
        assert.equal(await page.locator('.study-more').isVisible(), false);
        await page.click('.study-periods summary');
        await page.locator('.study-periods select').last().selectOption('715');
        assert.equal(await page.locator('.study-range-fields input').last().inputValue(), '11:55');
        await page.click('.study-periods summary');
        await page.locator('.study-stop').waitFor();
        await page.fill('.study-filter input','202');
        assert.equal(await page.locator('.study-alternatives strong').innerText(),other);
        const fields = page.locator('.study-range-fields input');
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
        await page.locator('.study-stop').nth(1).waitFor();
        assert.equal(await page.locator('.study-filter').isVisible(),false);
        for(const width of [390,320]) {
            await page.setViewportSize({width,height:844});
            await shot('mobile-'+width);
        }
        async function save(tab, expectedStatus = 200) {
            const [response] = await Promise.all([
                tab.waitForResponse(r => r.url().endsWith('/api/study-plan') && r.request().method() === 'PUT'),
                tab.click('.study-submit'),
            ]);
            assert.equal(response.status(),expectedStatus);
        }
        await page.click('[data-mode=weekly]');
        assert.equal(await page.locator('[data-days]:visible').count(),0);
        await page.click('.study-generate');
        await page.locator('.study-saved [data-remove]').nth(1).waitFor();
        assert.equal(await page.locator('.study-saved [data-remove]').count(),2);
        assert.equal(revision,0);
        await shot('preview');
        await page.locator('.study-saved [data-remove]').last().click();
        await page.locator('.study-saved [data-remove]').nth(1).waitFor({state:'detached'});
        assert.equal(revision,0);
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
        await page.click('.study-adjust');
        await page.locator('.study-apply').waitFor();
        assert.equal(await fields.first().inputValue(),'08:20');
        await fields.first().fill('905');
        await fields.first().press('Enter');
        await page.click('.study-apply');
        await page.locator('.study-saved strong').filter({hasText:'09:05'}).waitFor();
        assert.equal(preferences[0].start,500);
        await save(page);
        assert.equal(preferences[0].start,545);
        assert.equal(preferences.length,1);
        const second = await browser.newPage({viewport:{width:1280,height:900}});
        second.setDefaultTimeout(5000);
        second.on('pageerror', e => errors.push(e.message));
        await second.route('**/*',handler);
        await second.goto('http://urp.test/');
        await second.waitForFunction(()=>window.URP?.store.getState().currentUsername==='study-offline');
        await second.click('#desktop-nav-more summary');
        await second.click('[data-page=classrooms]:visible');
        await second.click('[data-mode=weekly]');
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
        await page.locator('.study-card').first().click();
        await page.click('.study-remove');
        await page.locator('.study-submit:enabled').waitFor();
        assert.equal(preferences.length,1);
        await save(page);
        assert.equal(preferences.length,0);
        await page.reload();
        await page.click('#mobile-nav-schedule');
        await page.locator('.is-current .course-card').first().waitFor();
        assert.equal(await page.locator('.study-card').count(),0);
        assert.deepEqual(errors,[]);
        console.log('一键预览、单次调整和取消、确认保存、跨设备同步及版本冲突保护通过');
    } finally { await browser.close(); }
})().catch(error => {console.error(error);process.exitCode=1;});
