import unittest

from MobaXSuite import browser


class BrowserPathTests(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(browser.normalize(""), "/")
        self.assertEqual(browser.normalize("home/ubuntu/"), "/home/ubuntu")
        self.assertEqual(browser.normalize("/a//b/../c"), "/a/c")
        self.assertEqual(browser.normalize("//etc"), "/etc")
        self.assertEqual(browser.normalize("\\var\\log"), "/var/log")

    def test_is_root(self):
        self.assertTrue(browser.is_root("/"))
        self.assertTrue(browser.is_root("/.."))
        self.assertFalse(browser.is_root("/home"))

    def test_parent(self):
        self.assertEqual(browser.parent("/home/ubuntu"), "/home")
        self.assertEqual(browser.parent("/home"), "/")
        self.assertEqual(browser.parent("/"), "/")

    def test_join(self):
        self.assertEqual(browser.join("/home/ubuntu", ".ssh"), "/home/ubuntu/.ssh")
        self.assertEqual(browser.join("/", "etc"), "/etc")
        self.assertEqual(browser.join("/home/ubuntu", ".."), "/home")

    def test_expand_user(self):
        home = "/home/ubuntu"
        self.assertEqual(browser.expand_user("~", home), home)
        self.assertEqual(browser.expand_user("~/logs", home), "/home/ubuntu/logs")
        self.assertEqual(browser.expand_user("logs", home), "/home/ubuntu/logs")
        self.assertEqual(browser.expand_user("/etc/", home), "/etc")


if __name__ == "__main__":
    unittest.main()
