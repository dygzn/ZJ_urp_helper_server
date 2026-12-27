import { pageResources } from './lifecycle.js';
import { checkLoginStatus, getDeviceId } from './auth.js';
import { state } from './store.js';
import { requestUiConfirmation, showUiToast } from './ui.js';
const resources = pageResources('evaluation');

export function mountEvaluation() {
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

export async function doFullEvaluation() {
    const operation = resources.capture();
    const scope = resources.capture();
    const resultDiv = document.getElementById('evaluation-result');
    resultDiv.className = 'evaluation-result';
    resultDiv.innerHTML = '<div class="loading">加载中...</div>';
    await operation.wait(checkLoginStatus());
    if (!scope.isActive()) return;
    const btn = document.getElementById('do-eval-btn');
    const originalLabel = btn.textContent;
    const restoreButton = () => { btn.disabled = false; btn.textContent = originalLabel; };
    const releaseButton = operation.addCleanup(restoreButton);
    btn.disabled = true; btn.textContent = '评估中...';
    resultDiv.className = 'evaluation-result';
    resultDiv.innerHTML = '<div class="loading">正在查询未评估课程...</div>';

    try {
        const response = await operation.wait(resources.fetch('/api/unevaluated_courses', { headers: { 'X-Device-ID': getDeviceId() } }));
        const data = await operation.wait(response.json());

        if (!data.success) {
            resultDiv.className = 'evaluation-result result-error';
            resultDiv.textContent = data.message || '查询失败';
            return;
        }

        if (!data.has_courses) {
            showEvaluationMessage(resultDiv, data.message, true);
            return;
        }

        resultDiv.innerHTML = `<ol class="evaluation-course-preview">${evaluationRows(data.courses)}</ol>
            <div class="loading">正在提交评教...</div>`;

        const evalResponse = await operation.wait(resources.fetch('/api/evaluation', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Device-ID': getDeviceId() }, body: JSON.stringify({ courses: data.courses }) }));
        const evalData = await operation.wait(evalResponse.json());

        if (evalData.success) {
            state.unevaluatedCoursesData = [];
            showEvaluationMessage(resultDiv, evalData.message || '评估成功');
        } else {
            resultDiv.className = 'evaluation-result result-error';
            resultDiv.textContent = evalData.message || '评价失败';
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        resultDiv.className = 'evaluation-result result-error';
        resultDiv.textContent = '网络错误，请重试';
    } finally {
        releaseButton();
        if (operation.isActive()) restoreButton();
    }
}

export async function checkUnevaluatedCourses() {
    const operation = resources.capture();
    const scope = resources.capture();
    const resultDiv = document.getElementById('evaluation-result');
    resultDiv.className = 'evaluation-result';
    resultDiv.innerHTML = '<div class="loading">加载中...</div>';
    await operation.wait(checkLoginStatus());
    if (!scope.isActive()) return;
    resultDiv.className = 'evaluation-result';
    resultDiv.innerHTML = '<div class="loading">正在查询未评估课程...</div>';
    try {
        const response = await operation.wait(resources.fetch('/api/unevaluated_courses', { headers: { 'X-Device-ID': getDeviceId() } }));
        const data = await operation.wait(response.json());
        if (data.success) {
            if (data.has_courses) {
                state.unevaluatedCoursesData = data.courses;
                displayUnevaluatedCourses(data.courses);
            } else {
                state.unevaluatedCoursesData = [];
                showEvaluationMessage(resultDiv, data.message, true);
            }
        } else {
            resultDiv.className = 'evaluation-result result-error';
            resultDiv.textContent = data.message || '查询失败';
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        resultDiv.className = 'evaluation-result result-error';
        resultDiv.textContent = '网络错误，请重试';
    }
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

export async function doEvaluation() {
    const operation = resources.capture();
    const scope = resources.capture();
    await operation.wait(checkLoginStatus());
    if (!scope.isActive()) return;
    const resultDiv = document.getElementById('evaluation-result');
    if (!state.unevaluatedCoursesData || state.unevaluatedCoursesData.length === 0) {
        showUiToast('没有未评估的课程', 'info');
        return;
    }
    const courses = [...state.unevaluatedCoursesData];
    const confirmed = await operation.wait(requestUiConfirmation({
        title: '确认完成评估',
        message: `即将对列表中的 ${courses.length} 项待评课程提交默认好评，该操作不可撤销，是否继续？`,
        confirmText: '提交评估',
        danger: true,
    }));
    if (!confirmed || !scope.isActive()) return;
    showConfirmedProgress(resultDiv, '正在提交评教...');
    try {
        const response = await operation.wait(resources.fetch('/api/evaluation', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Device-ID': getDeviceId() }, body: JSON.stringify({ courses }) }));
        const data = await operation.wait(response.json());
        if (data.success) {
            state.unevaluatedCoursesData = [];
            showEvaluationMessage(resultDiv, data.message || '评价完成');
        } else {
            resultDiv.className = 'evaluation-result result-error';
            resultDiv.textContent = data.message || '评价失败';
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        resultDiv.className = 'evaluation-result result-error';
        resultDiv.textContent = '网络错误，请重试';
    }
}

export async function oneClickEvaluation() {
    const operation = resources.capture();
    const scope = resources.capture();
    const confirmed = await operation.wait(requestUiConfirmation({
        title: '确认一键评教',
        message: '即将对本学期所有待评教师提交默认好评，该操作不可撤销，是否继续？',
        confirmText: '继续评教',
        danger: true,
    }));
    if (!confirmed || !scope.isActive()) return;
    const resultDiv = document.getElementById('evaluation-result');
    const btn = document.getElementById('one-click-eval-btn');
    const restoreButton = () => { btn.disabled = false; btn.textContent = '一键评教'; };
    const releaseButton = operation.addCleanup(restoreButton);
    btn.disabled = true; btn.textContent = '评教中...';
    showConfirmedProgress(resultDiv, '加载中...');
    try {
        await operation.wait(checkLoginStatus());
        if (!scope.isActive()) return;
        resultDiv.innerHTML = '<div class="loading">正在查询未评估课程...</div>';
        const response = await operation.wait(resources.fetch('/api/unevaluated_courses', { headers: { 'X-Device-ID': getDeviceId() } }));
        const data = await operation.wait(response.json());
        if (!data.success) {
            resultDiv.className = 'evaluation-result result-error';
            resultDiv.textContent = data.message || '查询失败';
            btn.disabled = false; btn.textContent = '一键评教'; return;
        }
        if (!data.has_courses) {
            showEvaluationMessage(resultDiv, data.message, true);
            btn.disabled = false; btn.textContent = '一键评教'; return;
        }
        resultDiv.innerHTML = '<div class="loading">正在提交评教...</div>';
        const evalResponse = await operation.wait(resources.fetch('/api/evaluation', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Device-ID': getDeviceId() }, body: JSON.stringify({ courses: data.courses }) }));
        const evalData = await operation.wait(evalResponse.json());
        if (evalData.success) {
            state.unevaluatedCoursesData = [];
            showEvaluationMessage(resultDiv, evalData.message || '评价完成');
        } else {
            resultDiv.className = 'evaluation-result result-error';
            resultDiv.textContent = evalData.message || '评价失败';
        }
    } catch (error) {
        if (error?.name === 'AbortError') return;
        resultDiv.className = 'evaluation-result result-error';
        resultDiv.textContent = '网络错误，请重试';
    } finally {
        releaseButton();
        if (operation.isActive()) restoreButton();
    }
}
