const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const scripts = ['admin.js','admin-overview.js'].map(name=>fs.readFileSync('static/js/'+name,'utf8'));
function stats() {
    return {success:true,date:'2026-10-25',generated_at:'2026-10-25T01:00:00+08:00',total:16,
        membership_growth:{current:6,previous:4,rate:50,baseline_date:'2026-10-18'},
        membership_rates:{grades:[{grade:'2023',users:4,members:1},{grade:null,users:12,members:5}]},
        daily:[['09-25',2],['09-26',3],['10-10',4],['10-18',1],['10-19',2],['10-25',4]]
            .map(([day,count])=>({date:'2026-'+day,count}))};
}
function page(respond=stats) {
    const elements=new Map(),timers=new Map(),events={},requests=[];
    let elapsed=0,seq=0;
    class Clock extends Date {
        constructor(...args) { super(...(args.length?args:[Clock.now()])); }
        static now(){return Date.parse('2031-01-01T00:00:00Z')+elapsed;}
    }
    const node=id=>{
        if(!elements.has(id))elements.set(id,{setAttribute(){},removeAttribute(){},classList:{contains:()=>false},
            addEventListener(type,f){this[type]=f;},value:'',innerHTML:'',textContent:''});
        return elements.get(id);
    };
    const browser=vm.createContext({
        window:{}, Date:Clock, Intl, AbortController,
        document:{visibilityState:'visible',getElementById:node,querySelector:node,querySelectorAll:()=>[],
            addEventListener:(type,cb)=>(events[type]??=[]).push(cb),
            createElement(){return {get innerHTML(){return String(this.textContent).replaceAll('<','&lt;');}};}},
        setTimeout(cb,delay){timers.set(++seq,{cb,delay,due:elapsed+delay});return seq;},
        clearTimeout:id=>timers.delete(id),
        fetch:async(url,options)=>{
            requests.push({url,options});
            const answer=await respond(url);
            if(!answer)throw new Error('offline');
            if(url==='/api/admin/users')return {ok:true,json:async()=>answer};
            let data;
            if(url.includes('activity'))data={date:answer.date,active_users:0};
            if(url.includes('expiry'))data={active:6,expired:0,unbound:1,durations:[{count:0,max_days:7},{count:2,max_days:30}],
                months:[],generated_at:answer.generated_at};
            if(url.endsWith('/overview'))data={date:answer.date,generated_at:answer.generated_at,tasks:{},payments:answer.payments};
            return {ok:true,json:async()=>({success:true,data})};
        }
    });
    scripts.forEach(source=>vm.runInContext(source,browser));
    vm.runInContext("adminSession={headers:{'X-Admin-Key':'test'}};",browser);
    // 复用真正的事件分发语义，让概览和教务线路各自的 visibilitychange 都得到调用。
    // 这些测试仅验证快照请求、计时器和生成的统计，布局事件由浏览器用例覆盖。
    return {node,requests,timers,load:()=>browser.loadUsers(),html:()=>node('users-list').innerHTML,
        visibility(value){browser.document.visibilityState=value;events.visibilitychange.forEach(f=>f());},
        async advance(ms){
            elapsed+=ms;
            for(const [id,timer] of [...timers])if(timer.due<=elapsed){timers.delete(id);await timer.cb();}
        }};
}
test('按北京时间统计首绑，7/30 日含今日，周对比排除未结束的今天',async()=>{
    const s=page();
    await s.load();
    assert.equal(s.node('today-new-count').textContent,'4');
    assert.equal(s.node('all-user-count').textContent,'累计绑定 16');
    assert.match(s.html(),/近 7 日 <b>6 人/);
    assert.match(s.html(),/近 30 日 <b>14 人/);
    assert.match(s.html(),/10\/18 至 10\/24 · 3 人/);
    assert.match(s.html(),/10\/11 至 10\/17 · 0 人/);
    assert.doesNotMatch(s.html().split('<details')[0],/10\/25/);
    assert.equal(s.html().match(/class="plot-day/g).length,7);
    assert.equal(s.html().match(/<dt>/g).length,14);
    assert.equal(s.requests.length,3);
});
test('年级表显示未识别组及会员比例，去除重复饼图，不泄露额外维度',async()=>{
    const s=page();
    await s.load();
    const html=s.node('grade-report').innerHTML;
    assert.match(html,/累计绑定/);
    assert.doesNotMatch(html,/conic-gradient/);
    assert.match(html,/2023 级/);
    assert.match(html,/25.0%/);
    assert.match(html,/未识别/);
    assert.doesNotMatch(html,/按专业|专业 011/);
});
test('有绑定历史的会员净增明确标注日期、基数、增长与下降，零基数不虚报百分比',async()=>{
    for(const [current,previous,rate,expected] of [[6,4,50,'+2 人 · +50.0%'],[3,5,-40,'-2 人 · -40.0%'],
        [3,3,0,'0 人 · 0.0%'],[3,0,null,'基数为零，无法计算增长率']]){
        const s=page(()=>({...stats(),membership_growth:{current,previous,rate,baseline_date:'2026-10-18'}}));
        await s.load();
        const html=s.node('member-growth').innerHTML;
        assert.ok(html.includes(expected));
        assert.match(html,/2026-10-18 日终/);
        assert.match(html,/有绑定记录/);
    }
});
test('逐日明细承接窗口前用户，缺失日期沿用上次累计，不归入无日期账号',async()=>{
    const s=page(()=>({...stats(),total:17}));
    await s.load();
    const labels=[...s.html().matchAll(/累计 (\d+) 人/g)].map(m=>Number(m[1])).reverse();
    assert.deepEqual(labels,[9,9,9,9,9,9,10,12,12,12,12,12,12,16]);
    assert.match(s.html(),/1 个账号缺少有效首绑日期/);
});
test('重复刷新合并在途请求，所有请求携带权限，禁用缓存',async()=>{
    const s=page();
    await Promise.all([s.load(),s.load()]);
    assert.equal(s.requests.length,3);
    for (const {options} of s.requests){
        assert.equal(options.headers['X-Admin-Key'],'test');
        assert.equal(options.cache,'no-store');
    }
    assert.match(s.node('users-stats-status').textContent,/2026-10-25 01:00/);
    await s.load();
    assert.equal(s.requests.length,6);
});
test('局部失败不展示旧数字或假零，刷新可恢复',async()=>{
    let fail=true;
    const s=page(url=>fail && url.endsWith('/users')?null:stats());
    await s.load();
    assert.equal(s.node('today-new-count').textContent,'暂不可用');
    assert.equal(s.node('today-active-count').textContent,'0');
    fail=false;
    await s.load();
    assert.equal(s.node('today-new-count').textContent,'4');
});
function boundary() {
    let day=25;
    const s=page(()=>day==null?null:{...stats(), date:'2026-10-'+day, generated_at:day===25?
        '2026-10-25T23:59:59+08:00':'2026-10-26T00:00:00+08:00'});
    s.next=n=>{day=n;};
    return s;
}
test('以服务端时间校准北京时间，零点刷新一次后安排下一天',async()=>{
    const s=boundary();
    await s.load();s.next(26);
    assert.deepEqual([...s.timers.values()].map(t=>t.delay),[1000]);
    await s.advance(1000);
    assert.equal(s.node('today-new-count').textContent,'0');
    assert.deepEqual([...s.timers.values()].map(t=>t.delay),[86400000]);
    assert.equal(s.requests.length,6);
});
test('隐藏时停止跨日计时，返回后仅补读一次',async()=>{
    const s=boundary();
    await s.load();s.visibility('hidden');
    assert.equal(s.timers.size,0);
    s.next(26);await s.advance(2000);
    assert.equal(s.requests.length,3);
    s.visibility('visible');await s.load();s.visibility('visible');
    assert.equal(s.requests.length,6);
    assert.equal(s.timers.size,1);
});
test('换日读取失败不反复重试',async()=>{
    const s=boundary();
    await s.load();s.next(null);
    await s.advance(1000);await s.advance(86400000);
    assert.equal(s.requests.length,6);
    assert.equal(s.timers.size,0);
    assert.match(s.node('users-stats-status').textContent,/刷新失败/);
});
test('零点前后的分区只重读旧日，重复过期时不能把昨天标成今天',async()=>{
    const s=page(url=>url.endsWith('/users') ? {...stats(),date:'2026-10-26',generated_at:'2026-10-26T00:00:00+08:00'} : stats());
    await s.load();
    assert.equal(s.requests.length,5);
    assert.equal(s.node('today-active-count').textContent,'暂不可用');
    assert.equal(s.node('today-paid-amount').textContent,'暂不可用');
    assert.equal(s.node('today-new-count').textContent,'0');
    assert.match(s.node('users-stats-status').textContent,/部分统计不可用/);
});
test('扣佣后保留负值、分位精度与方向，缺失金额不可当零',async()=>{
    const payments = {
        today:{amount:'12345678901234567890.01',after_rewards:'-0.05',orders:1,payers:1},
        month:{after_rewards:'-0.05'},week:{after_rewards:'-0.05'},
        closed_week:{after_rewards:'-0.05'}, previous_week:{after_rewards:'0.10'},
        daily:Array.from({length:14},(_,i)=>({date:'2026-10-'+(11+i),after_rewards:i===0?'0.10':i===7?'-0.05':'0.00'}))
    };
    const s=page(()=>({...stats(),payments}));
    await s.load();
    assert.equal(s.node('today-after-amount').textContent,'−¥0.05');
    assert.equal(s.node('today-paid-amount').textContent,'¥12,345,678,901,234,567,890.01');
    assert.match(s.node('income-trend').innerHTML,/较前 7 天少 ¥0\.15/);
    assert.match(s.node('income-trend').innerHTML,/line-point negative/);
    payments.today.after_rewards=null;
    payments.daily[0].after_rewards=null;
    await s.load();
    assert.equal(s.node('today-after-amount').textContent,'金额未知');
    assert.match(s.node('income-trend').innerHTML,/暂不比较/);
});
