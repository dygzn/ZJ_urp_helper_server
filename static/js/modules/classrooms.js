import { pageResources } from './lifecycle.js';
import { state } from './store.js';
import { switchPage, focusCurrentPage } from './router.js';
import { mountStudyRange } from './study-range.js';
import { requestStudy, fetchStudyPlan, saveStudyPlan, previewStudyPlan, legacyStudySlots } from './study-plan.js';

const weekdays = '一二三四五六日';
const clock = n => [Math.floor(n / 60), n % 60].map(x => String(x).padStart(2, '0')).join(':');
const interval = item => clock(item.start) + ' – ' + clock(item.end);
const normalize = text => text.normalize('NFKC').toLowerCase().replace(/\s/g, '');
function element(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
}

export function mountClassrooms(page, { editStudy = null } = {}) {
    const scope = pageResources('classrooms').capture();
    const $ = selector => page.querySelector(selector);
    const all = selector => Array.from(page.querySelectorAll(selector));
    const date = $('#study-date'), campus = $('#study-campus'), building = $('#study-building');
    const status = $('.study-status'), description = $('.study-description'), route = $('.study-route');
    const filter = $('.study-filter'), search = filter.querySelector('input');
    const list = $('.study-alternatives'), more = $('.study-more'), error = $('.study-error');
    const submit = $('.study-submit'), saved = $('.study-saved'), feedback = $('.study-feedback');
    const range = mountStudyRange($('.study-time'), scope, changed);
    const account = state.currentUsername;
    let weekly = false, config, request, timer, result, limit;
    const cancel = $('.study-cancel'), refresh = $('.study-refresh');
    const week = $('.study-week-select'), generate = $('.study-generate'), apply = $('.study-apply');
    const discard = $('.study-discard'), view = $('.study-view'), notice = $('.study-plan-note');
    let original, plan, editing, pending = false, dirty = false;

    function syncControls() {
        const locked = pending || !!editing;
        week.disabled = locked || dirty;
        refresh.disabled = locked || dirty;
        all('[data-mode]').forEach(b => { b.disabled = locked || dirty || !config; });
        saved.querySelectorAll('button').forEach(b => { b.disabled = locked; });
        generate.hidden = !!editing || dirty;
        generate.disabled = pending || !plan;
        $('.study-import').hidden = locked || dirty || !plan || plan.confirmed || !legacyStudySlots(config.first).length;
        for (const control of [$('.study-time'), $('.study-controls > .study-place')]) {
            control.toggleAttribute('inert', dirty && !editing);
        }
        generate.textContent = original?.confirmed ? '重新规划并预览' : '一键生成自习计划';
        cancel.hidden = apply.hidden = !editing;
        discard.hidden = !dirty || !!editing;
        submit.disabled = locked || !dirty;
        submit.hidden = !dirty || !!editing;
        view.hidden = dirty || !!editing || !original?.confirmed;
        view.disabled = pending;
        $('.study-controls').toggleAttribute('inert', pending);
        $('.study-edit-label').textContent = editing ? '调整周' + weekdays[editing.slot.day - 1] + '的自习时间' : '每天的自习范围';
        $('.study-plan-heading h3').textContent = dirty ? '计划预览 · 未保存' : original?.confirmed ? '已确认的计划' : '自习计划预览';
        notice.textContent = dirty ? '确认保存后，本周安排才会同步到日程表和首页提醒。' :
            original?.confirmed ? '已同步到教务账号。重新规划只生成预览，确认后才会替换本周安排。' :
            '自动查找七天内可自习的时段，避开课程、考试和短课间。';
    }

    function setMode(active) {
        if (pending || editing || dirty) return;
        weekly = active;
        all('[data-mode]').forEach(el => el.setAttribute('aria-pressed', String((el.dataset.mode === 'weekly') === weekly)));
        all('[data-weekly]').forEach(el => { el.hidden = !weekly; });
        all('[data-once]').forEach(el => { el.hidden = weekly; });
        feedback.textContent = error.textContent = '';
        if (weekly) {
            request?.abort();
            scope.clearTimeout(timer);
            week.value = String(editStudy?.week || Math.min(25, Math.max(1, 1 + Math.floor(
                (Date.parse(date.value || config.date) - Date.parse(config.first)) / 604800000))));
            refreshPlan();
        } else if (config) query();
    }

    function renderPlans() {
        saved.replaceChildren();
        if (!plan) return;
        if (!plan.slots.length) saved.append(element('li', dirty ? '本周没有保留的自习时段。' :
            plan.confirmed ? '本周已确认不安排自习。' : '选择计划周和时间范围，生成本周安排。'));
        plan.slots.forEach((slot, index) => {
            const row = element('li', '');
            const title = element('div', '');
            const label = '周' + weekdays[slot.day - 1] + '　' + interval(slot);
            title.append(element('strong', label));
            const skipped = plan.skipped?.find(item => item.day === slot.day && item.start === slot.start);
            const stops = plan.entries.filter(item => item.day === slot.day && item.start >= slot.start && item.end <= slot.end);
            if (skipped) title.append(element('small', '跳过，' + skipped.reason));
            for (const stop of stops) title.append(element('small', (stops.length > 1 ? interval(stop) + '　' : '') + stop.name));
            const actions = element('div', '');
            actions.className = 'study-plan-actions';
            for (const [action, name] of [['edit', '调整'], ['remove', '取消这次']]) {
                const button = element('button', name);
                button.type = 'button';
                button.className = 'btn-secondary';
                button.dataset[action] = index;
                button.setAttribute('aria-label', name + label);
                actions.append(button);
            }
            row.append(title, actions);
            saved.append(row);
        });
    }

    const selection = () => ({...range.get(), campus: campus.value, building: building.value});
    function setSelection(item) {
        range.set(item.start, item.end);
        campus.value = item.campus;
        buildings();
        building.value = item.building;
        for (const [control, name] of [[campus, item.campus], [building, item.building]]) {
            if (name && control.value !== name) control.add(new Option(name, name, true, true));
        }
    }

    function beginEdit(slot) {
        editing = {slot, previous: selection()};
        setSelection(slot);
        feedback.textContent = error.textContent = '';
        syncControls();
        $('.study-range-fields input').focus();
        $('.study-controls').scrollIntoView({block:'nearest'});
    }

    function endEdit() {
        if (editing) setSelection(editing.previous);
        editing = null;
    }

    function removeSlot(slot) {
        const keep = item => item.day !== slot.day || item.start < slot.start || item.end > slot.end;
        plan = {...plan, slots:plan.slots.filter(s => s !== slot), entries:plan.entries.filter(keep),
            skipped:(plan.skipped || []).filter(keep)};
        dirty = true;
        feedback.textContent = '已从预览移除，确认保存后生效。';
        renderPlans();
        syncControls();
    }

    async function perform(action) {
        if (pending || !weekly || account !== state.currentUsername) return;
        pending = true;
        error.textContent = '';
        feedback.textContent = '正在处理…';
        syncControls();
        try {
            const next = await action();
            if (!scope.isActive()) return;
            plan = next.data;
            dirty = next.dirty;
            if (!dirty) original = plan;
            endEdit();
            feedback.textContent = next.message;
            if (!dirty && next.message) feedback.scrollIntoView({block: 'center'});
            renderPlans();
        } catch (err) {
            if (!scope.isActive()) return;
            feedback.textContent = '';
            if (err.status === 409) {
                endEdit();
                original = plan = null;
                dirty = false;
                renderPlans();
            }
            error.textContent = err.message || '操作失败，请稍后重试。';
            error.scrollIntoView({block:'nearest'});
        } finally {
            pending = false;
            if (scope.isActive()) syncControls();
        }
    }

    async function refreshPlan() {
        if (!weekly || pending || dirty || editing) return;
        original = plan = null;
        renderPlans();
        await perform(async () => ({
            data: await fetchStudyPlan(scope, config.first, Number(week.value)), dirty:false, message:'',
        }));
        if (!scope.isActive() || !plan || !editStudy) return;
        if (editStudy.revision !== plan.revision || editStudy.first !== plan.first) {
            editStudy = null;
            feedback.textContent = '计划已在其他设备或页面变更，请核对最新安排后再操作。';
            return;
        }
        const slot = plan.slots.find(s => s.day === editStudy.day && s.start <= editStudy.start && s.end >= editStudy.end);
        const remove = editStudy.remove;
        editStudy = null;
        if (!slot) feedback.textContent = '该时段已变更，请查看最新计划。';
        else if (remove) { removeSlot(slot); submit.scrollIntoView({block:'center'}); }
        else beginEdit(slot);
    }

    async function preview() {
        if (!plan || $('.study-range-error').textContent) return;
        const options = editing ? {slots:plan.slots.map(s => s === editing.slot ? {...s,...selection()} : s)}
            : {...selection(), replace:!!original.confirmed};
        await perform(async () => {
            const data = await previewStudyPlan(scope, original, options);
            if (!data.slots.length && !editing) throw new Error('没有可安排的时段，请更换时间范围或地点。');
            return {data,dirty:true,message:'共 ' + data.slots.length + ' 段自习，可逐条调整或取消。'};
        });
        if (dirty && !editing) $('.study-plan-heading').scrollIntoView({block:'start'});
    }

    function buildings() {
        const names = campus.value ? config.buildings[campus.value] || [] :
            [...new Set(Object.values(config.buildings).flat())].sort();
        building.replaceChildren(new Option('全部教学楼', ''), ...names.map(name => new Option(name, name)));
    }

    function init(data) {
        config = data;
        const dayLabel = n => new Date(Date.parse(data.first) + n * 86400000).toISOString().slice(5,10).replace('-', '/');
        week.replaceChildren(...Array.from({length:25}, (_, i) =>
            new Option('第 ' + (i+1) + ' 周　' + dayLabel(i*7) + ' 至 ' + dayLabel(i*7+6), i+1)));
        date.min = data.first;
        date.max = data.last;
        date.value = data.date;
        range.setPeriods(data.periods);
        range.set(data.start, data.end);
        campus.replaceChildren(new Option('全部校区', ''), ...data.campuses.map(name => new Option(name, name)));
        buildings();
        all('[data-offset]').forEach(b => {
            const day = new Date(Date.parse(data.today) + Number(b.dataset.offset) * 86400000).toISOString().slice(0, 10);
            b.dataset.date = day;
            b.disabled = day < data.first || day > data.last;
        });
        all('[data-mode]').forEach(b => { b.disabled = false; });
        $('.study-controls').removeAttribute('inert');
    }

    function alternatives() {
        const key = normalize(search.value);
        const matches = result.rooms.filter((room, index) => (index || key) && normalize(room.name).includes(key));
        list.replaceChildren();
        if (!matches.length && key) list.append(element('li', '全程可用的教室中没有匹配项。'));
        for (const room of matches.slice(0, limit)) {
            const row = element('li', '');
            row.append(element('strong', room.name), element('small', room.next ? clock(room.next) + ' 有课' : '后续未见排课'));
            list.append(row);
        }
        more.hidden = matches.length <= limit;
    }

    function clear(message) {
        status.textContent = message;
        description.textContent = '';
        route.replaceChildren();
        list.replaceChildren();
        filter.hidden = more.hidden = true;
        $('.study-week').textContent = '';
        result = null;
    }

    function render(data) {
        result = data;
        limit = 8;
        search.value = '';
        $('.study-week').textContent = '第 ' + data.week + ' 周 · 周' + weekdays[data.day - 1];
        $('.study-meta').textContent = '已收录 ' + data.total + ' 间教室 · 汇总于 ' + data.updated_at;
        const moving = data.segments.length > 1;
        status.textContent = data.rooms.length ? data.rooms.length + ' 间教室全程未见排课' :
            moving ? '换 ' + (data.segments.length - 1) + ' 次教室可覆盖全程' : '未找到连续自习方案';
        description.textContent = data.total ? data.reason : '本学期尚未收录可用的教室数据。';
        if (data.conflict) {
            const warning = element('p', '此时段与本人的课程或考试冲突。');
            warning.className = 'study-warning';
            route.append(warning);
        }
        for (const part of data.segments) {
            const line = element('div', '');
            line.className = 'study-stop';
            line.append(element('span', interval(part)), element('strong', part.name));
            route.append(line);
        }
        if (moving) route.append(element('small', '按房号估算远近，未预留步行时间。建议提前收拾，按现场情况换教室。'));
        else if (data.rooms[0]?.next) route.append(element('small', '该教室下一节课从 ' + clock(data.rooms[0].next) + ' 开始。'));
        filter.hidden = data.rooms.length < 2;
        alternatives();
    }

    async function query() {
        scope.clearTimeout(timer);
        request?.abort();
        if (weekly) return;
        if ($('.study-range-error').textContent) return;
        if (config && !date.checkValidity()) { clear('请选择本学期内的日期'); return; }
        const controller = new AbortController();
        request = controller;
        const payload = config ? {date: date.value, ...range.get(), campus: campus.value, building: building.value} : {};
        clear('正在匹配教室…');
        error.textContent = '';
        try {
            const data = await requestStudy(scope, payload, controller.signal);
            if (!scope.isActive() || controller.signal.aborted) return;
            if (!config || config.first !== data.first) init(data);
            render(data);
            if (editStudy) setMode(true);
        } catch (err) {
            if (!scope.isActive() || controller.signal.aborted) return;
            clear('未能查询教室');
            error.textContent = err.message || '请稍后重试。';
            $('.study-controls').removeAttribute('inert');
        }
    }

    function changed() {
        feedback.textContent = error.textContent = '';
        if (weekly || !config || $('.study-range-error').textContent) return;
        request?.abort();
        scope.clearTimeout(timer);
        clear('正在匹配教室…');
        timer = scope.setTimeout(query, 180);
    }

    all('[data-mode]').forEach(b => {
        b.disabled = true;
        scope.listen(b, 'click', () => setMode(b.dataset.mode === 'weekly'));
    });
    all('[data-offset]').forEach(b => scope.listen(b, 'click', () => { date.value = b.dataset.date; changed(); }));
    scope.listen(week, 'change', refreshPlan);
    scope.listen($('.study-import'), 'click', () => perform(async () => ({
        data:await previewStudyPlan(scope, original, {slots:legacyStudySlots(config.first)}),
        dirty:true, message:'本机旧计划已载入，请核对后确认保存。',
    })));
    scope.listen(generate, 'click', preview);
    scope.listen(apply, 'click', preview);
    scope.listen(discard, 'click', () => {
        plan = original;
        dirty = false;
        feedback.textContent = error.textContent = '';
        renderPlans();
        syncControls();
    });
    scope.listen(saved, 'click', event => {
        const target = event.target.closest('button');
        if (!target || !plan || pending || editing) return;
        if (target.dataset.edit !== undefined) beginEdit(plan.slots[Number(target.dataset.edit)]);
        else if (target.dataset.remove !== undefined) removeSlot(plan.slots[Number(target.dataset.remove)]);
    });
    scope.listen(cancel, 'click', () => {
        endEdit();
        error.textContent = '';
        syncControls();
        (saved.querySelector('button') || generate).focus();
    });
    scope.listen(refresh, 'click', refreshPlan);
    scope.listen(document, 'visibilitychange', () => {
        if (document.visibilityState === 'visible') refreshPlan();
    });
    scope.listen($('.study-view'), 'click', () => { switchPage('schedule', {scheduleWeek:Number(week.value)}); focusCurrentPage('schedule'); });
    scope.listen(date, 'change', changed);
    scope.listen(campus, 'change', () => { buildings(); changed(); });
    scope.listen(building, 'change', changed);
    scope.listen(search, 'input', () => { if (result) { limit = 8; alternatives(); } });
    scope.listen(more, 'click', () => { limit += 12; alternatives(); });
    scope.listen(submit, 'click', () => {
        if (!dirty || editing) return;
        perform(async () => ({data:await saveStudyPlan(scope, original, plan.slots),
            dirty:false, message:'已保存到教务账号，可在其他设备查看。'}));
    });
    scope.listen($('.study-query'), 'click', () => {
        query();
        if (window.matchMedia('(max-width: 840px)').matches) status.scrollIntoView({block:'center'});
    });
    $('.study-controls > .study-place').removeAttribute('inert');
    $('.study-time').removeAttribute('inert');
    $('.study-controls').setAttribute('inert', '');
    $('.study-meta').textContent = '';
    saved.replaceChildren();
    cancel.hidden = true;
    submit.hidden = true;
    setMode(false);
    return query();
}
