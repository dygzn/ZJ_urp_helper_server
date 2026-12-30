import { pageResources } from './lifecycle.js';
import { checkLoginStatus, getDeviceId } from './auth.js';
import { state } from './store.js';
import { requestUiConfirmation, showUiToast } from './ui.js';
const resources = pageResources('evaluation');
let activeEvaluation = null;

export function mountEvaluation() {
    state.unevaluatedCoursesData = [];
    const resultDiv = document.getElementById('evaluation-result');
    resultDiv.className = 'evaluation-result';
    resultDiv.innerHTML = '';
}
export function unmountEvaluation() { resources.dispose(); }

function showConfirmedProgress(resultDiv, message) {
    resultDiv.className = 'evaluation-result';
    resultDiv.innerHTML = `<div class="loading">${escapeHtml(message)}</div>`;
    // A long list may have collapsed above the visible part of the page.
    resultDiv.focus?.({ preventScroll: true });
    resultDiv.scrollIntoView?.({ block: 'nearest', behavior: 'instant' });
}

function showEvaluationMessage(resultDiv, message, empty = false) {
    const icon = empty ? 'book-open-check' : 'circle-check';
    resultDiv.className = empty ? 'evaluation-result result-empty' : 'evaluation-result result-success';
    resultDiv.innerHTML = `
        <div class="evaluation-success">
            <svg class="evaluation-success-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <use href="/static/icons/lucide.svg#${icon}"/>
            </svg>
            <p class="evaluation-success-message">${escapeHtml(message || '当前没有待评课程')}</p>
        </div>`;
}

function evaluationRows(courses) {
    return courses.map(course => `
        <li class="evaluation-course">
            <span class="evaluation-course-name">${escapeHtml(course['未评课程'])}</span>
            <span class="evaluation-course-teacher">教师: ${escapeHtml(course['教师'])}</span>
        </li>`).join('');
}

export function displayUnevaluatedCourses(courses) {
    const resultDiv = document.getElementById('evaluation-result');
    resultDiv.className = 'evaluation-result';
    resultDiv.innerHTML = `
        <ol class="unevaluated-courses">${evaluationRows(courses)}</ol>
        <div class="evaluation-course-actions">
            <p class="evaluation-courses-title" id="evaluation-summary">
                <strong>共 ${courses.length} 项</strong>统一提交默认好评，不可撤销。
            </p>
            <button type="button" class="btn-primary" aria-describedby="evaluation-summary" onclick="doEvaluation()">完成评估</button>
        </div>`;
}

// 确认时保留触发按钮以便取消后恢复焦点，真正查询或提交时同步禁用两个入口。
async function runEvaluation(mode) {
    const operation = resources.capture();
    if (!operation.isActive() || activeEvaluation) return;
    activeEvaluation = operation;
    const generation = state.academicCacheGeneration;
    const username = state.currentUsername;
    const current = () => operation.isActive() && generation === state.academicCacheGeneration
        && state.currentUsername === username && !state.isGuestMode;
    const query = document.getElementById('do-eval-btn');
    const quick = document.getElementById('one-click-eval-btn');
    const result = document.getElementById('evaluation-result');
    const labels = [query.textContent, quick.textContent];
    const restore = () => {
        if (activeEvaluation !== operation) return;
        activeEvaluation = null;
        query.disabled = quick.disabled = false;
        [query.textContent, quick.textContent] = labels;
        if (operation.isActive() && !current()) {
            result.className = 'evaluation-result';
            result.innerHTML = '';
        }
    };
    const detach = operation.addCleanup(restore);
    const error = message => {
        result.className = 'evaluation-result result-error';
        result.textContent = message;
    };
    let submitted = false;
    try {
        let courses;
        if (mode === 'listed') {
            if (!state.unevaluatedCoursesData?.length) {
                showUiToast('没有未评估的课程', 'info');
                return;
            }
            courses = [...state.unevaluatedCoursesData];
            await operation.wait(checkLoginStatus());
            if (!current()) return;
            const confirmed = await operation.wait(requestUiConfirmation({
                title: '确认完成评估',
                message: `即将对列表中的 ${courses.length} 项待评课程提交默认好评，该操作不可撤销，是否继续？`,
                confirmText: '提交评估',
                danger: true,
            }));
            if (!confirmed || !current()) return;
        } else if (mode === 'quick') {
            const confirmed = await operation.wait(requestUiConfirmation({
                title: '确认一键评教',
                message: '即将对本学期所有待评教师提交默认好评，该操作不可撤销，是否继续？',
                confirmText: '继续评教',
                danger: true,
            }));
            if (!confirmed || !current()) return;
        }

        const headers = { 'X-Device-ID': getDeviceId() };
        if (username) headers['X-Academic-Account'] = encodeURIComponent(username);
        query.disabled = quick.disabled = true;
        state.unevaluatedCoursesData = [];
        if (mode === 'quick') {
            quick.textContent = '评教中...';
            showConfirmedProgress(result, '加载中...');
        } else if (mode === 'listed') {
            showConfirmedProgress(result, '正在提交评教...');
        } else {
            if (mode === 'preview') query.textContent = '评估中...';
            result.className = 'evaluation-result';
            result.innerHTML = '<div class="loading">加载中...</div>';
        }

        if (mode !== 'listed') {
            await operation.wait(checkLoginStatus());
            if (!current()) return;
            result.innerHTML = '<div class="loading">正在查询未评估课程...</div>';
            const response = await operation.fetch('/api/unevaluated_courses', { headers });
            const data = await response.json();
            if (!current()) return;
            if (!data.success) return error(data.message || '查询失败');
            if (!data.has_courses) return showEvaluationMessage(result, data.message, true);
            courses = data.courses;
            if (!Array.isArray(courses) || !courses.length) return error('待评课程数据不完整，请重新查询。');
            if (mode === 'query') {
                state.unevaluatedCoursesData = courses;
                displayUnevaluatedCourses(courses);
                return;
            }
            const preview = mode === 'preview'
                ? `<ol class="evaluation-course-preview">${evaluationRows(courses)}</ol>` : '';
            result.innerHTML = preview + '<div class="loading">正在提交评教...</div>';
        }

        submitted = true;
        const response = await operation.fetch('/api/evaluation', {
            method: 'POST',
            headers: { ...headers, 'Content-Type': 'application/json' },
            body: JSON.stringify({ courses }),
        });
        const data = await response.json();
        if (!current()) return;
        if (!data.success) return error(data.message || '无法确认评教结果，请重新查询待评课程。');
        showEvaluationMessage(result, data.message || '评价完成');
    } catch (cause) {
        if (cause?.name === 'AbortError') {
            if (!submitted && mode === 'listed') throw cause;
            return;
        }
        if (current()) error(submitted ? '无法确认评教结果，请重新查询待评课程。' : '网络错误，请重试');
    } finally {
        detach();
        restore();
    }
}

export function checkUnevaluatedCourses() { return runEvaluation('query'); }
export function doEvaluation() { return runEvaluation('listed'); }
export function oneClickEvaluation() { return runEvaluation('quick'); }
// 保留已有完整评教入口及其提交前预览。
export function doFullEvaluation() { return runEvaluation('preview'); }
