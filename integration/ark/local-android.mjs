import assert from 'node:assert/strict';
import { mkdir } from 'node:fs/promises';
import { chromium } from 'playwright';

const output = 'output/playwright';
await mkdir(output, { recursive: true });
const browser = await chromium.launch();
try {
    for (const width of [390, 1280]) {
        const page = await browser.newPage({ viewport: { width, height: 740 }, locale: 'zh-CN' });
        page.setDefaultTimeout(5000);
        const origin = 'https://console.test';
        const devices = [{ device_id: '127.0.0.1:5557', device_type: 'android', device_uuid: 'original', ark_adaptive: true, local_android_state: 'running', auto_shutdown: false }];
        const rows = [
            { name: 'Old-Android12', port: 5557, state: 'running', registered: true },
            { name: 'New-Android16', port: 5558, state: 'created', registered: false },
            { name: 'Blocked-Android12', port: 5559, state: 'exited', registered: false, reason: '数据挂载与实例配置不符，请修复后刷新。' },
        ];
        const adds = [];
        const powers = [];
        const adb = { enabled: false, ips: [], port: 5558 };
        let role = 'admin';
        let managed;
        let scans = 0;
        await page.route('**/*', async route => {
            const req = route.request();
            const url = new URL(req.url());
            if (url.origin !== origin) return route.abort();
            const path = url.pathname;
            if (path === '/api/console/bootstrap') return route.fulfill({ json: { role, login_method: 'password' } });
            if (path === '/api/account') return route.fulfill({ json: { username: role === 'admin' ? 'admin' : managed.username, password_enabled: true, passkeys: [] } });
            if (path === '/api/users') {
                if (req.method() === 'GET') return route.fulfill({ json: { users: managed ? [managed] : [] } });
                const { username, password } = req.postDataJSON();
                assert.deepEqual({ username, password }, { username: 'operator', password: 'test-password' });
                managed = { id: 2, username, device_uuids: [] };
                return route.fulfill({ status: 201, json: managed });
            }
            if (path === '/api/users/2/devices') {
                managed.device_uuids = req.postDataJSON().device_uuids;
                return route.fulfill({ status: 204 });
            }
            if (path === '/api/device/list') return route.fulfill({ json: { devices: role === 'admin' ? devices : devices.filter(d => managed.device_uuids.includes(d.device_uuid)) } });
            if (path === '/api/device/local-android/new/auto-shutdown') {
                devices[1].auto_shutdown = req.postDataJSON().enabled;
                return route.fulfill({ json: { ok: true, enabled: devices[1].auto_shutdown } });
            }
            if (path === '/api/device/local-android/new/power') {
                const action = req.postDataJSON().action;
                powers.push(action);
                devices[1].local_android_state = action === 'start' ? 'running' : 'exited';
                return route.fulfill({ json: { ok: true } });
            }
            if (path === '/api/device/local-android/new/adb') {
                if (req.method() === 'PUT') Object.assign(adb, req.postDataJSON());
                return route.fulfill({ json: adb });
            }
            if (path === '/api/device/local-android') {
                if (req.method() === 'GET') {
                    if (!scans++) return route.fulfill({ status: 502, json: { error: '管理脚本忙，请重试。' } });
                    return route.fulfill({ json: { devices: scans === 2 ? [] : rows } });
                }
                adds.push(req.postDataJSON());
                rows[1].registered = true;
                devices.push({ ...devices[0], device_id: '127.0.0.1:5558', device_uuid: 'new', device_display_name: rows[1].name, local_android_state: 'created' });
                return route.fulfill({ json: { device_id: devices[1].device_id } });
            }
            if (path.startsWith('/api/')) return route.fulfill({ json: path.includes('configDescription') ? [] : {} });
            if (path === '/screen/new') return route.fulfill({ status: 401, body: '请重新登录' });
            const file = path.startsWith('/console') ? 'public/console/index.html' : path.startsWith('/static/') ? 'public' + path : 'public/console' + path;
            try { await route.fulfill({ path: file }); } catch { await route.abort(); }
        });
        try {
            await page.goto(origin + '/console');
            await page.locator('.add-wrap > button').click();
            await page.getByRole('menuitem', { name: /添加本机安卓/ }).click();
            const dialog = page.getByRole('dialog', { name: '添加本机安卓' });
            const refresh = dialog.getByRole('button', { name: '刷新' });
            await dialog.getByText(/管理脚本忙/).waitFor();
            await refresh.click();
            await dialog.getByText(/没有找到安卓容器/).waitFor();
            await refresh.click();
            await dialog.getByText('已添加').waitFor();
            assert(await dialog.getByRole('button', { name: '添加 Old-Android12' }).isDisabled());
            assert(await dialog.getByRole('button', { name: '添加 Blocked-Android12' }).isDisabled());
            assert(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth));
            await page.screenshot({ path: `${output}/local-android-${width}.png`, animations: 'disabled' });
            await dialog.getByRole('button', { name: '添加 New-Android16' }).click();
            await dialog.waitFor({ state: 'hidden' });
            await page.getByRole('heading', { name: 'New-Android16' }).waitFor();
            assert.deepEqual(adds, [{ name: 'New-Android16', port: 5558 }]);
            const device = page.locator('article').filter({ hasText: rows[1].name });
            const start = device.getByRole('button', { name: '开机' });
            const automatic = device.getByRole('checkbox', { name: /自动关机/ });
            await start.waitFor();
            await automatic.check();
            await start.waitFor({ state: 'hidden' });
            await automatic.uncheck();
            await start.click();
            await device.getByRole('button', { name: '关机' }).waitFor();
            assert.deepEqual(powers, ['start']);

            await device.locator('.gear-btn').click();
            const settings = page.getByRole('dialog');
            await settings.getByRole('checkbox', { name: /允许 ADB 调试/ }).check();
            await settings.getByRole('textbox', { name: /来源 IP 白名单/ }).fill('192.0.2.5\n2001:db8::7');
            await settings.getByRole('button', { name: '保存 ADB 设置' }).click();
            await settings.getByText('已开启', { exact: true }).waitFor();
            assert.deepEqual(adb.ips, ['192.0.2.5', '2001:db8::7']);
            await page.screenshot({ path: `${output}/local-android-adb-${width}.png`, animations: 'disabled' });
            await settings.getByRole('checkbox', { name: /允许 ADB 调试/ }).uncheck();
            await settings.getByRole('button', { name: '保存 ADB 设置' }).click();
            await settings.getByText('已关闭', { exact: true }).waitFor();
            await page.keyboard.press('Escape');
            await settings.waitFor({ state: 'hidden' });

            assert.equal(await page.locator('.btn-start').count(), 2);
            await device.locator('.btn-start').click();
            await page.getByText(/串流页面未能加载/).waitFor();
            assert.equal(await page.locator('.ark-player iframe').count(), 0);

            await page.goto(origin + '/console/settings/account');
            await page.getByRole('heading', { name: '普通用户' }).waitFor();
            await page.getByLabel('用户名', { exact: true }).fill('operator');
            await page.getByLabel(/初始密码/).fill('test-password');
            await page.getByRole('button', { name: '创建用户' }).click();
            await page.getByRole('button', { name: /分配设备/ }).click();
            const assignment = page.getByRole('dialog', { name: '分配设备' });
            await assignment.getByRole('checkbox', { name: /New-Android16/ }).check();
            await page.screenshot({ path: `${output}/device-assignment-${width}.png`, animations: 'disabled' });
            await assignment.getByRole('button', { name: '保存分配' }).click();
            await assignment.waitFor({ state: 'hidden' });
            assert.deepEqual(managed.device_uuids, ['new']);

            role = 'viewer';
            await page.goto(origin + '/console');
            await page.getByRole('heading', { name: 'New-Android16' }).waitFor();
            await device.getByRole('button', { name: '关机' }).waitFor();
            assert.equal(await page.locator('article').count(), 1);
            assert.equal(await page.locator('.add-wrap, .gear-btn').count(), 0);
            assert.equal(await page.getByRole('checkbox', { name: /自动关机/ }).count(), 0);
        } finally { await page.close(); }
    }
} finally { await browser.close(); }
