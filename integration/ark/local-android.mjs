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
        const devices = [{ device_id: '127.0.0.1:5557', device_type: 'android', device_uuid: 'original', ark_adaptive: true }];
        const rows = [
            { name: 'Old-Android12', port: 5557, state: 'running', registered: true },
            { name: 'New-Android16', port: 5558, state: 'created', registered: false },
            { name: 'Blocked-Android12', port: 5559, state: 'exited', registered: false, reason: '数据挂载与实例配置不符，请修复后刷新。' },
        ];
        const adds = [];
        let scans = 0;
        await page.route('**/*', async route => {
            const req = route.request();
            const url = new URL(req.url());
            if (url.origin !== origin) return route.abort();
            const path = url.pathname;
            if (path === '/api/device/list') return route.fulfill({ json: { devices } });
            if (path === '/api/device/local-android') {
                if (req.method() === 'GET') {
                    if (!scans++) return route.fulfill({ status: 502, json: { error: '管理脚本忙，请重试。' } });
                    return route.fulfill({ json: { devices: scans === 2 ? [] : rows } });
                }
                adds.push(req.postDataJSON());
                rows[1].registered = true;
                devices.push({ ...devices[0], device_id: '127.0.0.1:5558', device_uuid: 'new', device_display_name: rows[1].name });
                return route.fulfill({ json: { device_id: devices[1].device_id } });
            }
            if (path.startsWith('/api/')) return route.fulfill({ json: path.includes('configDescription') ? [] : {} });
            if (path === '/screen/new') return route.fulfill({ status: 401, body: '请重新登录' });
            const file = path === '/console' ? 'public/console/index.html' : path.startsWith('/static/') ? 'public' + path : 'public/console' + path;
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
            assert.equal(await page.locator('.btn-start').count(), 2);
            await page.locator('article').filter({ hasText: rows[1].name }).locator('.btn-start').click();
            await page.getByText(/串流页面未能加载/).waitFor();
            assert.equal(await page.locator('.ark-player iframe').count(), 0);
        } finally { await page.close(); }
    }
} finally { await browser.close(); }
