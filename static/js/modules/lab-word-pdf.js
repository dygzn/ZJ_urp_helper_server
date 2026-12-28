const conversionPath = '/api/lab/word-conversions';
const pendingReleases = new Map();

function waitForPoll(signal) {
    return new Promise((resolve, reject) => {
        const timer = window.setTimeout(() => {
            signal.removeEventListener('abort', cancel);
            resolve();
        }, 1500);
        function cancel() {
            window.clearTimeout(timer);
            reject(signal.reason);
        }
        signal.addEventListener('abort', cancel, { once: true });
        if (signal.aborted) cancel();
    });
}

async function readStatus(response) {
    const result = await response.json().catch(() => null);
    if (response.status !== 202 || !result?.success) {
        const fallback = response.status === 413 ? 'Word 文档不能超过 20 MB' : 'Word 转换失败，请重试或自行导出 PDF';
        throw new Error(result?.message || fallback);
    }
    return result;
}

async function releaseTask(url, headers) {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 5000);
    try {
        await fetch(url, { method: 'DELETE', headers, signal: controller.signal, keepalive: true });
    } catch {
        // 断网或关闭页面时由服务端过期清理。
    } finally {
        window.clearTimeout(timeout);
    }
}

// 同一账号只有一个转换名额。新 Word 等待旧任务释放，切换回图片或 PDF 无需等待。
export async function convertWordReport(file, maxBytes, { signal, headers, student, onStatus }) {
    if (file.size > maxBytes) throw new Error('Word 文档不能超过 20 MB');
    const owner = JSON.stringify([student, headers['X-Device-ID']]);
    const previous = pendingReleases.get(owner);
    let release;
    const released = new Promise(resolve => { release = resolve; });
    pendingReleases.set(owner, released);
    if (previous) {
        onStatus('正在取消上一份 Word 文档的转换…');
        await previous;
    }
    let taskUrl, cancelTimeout;
    const controller = new AbortController();
    const cancel = () => {
        // POST 已发出时短暂等回任务号，避免服务端已入队而浏览器丢失取消凭据。
        if (taskUrl) controller.abort();
        else cancelTimeout = window.setTimeout(() => controller.abort(), 10000);
    };
    signal.addEventListener('abort', cancel, { once: true });
    const timeout = window.setTimeout(() => controller.abort(), 7 * 60 * 1000);
    const options = { headers, signal: controller.signal, cache: 'no-store' };
    try {
        signal.throwIfAborted();
        const body = new FormData();
        body.append('file', file);
        onStatus('正在上传 Word 文档到本站自动转换…');
        const task = await readStatus(await fetch(conversionPath, { ...options, method: 'POST', body }));
        if (!/^[\w-]+$/.test(task.task_id || '')) throw new Error('未获取到转换任务，请重新选择文档');
        taskUrl = conversionPath + '/' + task.task_id;
        signal.throwIfAborted();
        onStatus('Word 文档已上传，正在排队转换…');
        while (true) {
            await waitForPoll(controller.signal);
            const response = await fetch(taskUrl, options);
            if (response.status === 200 && response.headers.get('content-type')?.startsWith('application/pdf')) {
                const pdf = await response.blob();
                if (pdf.size > maxBytes) throw new Error('转换后的 PDF 超过 20 MB，请压缩文档内的图片后重试');
                if (await pdf.slice(0, 5).text() !== '%PDF-') throw new Error('无法读取转换后的 PDF，请自行导出 PDF');
                const name = (file.name.replace(/\.docx?$/i, '').trim() || '实验报告') + '.pdf';
                return new File([pdf], name, { type: 'application/pdf' });
            }
            const state = await readStatus(response);
            if (state.status === 'converting') onStatus('正在将 Word 文档转换为 PDF…');
        }
    } catch (error) {
        if (controller.signal.aborted) throw new Error('Word 转换超时，请重新选择文档或自行导出 PDF');
        if (error instanceof TypeError) throw new Error('无法连接转换服务，请检查网络后重试');
        throw error;
    } finally {
        signal.removeEventListener('abort', cancel);
        window.clearTimeout(cancelTimeout);
        window.clearTimeout(timeout);
        const finish = () => {
            if (pendingReleases.get(owner) === released) pendingReleases.delete(owner);
            release();
        };
        if (taskUrl) releaseTask(taskUrl, headers).finally(finish);
        else finish();
    }
}
