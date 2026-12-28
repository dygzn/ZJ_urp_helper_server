// 各区块独立读取。图表切换、年级排序与流水时间切换复用本次快照。
const AdminOverview = (() => {
    const byId = id => document.getElementById(id);
    function set(id, value) {
        const node = byId(id);
        node.textContent = value;
        if (node.matches?.('.today-stat dd:first-of-type')) {
            node.classList.toggle('long-figure', String(value).length > 8);
            node.classList.toggle('unknown-figure', !/\d/.test(value));
        }
    }
    const format = value => value == null ? '未提供' : Number(value).toLocaleString('zh-CN');
    // 后端使用两位小数的字符串，保留大额合计的每一分。
    function money(value) {
        if (!/^-?\d+(?:\.\d{1,2})?$/.test(String(value))) return '金额未知';
        const [yuan, fen = ''] = String(value).split('.');
        return (yuan.startsWith('-') ? '−¥' : '¥') + yuan.replace('-', '').replace(/\B(?=(\d{3})+(?!\d))/g, ',') + '.' + fen.padEnd(2, '0');
    }
    const note = text => `<p class="report-note">${escapeHtml(text)}</p>`;
    const rows = entries => `<dl class="report-lines">${entries.map(([label, value]) =>
        `<div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd></div>`).join('')}</dl>`;
    const time = stamp => stamp ? stamp.slice(0, 16).replace('T', ' ') : '';
    const dateLabel = date => date.slice(5).replace('-', '/');
    function periodLabel(from, stamp) {
        const end = time(stamp);
        const sameYear = from.slice(0,4) === end.slice(0,4);
        const startLabel = sameYear ? dateLabel(from) : from;
        const endLabel = sameYear ? dateLabel(end) : end;
        return (from === end.slice(0,10) ? '今日 00:00 至 ' + end.slice(11) : startLabel + ' 至 ' + endLabel) + ' · 北京时间';
    }
    const dateFor = (date, ago) => new Date(Date.parse(date + 'T00:00:00Z') - ago * 86400000).toISOString().slice(0, 10);
    const nowBeijing = () => new Date(Date.now() + clockOffset + 8 * 3600000);
    const busy = new Map();
    let users = null, overview = null;
    let revenue = 'after_rewards', period = 'today';
    let clockOffset = 0, snapshotDate = '', midnightTimer = null;
    const visible = () => adminSession && document.visibilityState !== 'hidden' && adminView === 'users';

    function stop() {
        clearTimeout(midnightTimer);
        midnightTimer = null;
    }

    function schedule() {
        stop();
        if (!visible() || !snapshotDate) return;
        const now = nowBeijing();
        const delay = 86400000 - now.getTime() % 86400000;
        midnightTimer = setTimeout(() => {
            midnightTimer = null;
            if (visible()) return refresh();
        }, delay);
    }

    document.addEventListener('visibilitychange', () => {
        if (!visible()) return stop();
        if (snapshotDate && snapshotDate !== nowBeijing().toISOString().slice(0, 10)) refresh();
        else schedule();
    });

    function read(path) {
        if (busy.has(path)) return busy.get(path);
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 10000);
        const job = (async () => {
            const response = await adminFetch('/api/admin/' + path, {cache: 'no-store', signal: controller.signal});
            const result = await response.json();
            if (!response.ok || !result.success) throw new Error('统计加载失败');
            return path === 'users' ? result : result.data;
        })().finally(() => {
            clearTimeout(timeout);
            busy.delete(path);
        });
        busy.set(path, job);
        return job;
    }

    // 数轴始终包含零。金额只在绘图定位时转为浮点，显示和比较保留到分。
    function scaleFor(series, currency) {
        const values = series.flatMap(d => [Number(d.count) || 0, Number(d.prior) || 0]);
        const high = Math.max(0, ...values);
        const low = Math.min(0, ...values);
        const target = Math.max((high - low) / 3, currency ? 0.01 : 1);
        const magnitude = 10 ** Math.floor(Math.log10(target));
        const step = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].map(n => n * magnitude)
            .find(n => n >= target && (currency || Number.isInteger(n)));
        const bottom = Math.floor(low / step);
        const top = high || low ? Math.ceil(high / step) : 3;
        const position = n => 100 * (top - n / step) / (top - bottom);
        const ticks = Array.from({length: top - bottom + 1}, (_, i) => (top - i) * step);
        return {position, ticks};
    }

    function axisLabel(n) {
        const magnitude = Math.abs(n);
        if (magnitude >= 1e8) return +((n / 1e8).toFixed(2)) + '亿';
        if (magnitude >= 1e4) return +((n / 1e4).toFixed(2)) + '万';
        return String(+n.toFixed(2));
    }

    function trendPlot(series, value, {currency = false, paired = true} = {}) {
        const {position, ticks} = scaleFor(series, currency);
        const zero = position(0);
        const grid = ticks.map(tick => `<div class="axis-line${tick === 0 ? ' zero' : ''}" style="top:${position(tick)}%">
            <span>${axisLabel(tick)}</span></div>`).join('');
        function bar(n, cls) {
            if (n == null) return '<i class="uncounted"></i>';
            const y = position(Number(n));
            return `<i class="${cls}" style="top:${y}%;height:${zero-y}%"></i>`;
        }
        // 线图与各日的指针目标使用同一组坐标，窄屏下圆点、文字和描边保持原尺寸。
        function linePlot() {
            const coords = key => series.map((d,i) =>
                `${(i+0.5)*100/series.length},${position(Number(d[key]))}`).join(' ');
            const current = coords('count');
            const offset = 50 / series.length;
            return `<svg class="income-lines" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
                <defs><linearGradient id="income-fill" x1="0" x2="0" y1="0" y2="1">
                    <stop offset="0" stop-color="currentColor" stop-opacity=".14"/>
                    <stop offset="1" stop-color="currentColor" stop-opacity=".01"/>
                </linearGradient></defs>
                <polygon fill="url(#income-fill)" points="${offset},${zero} ${current} ${100-offset},${zero}"/>
                <polyline class="line-previous" vector-effect="non-scaling-stroke" points="${coords('prior')}"/>
                <polyline class="line-current" vector-effect="non-scaling-stroke" points="${current}"/>
            </svg>`;
        }
        const calendarTicks = [0,4,9,13];
        const points = series.map((d,i) => {
            const date = escapeHtml(dateLabel(d.date));
            const previousDate = paired ? dateLabel(dateFor(d.date,7)) : '';
            const actual = d.count == null ? '未采集' : value(d.count);
            const previous = paired ? value(d.prior) : '';
            const aria = date + ' ' + actual + (paired ? '，' + previousDate + ' ' + previous : '');
            const graphics = currency ?
                `<i class="line-point${Number(d.count) < 0 ? ' negative' : ''}" style="top:${position(Number(d.count))}%"></i>` :
                (paired ? bar(d.prior,'bar-previous') : '') + bar(d.count,'bar-current');
            const edge = i < series.length * .33 ? ' near-start' : i+1 > series.length * .67 ? ' near-end' : '';
            return `<button type="button" class="plot-day${edge}" aria-label="${aria}" tabindex="${i ? -1 : 0}">
                <span class="plot-marks" aria-hidden="true">${graphics}</span>
                <span class="plot-date" aria-hidden="true">${paired || calendarTicks.includes(i) ? date : ''}</span>
                <span class="plot-tip" aria-hidden="true">
                    <span>${date}<b>${actual}</b></span>
                    ${paired ? `<span>${previousDate}<b>${previous}</b></span>` : ''}
                </span>
            </button>`;
        }).join('');
        return `<div class="trend-plot ${paired ? 'paired' : 'activity-plot'} ${currency ? 'money-chart' : 'people-chart'}" role="group" aria-label="按日查看${currency ? '金额，单位元' : '人数'}">
            <div class="plot-area"><div aria-hidden="true">${grid}</div>${currency ? linePlot() : ''}
                <div class="plot-columns">${points}</div>
            </div>
        </div>`;
    }

    function compareWeeks(series, previous, current, currency = false) {
        const value = currency ? money : n => format(n) + ' 人';
        const cents = amount => BigInt(String(amount).replace('.', ''));
        const delta = currency ? cents(current) - cents(previous) : current - previous;
        const absolute = delta < 0 ? -delta : delta;
        const amount = currency ? money(`${absolute / 100n}.${String(absolute % 100n).padStart(2,'0')}`) : value(absolute);
        const difference = !delta ? '与前 7 天持平' : `较前 7 天${delta > 0 ? '多' : '少'} ${amount}`;
        const range = i => escapeHtml(dateLabel(series[i].date) + ' 至 ' + dateLabel(series[i+6].date));
        const pairs = series.slice(7).map((d,i) => ({...d, prior:series[i].count}));
        const direction = delta > 0 ? 'up' : delta < 0 ? 'down' : 'flat';
        const icon = delta ? `<svg class="desk-icon" aria-hidden="true"><use href="#admin-icon-trending-${direction}"/></svg>` : '';
        return `<div class="trend-visual">
            <div class="trend-totals">
                <strong>${value(current)}</strong>
                <span class="trend-change ${direction}">${icon}${difference}</span>
                <span class="trend-cutoff">截至昨日</span>
            </div>
            <div class="trend-legend${currency ? ' line-legend' : ''}">
                <span class="trend-key" aria-label="${range(7)} · ${value(current)}">${range(7)}</span>
                <span class="trend-key prior">${range(0)} · ${value(previous)}</span>
            </div>
            ${trendPlot(pairs,value,{currency})}
        </div>`;
    }

    function dailyDetail(series, formatValue, title = '逐日明细', context = '') {
        return `<details class="trend-list"><summary>${title}</summary>${context}${rows(series.slice().reverse().map(d =>
            [d.date, d.count == null ? '未采集' : formatValue(d)]
        ))}</details>`;
    }

    function renderGrowth() {
        const today = users.date || nowBeijing().toISOString().slice(0, 10);
        const counts = new Map(users.daily.map(row => [row.date, row.count]));
        const days = Array.from({length:30}, (_, i) => dateFor(today, 29 - i));
        const sum = list => list.reduce((n, d) => n + (counts.get(d) || 0), 0);
        let cumulative = users.daily.filter(d => d.date < days[0]).reduce((n,d) => n+d.count,0);
        const values = days.map(date => {
            const count = counts.get(date) || 0;
            cumulative += count;
            return {date, count, total:cumulative};
        });
        set('today-new-count', format(counts.get(today) || 0));
        set('all-user-count', `累计绑定 ${format(users.total)}`);
        const previous = sum(days.slice(-15,-8)), current = sum(days.slice(-8,-1));
        const missing = users.total - cumulative;
        byId('users-list').innerHTML = users.total ?
            compareWeeks(values.slice(-15,-1), previous, current) +
            dailyDetail(values.slice(-14), d => `新增 ${format(d.count)} 人 · 累计 ${format(d.total)} 人`, '逐日明细',
                note('新增按全站首次绑定的学号去重，含归档。换绑不会重复计入。下表含今天，图表比较截至昨天的两个完整 7 天。') +
                `<p class="growth-totals">含今日新增 <span>近 7 日 <b>${format(sum(days.slice(-7)))} 人</b></span>
                <span>近 30 日 <b>${format(sum(days))} 人</b></span></p>`) +
            (missing > 0 ? note(`另有 ${format(missing)} 个账号缺少有效首绑日期，仅计入累计绑定。`) : '') :
            note('还没有绑定记录。');
    }

    function renderIncome() {
        const data = overview?.payments;
        const host = byId('income-trend');
        const after = revenue === 'after_rewards';
        const explanation = after ? '已扣记账返佣和奖励，未扣手续费等成本。' : '按支付时间统计成功订单，未扣返佣及其他成本。';
        const previous = data?.previous_week?.[revenue], current = data?.closed_week?.[revenue];
        if (previous == null || current == null || data.undated_orders ||
                data.daily?.length !== 14 || data.daily.some(d => d[revenue] == null)) {
            host.innerHTML = note(data ? '部分日期或金额无法核对，暂不比较。可在收支明细查看已知金额。' : '收支统计暂不可用，请刷新重试。');
            return;
        }
        const series = data.daily.map(d => ({date:d.date, count:d[revenue]}));
        host.innerHTML = compareWeeks(series, previous, current, true) +
            dailyDetail(series, d => money(d.count), '逐日明细', `<p id="income-note" class="report-note">${explanation}</p>`);
    }

    function renderGrades() {
        const groups = users?.membership_rates?.grades;
        const host = byId('grade-report');
        if (!groups?.length) {
            host.innerHTML = note(users?.total === 0 ? '暂无绑定账号，无法计算会员占比。' : '年级统计暂不可用，请刷新重试。');
            return;
        }
        const field = byId('grade-sort').value;
        const rate = d => d.users ? d.members / d.users : 0;
        const rank = d => field === 'rate' ? rate(d) : Number(d[field]);
        const grades = [...groups].sort((a,b) => {
            if (!a.grade || !b.grade) return Number(!a.grade) - Number(!b.grade);
            return rank(b) - rank(a) || Number(b.grade) - Number(a.grade);
        });
        const total = grades.reduce((out, row) => ({users: out.users + row.users, members: out.members + row.members}), {users:0,members:0});
        const row = (name, stats) => `<tr><th scope="row">${escapeHtml(name)}</th><td>${format(stats.users)}</td>
            <td>${format(stats.members)}</td><td>${stats.users ? (rate(stats) * 100).toFixed(1) + '%' : '无法计算'}</td></tr>`;
        const table = `<table class="grade-report-table"><thead><tr><th>年级</th><th>累计绑定</th><th>有效会员</th><th>会员占比</th></tr></thead>
            <tbody>${grades.map(g => row(g.grade ? g.grade + ' 级' : '未识别', g)).join('')}</tbody>
            <tfoot>${row('合计', total)}</tfoot></table>`;
        host.innerHTML = note('按学号推断年级。分母为各年级累计绑定账号，含归档。无绑定记录的会员不计入本表。') +
            table + note(`统计截至 ${time(users.generated_at)}（北京时间）`);
    }

    function renderGrowthMembers() {
        const g = users?.membership_growth;
        const report = byId('member-growth');
        if (!g) {
            report.innerHTML = note('会员净增统计暂不可用。');
            return;
        }
        const delta = g.current - g.previous;
        const change = g.rate == null ? '基数为零，无法计算增长率' : `${g.rate>0?'+':''}${Number(g.rate).toFixed(1)}%`;
        report.innerHTML = `<h3>近 7 日有效会员净增 · 有绑定记录</h3>` +
            rows([[g.baseline_date + ' 日终', format(g.previous)+' 人'], ['当前', format(g.current)+' 人'],
                ['净增', `${delta>0?'+':''}${format(delta)} 人 · ${change}`]]) +
            note('仅统计有绑定历史的账号。开通、重开、到期和后台调整都会影响净增。');
    }

    function renderActivity(data) {
        set('today-active-count', format(data.active_users));
        const weekly = data.weekly;
        set('week-active-count', weekly?.active_days ?
            `近 ${weekly.active_days} 日去重 ${format(weekly.active_users)}` : '多日统计暂不可用');
        for (const source of ['web','miniprogram','app','unknown']) {
            set('today-active-' + source, format(data.sources?.[source]));
        }
        set('today-activity-status', `${data.date} · 跨端去重后共 ${format(data.active_users)} 人`);
        const history = data.daily;
        byId('activity-history').innerHTML = history?.some(d => d.count != null) ?
            '<h3>每日活跃 · 截至昨日的 14 天</h3>' + trendPlot(history, n => format(n) + ' 人', {paired:false}) +
            (history.some(d => d.count == null) ? note('斜纹表示未采集，未按零人计算。') : '') +
            dailyDetail(history, d => format(d.count)+' 人') :
            note(history ? '暂无完整自然日的活跃记录。' : '历史统计暂不可用。');
    }

    function renderExpiry(data) {
        memberExpiry = data;
        renderMemberExpiry();
    }

    function renderPayments() {
        const data = overview?.payments?.[period];
        const host = byId('paid-report');
        if (!data) {
            host.innerHTML = note('支付统计暂不可用，请刷新重试。');
            return;
        }
        const from = period === 'week' ? dateFor(overview.date, 6) :
            period === 'month' ? overview.date.slice(0, 8) + '01' : overview.date;
        const entries = [['支付成功',format(data.orders)+' 笔'],['付费账号',format(data.payers)+' 人'],
            ['其中首次付费',format(data.first_payers)+' 人'], ['此前已付费',format(data.repeat_payers)+' 人'],
            ...(data.unknown_payers ? [['付费历史不明',format(data.unknown_payers)+' 人']] : []),
            ['订单均价',data.orders ? money(data.average) : '无订单']];
        const payments = overview.payments;
        const warnings = [];
        if (payments.undated_orders) warnings.push(`${format(payments.undated_orders)} 笔已付订单的支付时间不明，仅汇总有明确时间的流水。`);
        if (payments.undated_commissions) warnings.push(`${payments.undated_commissions} 笔返佣缺少记账时间。`);
        if (payments.undated_rewards) warnings.push(`${payments.undated_rewards} 笔奖励缺少记账时间。`);
        if (data.after_rewards == null) warnings.push('部分收支的时间或金额无法核对，暂不计算扣佣后金额。');
        host.innerHTML = `<p class="ledger-period">${escapeHtml(periodLabel(from,overview.generated_at))}</p>
            <div class="ledger-columns">
                <section class="ledger-amounts">
                    <h4>扣佣后金额</h4>
                    <strong class="amount-total">${money(data.after_rewards)}</strong>
                    ${rows([['支付流水', money(data.amount)], ['订单返佣', expense(data.commission)], ['里程碑奖励', expense(data.rewards)]])}
                </section>
                <section class="ledger-orders">
                    <h4>付款与订单</h4>${rows(entries)}
                </section>
            </div>
            ${warnings.map(note).join('')}
            <details class="trend-list"><summary>收支计算口径</summary>
                ${note('流水按支付成功时间统计。返佣和里程碑奖励按记账时间扣除，提现不重复扣减，金额未扣支付手续费和运营成本。')}
                ${note('付款人数按学号去重。首次付费后在同一区间再次购买，仍只计入首次付费。')}
            </details>`;
    }

    function expense(value) {
        return value != null && Number(value) > 0 ? '−' + money(value) : money(value);
    }

    function renderOverview(data) {
        overview = data;
        const today = data?.payments?.today;
        set('today-paid-amount', today ? money(today.amount) : '暂不可用');
        set('today-paid-count', data?.payments?.undated_orders ? '仅计支付时间明确的订单' : today ? `${format(today.orders)} 笔 · ${format(today.payers)} 人付款` : '请刷新重试');
        set('today-after-amount', today ? money(today.after_rewards) : '暂不可用');
        set('month-after-amount', today ? '本月 ' + money(data.payments.month?.after_rewards) : '请刷新重试');
        renderIncome();
        renderPayments();
        const events = data?.membership_week;
        const changes = [['支付后新增或重开','paid_activations'], ['后台开通或续期','grants'],
            ['其中新增或重开','grant_activations'], ['到期失效','expired'],
            ['后台撤销','revokes'], ['其中撤销有效权益','active_revokes']];
        byId('member-events').innerHTML = '<h3>近 7 日全部会员变更</h3>' +
            (events ? (events.renewing_payers == null ? '' :
                note(`有效期内付费续期 ${format(events.renewing_payers)} 人，按学号去重。续期不增加有效会员人数。`)) +
                rows(changes.filter(([,key]) => events[key] != null)
                .map(([label,key]) => [label,format(events[key])+' 次'])) +
                note(events.delta == null ? '历史订单与变更记录不完整，仅列出可核对的操作。' :
                    `含今日，按权益实际变化计算，全部有效会员净增 ${format(events.delta)} 人。`)
             : note('会员变更统计暂不可用。'));
        const tasks = data?.tasks;
        for (const [key,unit] of [['feedback','条'],['withdrawals','笔'],['reports','条']]) {
            set('task-' + key, tasks?.[key] == null ? '暂不可用' : `${format(tasks[key])} ${unit}`);
        }
        set('task-amount', tasks?.withdrawals && tasks.withdrawal_amount != null ? money(tasks.withdrawal_amount) : '');
        const paperCount = value => value == null ? '未知' : format(value) + ' 份';
        set('task-papers', '待审 ' + paperCount(tasks?.papers));
        set('task-reported-papers', '举报 ' + paperCount(tasks?.reported_papers));
        // 只展示有证据的线路故障。验证被拒不计入故障，进入概览不会发起连通性探测。
        const alert = document.querySelector('.routing-alert');
        const routing = data?.routing;
        alert.hidden = true;
        if (routing?.quarantined || routing?.errors) {
            const info = [];
            if (routing.quarantined) info.push(`${format(routing.quarantined)} 条教务线路已隔离`);
            if (routing.errors) info.push(`近 15 分钟超时或线路异常 ${format(routing.errors)} 次，登录成功 ${format(routing.successes)} 次`);
            alert.textContent = info.join(' · ') + '，查看教务线路';
            alert.hidden = false;
        }
    }

    function failed(key) {
        const msg = '统计暂不可用，请刷新重试。';
        if (key === 'overview') {
            renderOverview(null);
        } else if (key === 'users') {
            users = null;
            set('today-new-count', '暂不可用');
            set('all-user-count', '请刷新重试');
            for (const id of ['users-list','grade-report','member-growth']) set(id,msg);
        } else if (key === 'activity') {
            set('today-active-count', '暂不可用');
            set('week-active-count', '请刷新重试');
            for (const source of ['web','miniprogram','app','unknown']) set('today-active-' + source,'未知');
            set('today-activity-status',msg);
            set('activity-history','');
        } else if (key === 'expiry') {
            memberExpiry = null;
            set('expiry-report',msg);
        }
    }

    const resources = {
        users: ['users', data => {
            if (!Array.isArray(data?.daily) || !Number.isFinite(data.total)) throw new Error();
            users = data;
            renderGrowth();
            renderGrowthMembers();
            renderGrades();
        }],
        activity: ['activity/today?history=1', data => {
            if (!Number.isFinite(data?.active_users)) throw new Error();
            renderActivity(data);
        }],
        expiry: ['members/expiry', data => {
            if (!Array.isArray(data?.durations) || data.durations.length < 2 || !Number.isFinite(data.active)) throw new Error();
            renderExpiry(data);
        }],
        overview: ['overview', data => {
            if (!data?.date) throw new Error();
            renderOverview(data);
        }],
    };
    const viewRequests = {
        users: ['users','activity','overview'],
        grades: ['users'], expiry: ['expiry','users','overview'], payments: ['overview']
    };
    const refreshes = new Map();
    async function update(key) {
        const [path, render] = resources[key];
        try {
            const data = await read(path);
            render(data);
            return data;
        } catch {
            failed(key);
            return null;
        }
    }

    function refresh(view = 'users') {
        if (refreshes.has(view)) return refreshes.get(view);
        if (view === 'users') {
            stop();
            set('users-stats-status', '正在刷新…');
        }
        const keys = viewRequests[view];
        const target = byId('tab-' + view);
        target.setAttribute('aria-busy', 'true');
        const job = Promise.all(keys.map(update)).then(async results => {
            if (view !== 'users') return;
            // 请求恰好跨越零点时，仅补读一次旧日期的分区。仍未同步则隐藏，避免把昨日流水标为今天。
            const latest = () => results.reduce((day,d) => d?.date > day ? d.date : day, '');
            const anchor = latest();
            await Promise.all(results.map(async (result,i) => {
                if (result?.date && result.date < anchor) results[i] = await update(keys[i]);
            }));
            const day = latest();
            results.forEach((d,i) => {
                if (d?.date && d.date < day) {
                    failed(keys[i]);
                    results[i] = null;
                }
            });
            const snapshot = results.find(d => d?.date && d.generated_at);
            if (snapshot) {
                clockOffset = Date.parse(snapshot.generated_at) - Date.now();
                snapshotDate = snapshot.date;
                schedule();
            }
            const status = snapshot ? time(snapshot.generated_at) + ' · 北京时间' : '已刷新用户统计。';
            set('users-stats-status', results.every(Boolean) ? status :
                results.some(Boolean) ? '部分统计不可用，请刷新重试' : '刷新失败，请重试');
        }).finally(() => {
            target.removeAttribute('aria-busy');
            refreshes.delete(view);
        });
        refreshes.set(view, job);
        return job;
    }

    function select(group, selected) {
        document.querySelectorAll('[' + group + ']').forEach(button => {
            const match = button.getAttribute(group) === selected;
            button.setAttribute('aria-pressed', String(match));
            button.classList.toggle('active', match);
        });
    }
    function selectPeriod(value) {
        period = value;
        select('data-period', value);
        renderPayments();
    }
    // 两张桌面图在手机上共用一排指标按钮。跨断点只移动原按钮，保留读数和键盘焦点。
    function bindTrendLayout(workspace) {
        const narrow = window.matchMedia('(max-width: 760px)');
        const mobile = workspace.querySelector('.phone-series');
        const usersPanel = byId('audience-detail');
        const incomePanel = byId('income-detail');
        const userOptions = usersPanel.querySelector('.desk-switch');
        const incomeOptions = incomePanel.querySelector('.desk-switch');
        const controls = [...workspace.querySelectorAll('[data-metric],[data-revenue]')];
        let metric = 'growth', showingIncome = false;

        function sync() {
            usersPanel.hidden = narrow.matches && showingIncome;
            incomePanel.hidden = narrow.matches && !showingIncome;
            select('data-metric', usersPanel.hidden ? null : metric);
            select('data-revenue', incomePanel.hidden ? null : revenue);
            usersPanel.querySelectorAll('[data-detail]').forEach(el => { el.hidden = el.dataset.detail !== metric; });
        }

        function layout() {
            const focused = document.activeElement;
            if (controls.includes(focused)) showingIncome = Boolean(focused.dataset.revenue);
            if (focused?.closest('.overview-details')) showingIncome = incomePanel.contains(focused);
            mobile.hidden = !narrow.matches;
            for (const button of controls) {
                const desktop = button.dataset.metric ? userOptions : incomeOptions;
                const target = narrow.matches ? mobile : desktop;
                if (button.parentElement !== target) target.append(button);
            }
            if (narrow.matches) mobile.append(mobile.querySelector('[data-revenue=after_rewards]'));
            sync();
            if (controls.includes(focused)) focused.focus({preventScroll:true});
        }

        layout();
        narrow.addEventListener('change', layout);
        workspace.addEventListener('click', event => {
            // 桌面两个图都可直达详情。若在详情中缩窄窗口，返回时应显示原入口所在的图。
            const card = event.target.closest('.overview-details');
            if (card) showingIncome = card === incomePanel;
            const button = event.target.closest('[data-metric],[data-revenue]');
            if (!button) return;
            showingIncome = Boolean(button.dataset.revenue);
            if (showingIncome) {
                revenue = button.dataset.revenue;
                renderIncome();
            } else {
                metric = button.dataset.metric;
            }
            sync();
        });
    }

    document.addEventListener('DOMContentLoaded', () => {
        const workspace = byId('workspace-main');
        bindTrendLayout(workspace);
        workspace.addEventListener('keydown', event => {
            const day = event.target.closest('.plot-day');
            if (!day) return;
            const days = [...day.parentElement.children];
            const at = days.indexOf(day);
            const to = {ArrowRight:at+1, ArrowLeft:at-1, Home:0, End:days.length-1}[event.key];
            if (event.key === 'Escape') {
                day.classList.add('dismissed');
            } else if (to !== undefined) {
                event.preventDefault();
                days[Math.max(0,Math.min(to,days.length-1))].focus({preventScroll:true});
            }
        });
        workspace.addEventListener('focusin', event => {
            const day = event.target.closest('.plot-day');
            if (!day) return;
            day.classList.remove('dismissed');
            for (const item of day.parentElement.children) item.tabIndex = item === day ? 0 : -1;
        });
        workspace.addEventListener('click', event => {
            const day = event.target.closest('.plot-day');
            if (day) {
                day.classList.remove('dismissed');
                day.focus({preventScroll:true});
            }
        });
        byId('grade-sort').addEventListener('change', renderGrades);
        byId('workspace-main').addEventListener('click', event => {
            const button = event.target.closest('button');
            if (!button) return;
            const {period} = button.dataset;
            if (period) selectPeriod(period);
        });
    });
    function paperStatus() {
        const tasks = overview?.tasks;
        return tasks?.papers === 0 && tasks.reported_papers > 0 ? 'reported' : 'pending';
    }
    return { refresh, stop, selectPeriod, paperStatus };
})();

function loadUsers() {
    return AdminOverview.refresh();
}
