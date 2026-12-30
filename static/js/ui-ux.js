(function attachUrpUi(root, factory) {
    const api = factory();

    if (typeof module === 'object' && module.exports) {
        module.exports = api;
    }

    if (root) {
        root.URPUI = api;
    }
}(typeof globalThis !== 'undefined' ? globalThis : this, function createUrpUi() {
    const guestAccessCopy = {
        schedule: {
            title: '日程查询需要登录教务账号',
            description: '登录后即可查看课程与考试安排。',
            button: '立即登录',
        },
        exams: {
            title: '考试查询需要登录教务账号',
            description: '登录后即可查看考试时间、考场与座位安排。',
            button: '立即登录',
        },
        grades: {
            title: '成绩查询需要登录教务账号',
            description: '登录后即可查询本学期成绩、补考记录与学分绩点。',
            button: '立即登录',
        },
        evaluation: {
            title: '评教需要登录教务账号',
            description: '登录后即可查询待评课程并完成教学评估。',
            button: '立即登录',
        },
        lab: {
            title: '实验提交需要登录教务账号',
            description: '登录后即可查询实验任务并提交实验报告。',
            button: '立即登录',
        },
        'course-selection': {
            title: '网上选课需要登录教务账号',
            description: '登录后即可查看当前开放的可选课程并提交选课。',
            button: '立即登录',
        },
        classrooms: {
            title: '空教室查询需要登录教务账号',
            description: '登录后可按日期和节次查找课表中未排课的教室。',
            button: '立即登录',
        },
        feedback: {
            title: '反馈建议需要登录教务账号',
            description: '登录后即可提交反馈、查看公开讨论与管理员回复。',
            button: '立即登录',
        },
        chat: {
            title: '公共聊天室需要登录教务账号',
            description: '登录后即可查看消息并参与讨论。',
            button: '立即登录',
        },
        papers: {
            title: '试卷共享需要登录教务账号',
            description: '登录后即可下载已发布的试卷、上传试卷和查看审核进度。',
            button: '立即登录',
        },
        webpages: {
            title: '网页体验需要登录教务账号',
            description: '登录后即可打开已发布的网页。',
            button: '立即登录',
        },
        member: {
            title: '会员购买需要登录教务账号',
            description: '登录后即可查看当前会员状态、订单及邀请返佣。',
            button: '立即登录',
        },
    };

    function normalizePageName(value, availablePages, fallback = 'home') {
        const pages = Array.isArray(availablePages)
            ? availablePages
            : Array.from(availablePages || []);
        const validFallback = pages.includes(fallback)
            ? fallback
            : (pages.includes('home') ? 'home' : pages[0]);

        return pages.includes(value) ? value : (validFallback || 'home');
    }

    function getGuestAccessCopy(pageName) {
        return guestAccessCopy[pageName] || {
            title: '登录教务账号后继续',
            description: '请先登录教务账号，再使用此功能。',
            button: '立即登录',
        };
    }

    function isModalDismissible(modal) {
        if (!modal) return true;
        if (modal.id === 'login-modal') return false;

        const datasetValue = modal.dataset && modal.dataset.dismissible;
        return datasetValue !== 'false';
    }

    // 在列表打开期间管理员可能已经改名，优先使用本次下载返回的文件名。
    function savePaperPdf({ file, disposition }, fallback) {
        if (!file.size) throw new Error('试卷文件为空，请刷新后重试。');
        const encoded = disposition?.match(/;\s*filename\*=UTF-8''([^;]+)/i);
        const plain = disposition?.match(/;\s*filename=(?:"([^"]+)"|([^;]+))/i);
        let name = plain?.[1] || plain?.[2];
        if (encoded) {
            try { name = decodeURIComponent(encoded[1]); } catch { name = null; }
        }
        const link = document.createElement('a');
        link.download = name && /^[^/\\\r\n]+\.pdf$/i.test(name) ? name : fallback;
        link.href = URL.createObjectURL(file);
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 60000);
    }

    function getFocusableElements(container) {
        if (!container || typeof container.querySelectorAll !== 'function') {
            return [];
        }

        return Array.from(container.querySelectorAll(
            'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])',
        )).filter((element) => {
            if (!element || element.disabled || element.hidden) return false;

            const ariaHidden = typeof element.getAttribute === 'function'
                ? element.getAttribute('aria-hidden')
                : element['aria-hidden'];
            if (ariaHidden === 'true') return false;

            if (typeof element.getClientRects === 'function') {
                return element.getClientRects().length > 0;
            }

            return true;
        });
    }

    function syncTabAriaState(tabButtons, panels, selectedName) {
        const tabs = Array.from(tabButtons || []);
        const tabPanels = Array.from(panels || []);
        const getTabName = tab => {
            if (tab?.dataset?.tab) return tab.dataset.tab;
            const dataTab = tab?.getAttribute?.('data-tab');
            if (dataTab) return dataTab;
            return String(tab?.id || '').replace(/-button$/, '').replace(/^tab-/, '');
        };
        const getPanelName = panel => String(panel?.dataset?.tabPanel || panel?.id || '')
            .replace(/^tab-/, '');

        tabs.forEach(tab => {
            const name = getTabName(tab);
            const selected = name === selectedName;
            tab.classList?.toggle?.('active', selected);
            tab.setAttribute?.('aria-selected', String(selected));
            tab.setAttribute?.('aria-controls', `tab-${name}`);
            tab.setAttribute?.('tabindex', selected ? '0' : '-1');
        });

        tabPanels.forEach(panel => {
            const name = getPanelName(panel);
            const selected = name === selectedName;
            panel.classList?.toggle?.('active', selected);
            panel.setAttribute?.('role', 'tabpanel');
            panel.setAttribute?.('aria-labelledby', `tab-${name}-button`);
            panel.hidden = !selected;
        });
    }

    return {
        normalizePageName,
        getGuestAccessCopy,
        savePaperPdf,
        isModalDismissible,
        getFocusableElements,
        syncTabAriaState,
    };
}));
