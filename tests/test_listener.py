import os
import select
import tempfile
import unittest

from votyper.keyboard import _inotify_names, _inotify_watch


class InotifyTest(unittest.TestCase):
    def test_new_device_file_is_reported(self):
        folder = tempfile.mkdtemp()
        fd = _inotify_watch(folder)
        self.addCleanup(os.close, fd)
        self.assertEqual(select.select([fd], [], [], 0.1)[0], [])     # quiet at first
        open(os.path.join(folder, "event7"), "w").close()
        self.assertEqual(select.select([fd], [], [], 1)[0], [fd])
        self.assertEqual(list(_inotify_names(os.read(fd, 4096))), ["event7"])


if __name__ == "__main__":
    unittest.main()
