const test = require('node:test');
const assert = require('node:assert/strict');
const snow = import('../static/js/modules/snowpack.js');

test('两处积雪有各自的硬上限，反复堆回碎雪也不能越界', async () => {
    const { createBank } = await snow;
    for (const ledge of [false, true]) {
        const bank = createBank(360, true, ledge);
        bank.advance(30);
        assert.equal(bank.heightAt(120), 0);
        bank.advance(60);
        assert.ok(bank.heightAt(120) > 3);
        bank.advance(300);
        const full = bank.heightAt(120);
        bank.advance(86400);
        assert.equal(bank.heightAt(120), full);
        for (let i = 0; i < 50; i++) bank.deposit(120, 300);
        assert.equal(bank.heightAt(120), ledge ? 12 : 32);
    }
});

test('每次操作都耗雪，横扫的同一片雪不能重复收集，只有后续降雪逐渐补回', async () => {
    const { createBank } = await snow;
    const bank = createBank(390, true);
    bank.advance(300);
    const full = bank.heightAt(110);
    bank.consume(.05);
    const first = bank.heightAt(110);
    bank.consume(.05);
    assert.ok(bank.heightAt(110) < first && first < full);
    const taken = bank.sweep(90, 180);
    assert.ok(taken > 100);
    assert.equal(bank.heightAt(110), 0);
    // 反向扫过已清空的中心，避开两端尚有余雪的渐变边缘。
    assert.ok(bank.sweep(150, 120) < .01);
    bank.advance(305);
    assert.ok(bank.heightAt(110) > 0 && bank.heightAt(110) < full * .2);
    bank.advance(490);
    assert.equal(bank.heightAt(110), full);
});

test('碎雪只增加附近的积雪，缩放窗口不刷新被扫开的缺口', async () => {
    const { createBank } = await snow;
    const bank = createBank(300, true);
    bank.advance(350);
    bank.sweep(0, 300);
    bank.deposit(200, 50);
    assert.equal(bank.heightAt(100), 0);
    assert.ok(bank.heightAt(200) > 0);
    const collected = bank.sweep(100, 300);
    assert.ok(collected > 0 && collected <= 50.01);
    bank.advance(580);
    bank.sweep(70, 120);
    const resized = createBank(600, true, false, bank);
    resized.advance(581);
    assert.ok(resized.heightAt(200) < 1 && resized.heightAt(400) > 5);
});
