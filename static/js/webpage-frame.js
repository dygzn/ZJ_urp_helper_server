// 后台预览和用户打开共用同一运行环境。只把上传内容交给独立来源的
// srcdoc，不能写入主文档、同源文件或能脱离沙箱单独打开的 blob URL。
const policy = [
    "default-src 'none'",
    "script-src 'unsafe-inline'",
    "style-src 'unsafe-inline'",
    "img-src data: blob:",
    "media-src data: blob:",
    "font-src data:",
    "base-uri 'none'",
    "form-action 'none'",
    "worker-src 'none'",
].join('; ');

// 跨来源的按键和资源拦截事件不会冒泡到宿主页。只发送固定通知，不传递
// 网页内容、网址或账号信息。脚本执行后移除自己，保留原网页的脚本顺序。
const events = `<script>
    for (const type of ['securitypolicyviolation', 'error', 'unhandledrejection']) {
        addEventListener(type, () => parent.postMessage('urp:webpage:problem', '*'),
            { capture: true, once: true });
    }
    addEventListener('keydown', event => {
        if (!event.isTrusted || event.key !== 'Escape' || event.repeat || document.querySelector('dialog[open]')) return;
        setTimeout(() => {
            if (!event.defaultPrevented) parent.postMessage('urp:webpage:escape', '*');
        }, 0);
    });
    document.currentScript.remove();
</script>`;

export function createWebpageFrame({ title, html }, { signal, onEscape, onProblem }) {
    const frame = document.createElement('iframe');
    frame.className = 'webpage-frame';
    frame.title = title;
    frame.referrerPolicy = 'no-referrer';
    // 允许页内表单校验与 submit 事件，form-action 禁止实际提交。
    // 宿主页的 frame-src 另行限制框内跳转，始终不授予 allow-same-origin。
    frame.setAttribute('sandbox', 'allow-scripts allow-forms');
    frame.setAttribute('allow', "camera 'none'; microphone 'none'; geolocation 'none'; fullscreen 'none'");
    window.addEventListener('message', event => {
        if (event.origin !== 'null' || !frame.contentWindow || event.source !== frame.contentWindow) return;
        if (event.data === 'urp:webpage:escape') onEscape?.();
        if (event.data === 'urp:webpage:problem') onProblem?.();
    }, { signal });
    frame.srcdoc = `<!doctype html><meta charset="utf-8"><base href="about:srcdoc">
        <meta http-equiv="Content-Security-Policy" content="${policy}">
        <meta name="referrer" content="no-referrer">` + events + html;
    return frame;
}
