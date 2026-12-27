(() => {
    const ua = navigator.userAgent;
    const apple = /iPhone|iPad|iPod/i.test(ua) ||
        (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    const mobile = apple || /Android|Mobile/i.test(ua);
    const wechat = mobile && /MicroMessenger/i.test(ua);
    const standalone = matchMedia('(display-mode: standalone)');
    const tips = document.querySelectorAll('.wechat-tip');
    const buttons = document.querySelectorAll('[data-install]');
    const miniApp = document.getElementById('miniapp-notice');
    const guide = document.querySelector('.install-guide');
    const copy = guide.querySelector('[data-copy-site]');
    const status = guide.querySelector('[role="status"]');
    const key = 'urp_wechat_tip_dismissed';
    let dismissed = false;
    let installed = false;
    let browserInstallOffered = false;
    let pending;
    try {
        dismissed = localStorage.getItem(key) === '1';
    } catch { /* 禁用存储时仅记住当前页的选择。 */ }

    function render() {
        const hide = installed || standalone.matches || navigator.standalone;
        if (hide && guide.open) guide.close();
        for (const tip of tips) tip.hidden = hide || !wechat || dismissed;
        for (const button of buttons) {
            button.hidden = Boolean(hide || (button.hasAttribute('data-home-install') && (!mobile || wechat)));
        }
        // 首页只给一种引导。先记录环境，账号初始化后由小程序模块结合关闭偏好显示。
        if (miniApp) {
            miniApp.toggleAttribute('data-eligible', !hide && !mobile && !browserInstallOffered);
            miniApp.dispatchEvent(new Event('urp:install-change'));
        }
    }

    for (const tip of tips) {
        if (wechat) {
            tip.querySelector('p').textContent = '微信内部分功能可能受限。点右上角「…」，'
                + (apple ? '复制网址到 Safari 打开。' : '选择「在浏览器打开」。');
        }
        tip.querySelector('[data-dismiss-tip]').addEventListener('click', () => {
            dismissed = true;
            render();
            try {
                localStorage.setItem(key, '1');
            } catch { /* 当前页仍可关闭。 */ }
            const title = tip.parentElement.querySelector('h2');
            title.tabIndex = -1;
            title.focus({ preventScroll: true });
        });
    }

    const openBrowser = guide.querySelector('[data-open-browser]');
    openBrowser.hidden = copy.hidden = !wechat;
    openBrowser.textContent = '点微信右上角「…」，选择「在浏览器打开」。也可以复制网址，粘贴到' +
        (apple ? ' Safari' : '手机浏览器') + ' 中打开。';
    guide.querySelector('[data-install-steps]').textContent = apple
        ? '在 Safari 中点「分享」→「添加到主屏幕」→「添加」。如果没看到分享按钮，请先点「…」。'
        : '在手机浏览器菜单中选择「添加到主屏幕」或「安装应用」，按提示确认。找不到该选项时，可尝试用 Chrome 打开。';
    copy.addEventListener('click', async () => {
        const url = location.origin + '/';
        try {
            await navigator.clipboard.writeText(url);
            status.textContent = '网址已复制，请粘贴到浏览器中打开。';
        } catch {
            status.textContent = '请长按复制网址：' + url;
        }
    });
    guide.addEventListener('click', event => {
        if (event.target !== guide) return;
        const rect = guide.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right ||
            event.clientY < rect.top || event.clientY > rect.bottom) guide.close();
    });

    window.addEventListener('beforeinstallprompt', event => {
        if (!mobile) {
            browserInstallOffered = true;
            render();
            return;
        }
        event.preventDefault();
        pending = event;
    });
    window.addEventListener('appinstalled', () => {
        installed = true;
        pending = null;
        render();
    });
    standalone.addEventListener?.('change', render);
    async function install() {
        if (pending) {
            const prompt = pending;
            pending = null;
            try {
                await prompt.prompt();
                return;
            } catch { /* 浏览器已撤销安装请求，改为显示手动步骤。 */ }
        }
        status.textContent = '';
        guide.showModal();
    }
    for (const button of buttons) button.addEventListener('click', install);
    render();
})();
