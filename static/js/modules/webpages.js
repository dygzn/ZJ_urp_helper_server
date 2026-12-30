import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { focusCurrentPage, switchPage } from './router.js';
import { createWebpageFrame } from '../webpage-frame.js';

let visitNumber = 0;

function entry(item, categories, open) {
    const row = document.createElement('li');
    row.dataset.category = categories.has(item.category) ? item.category : 'other';
    const button = document.createElement('button');
    button.type = 'button';
    button.setAttribute('aria-haspopup', 'dialog');
    const label = document.createElement('span');
    const title = document.createElement('strong');
    title.textContent = item.title;
    const tag = document.createElement('span');
    tag.className = 'webpages-category';
    tag.textContent = categories.get(row.dataset.category) || '其他';
    label.append(title, tag);
    if (item.description) {
        const description = document.createElement('small');
        description.textContent = item.description;
        label.append(description);
    }
    const action = document.createElement('span');
    action.className = 'webpages-open';
    action.textContent = '打开';
    button.append(label, action);
    button.addEventListener('click', () => open(item.id, button));
    row.append(button);
    return row;
}

// 独立网页可能在任意角落摆放控件，允许把返回入口拖到空白处。
function setupHomeButton(scope, button, goHome) {
    let start, moved = false;
    scope.listen(button, 'pointerdown', event => {
        if (!event.isPrimary || event.button !== 0) return;
        const rect = button.getBoundingClientRect();
        start = { id: event.pointerId, x: event.clientX, y: event.clientY, rect };
        moved = false;
        button.setPointerCapture(event.pointerId);
    });
    scope.listen(button, 'pointermove', event => {
        if (event.pointerId !== start?.id) return;
        const x = event.clientX - start.x, y = event.clientY - start.y;
        if (!moved && Math.hypot(x, y) < 6) return;
        moved = true;
        button.style.setProperty('--home-x', start.rect.left + x + 'px');
        button.style.setProperty('--home-y', start.rect.top + y + 'px');
    });
    scope.listen(button, 'lostpointercapture', () => { start = null; });
    scope.listen(button, 'click', event => {
        if (!moved || !event.detail) goHome();
    });
}

export function mountWebpages(page) {
    const scope = pageResources('webpages').capture();
    const { currentUsername, academicCacheGeneration } = state;
    const list = page.querySelector('.webpages-list');
    const filters = page.querySelector('.webpages-filters');
    const status = page.querySelector('.webpages-status');
    const refresh = page.querySelector('#webpages-refresh');
    const retry = page.querySelector('#webpages-retry');
    const viewer = page.querySelector('.webpage-viewer');
    const home = viewer.querySelector('.webpage-home');
    const listTitle = document.title;
    let selected, pending;
    let category = '';

    function filterBy(value) {
        category = value;
        selected = null;
        for (const button of filters.children) {
            button.setAttribute('aria-pressed', String(button.value === category));
        }
        for (const row of list.children) {
            row.hidden = Boolean(category && row.dataset.category !== category);
        }
    }

    function renderList(data) {
        const focused = filters.contains(document.activeElement) ? document.activeElement.value : null;
        const categories = new Map((data.categories || []).map(({ value, label }) => [value, label]));
        const rows = data.items.map(item => entry(item, categories, load));
        const available = new Set(rows.map(row => row.dataset.category));
        list.replaceChildren(...rows);
        // 只展示有已发布网页的分类，分类顺序与后台上传时一致。
        filters.replaceChildren();
        filters.hidden = available.size < 2;
        if (!filters.hidden) {
            for (const [value, label] of [['', '全部'], ...categories]) {
                if (value && !available.has(value)) continue;
                const button = document.createElement('button');
                button.type = 'button';
                button.value = value;
                button.textContent = label;
                button.setAttribute('aria-controls', list.id);
                filters.append(button);
            }
        }
        filterBy(!filters.hidden && available.has(category) ? category : '');
        status.textContent = rows.length ? '' : '暂时没有可体验的网页。';
        if (focused !== null) {
            const match = [...filters.children].find(button => button.value === focused);
            if (filters.hidden) refresh.disabled = false;
            (match || filters.firstElementChild || refresh).focus({ preventScroll: true });
        }
    }

    function closeViewer() {
        if (!viewer.open) return;
        pending?.controller.abort();
        viewer.querySelector('iframe')?.remove();
        viewer.close();
        viewer.setAttribute('aria-label', '网页体验');
        document.title = listTitle;
        if (scope.isActive()) selected?.button.focus({ preventScroll: true });
    }

    function dismiss() {
        // 先撤掉文档。网页内部的锚点也会产生历史记录，不能依赖 popstate 来关窗。
        const undo = selected && history.state?.webpage === selected.visit;
        closeViewer();
        selected = null;
        if (undo) history.back();
    }

    async function load(id, button, fromHistory = false) {
        pending?.controller.abort();
        pending = { id, controller: new AbortController() };
        const { signal } = pending.controller;
        const refreshFocused = !id && (document.activeElement === refresh || document.activeElement === retry);
        if (!id) selected = null;
        const action = button?.querySelector('.webpages-open');
        if (button) button.disabled = true;
        status.classList.remove('is-error');
        status.textContent = id ? '' : '正在加载网页列表…';
        retry.hidden = refresh.disabled = true;
        if (action) action.textContent = '打开中…';
        try {
            const response = await scope.request(id ? '/api/webpages/' + id : '/api/webpages', {
                cache: 'no-store', signal, timeout: id ? 30000 : 10000,
            }, globalThis.apiClient.request);
            const result = await response.json().catch(() => null);
            if (signal.aborted || !scope.isActive()) return;
            if (!response.ok || !result?.success) {
                throw new Error(result?.message || '加载失败，请稍后重试。');
            }
            const data = result.data;
            if (!id) return renderList(data);
            const frame = createWebpageFrame(data, { signal, onEscape: dismiss });
            viewer.setAttribute('aria-label', data.title);
            viewer.showModal();
            if (!fromHistory) {
                // 同一网页可以多次打开。前进只恢复本次访问，不能命中旧标签记录或前一个账号。
                const visit = performance.timeOrigin + '-' + ++visitNumber;
                history.pushState({ ...history.state, webpage: visit }, '');
                selected = { id, button, visit };
            }
            document.title = data.title;
            viewer.append(frame);
            frame.focus({ preventScroll: true });
        } catch (error) {
            if (signal.aborted || !scope.isActive()) return;
            closeViewer();
            status.textContent = error.message;
            status.classList.add('is-error');
            retry.hidden = Boolean(id);
            status.focus();
        } finally {
            if (action) {
                action.textContent = '打开';
                button.disabled = false;
            }
            if (!signal.aborted && scope.isActive()) {
                refresh.disabled = false;
                if (refreshFocused && document.activeElement === document.body) refresh.focus({ preventScroll: true });
            }
        }
    }

    setupHomeButton(scope, home, () => {
        dismiss();
        switchPage('home');
        window.scrollTo({ top: 0, behavior: 'instant' });
        focusCurrentPage('home');
    });
    scope.listen(viewer, 'cancel', event => {
        event.preventDefault();
        dismiss();
    });
    scope.listen(window, 'popstate', event => {
        if (!selected) return;
        pending?.controller.abort();
        refresh.disabled = false;
        if (viewer.open) closeViewer();
        else if (event.state?.webpage === selected.visit) load(selected.id, selected.button, true);
    });
    scope.listen(filters, 'click', event => {
        const button = event.target.closest('button');
        if (!button || category === button.value) return;
        // 仅取消上一分类的详情。进行中的列表刷新完成后会应用最新选择。
        if (pending?.id) {
            pending.controller.abort();
            refresh.disabled = false;
            status.textContent = '';
        }
        filterBy(button.value);
    });
    scope.listen(refresh, 'click', () => load());
    scope.listen(retry, 'click', () => load());
    scope.addCleanup(() => {
        pending?.controller.abort();
        closeViewer();
        list.replaceChildren();
        filters.replaceChildren();
        filters.hidden = true;
        status.textContent = '';
        retry.hidden = true;
        refresh.disabled = false;
    });
    scope.addCleanup(store.subscribe(current => {
        if (current.isGuestMode || current.currentUsername !== currentUsername
            || current.academicCacheGeneration !== academicCacheGeneration) {
            scope.dispose();
            status.textContent = '账号已切换，请重新进入此页面。';
        }
    }));
    return load();
}
