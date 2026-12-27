// 只在用户确认时通过表单提交，链接预览不会领走课表。
(() => {
    const form = document.querySelector('form');
    const button = form.querySelector('button');
    const notice = document.getElementById('notice');
    const hint = notice.textContent;
    let ticket = '';
    function loadTicket() {
        const value = window.location.hash.slice(1);
        history.replaceState(null, '', window.location.pathname);
        form.elements.ticket.value = '';
        ticket = /^[A-Za-z0-9_-]{43}$/.test(value) ? value : '';
        button.disabled = !ticket;
        notice.textContent = ticket ? hint : '链接不完整。请回到日程表重新复制完整链接。';
    }
    // 在已打开的导入页粘贴新链接时，WebView 可能仅更改片段而不重新加载文档。
    window.addEventListener('hashchange', loadTicket);
    loadTicket();
    form.addEventListener('submit', event => {
        if (!ticket) {
            event.preventDefault();
            return;
        }
        form.elements.ticket.value = ticket;
        ticket = '';
        button.disabled = true;
        notice.textContent = '正在读取课表…';
    });
    window.addEventListener('pagehide', () => {
        ticket = '';
        form.elements.ticket.value = '';
        button.disabled = true;
        notice.textContent = '请回到日程表重新生成链接。';
    });
})();
