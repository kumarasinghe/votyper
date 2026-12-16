import unittest
from unittest import mock

from votyper.dbus import F_MEMBER, F_PATH
from votyper.hotkey import Hotkey
from votyper.shortcut import GlobalShortcut, bound_keys, portal_trigger


class PortalTriggerTest(unittest.TestCase):
    def test_spelled_the_way_the_portal_wants(self):
        self.assertEqual(portal_trigger(Hotkey.parse("ctrl+space")), "CTRL+space")
        self.assertEqual(portal_trigger(Hotkey.parse("super+shift+f9")), "SHIFT+LOGO+f9")
        self.assertEqual(portal_trigger(Hotkey.parse("f9")), "f9")


class BoundKeysTest(unittest.TestCase):
    def test_reads_the_key_the_desktop_assigned(self):
        results = {"shortcuts": [("toggle", [("trigger_description", "Ctrl+Space")])]}
        self.assertEqual(bound_keys(results), "Ctrl+Space")

    def test_no_key_means_the_user_must_choose_one(self):
        self.assertEqual(bound_keys({"shortcuts": [("toggle", [("trigger_description", "")])]}), "")
        self.assertEqual(bound_keys({"shortcuts": [("toggle", [])]}), "")
        self.assertEqual(bound_keys({}), "")


class SignalTest(unittest.TestCase):
    def signal(self, member, body, path="/p"):
        return {"fields": {F_MEMBER: member, F_PATH: path}, "body": body}

    def test_pressing_the_shortcut_calls_back(self):
        shortcut, pressed = GlobalShortcut(), mock.Mock()
        shortcut._on_press = pressed
        with mock.patch("votyper.shortcut.threading.Thread") as thread:
            shortcut._on_signal(self.signal("Activated", ("/s", "toggle", 0, [])))
            thread.assert_called_once_with(target=pressed, daemon=True)

    def test_other_shortcuts_are_ignored(self):
        shortcut = GlobalShortcut()
        with mock.patch("votyper.shortcut.threading.Thread") as thread:
            shortcut._on_signal(self.signal("Activated", ("/s", "other", 0, [])))
            thread.assert_not_called()

    def test_answers_are_kept_by_request_path(self):
        shortcut = GlobalShortcut()
        shortcut._on_signal(self.signal("Response", (0, [("k", "v")]), "/req/1"))
        self.assertEqual(shortcut._responses["/req/1"], (0, [("k", "v")]))

    def test_a_restarted_portal_triggers_a_rebind(self):
        shortcut = GlobalShortcut()
        shortcut._on_signal(self.signal("NameOwnerChanged", ("n", "", ":1.9")))
        self.assertTrue(shortcut._rebind)


if __name__ == "__main__":
    unittest.main()
