"""为没有应用的 scrcpy 独立副屏启动全屏桌面。"""
import re
import subprocess
import sys


def empty_screen(displays, windows, activities=''):
    ids = re.findall(r'(?m)^\s*mBaseDisplayInfo=DisplayInfo\{"scrcpy", displayId ([1-9]\d*)"?, '
                     r'[^\n]*\btype VIRTUAL, uniqueId "virtual:com\.android\.shell,2000,scrcpy,\d+"', displays)
    if len(ids) != 1:
        return
    screen = ids[0]
    if re.search(rf'(?m)^\s*Display: mDisplayId={screen} rootTasks=0\s*$', windows):
        return screen
    # 安卓 16 默认已启动系统副屏桌面；镜像屏没有独立显示组，不能在上面启动应用。
    if not re.search(rf'(?m)^\s*mBaseDisplayInfo=DisplayInfo\{{"scrcpy", displayId {screen}, [^\n]*\bFLAG_OWN_DISPLAY_GROUP\b', displays):
        return
    section = activities.partition(f'Display #{screen} (activities from top to bottom):\n')[2].split('\nDisplay #', 1)[0]
    if not section or not re.search(rf'(?m)^\s*Display: mDisplayId={screen} \(organized\)$', windows):
        return
    history = re.findall(r'(?m)^\s*\* Hist .*$', section)
    if len(history) == 1 and ' u0 com.android.launcher3/.secondarydisplay.SecondaryDisplayLauncher ' in history[0]:
        return screen
    if not history and '* Task{' not in section and 'ActivityRecord{' not in section:
        return screen


def launch_empty(cid):
    def android(*args):
        return subprocess.check_output(['docker', 'exec', cid, *args], timeout=3, text=True, stderr=subprocess.STDOUT)

    try:
        displays = android('dumpsys', 'display')
        if 'virtual:com.android.shell,2000,scrcpy,' not in displays:
            return
        windows = android('dumpsys', 'window', 'displays')
        activities = android('dumpsys', 'activity', 'activities') if 'FLAG_OWN_DISPLAY_GROUP' in displays and '(organized)' in windows else ''
        screen = empty_screen(displays, windows, activities)
        if not screen:
            return
        # 只有安装了副屏应用的实例使用全屏布局。保留原系统桌面供未升级的实例使用。
        for component in ('io.scrmux.desktop/.Desktop',
                          'com.android.launcher3/.secondarydisplay.SecondaryDisplayLauncher'):
            result = android('am', 'start', '--display', screen, '-n', component,
                             '-a', 'android.intent.action.MAIN', '-c', 'android.intent.category.LAUNCHER',
                             '-f', '0x18000000')
            if 'Error' not in result and 'Exception' not in result:
                print(f'已向空白 scrcpy 副屏 {screen} 请求启动 {component}', file=sys.stderr)
                return
        raise RuntimeError(result.strip())
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        print(f'启动副屏桌面失败：{exc}，可指定应用后重连', file=sys.stderr)
