import unittest
from unittest.mock import patch

from virtual_display import empty_screen, launch_empty


class VirtualDisplayTest(unittest.TestCase):
    def test_android16_secondary_home_only(self):
        displays = ('mBaseDisplayInfo=DisplayInfo{"scrcpy", displayId 4, FLAG_OWN_DISPLAY_GROUP, '
                    'type VIRTUAL, uniqueId "virtual:com.android.shell,2000,scrcpy,2"')
        windows = '  Display: mDisplayId=4 (organized)'
        header = 'Display #4 (activities from top to bottom):\n'
        home = '  * Hist  #0: ActivityRecord{123 u0 com.android.launcher3/.secondarydisplay.SecondaryDisplayLauncher t11}\n'
        app = '  * Hist  #1: ActivityRecord{456 u0 com.android.settings/.Settings t12}\n'
        self.assertEqual(empty_screen(displays, windows, header + home + header.replace('#4', '#0') + app), '4')
        self.assertIsNone(empty_screen(displays, windows, header + app + home))
        self.assertIsNone(empty_screen(displays, windows, header + app))
        self.assertIsNone(empty_screen(displays.replace('FLAG_OWN_DISPLAY_GROUP', 'FLAG_PRIVATE'), windows, header + home))
        self.assertIsNone(empty_screen(displays, windows, ''))

    def test_only_empty_shell_display(self):
        displays = ('    mBaseDisplayInfo=DisplayInfo{"scrcpy", displayId 5", displayGroupId 0, '
                    'type VIRTUAL, uniqueId "virtual:com.android.shell,2000,scrcpy,0", app 1080 x 1920}')
        windows = '  Display: mDisplayId=5 rootTasks=0\n  Display: mDisplayId=0 rootTasks=1'
        self.assertEqual(empty_screen(displays, windows), '5')
        self.assertIsNone(empty_screen(displays, windows.replace('rootTasks=0', 'rootTasks=1')))
        self.assertIsNone(empty_screen(displays.replace('2000', '2001'), windows))
        self.assertIsNone(empty_screen(displays + '\n' + displays, windows))
        self.assertIsNone(empty_screen(displays.replace('Id 5', 'Id 0'), windows))

    def test_desktop_is_only_launched_on_empty_secondary_screen(self):
        displays = 'mBaseDisplayInfo=DisplayInfo{"scrcpy", displayId 7", type VIRTUAL, uniqueId "virtual:com.android.shell,2000,scrcpy,0"'
        windows = 'Display: mDisplayId=7 rootTasks=0'
        with patch('subprocess.check_output', side_effect=[displays, windows, 'Starting: Intent']) as run:
            launch_empty('cid')
            self.assertEqual(run.call_args.args[0][5:9], ['--display', '7', '-n', 'io.scrmux.desktop/.Desktop'])
        with patch('subprocess.check_output', side_effect=[displays, windows.replace('=0', '=1')]) as run:
            launch_empty('cid')
            self.assertEqual(run.call_count, 2)
        with patch('subprocess.check_output', side_effect=[displays, windows, 'Error type 3', 'Starting: Intent']) as run:
            launch_empty('cid')
            self.assertIn('SecondaryDisplayLauncher', run.call_args.args[0][8])
