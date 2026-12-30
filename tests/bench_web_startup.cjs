// node tests/bench_web_startup.cjs [基线源码目录] [测量轮数]。使用本地 HTTP、真实模板和全新浏览器上下文。
// URP_PYTHON 指定已装项目依赖的解释器，PLAYWRIGHT_MODULE 指定 Playwright。CHAT_ENABLED=1 测启用聊天的首页。
// GRADE_INTENT_MS=250 在点击前先聚焦成绩入口 250 毫秒，同时核验预取不触发查分。
// BIND_DELAY_MS=300 模拟绑定接口多等 300 毫秒。记录首次内容绘制和首页安排就绪时间。
const assert = require('node:assert/strict');
const {execFileSync} = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');
const {gzipSync} = require('node:zlib');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const root = path.resolve(__dirname, '..');
const iterations = Number(process.argv[3] || 7);
const chat = process.env.CHAT_ENABLED === '1';
const intent = Number(process.env.GRADE_INTENT_MS || 0);
const bindDelay = Number(process.env.BIND_DELAY_MS || 0);
const network = {offline:false, latency:40, downloadThroughput:500000, uploadThroughput:125000};
const python = process.env.URP_PYTHON || path.join(root, '.venv/bin/python');
const types = {js:'text/javascript', css:'text/css', svg:'image/svg+xml', png:'image/png',
    webmanifest:'application/manifest+json'};
assert(Number.isInteger(iterations) && iterations > 0);
assert(Number.isInteger(intent) && intent >= 0);
assert(Number.isInteger(bindDelay) && bindDelay >= 0 && bindDelay < 15000);

// 配置、考试缓存和 Flask 客户端均在临时目录内创建，不加载 app.py 或实际账号。
function fixture(source) {
    const result = execFileSync(python, ['-IB', '-c', `
import json, os, sys, tempfile
from pathlib import Path
from unittest.mock import patch
from flask import Flask
from jinja2 import Environment, FileSystemLoader
root = Path(sys.argv[1])
sys.path.insert(0, str(root))
with tempfile.TemporaryDirectory() as d:
    os.chdir(d)
    from routes.data_routes import data_bp
    env = Environment(loader=FileSystemLoader(root / 'templates'), autoescape=True)
    env.globals['static_versioned'] = lambda name: '/static/' + name + '?v=1'
    html = env.get_template('index.html').render(ad={'enabled':False}, chat_enabled=sys.argv[2]=='1')
    folder = Path('user_data/demo')
    folder.mkdir(parents=True)
    (folder/'exams.json').write_text('{}')
    app=Flask(__name__)
    app.register_blueprint(data_bp)
    user=dict(username='demo',device_id='test',bind_time='first')
    with patch('auth.get_user_by_device',return_value=user):
        exams=app.test_client().get('/api/exams',headers={'X-Device-ID':'test','X-Calendar-Version':'1'}).json
    assert exams['success'] and exams['exams']==[] and not exams['cache_stale']
    print(json.dumps(dict(html=html,exams=exams)))
`, source, chat ? '1':'0'], {encoding:'utf8'});
    return JSON.parse(result);
}

function originFor(source) {
    const {html, exams} = fixture(source);
    const compressedHtml = gzipSync(html, {level:6});
    const files = new Map();
    const responses = {
        '/api/check_bind':{bound:true, username:'demo'},
        '/api/urgent_event':{event:{current_week:1,current:null,next:null,current_exams:[],
            completed:[],upcoming:[],upcoming_exams:[]}},
        '/api/member/status':{data:{is_member:true, member_type:'basic'}},
        '/api/exams':exams, '/api/update_exams':{data:{}},
        '/api/grades/latest_summary':{semester:'2026秋', passed:[{course:'性能对照课',credit:'3',score:'95'}],
            failed:{current:[],past:[]}},
        '/api/grades/latest_makeup':{latest_session:null,latest_published:null},
        '/api/grades/gpa':{gpa:{学分绩点:'3.8'}},
        '/api/grade-alerts':{ok:true,state:'off'},
        '/api/chat/unread':{data:{enabled:true,viewer_key:'local',latest_id:0}},
    };
    const requests = [];
    const server = http.createServer((req, res) => {
        const pathname = new URL(req.url,'http://localhost').pathname;
        let type = 'application/json', data;
        if (pathname === '/') {
            type = 'text/html';
            data = compressedHtml;
            res.setHeader('Content-Encoding','gzip');
        } else if (pathname.startsWith('/static/')) {
            const file = path.resolve(source,'.'+pathname);
            type = types[path.extname(file).slice(1)];
            if (!type || !file.startsWith(path.join(source,'static')+path.sep) || !fs.existsSync(file)) {
                res.writeHead(404); res.end(); return;
            }
            if (!files.has(file)) {
                const raw = fs.readFileSync(file);
                files.set(file, {raw:raw.length, gzip:gzipSync(raw,{level:6})});
            }
            const asset = files.get(file);
            data = asset.gzip;
            res.setHeader('Content-Encoding','gzip');
            if (/\.(js|css)$/.test(file)) {
                requests.push({path:pathname,raw:asset.raw,gzip:data.length});
            }
        } else {
            requests.push({path:pathname,method:req.method});
            const payload = {success:true,account:'demo',announcements:[],...responses[pathname]};
            if (req.headers['x-announcement-summary'] === '1') {
                payload.announcement_summary = {success:true,unread_count:0,preview:null};
            }
            if (req.headers['x-feedback-summary'] === '1') {
                payload.feedback_summary = {success:true,account:'demo',unread_count:0,latest_reply_id:0};
            }
            data = Buffer.from(JSON.stringify(payload));
        }
        res.writeHead(200, {'Content-Type':type, 'Content-Length':data.length, 'Cache-Control':'no-store'});
        if (bindDelay && pathname === '/api/check_bind') setTimeout(() => res.end(data), bindDelay);
        else res.end(data);
    });
    return {server,requests};
}

async function sample(browser, endpoint) {
    const {server,requests} = endpoint;
    requests.length = 0;
    const origin = 'http://127.0.0.1:' + server.address().port;
    const context = await browser.newContext({serviceWorkers:'block',reducedMotion:'reduce',viewport:{width:1280,height:900}});
    try {
        const page = await context.newPage();
        const problems=[];
        page.on('pageerror', error => problems.push(error.message));
        page.on('response', response => { if (!response.ok()) problems.push(new URL(response.url()).pathname); });
        const cdp = await context.newCDPSession(page);
        await cdp.send('Network.enable');
        await cdp.send('Network.emulateNetworkConditions',network);
        await page.addInitScript(() => {
            window.timings = {};
            const watch = new MutationObserver(() => {
                if (!timings.home && document.querySelector('#page-home.active .home-state-empty')) {
                    timings.home = performance.now();
                }
                if (timings.examStart && !timings.exam && document.querySelector('#exams-content')?.textContent.includes('暂无考试安排')) {
                    timings.exam = performance.now() - timings.examStart;
                }
                if (timings.gradeStart && !timings.grade && document.querySelector('#grades-content')?.textContent.includes('性能对照课')) {
                    timings.grade = performance.now() - timings.gradeStart;
                }
                if (timings.repeatStart && !timings.repeat && document.querySelector('#grades-content')?.textContent.includes('性能对照课')) {
                    timings.repeat = performance.now() - timings.repeatStart;
                }
            });
            watch.observe(document,{childList:true,subtree:true});
        });
        await page.goto(origin, {timeout:15000});
        await page.waitForFunction(() => timings.home > 0);
        assert.equal(requests.filter(r => r.path === '/api/check_bind').length, 1);
        const assets=requests.filter(item=>item.raw);
        const totals = {js:assets.filter(item=>item.path.endsWith('.js')).length,
            css:assets.filter(item=>item.path.endsWith('.css')).length,
            raw:assets.reduce((n,s)=>n+s.raw,0),gzip:assets.reduce((n,s)=>n+s.gzip,0)};
        await page.evaluate(() => { timings.examStart=performance.now(); openScheduleExams(); });
        await page.waitForFunction(() => timings.exam > 0);
        const calls = requests.filter(item => /\/(?:update_)?exams$/.test(item.path)).map(r=>r.method+' '+r.path);
        await page.keyboard.press('Escape');
        await page.locator('#exams-modal').waitFor({state:'hidden'});
        // 默认直接打开，量出首次进入成绩页的完整代价。
        const gradeQueries = () => requests.filter(r => r.path === '/api/grades/latest_summary').length;
        if (intent) {
            await page.locator('.home-feature-card[onclick*="grades"]').focus();
            await page.waitForTimeout(intent);
        }
        assert.equal(gradeQueries(), 0);
        await page.evaluate(() => { timings.gradeStart=performance.now(); openHomeShortcut('grades'); });
        await page.waitForFunction(() => timings.grade > 0);
        assert.equal(gradeQueries(), 1);
        await Promise.all([page.waitForResponse('**/api/urgent_event'), page.evaluate(() => switchPage('home'))]);
        await page.evaluate(() => { timings.repeatStart=performance.now(); openHomeShortcut('grades'); });
        await page.waitForFunction(() => timings.repeat > 0);
        assert.equal(gradeQueries(), 2);
        const times=await page.evaluate(() => ({
            fcp:performance.getEntriesByName('first-contentful-paint')[0].startTime,
            bind:performance.getEntriesByType('resource').find(e=>e.name.endsWith('/api/check_bind')).startTime,
            home:timings.home, exam:timings.exam, grade:timings.grade, repeat:timings.repeat,
        }));
        assert.deepEqual(problems,[]);
        return {totals, calls, times};
    } finally { await context.close(); }
}

function summarize(rows) {
    const {totals,calls}=rows[0];
    for(const row of rows) {
        assert.deepEqual(row.totals,totals);
        assert.deepEqual(row.calls,calls);
    }
    const values={};
    for(const key of Object.keys(rows[0].times)) {
        const times=rows.map(r=>r.times[key]).sort((a,b)=>a-b);
        const middle = Math.floor(times.length/2);
        values[key+'_median_ms'] = +((times[middle]+times[times.length-1-middle])/2).toFixed(1);
        values[key+'_p95_ms'] = +times[Math.ceil(times.length*.95)-1].toFixed(1);
    }
    return {assets:totals,exam_calls:calls,...values,samples_ms:rows.map(r=>r.times)};
}

(async () => {
    const targets = process.argv[2] ? [path.resolve(process.argv[2]), root] : [root];
    const endpoints=targets.map(originFor);
    const browser=await chromium.launch({headless:true,args:['--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1']});
    try {
        for(const {server} of endpoints) await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
        const rows=targets.map(()=>[]);
        for(let i=0;i<=iterations;i++) {
            const order=Array.from(endpoints.keys());
            if(i%2)order.reverse();
            for(const n of order) {
                const result=await sample(browser,endpoints[n]);
                if(i)rows[n].push(result);
            }
        }
        console.log(JSON.stringify({browser:browser.version(),network,iterations,chat,bind_delay_ms:bindDelay,grade_intent_ms:intent,
            ...(rows.length===2 && {baseline:summarize(rows[0])}),current:summarize(rows.at(-1))},null,2));
    } finally {
        for(const {server} of endpoints)server.close();
        await browser.close();
    }
})().catch(e=>{console.error(e);process.exitCode=1});
