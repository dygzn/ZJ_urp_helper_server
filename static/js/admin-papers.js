const AdminPapers = (() => {
    const field = name => document.getElementById('admin-paper-' + name);
    const root = document.getElementById('tab-papers');
    const modal = field('modal');
    const refreshButton = document.querySelector('#tab-content [data-refresh-view]');
    const endpoint = '/api/admin/papers';
    const labels = { pending: '待审核', published: '已发布', rejected: '已退回', removed: '已下架', withdrawn: '已撤回' };
    const clock = new Intl.DateTimeFormat('zh-CN', {
        dateStyle: 'short', timeStyle: 'short', timeZone: 'Asia/Shanghai', hourCycle: 'h23',
    });
    const date = value => clock.format(new Date(value));
    function size(bytes) {
        if (bytes >= 1024 ** 3) return (bytes / 1024 ** 3).toFixed(2) + ' GB';
        if (bytes >= 1024 ** 2) return (bytes / 1024 ** 2).toFixed(1) + ' MB';
        return Math.ceil(bytes / 1024) + ' KB';
    }

    function showCapacity({ used_bytes: used, limit_bytes: limit }) {
        const capacity = field('capacity');
        if (used === undefined) return;
        capacity.className = limit && used < limit ? '' : 'paper-warning';
        if (limit == null || used == null) capacity.textContent = '试卷容量配置异常';
        else if (!limit) capacity.textContent = '已暂停上传，已用 ' + size(used);
        else capacity.textContent = '试卷已用 ' + size(used) + ' / ' + size(limit)
            + (used >= limit ? '，容量已满' : '');
    }
    let status = 'pending', query = '', page = 1;
    let listRequest, review;

    async function request(path, options, download = false) {
        if (AbortSignal.any && AbortSignal.timeout) {
            options.signal = AbortSignal.any([options.signal, AbortSignal.timeout(download ? 120000 : 30000)]);
        }
        const response = await adminFetch(endpoint + path, options);
        if (download && response.ok && /^application\/pdf(?:;|$)/i.test(response.headers.get('Content-Type'))) {
            return { file: await response.blob(), disposition: response.headers.get('Content-Disposition') };
        }
        const result = await response.json().catch(() => null);
        if (options.signal.aborted) throw options.signal.reason;
        if (!response.ok || !result?.success || download) {
            throw Object.assign(new Error(result?.message || '请求失败，请刷新后重试。'), { status: response.status });
        }
        return result.data;
    }

    function paperRow(item) {
        const title = document.createElement('strong');
        title.textContent = item.title;
        const owner = document.createElement('div');
        owner.textContent = item.username;
        const created = document.createElement('small');
        created.textContent = date(item.created_at);
        owner.append(created);
        const state = document.createElement('span');
        state.textContent = labels[item.status];
        if (item.report_count) {
            state.textContent += ' · ' + item.report_count + ' 条举报';
            state.className = 'paper-warning';
        }
        let action = '文件已清除';
        if (item.status === 'pending' || item.status === 'published') {
            action = document.createElement('button');
            action.type = 'button';
            action.className = 'btn-secondary';
            action.textContent = item.status === 'pending' ? '审核试卷' : item.report_count ? '核查举报' : '管理试卷';
            action.setAttribute('aria-label', action.textContent + ' · ' + item.title);
            action.setAttribute('aria-haspopup', 'dialog');
            action.addEventListener('click', () => {
                // WebKit 点击按钮不会自动聚焦，共享弹窗从当前焦点记录返回位置。
                action.focus({ preventScroll: true });
                openReview(item);
            });
        } else if (item.reason) {
            const reason = document.createElement('small');
            reason.textContent = item.reason;
            state.append(reason);
        }
        return [title, item.course + (item.year ? ' · ' + item.year : ''), size(item.size), owner, state, action];
    }

    function clearList() {
        field('list').replaceChildren();
        field('pages').hidden = true;
        for (const name of ['status', 'page', 'capacity']) field(name).textContent = '';
    }

    async function refresh(moveFocus = false, outcome = '') {
        if (review || adminView !== 'papers') return;
        listRequest?.abort();
        listRequest = new AbortController();
        const { signal } = listRequest;
        const message = field('status');
        refreshButton.disabled = true;
        clearList();
        root.querySelectorAll('[data-status]').forEach(button => {
            button.setAttribute('aria-pressed', String(button.dataset.status === status));
        });
        message.classList.remove('paper-warning');
        message.textContent = '加载中…';
        if (moveFocus) message.focus();
        try {
            const params = new URLSearchParams({ status, page, page_size: 12, q: query });
            const data = await request('?' + params, { signal });
            if (signal.aborted) return;
            const last = Math.max(1, Math.ceil(data.total / data.page_size));
            if (page > last) {
                page = last;
                return refresh(false, outcome);
            }
            field('pending').textContent = data.pending_count;
            field('reported').textContent = data.reported_count;
            showCapacity(data);
            const summary = outcome + (query ? '“' + query + '” · ' : '');
            if (!data.items.length) {
                message.textContent = summary + (query ? '没有匹配的试卷。' : status === 'pending'
                    ? '暂无待审核试卷。' : status === 'reported' ? '暂无待处理举报。' : '暂无试卷。');
                return;
            }
            message.textContent = summary + '共 ' + data.total + ' 份试卷';
            field('list').append(adminRecordTable('tab-papers-button', 'paper-table',
                ['试卷名称', '课程与年份', '文件大小', '上传信息', '状态', '操作'], data.items, paperRow));
            field('pages').hidden = last === 1;
            field('page').textContent = page + ' / ' + last;
            field('prev').disabled = page === 1;
            field('next').disabled = page === last;
        } catch (error) {
            if (signal.aborted) return;
            message.classList.add('paper-warning');
            message.textContent = outcome + (error.status ? error.message : '试卷加载失败，请刷新重试。');
        } finally {
            if (!signal.aborted) refreshButton.disabled = false;
        }
    }

    function openReview(item) {
        review = { item, controller: new AbortController() };
        field('original').textContent = item.original_name;
        field('meta').textContent = [item.username, date(item.created_at), size(item.size)].join(' · ');
        field('title').value = item.title;
        field('course').value = item.course;
        field('year').value = item.year ?? '';
        if (item.report_count) {
            const count = item.reports.length;
            field('report-title').textContent = '待处理举报 ' + item.report_count + ' 条'
                + (item.report_count > count ? '，本次核查最新 ' + count + ' 条' : '');
            for (const report of item.reports) {
                const reason = document.createElement('li');
                reason.textContent = date(report.created_at) + ' · ' + report.reason;
                field('reasons').append(reason);
            }
        }
        setDecision(false);
        adminOpenModal(modal, '#admin-paper-download');
        modal.querySelector('.paper-body').scrollTop = 0;
    }

    function setDecision(negative) {
        const { item } = review;
        const pending = item.status === 'pending';
        const action = pending ? '退回' : '下架';
        review.action = negative ? (pending ? 'reject' : 'remove') : (pending ? 'publish' : 'edit');
        field('heading').textContent = negative ? action + '试卷' : pending ? '审核试卷' : '管理试卷';
        field('confirm').className = negative ? 'btn-danger' : 'btn-primary';
        field('confirm').textContent = negative ? '确认' + action : pending ? '审核通过并发布' : '保存修改';
        field('negative').textContent = action;
        field('negative').hidden = negative;
        field('fields').hidden = negative;
        field('reports').hidden = negative || !item.report_count;
        field('decision').hidden = !negative;
        field('target').textContent = item.title;
        field('reason-label').textContent = action + '原因（上传者可见）';
        field('note').classList.toggle('paper-warning', negative);
        field('note').textContent = negative
            ? action + '后将清除文件，无法恢复。' + (pending ? '' : '已下载的副本不受影响。')
                + (item.report_count ? '该卷的全部举报将同时处理。' : '')
            : pending ? '请核对分享权限、个人信息和试题公开情况。发布后其他用户可下载。'
                : '修改后立即生效，不会替换原文件或处理举报。';
        field('message').textContent = '';
    }

    // 关闭、切换栏目或退出时，下载失效并清空涉个人信息的字段。
    function clearReview(force) {
        if (review?.submitting && !force) return false;
        review?.controller.abort();
        review = null;
        for (const input of modal.querySelectorAll('input,textarea')) input.value = '';
        for (const name of ['original', 'meta', 'report-title', 'reasons', 'target', 'message']) {
            field(name).replaceChildren();
        }
        for (const control of modal.querySelectorAll('button,input,textarea')) control.disabled = false;
        field('download').textContent = '下载核对';
        field('reload').hidden = true;
        return true;
    }

    async function download() {
        const { item, controller: { signal } } = review;
        const button = field('download');
        button.disabled = true;
        field('confirm').disabled = field('dismiss').disabled = true;
        button.textContent = '下载中…';
        field('message').textContent = '';
        try {
            const pdf = await request('/' + item.id + '/download', { signal }, true);
            if (signal.aborted) return;
            URPUI.savePaperPdf(pdf, item.download_name);
        } catch (error) {
            if (!signal.aborted) field('message').textContent = error.status ? error.message : '下载失败，请重试。';
        } finally {
            if (!signal.aborted) {
                button.disabled = false;
                field('confirm').disabled = field('dismiss').disabled = false;
                button.textContent = '下载核对';
            }
        }
    }

    function invalid(name, message) {
        field('message').textContent = message;
        field(name).focus();
    }

    function decision(action) {
        const { item } = review;
        const body = { action, version: item.version };
        if (action === 'dismiss_reports') {
            const count = item.reports.length;
            return confirm('保留《' + item.title + '》并将本次显示的 ' + count + ' 条举报标记为已处理？未保存的修改将丢失。')
                ? body : null;
        }
        if (action === 'reject' || action === 'remove') {
            const reason = field('reason').value.trim();
            if (!reason) return invalid('reason', '请填写原因。');
            return { ...body, reason };
        }
        const title = field('title').value.trim().replace(/\.pdf$/i, '').trim();
        const course = field('course').value.trim();
        const year = field('year').value.trim();
        if (!title || Array.from(title).length > 100) return invalid('title', '请填写 1 至 100 字的发布名称。');
        if (!course) return invalid('course', '请填写课程名称。');
        const currentYear = new Intl.DateTimeFormat('en', { year: 'numeric', timeZone: 'Asia/Shanghai' }).format(new Date());
        if (year && (!/^\d{4}$/.test(year) || Number(year) < 1900 || Number(year) > Number(currentYear))) {
            return invalid('year', '请填写 1900 至 ' + currentYear + ' 的四位年份，或留空。');
        }
        return { ...body, title, course, year: year ? Number(year) : null };
    }

    async function submit(action) {
        if (!review || review.submitting || field('download').disabled || !field('reload').hidden) return;
        const body = decision(action);
        if (!body) return;
        const { item, controller: { signal } } = review;
        review.submitting = true;
        const controls = modal.querySelectorAll('button,input,textarea');
        for (const control of controls) control.disabled = true;
        field('message').textContent = '提交中…';
        try {
            await request('/' + item.id + '/review', {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
                signal,
            });
            if (signal.aborted) return;
            adminCloseModal(modal, false, { force: true });
            const results = { publish: '试卷已发布', edit: '已保存修改', reject: '试卷已退回', remove: '试卷已下架',
                dismiss_reports: '已保留试卷并处理本轮举报' };
            refresh(true, results[action] + '。');
        } catch (error) {
            if (signal.aborted) return;
            review.submitting = false;
            const uncertain = error.name === 'TimeoutError' || error instanceof TypeError;
            const stale = error.status === 409 || error.status === 404 || uncertain;
            for (const control of controls) control.disabled = stale;
            field('close').disabled = field('reload').disabled = false;
            field('reload').hidden = !stale;
            field('message').textContent = uncertain ? '未能确认提交结果，请刷新核实。' : error.message;
            field(stale ? 'reload' : 'confirm').focus();
        }
    }

    function unmount() {
        listRequest?.abort();
        if (review) adminCloseModal(modal, false, { force: true });
        clearList();
        field('pending').textContent = field('reported').textContent = '';
        refreshButton.disabled = false;
        status = 'pending';
        page = 1;
        field('query').value = query = '';
    }

    function selectStatus(value) {
        status = value;
        query = field('query').value.trim();
        page = 1;
    }

    root.querySelectorAll('[data-status]').forEach(button => button.addEventListener('click', () => {
        selectStatus(button.dataset.status);
        refresh();
    }));
    field('search').addEventListener('submit', event => {
        event.preventDefault();
        selectStatus(status);
        refresh();
    });
    field('prev').addEventListener('click', () => { page--; refresh(true); });
    field('next').addEventListener('click', () => { page++; refresh(true); });
    field('download').addEventListener('click', download);
    field('close').addEventListener('click', () => adminCloseModal(modal));
    modal.addEventListener('click', adminHandleOverlayClick);
    field('negative').addEventListener('click', () => { setDecision(true); field('reason').focus(); });
    field('cancel').addEventListener('click', () => {
        if (field('decision').hidden) return adminCloseModal(modal);
        setDecision(false);
        field('negative').focus();
    });
    field('confirm').addEventListener('click', () => submit(review.action));
    field('dismiss').addEventListener('click', () => submit('dismiss_reports'));
    field('reload').addEventListener('click', () => { adminCloseModal(modal, false); refresh(true); });

    return { refresh, unmount, clearReview, selectStatus };
})();
