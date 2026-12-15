import unittest

from core.roxy_registration import _is_cloudflare_wait_page


class RegistrationChallengePageTests(unittest.TestCase):
    def test_detects_japanese_cloudflare_wait_page_without_inputs(self):
        state = {
            "url": "https://chatgpt.com/auth/login",
            "title": "しばらくお待ちください...",
            "body": "",
            "inputs": [],
        }

        self.assertTrue(_is_cloudflare_wait_page(state))

    def test_does_not_treat_loaded_login_form_as_challenge(self):
        state = {
            "url": "https://chatgpt.com/auth/login",
            "title": "しばらくお待ちください...",
            "body": "",
            "inputs": [{"type": "email"}],
        }

        self.assertFalse(_is_cloudflare_wait_page(state))

    def test_does_not_treat_normal_empty_page_as_cloudflare(self):
        state = {
            "url": "https://auth.openai.com/log-in",
            "title": "Welcome back - OpenAI",
            "body": "Log in to continue",
            "inputs": [],
        }

        self.assertFalse(_is_cloudflare_wait_page(state))


if __name__ == "__main__":
    unittest.main()
