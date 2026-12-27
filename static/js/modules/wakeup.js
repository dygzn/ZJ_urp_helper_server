import { getDeviceId } from './auth.js';
import { createScope, pageResources } from './lifecycle.js';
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
    const options = modal.querySelector('.wakeup-scope');
    const examHint = modal.querySelector('#wakeup-exam-hint');
    const notice = modal.querySelector('#wakeup-notice');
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
    let selection = createScope();
    let range = document.querySelector('.schedule-workbench').dataset.view === 'exams' ? 'exams' : 'courses';
    options.querySelector(`[value="${range}"]`).checked = true;
    updateExamHint();

    function updateExamHint() {
        examHint.hidden = range === 'courses';
        examHint.querySelector('strong').hidden = range !== 'exams';
    }

    function summary(courses, exams) {
        return [courses && `${courses} 条上课安排`, exams && `${exams} 场考试`].filter(Boolean).join(' · ');
    }

    function checkCounts(courses, exams, total = courses + exams) {
        // 更新过程中，旧服务端会忽略范围请求头并仅返回课程。
        if (range === 'courses' && courses == null && exams == null) return;
        if (![courses, exams].every(n => Number.isSafeInteger(n) && n >= 0)
            || !total || total !== courses + exams || (range === 'exams' && courses !== 0)
            || (range === 'courses' && exams !== 0)) {
            throw new Error('无法确认导入范围，请刷新页面后重试。');
        }
    }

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
        input.value = timer.textContent = count.textContent = notice.textContent = '';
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
        const response = await selection.fetch(path, {
            method, cache: 'no-store',
            headers: { 'X-Device-ID': getDeviceId(), 'X-Export-Account': account, 'X-WakeUp-Scope': range },
        });
        if (response.ok && method === 'GET' && response.headers.get('content-type')?.startsWith('text/csv')) {
            const header = key => {
                const value = response.headers.get('X-WakeUp-' + key);
                return value === null ? null : /^\d+$/.test(value) ? Number(value) : NaN;
            };
            const courses = header('Course-Count');
            const exams = header('Exam-Count');
            const file = await response.blob();
            checkCounts(courses, exams);
            return { file, courses, exams, skipped: header('Skipped-Exams') };
        }
        const result = await response.json();
        if (!response.ok || !result?.success || method === 'GET') {
            throw new Error(result?.message || '暂时无法导出课表，请稍后重试。');
        }
        checkCounts(result.data?.course_count, result.data?.exam_count, result.data?.count);
        return result.data;
    }

    async function generateOrCopy(event) {
        const active = selection;
        const generate = !input.value || event.currentTarget === renew;
        if (generate) resetLink();
        else message(status, '');
        primary.disabled = renew.disabled = true;
        primaryLabel.textContent = generate ? '正在生成…' : '正在复制…';
        try {
            if (generate) {
                const started = Date.now();
                const data = await request('/api/schedule/wakeup/link', 'POST');
                if (!active.isActive()) return;
                if (!/^\/wakeup#[\w-]{43}$/.test(data?.path) || !Number.isInteger(data.expires_in)
                    || data.expires_in < 1 || data.expires_in > 300) {
                    throw new Error('未能生成有效链接，请重试。');
                }
                input.value = location.origin + data.path;
                input.hidden = renew.hidden = false;
                const counts = summary(data.course_count ?? data.count, data.exam_count);
                count.textContent = counts ? ' · ' + counts : '';
                notice.textContent = data.notice || '';
                deadline = started + data.expires_in * 1000;
                interval = scope.setInterval(tick, 1000);
            }
            if (!tick()) return;
            try {
                await navigator.clipboard.writeText(input.value);
                if (active.isActive() && deadline && tick()) {
                    message(status, '已复制链接。打开后点「显示课表」，再点「导入」。');
                }
            } catch {
                if (!active.isActive() || !deadline || !tick()) return;
                input.focus();
                input.select();
                message(status, '未能自动复制，请手动复制选中的链接。', true);
            }
        } catch (error) {
            if (active.isActive()) showFailure(status, error);
        } finally {
            if (active.isActive()) {
                primary.disabled = renew.disabled = false;
                primaryLabel.textContent = !deadline ? '生成并复制链接'
                    : status.classList.contains('is-error') ? '复制链接' : '再次复制';
                if (document.activeElement === document.body) focusUiElement(primary);
            }
        }
    }

    async function downloadCsv() {
        const active = selection;
        download.disabled = true;
        downloadLabel.textContent = '正在准备…';
        fileStatus.classList.remove('wakeup-notice');
        message(fileStatus, '');
        try {
            const {file, courses, exams, skipped} = await request('/api/schedule/wakeup.csv', 'GET');
            if (!active.isActive()) return;
            const anchor = document.createElement('a');
            const url = URL.createObjectURL(file);
            anchor.href = url;
            anchor.download = range === 'exams' ? 'WakeUp考试.csv' : range === 'all' ? 'WakeUp课程和考试.csv' : 'WakeUp课表.csv';
            document.body.appendChild(anchor);
            anchor.click();
            anchor.remove();
            window.setTimeout(() => URL.revokeObjectURL(url), 1000);
            const counts = summary(courses, exams);
            const warnings = [
                range === 'all' && !courses && '未包含课程，请先更新课表。',
                range === 'all' && !exams && !skipped && '未包含考试，请核对考试安排。',
                skipped > 0 && `${skipped} 场考试未导出，请到「考试安排」核对时间。`,
            ].filter(Boolean).join('');
            fileStatus.classList.toggle('wakeup-notice', !!warnings);
            message(fileStatus, `已生成文件${counts ? '，含 ' + counts : ''}。${warnings}请在 WakeUp 中选择「Excel 导入」。`);
        } catch (error) {
            if (active.isActive()) showFailure(fileStatus, error);
        } finally {
            if (active.isActive()) {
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
    function clearSelection() {
        selection.dispose();
        resetLink();
        primary.disabled = renew.disabled = download.disabled = false;
        downloadLabel.textContent = '下载 CSV 课表';
        message(fileStatus, '');
    }
    scope.addCleanup(clearSelection);
    scope.listen(options, 'change', event => {
        // 切换范围后，旧请求不能回填链接、写剪贴板或下载文件。
        clearSelection();
        selection = createScope();
        range = event.target.value;
        updateExamHint();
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
