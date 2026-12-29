import { gradeTrendRows, selectedGradeTerm, gradeTermKey, gradeTrendDetail, matchGradeSemester } from './grade-format.js';
export { gradeTermKey, gradeTrendDetail, matchGradeSemester };

function gradeTrendPlot(rows, selected) {
    const scores = rows.map(item => item.score).filter(Number.isFinite);
    if (scores.length < 2) {
        const choices = rows.map(term =>
            `<button type="button" class="grade-trend-term" data-gpa-term="${escapeHtml(term.id)}" aria-pressed="${term === selected}">
                ${escapeHtml(term.semester || '学期未注明')}<span>${escapeHtml(term.raw || '暂无明细')}</span></button>`
        ).join('');
        return `<div class="grade-trend-choices" role="group" aria-label="选择学期查看绩点明细">${choices}</div>`;
    }
    const low = Math.min(...scores), high = Math.max(...scores);
    const range = Math.max(high - low, 0.5);
    // 手机每行最多四学期，较宽时八学期。均分行数，避免末行只剩一个学期。
    const count = limit => Math.ceil(rows.length / Math.ceil(rows.length / limit));
    const narrow = count(4), wide = count(8);
    // 缺少明细时断线，文字成绩保留在学期明细中。相同分数落在同一高度。
    const tops = rows.map(({ score }) => score === null ? null
        : Math.round(65 + ((high - score) - (high - low) / 2) / range * 66));
    const columns = rows.map((term, index) => {
        const top = tops[index], next = tops[index + 1];
        const title = term.semester || `明细 ${index + 1}`;
        const label = term.caption && term.caption.length <= 7 ? term.caption : `明细 ${index + 1}`;
        const value = term.score === null ? (term.raw.length <= 4 && term.raw) || '-'
            : term.raw.length <= 5 ? term.raw : term.score.toFixed(2);
        const line = top != null && next != null
            ? `<svg class="${(index + 1) % narrow ? 'join-narrow' : ''} ${(index + 1) % wide ? 'join-wide' : ''}"
                viewBox="0 0 100 112" preserveAspectRatio="none" aria-hidden="true">
                <polygon points="0,${top} 100,${next} 100,112 0,112"/>
                <line x1="0" y1="${top}" x2="100" y2="${next}" vector-effect="non-scaling-stroke"/></svg>` : '';
        return `<div class="grade-trend-column">${line}
            <button type="button" class="grade-trend-term" data-gpa-term="${escapeHtml(term.id)}" aria-pressed="${term === selected}"
                aria-label="${escapeHtml(title)}，学期绩点 ${escapeHtml(term.raw || '暂无')}" style="--term-position:${top ?? 88}px">
                <b>${escapeHtml(value)}</b>${top !== null ? '<i aria-hidden="true"></i>' : ''}
                <span>${escapeHtml(label)}</span></button></div>`;
    }).join('');
    return `<div class="grade-trend-heading"><h3>学期 GPA 趋势</h3><small>点选学期看明细</small></div>
        <div class="grade-trend-plot" role="group" aria-label="选择学期查看绩点明细" style="--term-narrow:${narrow};--term-wide:${wide}">${columns}</div>`;
}

function gradeTrendValue(value) {
    return escapeHtml(String(value ?? '').trim() || '-');
}

export function buildGradeTrend(gpa, selectedSemester = '') {
    const summary = ['学分绩点', '学位绩点', '加权学分学位绩点'].map((key, index) =>
        `<div><dt>${index === 0 ? '累计' : ''}${key}</dt><dd class="gpa-value">${gradeTrendValue(gpa?.[key])}</dd></div>`
    ).join('');
    let html = `<section class="grade-trend"><dl class="grade-trend-total" aria-label="总体绩点">${summary}</dl>`;
    const rows = gradeTrendRows(gpa);
    if (!rows.length) return html + '<p class="grade-summary-empty">暂无学期绩点明细</p></section>';
    const selected = selectedGradeTerm(rows, selectedSemester) || rows.at(-1);
    if (rows.length > 1) html += gradeTrendPlot(rows, selected);
    const details = Object.entries(selected.row).filter(([key]) => key !== '学年学期')
        .map(([key, value]) => {
            const wide = key.length > 6 || String(value ?? '').length > 9;
            return `<div${wide ? ' class="grade-trend-wide"' : ''}><dt>${escapeHtml(key)}</dt><dd>${gradeTrendValue(value)}</dd></div>`;
        }).join('');
    const courses = selected.semester
        ? `<button type="button" class="grade-trend-courses gw-arrow" data-gpa-courses="${escapeHtml(selected.semester)}">查看该学期课程</button>`
        : '';
    return html + `<div class="grade-trend-detail">
        <div class="grade-trend-heading"><h3>${escapeHtml(selected.semester || '学期未注明')}</h3><small>学期绩点明细</small></div>
        <dl>${details}</dl>${courses}</div></section>`;
}
