import unittest
from unittest.mock import patch

from core.cloakbrowser_driver import CloakElement
from core.roxy_registration import _find_visible_email_input


class _Keyboard:
    def __init__(self, locator):
        self.locator = locator

    def press(self, key):
        self.locator.press(key)

    def type(self, text, delay=0):
        self.locator.press_sequentially(text, delay=delay)


class _Page:
    def __init__(self, locator):
        self.keyboard = _Keyboard(locator)


class _Locator:
    def __init__(self):
        self.value = ""
        self.selected_all = False
        self.fill_calls = []

    def click(self, timeout=0):
        return None

    def is_visible(self, timeout=0):
        return True

    def is_enabled(self, timeout=0):
        return True

    def press(self, key, timeout=0):
        if key in {"Control+A", "Meta+A"}:
            self.selected_all = True
        elif key == "Backspace":
            self.value = "" if self.selected_all else self.value[:-1]
            self.selected_all = False

    def press_sequentially(self, text, delay=0, timeout=0):
        self.value += text

    def fill(self, text, timeout=0):
        self.fill_calls.append(text)
        self.value = text

    def get_attribute(self, name, timeout=0):
        return self.value if name == "value" else None

    def inner_text(self, timeout=0):
        return "Visible label"


class CloakDriverTypingTests(unittest.TestCase):
    def test_send_keys_appends_successive_chunks(self):
        locator = _Locator()
        element = CloakElement(_Page(locator), locator=locator)

        element.send_keys("sample-")
        element.send_keys("account")
        element.send_keys("@icloud.com")

        self.assertEqual(locator.value, "sample-account@icloud.com")
        self.assertEqual(locator.fill_calls, [])

    def test_control_a_backspace_clears_before_typing(self):
        locator = _Locator()
        locator.value = "stale@example.com"
        element = CloakElement(_Page(locator), locator=locator)

        element.send_keys("\ue009", "a")
        element.send_keys("\ue003")
        element.send_keys("fresh@example.com")

        self.assertEqual(locator.value, "fresh@example.com")

    def test_email_lookup_prefers_cloak_locator_over_js_handle(self):
        locator = _Locator()
        element = CloakElement(_Page(locator), locator=locator)

        class CloakSeleniumDriver:
            def find_elements(self, _by, _selector):
                return [element]

            def execute_script(self, *_args):
                raise AssertionError("Cloak lookup should not fall back to a JS ElementHandle")

        with patch("core.roxy_registration._visible", return_value=True):
            found = _find_visible_email_input(CloakSeleniumDriver())

        self.assertIs(found, element)

    def test_text_property_matches_selenium_contract(self):
        locator = _Locator()
        element = CloakElement(_Page(locator), locator=locator)

        self.assertEqual(element.text, "Visible label")


if __name__ == "__main__":
    unittest.main()
