import { getDeviceId } from './auth.js';
import { pageResources } from './lifecycle.js';
import { state, store } from './store.js';
import { closeUiModal, focusUiElement, openUiModal, registerModalCleanup } from './ui.js';

const resources = pageResources('wakeup');

export function initializeWakeup() {
    const modal = document.getElementById('wakeup-modal');
    registerModalCleanup(modal.id, resources.dispose);
    modal.querySelector('.modal-close').addEventListener('click', () => closeUiModal(modal));
    document.querySelector('[data-schedule-action="wakeup"]').addEventListener('click', () => openWakeup(modal));
}

function openWakeup(modal) {
    const scope = resources.activate();
    const account = state.currentUsername;
    const generation = state.academicCacheGeneration;
    const body = modal.querySelector('.wakeup-body');
    const count = modal.querySelector('#wakeup-count');
    const input = modal.querySelector('#wakeup-url');
    const timer = modal.querySelector('#wakeup-time');
    const primary = modal.querySelector('#wakeup-generate');
    const renew = modal.querySelector('#wakeup-renew');
    const download = modal.querySelector('#wakeup-download');
    const primaryLabel = primary.querySelector('span');
    const downloadLabel = download.querySelector('span');
    const status = modal.querySelector('#wakeup-status');
    const fileStatus = modal.querySelector('#wakeup-file-status');
    let deadline = 0;
    let interval;

    function message(node, text, error = false) {
        node.classList.toggle('is-error', error);
        node.textContent = text;
    }

    function showFailure(node, error) {
        if (!scope.isActive()) return;
        message(node, error.name === 'Error' && error.message
            ? error.message : '导出失败，请检查网络后重试。', true);
    }

    function resetLink() {
        scope.clearInterval(interval);
        input.hidden = renew.hidden = true;
        input.value = timer.textContent = count.textContent = '';
        timer.classList.remove('is-ending');
        deadline = 0;
        primaryLabel.textContent = '生成并复制链接';
        message(status, '');
    }

    function tick() {
        const left = Math.ceil((deadline - Date.now()) / 1000);
        if (left > 0) {
            timer.textContent = `剩余 ${Math.floor(left / 60)}:${String(left % 60).padStart(2, '0')}`;
            timer.classList.toggle('is-ending', left <= 60);
            return true;
        }
        const restore = [input, renew].includes(document.activeElement);
        resetLink();
        message(status, '链接已过期，请重新生成。', true);
        if (restore) focusUiElement(primary);
        return false;
    }

    async function request(path, method) {
        if (!account || state.isGuestMode) throw new Error('请先登录，再导入课表。');
        const response = await scope.fetch(path, {
            method, cache: 'no-store',
            headers: { 'X-Device-ID': getDeviceId(), 'X-Export-Account': account },
        });
        if (response.ok && method === 'GET' && response.headers.get('content-type')?.startsWith('text/csv')) {
            return response.blob();
        }
        const result = await response.json();
        if (!response.ok || !result?.success || method === 'GET') {
            throw new Error(result?.message || '暂时无法导出课表，请稍后重试。');
        }
        return result.data;
    }

    async function generateOrCopy(event) {
        const generate = !input.value || event.currentTarget === renew;
        if (generate) resetLink();
        else message(status, '');
        primary.disabled = renew.disabled = true;
        primaryLabel.textContent = generate ? '正在生成…' : '正在复制…';
        try {
            if (generate) {
                const started = Date.now();
                const data = await request('/api/schedule/wakeup/link', 'POST');
                if (!scope.isActive()) return;
                if (!/^\/wakeup#[\w-]{43}$/.test(data?.path) || !Number.isInteger(data.expires_in)
                    || data.expires_in < 1 || data.expires_in > 300) {
                    throw new Error('未能生成有效链接，请重试。');
                }
                input.value = location.origin + data.path;
                input.hidden = renew.hidden = false;
                if (Number.isSafeInteger(data.count) && data.count > 0) {
                    count.textContent = ` · ${data.count} 条上课安排`;
                }
                deadline = started + data.expires_in * 1000;
                interval = scope.setInterval(tick, 1000);
            }
            if (!tick()) return;
            try {
                await navigator.clipboard.writeText(input.value);
                if (scope.isActive() && deadline && tick()) {
                    message(status, '已复制链接，请在 WakeUp 中粘贴。');
                }
            } catch {
                if (!scope.isActive() || !deadline || !tick()) return;
                input.focus();
                input.select();
                message(status, '未能自动复制，请手动复制选中的链接。', true);
            }
        } catch (error) {
            showFailure(status, error);
        } finally {
            if (scope.isActive()) {
                primary.disabled = renew.disabled = false;
                primaryLabel.textContent = !deadline ? '生成并复制链接'
                    : status.classList.contains('is-error') ? '复制链接' : '再次复制';
                if (document.activeElement === document.body) focusUiElement(primary);
            }
        }
    }

    async function downloadCsv() {
        download.disabled = true;
        downloadLabel.textContent = '正在准备…';
        message(fileStatus, '');
        try {
            const file = await request('/api/schedule/wakeup.csv', 'GET');
            if (!scope.isActive()) return;
            const anchor = document.createElement('a');
            const url = URL.createObjectURL(file);
            anchor.href = url;
            anchor.download = 'WakeUp课表.csv';
            document.body.appendChild(anchor);
            anchor.click();
            anchor.remove();
            window.setTimeout(() => URL.revokeObjectURL(url), 1000);
            message(fileStatus, '已生成文件，请在 WakeUp 中选择「Excel 导入」。');
        } catch (error) {
            showFailure(fileStatus, error);
        } finally {
            if (scope.isActive()) {
                download.disabled = false;
                downloadLabel.textContent = '下载 CSV 课表';
                fileStatus.scrollIntoView({block: 'nearest'});
                if (document.activeElement === document.body) focusUiElement(download);
            }
        }
    }

    const dismiss = () => closeUiModal(modal, { restoreFocus: false });
    scope.addCleanup(store.subscribe(current => {
        if (current.isGuestMode || current.currentUsername !== account || current.academicCacheGeneration !== generation) {
            dismiss();
        }
    }));
    scope.addCleanup(() => {
        resetLink();
        primary.disabled = renew.disabled = download.disabled = false;
        downloadLabel.textContent = '下载 CSV 课表';
        message(fileStatus, '');
    });
    scope.listen(window, 'pagehide', dismiss);
    scope.listen(body, 'focusin', event => event.target.scrollIntoView({block: 'nearest'}));
    scope.listen(document, 'visibilitychange', () => { if (deadline) tick(); });
    scope.listen(primary, 'click', generateOrCopy);
    scope.listen(renew, 'click', generateOrCopy);
    scope.listen(input, 'click', () => input.select());
    scope.listen(download, 'click', downloadCsv);
    openUiModal(modal, { initialFocusSelector: '#wakeup-generate' });
    body.scrollTop = 0;
}
