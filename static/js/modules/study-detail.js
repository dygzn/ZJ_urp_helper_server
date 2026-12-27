import { createScope } from './lifecycle.js';
import { state } from './store.js';
import { focusUiElement, registerModalCleanup } from './ui.js';
import { changeStudySession, previewStudyPlan, remainingSlots, requestClassrooms } from './study-plan.js';

const clock = n => [Math.floor(n / 60), n % 60].map(v => String(v).padStart(2, '0')).join(':');
const span = s => clock(s.start) + '–' + clock(s.end);

function sessionHtml(entries) {
    const rows = entries.map(entry => `<div class="study-detail-room">
        <strong>${span(entry)}</strong><span>${escapeHtml(entry.name)}</span>
    </div>`);
    return rows.join('');
}

export function mountStudyDetail(modal, course, date, page, finish) {
    const scope = createScope();
    const detach = page.addCleanup(scope.dispose);
    const account = state.currentUsername;
    const generation = state.academicCacheGeneration;
    const current = () => scope.isActive() && account === state.currentUsername &&
        generation === state.academicCacheGeneration && state.uiModalState.activeModal === modal;
    const { itinerary, dayNumber:day, slot } = course;
    const target = {day, start:itinerary[0].start, end:itinerary.at(-1).end};
    const title = document.getElementById('course-detail-name');
    const body = document.getElementById('course-detail-body');
    const close = modal.querySelector('.modal-close');
    const footer = modal.querySelector('.course-detail-footer');
    title.setAttribute('aria-live', 'polite');
    body.setAttribute('aria-label', '自习详细信息');
    body.innerHTML = `<div class="study-detail">
        <p class="study-detail-date">${escapeHtml(date)}　${escapeHtml(course.day)} · 第 ${course.week} 周</p>
        <div class="study-detail-content"></div>
        <p class="study-notice"></p>
    </div>
    <p class="study-detail-error" role="alert"></p>
    <div class="study-detail-actions"><button type="button"></button><button type="button"></button></div>`;
    const content = body.querySelector('.study-detail-content');
    const notice = body.querySelector('.study-notice');
    const error = body.querySelector('.study-detail-error');
    const [leftButton, rightButton] = body.querySelectorAll('.study-detail-actions button');
    let busy = false, editor;

    function lockWrite(locked) {
        close.disabled = locked;
        if (locked) modal.dataset.dismissible = 'false';
        else delete modal.dataset.dismissible;
    }

    scope.addCleanup(() => {
        detach();
        lockWrite(false);
        footer.hidden = false;
        title.removeAttribute('aria-live');
        body.setAttribute('aria-label', '课程详细信息');
    });
    registerModalCleanup(modal.id, scope.dispose);

    function actions(heading, note, left, right) {
        title.textContent = heading;
        notice.textContent = note;
        error.textContent = '';
        body.querySelector('.study-detail').scrollTop = 0;
        for (const [button, action] of [[leftButton, left], [rightButton, right]]) {
            button.hidden = !action;
            if (!action) continue;
            const [label, callback, style] = action;
            button.textContent = label;
            button.className = style || 'btn-secondary';
            button.onclick = callback;
        }
    }

    function details(focus) {
        footer.hidden = false;
        content.innerHTML = sessionHtml(itinerary);
        actions('自习安排', '教室空闲情况仅供参考，请以现场为准。',
            ['调整这次自习', edit, 'btn-secondary study-adjust'],
            ['取消这次自习', confirmCancel, 'btn-secondary study-remove']);
        focusUiElement(focus);
    }

    function confirmCancel() {
        footer.hidden = true;
        // 让“保留自习”占据原按钮位置，避免误连点直接提交。
        actions('取消这次自习？', itinerary.length > 1
            ? '这次自习中途换教室，以上时段将一起取消。其他自习不受影响。'
            : '只移除这次自习，其他安排不受影响。',
            ['确认取消', () => save([]), 'btn-primary btn-danger study-confirm-remove'],
            ['保留自习', () => details(rightButton)]);
        focusUiElement(rightButton);
    }

    async function perform(button, label, task, writing = false) {
        if (busy || !current()) return;
        busy = leftButton.disabled = rightButton.disabled = content.inert = true;
        if (writing) lockWrite(true);
        error.textContent = '';
        const previous = button.textContent;
        button.textContent = label;
        try {
            return await task();
        } catch (err) {
            if (!current()) return;
            if (err.status === 409 || err.code === 'STUDY_WRITE_UNKNOWN') {
                footer.hidden = true;
                const conflict = err.status === 409;
                actions(conflict ? '自习安排已变更' : '保存结果待核对',
                    conflict ? '请刷新日程，核对最新安排后再操作。' : '未收到服务器回复，请刷新日程核对是否已保存。',
                    null, ['刷新日程', () => finish(), 'btn-primary']);
                content.replaceChildren();
                return;
            }
            error.textContent = err.message || '操作失败，请稍后重试。';
            return;
        } finally {
            if (current()) {
                lockWrite(false);
                busy = leftButton.disabled = rightButton.disabled = content.inert = false;
                if (button.textContent === label) button.textContent = previous;
                focusUiElement(button.hidden ? rightButton : button);
            }
        }
    }

    async function save(replacements) {
        const removing = replacements.length === 0;
        const result = await perform(removing ? leftButton : rightButton, removing ? '正在取消…' : '正在保存…',
            () => changeStudySession(scope, course, target, replacements), true);
        if (!result || !current()) return;
        if (result.not_saved) {
            error.textContent = '可用时段已变化，原安排已保留。请重新核对时间。';
            return;
        }
        finish(result, removing ? '已取消这次自习' : '自习安排已更新');
    }

    async function edit() {
        if (editor) return editForm();
        const loaded = await perform(leftButton, '正在读取教室…', async () => {
            const [config, {mountStudyRange}] = await Promise.all([
                requestClassrooms(scope, {}),
                import('./study-range.js').catch(() => { throw new Error('时间选择器加载失败，请刷新网页后重试。'); }),
            ]);
            if (config.first !== course.first) throw Object.assign(new Error('学期已切换。'), {status:409});
            return {config, mountStudyRange};
        });
        if (!loaded || !current()) return;
        editor = buildEditor(scope, loaded.config, {...slot, ...target}, loaded.mountStudyRange);
        scope.listen(editor.root, 'input', () => { error.textContent = ''; });
        editForm();
    }

    function editForm() {
        footer.hidden = true;
        content.replaceChildren(editor.root);
        actions('调整这次自习', '预览时会避开课程、考试和其他自习。',
            ['取消', () => { editor.reset(); details(leftButton); }], ['预览调整', preview, 'btn-primary study-preview']);
        focusUiElement(editor.root.querySelector('input'));
    }

    async function preview() {
        if (editor.root.querySelector('.study-range-error').textContent) return;
        const others = (course.slots || []).filter(item => item !== slot);
        const additions = remainingSlots([editor.selection()], others);
        if (!additions.length) {
            error.textContent = '这个时间已有自习安排，请换个时段。';
            return;
        }
        const plan = await perform(rightButton, '正在核对…', () => previewStudyPlan(scope, course, {slots:additions}));
        if (!plan || !current()) return;
        if (!plan.entries.length || !plan.slots.length) {
            error.textContent = '这段时间没有可用教室，请调整时间或地点。';
            return;
        }
        content.innerHTML = sessionHtml(plan.entries);
        actions('确认调整自习', '将替换原来的 ' + span(target) + ' 自习，其他安排不变。',
            ['继续修改', editForm], ['确认保存', () => save(plan.slots), 'btn-primary study-confirm-edit']);
        focusUiElement(leftButton);
    }

    details();
}

function buildEditor(scope, config, original, mountStudyRange) {
    const root = document.createElement('div');
    root.className = 'study-detail-editor';
    root.innerHTML = `<div class="study-time"></div>
        <div class="study-place">
            <label>校区<select></select></label>
            <label>教学楼<select></select></label>
        </div><p class="study-notice"></p>`;
    const range = mountStudyRange(root.querySelector('.study-time'), scope, () => {});
    const [campus, building] = root.querySelectorAll(':scope > .study-place select');
    function options(input, label, names, value) {
        input.replaceChildren(new Option(label, ''), ...names.map(name => new Option(name, name)));
        if (value && !names.includes(value)) input.add(new Option(value, value));
        input.value = value || '';
    }
    function buildings(value) {
        const zone = Object.keys(config.campus_periods || {}).find(name => campus.value.includes(name));
        range.setPeriods(config.campus_periods?.[zone] || config.periods);
        const names = campus.value ? config.buildings[campus.value] || [] :
            [...new Set(Object.values(config.buildings).flat())].sort();
        options(building, '全部教学楼', names, value);
    }
    function selection() {
        const next = {...original, ...range.get(), campus:campus.value, building:building.value};
        if (next.campus !== original.campus || next.building !== original.building) delete next.room;
        return next;
    }
    function locationNote() {
        const room = selection().room;
        root.querySelector('.study-notice').textContent = room ? '保留教室 · ' + room : '按所选地点重新匹配空闲教室。';
    }
    function reset() {
        range.set(original.start, original.end);
        options(campus, '全部校区', config.campuses, original.campus);
        buildings(original.building);
        locationNote();
    }
    reset();
    scope.listen(campus, 'change', () => { buildings(); locationNote(); });
    scope.listen(building, 'change', locationNote);
    return {root, selection, reset};
}
