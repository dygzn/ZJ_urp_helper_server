import { findStudyRooms, fetchStudyPlan, saveStudyPlan } from './study-plan.js';
import { switchPage, focusCurrentPage } from './router.js';

const clock = n => [Math.floor(n / 60), n % 60].map(x => String(x).padStart(2,'0')).join(':');
const minute = value => {
    const [h,m] = value.split(':').map(Number);
    return h * 60 + m;
};
const span = s => clock(s.start) + '–' + clock(s.end);
function shortRoom(name, campus, building) {
    const local = campus && name.startsWith(campus + ' ') ? name.slice(campus.length + 1) : name;
    const block = building?.match(/^(?:仙林(?:校区)?)?(?:教学楼|教学|教)?[-(]?([ABC])\)?(?:教学楼|楼|栋|座)?$/)?.[1];
    if (block && local.startsWith(building + ' ')) {
        const number = local.slice(building.length + 1).replace(new RegExp('^(?:(?:教)?' + block + ')?-?(?=[0-9])'), '');
        return '教' + block + number;
    }
    return local.replace(/\s/g, '');
}
const weekday = n => '周' + '一二三四五六日'[n-1];
const dateLabel = (monday, day) => new Date(Date.parse(monday) + (day-1)*86400000).toISOString().slice(5,10).replace('-', '/');
const overlap = (a,b) => a.day === b.day && a.start < b.end && b.start < a.end;
function el(tag, text, className) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
}

export function mountFinderResults(page, scope, trigger) {
    const dialog = page.querySelector('.finder-dialog');
    const $ = selector => dialog.querySelector(selector);
    const body = $('.finder-body'), title = $('#finder-title'), tools = $('.finder-tools');
    const sort = $('.finder-sort'), results = $('.finder-results'), source = $('.finder-source');
    const change = $('.finder-change'), save = $('.finder-save'), message = $('.finder-message');
    const walkSort = sort.querySelector('[value="walk"]');
    let request, query, data, phase, draft, prior, saving = false;
    const roomName = ({name, building}) => shortRoom(name, query.campus, building);

    function close() {
        request?.abort();
        dialog.close();
        trigger.focus({preventScroll:true});
    }

    function say(text, error=false) {
        message.textContent = text;
        message.classList.toggle('finder-warning',error);
    }

    function roomList(item) {
        const list = el('div',null,'finder-rooms');
        list.setAttribute('role','radiogroup');
        list.setAttribute('aria-label',weekday(item.day) + '可用教室');
        for (const [index, choice] of item.ordered.entries()) {
            const label = el('label');
            const radio = el('input');
            Object.assign(radio, {type:'radio', name:'room-' + item.day, value:index, checked:index === item.index});
            radio.dataset.choose = item.day;
            label.append(radio,el('span',roomName(choice.segments[0])));
            list.append(label);
        }
        return list;
    }

    function selectRoom(item, index) {
        item.index = index;
        item.chosen = {...item.ordered[index].segments[0]};
    }

    function renderDay(item) {
        const section = item.section;
        section.replaceChildren();
        const header = el('div',null,'finder-line');
        header.append(el('strong',weekday(item.day) + '　' + dateLabel(data.monday,item.day)));
        if (query.weekly && item.chosen) {
            const toggle = el('button',item.skip ? '恢复' : '跳过','btn-secondary');
            toggle.type = 'button';
            toggle.dataset.skip = item.day;
            header.append(toggle);
        }
        if (query.weekly) section.append(header);
        if (item.skip) section.append(el('p','已跳过这一天。'));
        else if (!item.chosen) section.append(el('p', item.reason || '没有可选教室，请调整筛选条件。'));
        else if (!query.weekly) section.append(roomList(item));
        else if (item.ordered.length === 1) section.append(el('strong',roomName(item.chosen)));
        else {
            const details = el('details',null,'finder-expand');
            details.append(el('summary',roomName(item.chosen)),roomList(item));
            section.append(details);
        }
        save.hidden = !data.days.some(d => d.chosen && !d.skip);
    }

    function sortDays() {
        const rank = choice => choice[sort.value === 'low' ? 'floor' : 'walk'] ?? Infinity;
        for (const item of data.days) {
            item.ordered = [...item.choices];
            if (sort.value !== 'default') item.ordered.sort((a,b)=>rank(a)-rank(b));
            if (item.ordered.length) selectRoom(item,0);
            renderDay(item);
        }
        body.scrollTop = 0;
        say('');
    }

    function render() {
        phase = 'choices';
        change.textContent = '修改条件';
        save.textContent = query.weekly ? '预览自习安排' : '加入日程表';
        const ordered = [...data.days].sort((a,b)=>Number(!!b.chosen)-Number(!!a.chosen));
        results.replaceChildren(...ordered.map(item => item.section));
        tools.hidden = false;
        sort.hidden = !data.days.some(item=>item.ordered.length > 1);
        $('.finder-summary').textContent = query.weekly ? '第 ' + data.week + ' 周 · ' +
            data.days.filter(d => d.choices.length).length + ' 天可安排' : query.date.slice(5).replace('-', '/') + ' · ' + weekday(data.days[0].day);
        save.hidden = !data.days.some(d=>d.chosen && !d.skip);
        source.textContent = '';
        if (data.unchecked) say('未读取到个人课表，请核对上课时间。',true);
        body.scrollTop = 0;
    }

    function editTimes(item) {
        const edit = el('details',null,'finder-info');
        edit.append(el('summary','调整自习时间'));
        const row = el('div',null,'finder-grid');
        for (const [key,text] of [['start','开始'],['end','结束']]) {
            const label = el('label',text);
            const input = el('input');
            Object.assign(input,{type:'time',value:clock(item.chosen[key]),min:clock(query.start),max:clock(query.end)});
            Object.assign(input.dataset,{time:key,day:item.day});
            label.append(input);
            row.append(label);
        }
        edit.append(el('p','可在 ' + span(query) + ' 内调整。'),row);
        return edit;
    }

    function updateDraft() {
        const selected = data.days.filter(d => d.chosen && !d.skip).map(({day,chosen}) => ({
            day, start:chosen.start, end:chosen.end, campus:query.campus, building:chosen.building, room:chosen.name,
        }));
        const keep = prior.slots.filter(slot=>!selected.some(s=>overlap(slot,s)));
        const conflicts = prior.slots.filter(slot=>!keep.includes(slot));
        draft = [...keep,...selected];
        const summary = $('.finder-review-summary');
        summary.replaceChildren(el('h4','第 ' + data.week + ' 周 · 新增 ' + selected.length + ' 段'),
            el('p','保留其他 ' + keep.length + ' 段自习安排。'));
        if (conflicts.length) {
            summary.append(el('p','以下原安排与新时段重叠，确认后将整段替换。','finder-warning'));
            for (const slot of conflicts) {
                const location = slot.room ? shortRoom(slot.room, slot.campus, slot.building) : slot.building;
                summary.append(el('p',weekday(slot.day) + ' ' + span(slot) + ' ' + location));
            }
        }
        save.textContent = conflicts.length ? '确认替换' : '确认保存';
    }

    function reviewDay(item) {
        const section = el('section',null,'finder-review-day');
        const row = el('div',null,'finder-review');
        row.append(el('strong',dateLabel(data.monday,item.day) + ' ' + weekday(item.day) + '　' + span(item.chosen)),
            el('span',roomName(item.chosen)));
        section.append(row, editTimes(item));
        return section;
    }

    async function review() {
        const current = request;
        save.disabled = true;
        body.inert = true;
        say('正在核对已有计划…');
        try {
            const existing = await fetchStudyPlan(scope,query.first,data.week,current.signal);
            if (current.signal.aborted || !scope.isActive()) return;
            prior = existing;
            phase = 'confirm';
            title.textContent = '确认自习安排';
            tools.hidden = true;
            results.replaceChildren(el('div',null,'finder-review-summary'));
            for (const item of data.days) {
                if (item.chosen && !item.skip) results.append(reviewDay(item));
            }
            updateDraft();
            source.textContent = '确认后同步到日程表和首页。教室占用如有变化，将重新校验。';
            change.textContent = '返回推荐';
            say('');
            body.scrollTop = 0;
        } catch (err) {
            if (!current.signal.aborted && scope.isActive()) say(err.message,true);
        } finally {
            if (current === request) { save.disabled = false; body.inert = false; }
        }
    }

    async function confirm() {
        if (saving) return;
        const current = request;
        saving = save.disabled = change.disabled = body.inert = true;
        say('正在保存…');
        try {
            await saveStudyPlan(scope,prior,draft);
            if (current.signal.aborted || !scope.isActive()) return;
            phase = 'saved';
            results.querySelectorAll('.finder-info').forEach(edit=>edit.remove());
            say('已保存到日程表。');
            change.textContent = '关闭';
            save.textContent = '查看日程表';
        } catch (err) {
            if (current.signal.aborted || !scope.isActive()) return;
            say(err.message,true);
            if (err.status === 409) save.hidden = true;
        } finally {
            saving = false;
            if (current === request) save.disabled = change.disabled = body.inert = false;
        }
    }

    scope.listen(results,'click',event=>{
        const day = Number(event.target.closest('[data-skip]')?.dataset.skip);
        if (!day) return;
        const item = data.days.find(d=>d.day===day);
        item.skip = !item.skip;
        renderDay(item);
        item.section.querySelector('[data-skip]').focus({preventScroll:true});
    });
    scope.listen(results,'change',event=>{
        const input = event.target;
        const day = Number(input.dataset.choose || input.dataset.day);
        const item = data.days.find(d=>d.day===day);
        if (!item) return;
        say('');
        if (input.dataset.choose) {
            selectRoom(item,Number(input.value));
            const summary = item.section.querySelector('.finder-expand > summary');
            if (summary) summary.textContent = roomName(item.chosen);
            return;
        }
        const section = input.closest('.finder-review-day');
        const range = {...item.chosen,[input.dataset.time]:minute(input.value)};
        if (!(range.start >= query.start && range.end <= query.end && range.end > range.start)) {
            input.value = clock(item.chosen[input.dataset.time]);
            say('请在查询时段内选择有效的起止时间。',true);
            return;
        }
        item.chosen = range;
        section.querySelector('.finder-review strong').textContent =
            dateLabel(data.monday,item.day) + ' ' + weekday(item.day) + '　' + span(range);
        updateDraft();
    });
    scope.listen(sort,'change',sortDays);
    scope.listen(change,'click',()=>{
        if (phase !== 'confirm') return close();
        title.textContent = query.weekly ? '一周自习推荐' : '推荐教室';
        say('');
        render();
    });
    scope.listen(save,'click',()=>{
        if (phase === 'choices') return review();
        if (phase === 'confirm') return confirm();
        if (phase === 'saved') {
            close();
            switchPage('schedule',{scheduleWeek:data.week});
            focusCurrentPage('schedule');
        }
    });
    scope.listen($('.finder-close'),'click',close);
    scope.listen(dialog,'cancel',e=>{ e.preventDefault(); close(); });
    scope.listen(dialog,'click',e=>{ if (e.target === dialog) close(); });
    scope.addCleanup(()=>{ if (dialog.open) dialog.close(); });

    return async function open(options,xianlin) {
        if (dialog.open) return;
        query = options;
        const current = request = new AbortController();
        phase = 'loading';
        title.textContent = query.weekly ? '一周自习推荐' : '推荐教室';
        change.textContent = '修改条件';
        save.hidden = tools.hidden = true;
        body.inert = save.disabled = change.disabled = false;
        sort.value = 'default';
        if (xianlin) sort.insertBefore(walkSort, sort.querySelector('[value="low"]'));
        else walkSort.remove();
        results.replaceChildren(el('p','正在匹配教室…'));
        source.textContent = '';
        say('');
        dialog.showModal();
        body.scrollTop = 0;
        try {
            const response = await findStudyRooms(scope,query,current.signal);
            if (current.signal.aborted || !scope.isActive()) return;
            data = response;
            for (const item of data.days) item.section = el('section',null,'finder-day');
            sortDays();
            render();
        } catch (err) {
            if (current.signal.aborted || !scope.isActive()) return;
            results.replaceChildren(el('p',err.message || '查找失败，请重试。','finder-warning'));
        }
    };
}
