const test = require('node:test');
const assert = require('node:assert/strict');
const snow = import('../static/js/modules/snowpack.js');

test('起初几秒就有少量积雪，30 秒前后连续增厚，小步和整段计时结果一致', async () => {
    const { createBank } = await snow;
    for (const mobile of [true, false]) {
        for (const ledge of [true, false]) {
            const bank = createBank(390, mobile, ledge);
            assert.equal(bank.heightAt(200), 0);
            let last = 0;
            for (let t = 1; t <= 65; t++) {
                bank.advance(t);
                const now = bank.heightAt(200);
                assert.ok(now > last && now - last < .6, `第 ${t} 秒雪层突变 ${last} → ${now}`);
                last = now;
            }
            const skipped = createBank(390, mobile, ledge);
            skipped.advance(65);
            assert.ok(Math.abs(skipped.heightAt(200) - last) < .01);
        }
    }
});

test('两处积雪有各自的硬上限，反复堆回碎雪也不能越界', async () => {
    const { createBank } = await snow;
    for (const ledge of [false, true]) {
        const bank = createBank(360, true, ledge);
        bank.advance(30);
        assert.ok(bank.heightAt(120) > 1);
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

test('滚动只收走实际经过的雪，分步滚动和连续滚动等价，满球不再吞雪', async () => {
    const { createBank } = await snow;
    const bank = createBank(360, true);
    const other = createBank(360, true);
    bank.advance(300);
    other.advance(300);
    const amount = bank.collect(31, 160, 5000);
    assert.ok(amount > 100);
    assert.equal(bank.heightAt(100), 0);
    assert.equal(bank.heightAt(200), other.heightAt(200));
    assert.equal(bank.collect(160, 31, 5000), 0);
    let parts = 0;
    for (let x = 31; x < 160; x += .25) parts += other.collect(x, x + .25, 5000);
    assert.ok(Math.abs(amount - parts) < .01);
    assert.equal(bank.collect(180, 240, 0), 0);
    assert.equal(bank.collect(180, 240, 5), 5);
    assert.equal(bank.heightAt(200), other.heightAt(200));
});

test('雪球在两列之间缓慢滚动，接触面两侧的雪不会把球交替顶高', async () => {
    const { createBank } = await snow;
    for (const direction of [-1, 1]) {
        const bank = createBank(390, true);
        bank.advance(300);
        const initial = bank.heightAt(200);
        assert.equal(bank.collect(200, 200, 5000, 12), 0);
        assert.equal(bank.heightAt(200), initial);
        for (let step = 0; step < 40; step++) {
            const x = 200 + direction * step * .5;
            const next = x + direction * .5;
            bank.collect(x, next, 5000, 12);
            assert.ok(bank.heightAt(next) < .01, `落点 ${next} 不应残留支撑雪球的尖峰`);
        }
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
