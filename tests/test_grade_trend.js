const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { readDomainSource } = require('./helpers/app-source');

function trendContext() {
    const context = vm.createContext({});
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/js/schedule-layout.js'), 'utf8'), context);
    vm.runInContext(readDomainSource('grade-trend'), context);
    return context;
}

test('grade trend matches calendar seasons to the right school year and rejects ambiguous terms', () => {
    const { gradeTermKey, matchGradeSemester } = trendContext();
    const terms = ['2025-2026学年春(两学期)', '2025-2026学年秋(两学期)'];
    assert.equal(gradeTermKey('2025–2026 学年 · 春季'), '2025:2');
    assert.equal(matchGradeSemester('2026春', terms), terms[0]);
    assert.equal(matchGradeSemester('2025-2026-1-1', terms), terms[1]);
    assert.equal(matchGradeSemester('2025-2026学年第二学期', terms), terms[0]);
    assert.equal(matchGradeSemester('大一上', ['大一 第一学期', '大一下']), '大一 第一学期');
    assert.equal(matchGradeSemester('大一上', terms), '');
    assert.equal(matchGradeSemester('2025春', terms), '');
    assert.equal(matchGradeSemester('2026春', [...terms, '2025-2026学年下学期']), '');
    assert.equal(matchGradeSemester('未注明', ['其他']), '');
});

test('GPA, grade and exam query labels use the same semester without assuming missing years', () => {
    const { gradeTermKey, gradeTrendDetail, matchGradeSemester } = trendContext();
    const spring = { 学年学期: '2025-2026学年春（两学期）', 学分绩点: '3.61' };
    const gpa = { 学期绩点明细: [spring, { 学年学期: '2025-2026学年秋', 学分绩点: '2.97' }] };
    for (const label of ['2025-2026-2', '2025-2026-2-1', '2025 至 2026 学年 第二学期',
        '2025-2026学年下学期', '2026春学期', '2025学年第二学期', '2025-2026学年春(两学期)']) {
        assert.equal(gradeTermKey(label), '2025:2', label);
        assert.equal(gradeTrendDetail(gpa, label), spring, label);
    }
    assert.equal(matchGradeSemester('第一学期', ['一学期', '二学期']), '一学期');
    assert.equal(matchGradeSemester('大一/一学期', ['大一上学期', '大二上学期']), '大一上学期');
    assert.equal(gradeTrendDetail(gpa, '第二学期'), null);
    assert.equal(gradeTrendDetail(gpa, '2025-2026学年'), null);
});

test('grade trend selects a semester in chronological order and keeps every field in its detail', () => {
    const { buildGradeTrend, gradeTrendDetail } = trendContext();
    const spring = { 学年学期: '2025-2026学年春(两学期)', 学分绩点: '3.450', 学位绩点: '3.68', 总学分: '6' };
    const autumn = { 学年学期: '2025-2026学年第一学期', 学分绩点: '3.15', 学位绩点: '3.29',
        加权学分学位绩点: '3.21', 获得学分: 23, '备注<甲>': '<b>特殊</b>' };
    const gpa = { 学分绩点: '3.28', 学位绩点: '3.52', 加权学分学位绩点: '3.38', 学期绩点明细: [spring, autumn] };
    assert.equal(gradeTrendDetail(gpa, '2025-2026-2'), spring);
    assert.equal(gradeTrendDetail(gpa, '2023秋'), null);
    const first = buildGradeTrend(gpa);
    for (const value of ['累计学分绩点', '3.28', '3.52', '3.38', '3.450', '3.68']) assert.ok(first.includes(value));
    assert.ok(first.indexOf('2025 秋') < first.indexOf('2026 春'));
    assert.ok(first.includes('data-gpa-courses="2025-2026学年春(两学期)"'));
    const selected = buildGradeTrend(gpa, '2025秋');
    assert.match(selected, /data-gpa-term="2025-2026学年第一学期"[^>]*aria-pressed="true"/);
    assert.ok(selected.includes('data-gpa-courses="2025-2026学年第一学期"'));
    for (const value of ['3.29', '3.21', '获得学分', '23', '备注&lt;甲&gt;', '&lt;b&gt;特殊&lt;/b&gt;']) {
        assert.ok(selected.includes(value));
    }
    assert.doesNotMatch(selected, /<b>特殊|<甲>/);
    assert.equal(gpa.学期绩点明细[0], spring);
});

test('grade trend never plots missing values as zero or joins across a missing point', () => {
    const { buildGradeTrend } = trendContext();
    const gpa = { semester_details: [
        { 学年学期: '2024秋', 平均学分绩点: 0 },
        { 学年学期: '2025春', 学分绩点: '尚未统计' },
        { 学年学期: '2025秋', 学分绩点: '3.00' },
        { 学年学期: '2026春', 学分绩点: '3.00' },
    ] };
    const html = buildGradeTrend(gpa, '2025春');
    assert.match(html, /尚未统计/);
    assert.match(html, />0</);
    assert.doesNotMatch(html, /NaN|Infinity|undefined/);
    assert.equal((html.match(/<line /g) || []).length, 1);
    assert.equal((html.match(/data-gpa-term=/g) || []).length, 4);
});

test('grade trend handles absent, single and unnamed semesters without inventing points or courses', () => {
    const { buildGradeTrend } = trendContext();
    const empty = buildGradeTrend({ 学分绩点: '0' });
    assert.match(empty, /总体绩点.*>0</);
    assert.match(empty, /暂无学期绩点明细/);
    assert.doesNotMatch(empty, /data-gpa-courses|<svg/);
    const single = buildGradeTrend({ 学期绩点明细: [{ 学年学期: '秋季"特殊<学期>', 学分绩点: '通过' }] });
    assert.match(single, /data-gpa-courses="秋季&quot;特殊&lt;学期&gt;"/);
    assert.match(single, /通过/);
    assert.doesNotMatch(single, /<line |<学期>/);
    const unnamed = buildGradeTrend({ 学期绩点明细: [null, {}, { 自定义字段: '保留值' }] });
    assert.match(unnamed, /自定义字段.*保留值/);
    assert.doesNotMatch(unnamed, /data-gpa-courses|undefined/);
});

test('all-text GPA records still let students choose a semester without an empty chart', () => {
    const { buildGradeTrend } = trendContext();
    const html = buildGradeTrend({ 学期绩点明细: [
        { 学年学期: '2025秋', 学分绩点: '教务暂未发布' },
        { 学年学期: '2026春', 学分绩点: null },
    ] });
    assert.match(html, /教务暂未发布/);
    assert.doesNotMatch(html, /趋势|<svg|NaN|Infinity/);
    assert.equal((html.match(/data-gpa-term=/g) || []).length, 2);
});

test('grade trend keeps separately named school-year fields and never loses duplicate rows', () => {
    const { buildGradeTrend, gradeTrendDetail } = trendContext();
    const rows = [
        { 学年: '2024-2025', 学期: '2', 学分绩点: '3.723' },
        { 学年学期: '2025秋', 学分绩点: '3.60', 备注: '第一次' },
        { 学年学期: '2025秋', 学分绩点: '3.62', 备注: '修订后' },
    ];
    const data = { 学期绩点明细: rows };
    assert.equal(gradeTrendDetail(data, '2025春'), rows[0]);
    assert.equal(gradeTrendDetail(data, '2025秋'), null);
    const buttons = [...buildGradeTrend(data).matchAll(/data-gpa-term="([^"]+)"/g)].map(m => m[1]);
    assert.equal(new Set(buttons).size, 3);
    assert.match(buildGradeTrend(data, buttons[1]), /第一次/);
    assert.match(buildGradeTrend(data, buttons[2]), /修订后/);
});
