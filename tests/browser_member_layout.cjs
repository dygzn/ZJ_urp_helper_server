const assert = require('node:assert/strict');
const { withSchedulePage } = require('./browser_schedule_actions.cjs');

const fixtures = {
    '/api/member/status': { is_member: true, member_type: 'basic', expire_time: '2027-01-30T12:00:00' },
    '/api/member/orders': [
        { order_no: 'old-tab', member_type: 'basic', amount: '3.00', status: 'pending', create_time: '2026-10-21 09:56:00',
            active_pay_url: 'http://urp.test/checkout', expire_seconds: 180 },
        { member_type: 'advanced', amount: '5.00', status: 'paid', create_time: '2026-09-15 13:00:00' },
        { member_type: 'advanced', amount: '5.00', status: 'pending', awaiting_link: true },
        { member_type: 'basic', amount: '3.00', status: 'pending', awaiting_link: false },
    ],
    '/api/invitation/link': { has_link: true, invite_url: 'http://urp.test/?invite=example-long-invitation-code' },
    '/api/invitation/earnings': {
        effective_invite_count: 3, earned: '2.40', available: '2.40', invitee_total: '9.00',
        next_level_count: 5, next_reward: '1.00',
        levels: [{ min_count: 1, reward: '0.80' }, { min_count: 5, reward: '1.00' }],
    },
    '/api/invitation/withdrawals': [],
};

async function checkLayout(page, width, height) {
    await page.setViewportSize({ width, height });
    const member = page.locator('#page-member');
    const errors = await member.evaluate(root => {
        const issues = [];
        const orders = root.querySelector('.member-activity');
        const position = selector => root.querySelector(selector).getBoundingClientRect();
        if (position('.earnings-total').bottom > position('.referral-levels').top + 1) {
            issues.push('可提现金额应在奖励阶梯之前');
        }
        if (position('#invitation-card').top > position('.member-offer').bottom && innerWidth > 768) {
            issues.push('宽屏返佣与会员方案应并排');
        }
        for (const id of ['member-basic-title', 'member-support-title', 'member-referral-title']) {
            const section = root.querySelector('#' + id).closest('section');
            const box = section.getBoundingClientRect();
            if (!box.height || box.bottom > orders.getBoundingClientRect().top + 1 ||
                !(section.compareDocumentPosition(orders) & Node.DOCUMENT_POSITION_FOLLOWING)) {
                issues.push(id + ' 应在支付记录之前');
            }
        }
        for (const el of [document.documentElement, root, ...root.querySelectorAll('section')]) {
            if (el.scrollWidth > el.clientWidth + 1) issues.push((el.id || el.className || el.tagName) + ' 横向溢出');
        }
        return issues;
    });
    assert.deepEqual(errors, [], width + 'px ' + errors.join('，'));

    // 滚动到操作位置后检查按钮上下边缘，避免底栏遮挡，不触发复制、提现或支付。
    for (const [area, name] of [
        ['#invitation-card', '复制链接'], ['#invitation-card', '提现'],
        ['.member-activity', '立即支付'], ['.member-activity', '去支付'],
    ]) {
        const button = member.locator(area).getByRole('button', { name, exact: true });
        const visible = await button.evaluate(el => {
            el.scrollIntoView({ block: 'center', behavior: 'instant' });
            const { left, right, top, bottom } = el.getBoundingClientRect();
            return left >= 0 && right <= innerWidth && top >= 0 && bottom <= innerHeight &&
                el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1 &&
                [top + 1, bottom - 1].every(y => el.contains(document.elementFromPoint((left + right) / 2, y)));
        });
        assert.ok(visible && await button.isEnabled(), width + 'px ' + name + ' 入口应完整可用');
    }
}

withSchedulePage({}, ({ pathname }) => ({ data: fixtures[pathname] }), async page => {
    await page.evaluate(() => switchPage('member'));
    await page.locator('#invitation-link-copy').waitFor();
    await page.locator('#member-orders-content .member-order-pay').waitFor();
    const orders = page.locator('#member-orders-content');
    assert.equal(await orders.locator('.member-order-pay').count(), 1);
    assert.match(await orders.innerText(), /确认中/);
    assert.match(await orders.innerText(), /已失效/);
    assert.ok(await page.locator('.member-benefits li').count() >= 4);
    assert.equal(await page.inputValue('#invitation-link-input'), fixtures['/api/invitation/link'].invite_url);
    assert.match(await page.locator('#invitation-card .earnings-total').innerText(), /可提现\s*¥2\.40/);
    for (const colorScheme of ['light', 'dark']) {
        await page.emulateMedia({ colorScheme });
        await page.locator(`html[data-color-scheme="${colorScheme}"]`).waitFor();
        for (const [width, height] of [[320, 568], [390, 844], [1360, 840]]) {
            await checkLayout(page, width, height);
        }
    }
    // 使用真实付款入口，拦截所有下单。尚未建好支付链接时不得误跳转。
    const posts = [];
    await page.route('**/api/member/create_order', async route => {
        posts.push(route.request().postDataJSON());
        if (posts.length === 1) return route.fulfill({status:409, json:{
            success:false, code:'ORDER_IN_PROGRESS', message:'订单正在确认，请稍后查看支付记录。',
        }});
        if (posts.length <= 4) {
            return route.fulfill({json:{success:true, data:{order_no:posts.at(-1).order_no || 'already-paid', paid:true}}});
        }
        return route.fulfill({json:posts.at(-1).operation_warning_confirmed
            ? {success:true, data:{order_no:'old-tab', pay_url:'http://urp.test/checkout'}}
            : {success:false, requires_confirmation:true, message:'网站2028年六月之后可能不运营，你确定要继续吗？'}});
    });
    await page.locator('#member-buy').click();
    await page.locator('#pay-confirm-btn').click();
    await page.locator('#pay-error').filter({hasText:'订单正在确认'}).waitFor();
    assert.equal(posts.length, 1);
    assert.ok(!('order_no' in posts[0]));
    const refreshed = page.waitForRequest('**/api/member/status');
    await page.locator('#pay-confirm-btn').click();
    await page.locator('#pay-modal').waitFor({state:'hidden'});
    await refreshed;
    assert.equal(posts.length, 2);
    for (const selector of ['#active-pay-links', '#member-orders-content']) {
        const complete = page.waitForResponse('**/api/member/orders');
        await page.locator(selector + ' .member-order-pay').click();
        await complete;
        assert.equal(posts.at(-1).order_no, 'old-tab');
    }
    assert.equal(posts.length, 4);
    assert.equal(new URL(page.url()).pathname, '/');

    // 旧记录续付也须经过运营期限确认。取消后不再请求，确认后仍指向同一笔订单。
    const payAgain = orders.locator('.member-order-pay');
    const warning = page.locator('#ui-confirm-modal');
    await page.route('**/checkout', route => route.fulfill({body:'offline payment destination'}));
    await payAgain.click();
    await warning.waitFor();
    await page.keyboard.press('Escape');
    await warning.waitFor({state:'hidden'});
    assert.equal(posts.length, 5);
    assert.equal(new URL(page.url()).pathname, '/');
    await payAgain.click();
    await warning.waitFor();
    await page.locator('#ui-confirm-confirm').click();
    await page.waitForURL('http://urp.test/checkout');
    assert.deepEqual(posts.slice(4).map(body => [body.order_no, body.operation_warning_confirmed]),
        [['old-tab', false], ['old-tab', false], ['old-tab', true]]);
    console.log('会员页明暗模式、订单确认中、提前回调、取消和确认原单续付通过');
}).catch(error => { console.error(error); process.exitCode = 1; });
