// 预测单独刷新，不重建增长图表或折叠正在查看的公式。
const AdminForecast = (() => {
    const result = document.getElementById('forecast-result');
    const status = document.getElementById('forecast-status');
    const formatTime = new Intl.DateTimeFormat('zh-CN', {
        timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    });
    const labels = {
        renewal: '上学期付费用户复购', old_free: '上学期未付费用户首购',
        new: '7 月 20 日起注册的新用户', future: '预计未来新增用户',
    };
    let timer = null;
    let pending = null;

    function isForecastVisible() {
        return adminSession && adminView === 'forecast' && document.visibilityState !== 'hidden';
    }

    function stop() {
        clearTimeout(timer);
        pending?.abort();
        pending = null;
    }

    function render(data) {
        const { groups, price, people, remaining, end_date: end } = data;
        const lines = document.createDocumentFragment();
        for (const [key, label] of Object.entries(labels)) {
            const { base, rate, paid, eligible, remaining: buyers } = groups[key];
            const term = document.createElement('dt');
            const value = document.createElement('dd');
            term.textContent = label;
            const deducted = key === 'future' ? '' : ` − 已付 ${paid} 人`;
            const cap = Math.round(base * rate / 100) - paid > eligible ? `（上限 ${eligible} 人）` : '';
            value.textContent = `${base} 人 × ${rate}%${deducted} → ${buyers} 人${cap}`;
            lines.append(term, value);
        }
        document.getElementById('forecast-groups').replaceChildren(lines);
        document.getElementById('forecast-growth').textContent =
            `从 ${data.growth_start} 起预计新增 ${data.growth_plan} 人，已新增 ${data.growth_added} 人。以 ${data.vacation} 放假为界，放假前预计新增 ${data.before_break} 人，假期预计新增 ${data.during_break} 人。剩余新增按两个阶段的剩余时间折算，且不超过计划剩余人数。`;
        document.getElementById('forecast-price').textContent = data.price_orders
            ? `近 ${data.price_days} 天（含今天）共 ${data.price_orders} 笔成功订单，均价 ${price.toFixed(2)} 元。每人预计再付 1 次。`
            : `近 ${data.price_days} 天暂无有效订单，暂用默认假设单价 ${price.toFixed(2)} 元。每人预计再付 1 次。`;
        document.getElementById('forecast-assumption').textContent = data.assumption;
        document.getElementById('forecast-amount').textContent = remaining.toLocaleString('zh-CN', {
            style: 'currency', currency: 'CNY', maximumFractionDigits: 0, minimumFractionDigits: 0,
        });
        document.getElementById('forecast-equation').textContent = `预计 ${people} 人 × ${price.toFixed(2)} 元/单`;
        document.getElementById('forecast-period').textContent = `截至 ${end} 00:00（北京时间）`;
        status.textContent = `${formatTime.format(new Date(data.as_of))} 刷新 · 每分钟更新`;
        result.hidden = false;
    }

    async function refresh() {
        if (!isForecastVisible() || pending) return;
        clearTimeout(timer);
        const controller = new AbortController();
        pending = controller;
        const timeout = setTimeout(() => controller.abort(), 10000);
        let delay = 60000;
        if (result.hidden) status.textContent = '正在计算…';
        try {
            const response = await adminFetch('/api/admin/revenue_forecast', { signal: controller.signal });
            if (!response.ok) throw new Error();
            const { success, data } = await response.json();
            if (pending !== controller || !isForecastVisible()) return;
            if (!success) throw new Error();
            if (data.status === 'ended' || data.status === 'upcoming') {
                delay = null;
                result.hidden = true;
                status.textContent = data.status === 'ended'
                    ? `${data.end_date} 预测期已结束，剩余订单流水预测为 0 元` : '预测期尚未开始';
            } else if (data.status === 'empty') {
                result.hidden = true;
                status.textContent = '暂无符合条件的用户';
            } else {
                render(data);
                const untilEnd = Date.parse(data.end_date + 'T00:00:00+08:00') - Date.parse(data.as_of);
                delay = Math.min(delay, Math.max(1000, untilEnd));
            }
        } catch {
            if (pending !== controller) return;
            result.hidden = true;
            status.textContent = '预测暂不可用，请点击刷新重试';
        } finally {
            clearTimeout(timeout);
            if (pending === controller) {
                pending = null;
                if (delay && isForecastVisible()) timer = setTimeout(refresh, delay);
            }
        }
    }

    document.addEventListener('visibilitychange', () => isForecastVisible() ? refresh() : stop());
    return { refresh, stop };
})();
