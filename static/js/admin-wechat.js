let wechatPage = 1;
let wechatRequest = 0;
async function loadWechatBindings(page = wechatPage) {
    const requestId = ++wechatRequest;
    const container = document.getElementById('wechat-bindings-list');
    container.textContent = '正在加载…';
    const username = document.getElementById('wechat-username-filter').value.trim();
    try {
        const response = await adminFetch(`/api/admin/wechat/bindings?page=${Math.max(1, page)}&username=${encodeURIComponent(username)}`);
        const result = await response.json();
        if (!response.ok || !result.success) throw new Error(result.message || '加载失败');
        if (requestId !== wechatRequest) return;
        wechatPage = result.page;
        container.replaceChildren();
        if (!result.data.length) container.textContent = '暂无微信绑定';
        result.data.forEach(binding => {
            const row = document.createElement('div');
            row.className = 'wechat-binding-card';
            const info = document.createElement('div');
            info.className = 'wechat-binding-info';
            const account = document.createElement('strong');
            account.textContent = binding.username;
            const time = document.createElement('span');
            time.textContent = `绑定时间 ${binding.bind_time || '未知'}`;
            info.append(account, time);
            const button = document.createElement('button');
            button.className = 'btn-danger';
            button.type = 'button';
            button.textContent = '解除微信绑定';
            button.addEventListener('click', async () => {
                if (!window.confirm(`确认解除学号 ${binding.username} 的微信绑定？网页绑定和会员权益不受影响。`)) return;
                button.disabled = true;
                try {
                    const res = await adminFetch('/api/admin/wechat/bindings/' + encodeURIComponent(binding.openid), {method: 'DELETE' });
                    const data = await res.json();
                    if (!res.ok || !data.success) throw new Error(data.message || '解绑失败');
                    await loadWechatBindings();
                } catch (error) { showAdminToast(error.message, 'error'); button.disabled = false; }
            });
            row.append(info, button);
            container.append(row);
        });
        document.getElementById('wechat-page').textContent = `第 ${wechatPage} 页 · 共 ${result.total} 个绑定`;
        document.getElementById('wechat-prev').disabled = wechatPage <= 1;
        document.getElementById('wechat-next').disabled = wechatPage * 50 >= result.total;
    } catch (error) { if (requestId === wechatRequest) container.textContent = error.message; }
}

// 查账号时只读该学号的绑定摘要。解绑和翻页仍统一由微信绑定视图处理。
async function loadAccountWechat(username, isCurrent) {
    const panel = document.getElementById('account-wechat');
    panel.hidden = false;
    panel.textContent = '正在查询微信绑定…';
    try {
        const response = await adminFetch('/api/admin/wechat/bindings?page=1&username=' + encodeURIComponent(username));
        const result = await response.json();
        if (!isCurrent()) return;
        if (!response.ok || !result.success || !Array.isArray(result.data)) throw new Error();
        panel.textContent = result.total ? `微信绑定 ${result.total} 个` : '暂无微信绑定';
        if (result.total) {
            const manage = document.createElement('button');
            manage.className = 'icon-btn';
            manage.type = 'button';
            manage.textContent = '管理该学号的微信绑定';
            manage.addEventListener('click', () => {
                if (!isCurrent()) return;
                document.getElementById('wechat-username-filter').value = username;
                wechatPage = 1;
                switchTab('wechat');
                document.getElementById('tab-wechat-button').focus();
            });
            panel.append(manage);
        }
    } catch {
        if (isCurrent()) panel.textContent = '微信绑定查询失败，请刷新重试。';
    }
}
