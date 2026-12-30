const AdminWebpages = (() => {
    const endpoint = '/api/admin/webpages';
    const field = name => document.getElementById('admin-webpage-' + name);
    const modal = field('modal');
    const refreshButton = document.querySelector('#tab-content [data-refresh-view]');
    const fileInput = field('file');
    const categoryInput = field('category');
    const categoryLabels = new Map();
    const categoryError = '请选择网页分类。';
    const editorControls = 'button, input, select, textarea';
    const extension = /\.html?$/i;
    let read, write, editor, preview;

    async function request(path, signal, options = {}) {
        const timeout = AbortSignal.any && AbortSignal.timeout
            ? AbortSignal.any([signal, AbortSignal.timeout(30000)]) : signal;
        const response = await adminFetch(endpoint + path, { ...options, signal: timeout });
        const result = await response.json().catch(() => null);
        if (!response.ok || !result?.success) {
            const fallback = response.status === 413 ? '文件不能超过 2 MB。' : '请求失败，请刷新后重试。';
            throw Object.assign(new Error(result?.message || fallback), { status: response.status });
        }
        return result.data;
    }

    function fileSize(bytes) {
        if (bytes < 1024) return bytes + ' B';
        if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
        return (bytes / 1048576).toFixed(2) + ' MB';
    }

    function clearCategories() {
        categoryLabels.clear();
        categoryInput.replaceChildren(categoryInput.firstElementChild);
    }

    function loadCategories(categories) {
        if (!Array.isArray(categories) || !categories.length || !categories.every(entry =>
            typeof entry?.value === 'string' && entry.value.trim() &&
            typeof entry.label === 'string' && entry.label.trim())) return false;
        for (const { value, label } of categories) {
            categoryLabels.set(value, label);
            const option = document.createElement('option');
            option.value = value;
            option.textContent = label;
            categoryInput.append(option);
        }
        return true;
    }

    function rowFor(item) {
        const info = document.createElement('div');
        const title = document.createElement('strong');
        title.id = 'webpage-name-' + item.id;
        title.textContent = item.title;
        const category = document.createElement('span');
        category.className = 'webpage-category';
        category.textContent = categoryLabels.get(item.category) || '未分类';
        info.append(title, category);
        if (item.description) {
            const description = document.createElement('small');
            description.textContent = item.description;
            info.append(description);
        }
        const file = document.createElement('div');
        file.textContent = item.filename;
        const size = document.createElement('small');
        size.textContent = fileSize(item.size_bytes);
        file.append(size);
        const status = document.createElement('strong');
        status.textContent = item.published ? '已发布' : '草稿';
        status.className = item.published ? 'webpage-published' : 'webpage-draft';
        const actions = document.createElement('div');
        actions.className = 'webpage-actions';
        function action(label, callback, dialog = false) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'btn-secondary';
            button.textContent = label;
            button.setAttribute('aria-describedby', title.id);
            if (dialog) button.setAttribute('aria-haspopup', 'dialog');
            button.addEventListener('click', () => callback(button));
            actions.append(button);
        }
        action('预览', button => openPreview(item, button));
        action('编辑', button => openEditor(button, item), true);
        action(item.published ? '下架' : '发布', () => changeVisibility(item));
        action('删除', button => openEditor(button, item, true), true);
        return [info, file, status, formatBeijingTimestamp(item.updated_at), actions];
    }

    function busy(value) {
        refreshButton.disabled = value;
        field('add').disabled = value || !categoryLabels.size;
        for (const button of field('list').querySelectorAll('button')) button.disabled = value;
        for (const control of modal.querySelectorAll(editorControls)) control.disabled = value;
    }

    function report(text, error = false, focus = false) {
        const status = field('status');
        status.classList.toggle('webpage-error', error);
        status.textContent = text;
        if (focus) status.focus();
    }

    async function refresh(outcome = '') {
        if (adminView !== 'webpages' || write || editor) return;
        closePreview(false);
        read?.abort();
        read = new AbortController();
        const { signal } = read;
        const list = field('list');
        list.replaceChildren();
        clearCategories();
        busy(true);
        report(outcome + '加载中…', false, Boolean(outcome));
        try {
            const { items, categories } = await request('', signal);
            if (signal.aborted) return;
            if (!loadCategories(categories)) {
                report(outcome + '网页分类加载失败，请刷新重试。', true);
                return;
            }
            if (!items.length) {
                report(outcome + '暂无网页。点击「上传网页」保存第一份草稿。');
                return;
            }
            const count = items.filter(item => item.published).length;
            report(outcome + '已发布 ' + count + ' 个，草稿 ' + (items.length - count) + ' 个');
            list.append(adminRecordTable('tab-webpages-button', 'webpage-table',
                ['网页', '文件', '状态', '修改时间', '操作'], items, rowFor));
        } catch (error) {
            if (!signal.aborted) report(outcome + (error.status ? error.message : '网页列表加载失败，请刷新重试。'), true);
        } finally {
            if (!signal.aborted) busy(false);
        }
    }

    async function openPreview(item, trigger) {
        read?.abort();
        read = new AbortController();
        const { signal } = read;
        preview = { trigger, top: window.scrollY };
        field('library').hidden = field('add').hidden = refreshButton.hidden = true;
        field('preview').hidden = false;
        field('preview-title').textContent = '预览 · ' + item.title;
        const status = field('preview-status');
        status.textContent = '加载中…';
        field('back').focus({ preventScroll: true });
        field('back').scrollIntoView({ block: 'start', behavior: 'instant' });
        try {
            const [data, { createWebpageFrame }] = await Promise.all([
                request('/' + item.id, signal), import('./webpage-frame.js'),
            ]);
            if (signal.aborted) return;
            if (data.revision !== item.revision) {
                status.textContent = '网页已修改，请返回列表刷新后再预览。';
                return;
            }
            const frame = createWebpageFrame(data, {
                signal,
                onEscape: () => closePreview(true),
                onProblem() {
                    status.textContent = '部分内容未能加载或运行。请检查脚本是否报错，或网页是否依赖其他文件、网络或本地存储。';
                },
            });
            status.textContent = '';
            field('frame').replaceChildren(frame);
        } catch (error) {
            if (!signal.aborted) status.textContent = error.status ? error.message : '预览失败，请返回列表重试。';
        }
    }

    function closePreview(restoreFocus) {
        if (!preview) return;
        read.abort();
        field('frame').replaceChildren();
        field('preview-title').textContent = field('preview-status').textContent = '';
        field('preview').hidden = true;
        field('library').hidden = field('add').hidden = refreshButton.hidden = false;
        if (restoreFocus) {
            window.scrollTo({ top: preview.top, behavior: 'instant' });
            preview.trigger.focus({ preventScroll: true });
        }
        preview = null;
    }

    function fileError(file) {
        if (!file) return editor.item ? '' : '请选择网页文件。';
        if (!extension.test(file.name)) return '请选择 .html 或 .htm 文件。';
        if (!file.size) return '文件为空，请重新选择。';
        if (file.size > 2 * 1024 * 1024) return '文件不能超过 2 MB。';
        return '';
    }

    function selectFile() {
        const { item } = editor;
        const file = fileInput.files[0];
        const error = file && fileError(file);
        field('message').textContent = error || '';
        const title = field('title');
        if (file && !error && (!title.value.trim() || title.value === editor.autoTitle)) {
            editor.autoTitle = Array.from(file.name.replace(extension, '').trim()).slice(0, 60).join('');
            title.value = editor.autoTitle;
        }
        field('filename').textContent = file ? file.name + ' · ' + fileSize(file.size)
            : item ? '当前文件为 ' + item.filename : '未选择文件';
        field('keep').hidden = !item || !file;
        field('note').textContent = !item ? '先保存为草稿，预览后再发布。'
            : item.published ? '修改标题、分类或简介会立即生效。替换文件会下架网页，需要重新发布。'
                : '保存后仍为草稿，发布后用户才能看到。';
        field('submit').textContent = !item ? '保存草稿' : file && item.published ? '替换并转为草稿' : '保存修改';
    }

    function openEditor(trigger, item = null, deleting = false) {
        editor = { item, deleting };
        field('heading').textContent = deleting ? '删除网页' : item ? '编辑网页' : '上传网页';
        field('fields').hidden = deleting;
        field('delete-note').hidden = !deleting;
        field('submit').className = deleting ? 'btn-danger' : 'btn-primary';
        if (deleting) {
            field('delete-note').textContent = '删除《' + item.title + '》及其文件？'
                + (item.published ? '用户将无法再打开此网页。' : '') + '删除后无法恢复。';
            field('submit').textContent = '确认删除';
        } else {
            fileInput.required = !item;
            field('file-label').textContent = item ? '替换文件（选填）' : '网页文件';
            field('title').value = item?.title || '';
            categoryInput.value = categoryLabels.has(item?.category) ? item.category : '';
            field('description').value = item?.description || '';
            selectFile();
        }
        trigger.focus({ preventScroll: true });
        const initial = deleting ? 'cancel' : item ? 'title' : 'file';
        adminOpenModal(modal, '#admin-webpage-' + initial);
        field('fields').scrollTop = 0;
        if (!deleting) field(initial).scrollIntoView({ block: 'nearest' });
    }

    function clearEditor(force) {
        if (write && !force) return false;
        editor = null;
        field('form').reset();
        for (const control of field('fields').querySelectorAll(editorControls)) control.disabled = false;
        for (const name of ['delete-note', 'filename', 'message', 'note']) field(name).textContent = '';
        field('submit').hidden = false;
        field('reload').hidden = true;
        return true;
    }

    async function mutate(path, method, body, outcome) {
        if (write || adminView !== 'webpages') return;
        write = new AbortController();
        const { signal } = write;
        busy(true);
        if (editor) {
            field('message').textContent = '';
            field('submit').textContent = '提交中…';
        } else {
            report('提交中…');
        }
        try {
            const options = body instanceof FormData ? { method, body }
                : { method, body: JSON.stringify(body), headers: { 'Content-Type': 'application/json' } };
            await request(path, signal, options);
            if (signal.aborted) return;
            write = null;
            if (editor) adminCloseModal(modal, false);
            return refresh(outcome);
        } catch (error) {
            if (signal.aborted) return;
            write = null;
            busy(false);
            const uncertain = !error.status || error.status < 400 || error.status >= 500;
            const message = uncertain ? '未能确认提交结果，请刷新列表核实。' : error.message;
            if (!editor) return report(message, true, true);
            const stale = uncertain || error.status === 409 || error.status === 404;
            if (stale) {
                for (const control of field('fields').querySelectorAll(editorControls)) control.disabled = true;
            }
            if (editor.deleting) field('submit').textContent = '确认删除';
            else selectFile();
            field('message').textContent = message;
            field('submit').hidden = stale;
            field('reload').hidden = !stale;
            field(stale ? 'reload' : 'submit').focus();
        }
    }

    function changeVisibility(item) {
        return mutate('/' + item.id + '/visibility', 'POST',
            { published: !item.published, revision: item.revision }, item.published ? '网页已下架。' : '网页已发布。');
    }

    function submit(event) {
        event.preventDefault();
        if (!editor || write || field('submit').hidden) return;
        const { item, deleting } = editor;
        const path = item ? '/' + item.id : '';
        if (deleting) return mutate(path, 'DELETE', { revision: item.revision }, '网页已删除。');
        const file = fileInput.files[0];
        const title = field('title').value.trim();
        const description = field('description').value.trim();
        function invalid(name, message) {
            field('message').textContent = message;
            field(name).focus();
        }
        const error = fileError(file);
        if (error) return invalid('file', error);
        if (!title || Array.from(title).length > 60) return invalid('title', '请填写 1 至 60 字的网页标题。');
        if (!categoryLabels.has(categoryInput.value)) return invalid('category', categoryError);
        if (Array.from(description).length > 200) return invalid('description', '简介不能超过 200 字。');
        const body = new FormData();
        body.append('title', title);
        body.append('category', categoryInput.value);
        body.append('description', description);
        if (item) body.append('revision', String(item.revision));
        if (file) body.append('file', file);
        return mutate(path, 'POST', body, !item ? '已保存草稿。'
            : file ? '文件已替换，请预览后重新发布。' : '修改已保存。');
    }

    function unmount() {
        read?.abort();
        write?.abort();
        write = null;
        closePreview(false);
        if (editor) adminCloseModal(modal, false, { force: true });
        field('list').replaceChildren();
        clearCategories();
        report('');
        busy(false);
    }

    field('add').addEventListener('click', () => openEditor(field('add')));
    field('back').addEventListener('click', () => closePreview(true));
    field('close').addEventListener('click', () => adminCloseModal(modal));
    field('cancel').addEventListener('click', () => adminCloseModal(modal));
    field('reload').addEventListener('click', () => { adminCloseModal(modal, false); refresh('请核对最新状态。'); });
    field('form').addEventListener('submit', submit);
    modal.addEventListener('click', adminHandleOverlayClick);
    fileInput.addEventListener('change', selectFile);
    categoryInput.addEventListener('change', () => {
        const message = field('message');
        if (categoryLabels.has(categoryInput.value) && message.textContent === categoryError) message.textContent = '';
    });
    field('keep').addEventListener('click', () => {
        fileInput.value = '';
        selectFile();
        fileInput.focus();
    });

    return { refresh, unmount, clearEditor };
})();
