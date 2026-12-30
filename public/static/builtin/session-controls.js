// /static/builtin/session-controls.js
import { definePlugin, PERMISSIONS } from '@scrmux/sdk';

const EXIT_STREAM_ICON_PATH =
    'M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12 19 6.41z';

export const SESSION_CONTROLS_TOOLBAR_BUTTONS = [
    {
        id: 'exitStreamBtn',
        title: '退出串流',
        titleKey: 'exit_stream',
        iconPath: EXIT_STREAM_ICON_PATH,
    },
];

export default definePlugin({
    id: 'scrmux.builtin.session-controls',
    name: 'Session Controls',
    version: '1.0.0',
    description: '退出串流入口：内嵌控制台时通知父页关闭，独立页关闭当前标签。',
    author: 'scrmux',
    scope: 'global',
    locked: true, // 退出串流是兜底入口，不允许在商店或运行时禁用
    iconPath: EXIT_STREAM_ICON_PATH,
    permissions: [PERMISSIONS.UI],
    toolbarButtons: SESSION_CONTROLS_TOOLBAR_BUTTONS,

    setup(ctx) {
        ctx.ui.addButton({
            id: 'exitStreamBtn',
            onClick: () => {
                if (window.parent !== window) {
                    window.parent.postMessage('scrmux:close', window.location.origin);
                    return;
                }
                window.close();
                // 浏览器只关闭脚本打开的窗口；直接访问页面时关不掉，提示用户手动关闭。
                window.setTimeout(() => {
                    ctx.ui.toast('浏览器未关闭此标签页，请手动关闭或返回控制台。', 3000);
                }, 200);
            },
        });
    },
});
