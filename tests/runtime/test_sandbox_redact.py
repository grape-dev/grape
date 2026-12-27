import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_AWS_AK_SAMPLE = "AKIA" + "IOSFODNN7EXAMPLE"
_HUAWEI_AK_SAMPLE = "HPUA" + "1RGZONSTYDPQLPZR"
_PRIVATE_KEY_SAMPLE = "-----BEGIN " + "RSA PRIVATE KEY-----"


class TestExactValueRedact(unittest.TestCase):

    def test_exact_value_replaced(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["secret_token_12345"])
        result = engine.redact("use secret_token_12345 to auth")
        self.assertIn("[REDACTED]", result.text)
        self.assertNotIn("secret_token_12345", result.text)
        self.assertGreater(result.redacted_count, 0)

    def test_multiple_occurrences(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["my_token"])
        result = engine.redact("my_token and my_token again")
        self.assertEqual(result.text.count("[REDACTED]"), 2)

    def test_no_match_no_change(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["nonexistent_token"])
        result = engine.redact("hello world")
        self.assertEqual(result.text, "hello world")
        self.assertEqual(result.redacted_count, 0)

    def test_short_secret_ignored(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["ab"])
        result = engine.redact("ab cd ab")
        self.assertEqual(result.text, "ab cd ab")

    def test_multiple_secrets(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["token_aaaa", "key_bbbb"])
        result = engine.redact("token_aaaa and key_bbbb")
        self.assertNotIn("token_aaaa", result.text)
        self.assertNotIn("key_bbbb", result.text)
        self.assertIn("[REDACTED]", result.text)


class TestClearMethod(unittest.TestCase):

    def test_clear_removes_secrets(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["secret_token_12345"])
        result1 = engine.redact("use secret_token_12345")
        self.assertIn("[REDACTED]", result1.text)
        engine.clear()
        result2 = engine.redact("use secret_token_12345")
        self.assertNotIn("[REDACTED]", result2.text)
        self.assertIn("secret_token_12345", result2.text)

    def test_clear_still_does_regex(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["my_secret"])
        engine.clear()
        result = engine.redact("sk-abcdefghijklmnopqrstuvwxyz")
        self.assertIn("[REDACTED]", result.text)
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz", result.text)

    def test_clear_idempotent(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["my_secret"])
        engine.clear()
        engine.clear()
        engine.clear()


class TestRegexPatterns(unittest.TestCase):

    def test_openai_key(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact("api key is sk-abcdefghijklmnopqrstuvwxyz")
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz", result.text)
        types = [m["type"] for m in result.matches]
        self.assertIn("openai_key", types)

    def test_aws_ak(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact("AWS key: " + _AWS_AK_SAMPLE)
        self.assertNotIn(_AWS_AK_SAMPLE, result.text)
        types = [m["type"] for m in result.matches]
        self.assertIn("aws_ak", types)

    def test_huawei_ak(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact("HUAWEI AK: " + _HUAWEI_AK_SAMPLE)
        self.assertNotIn(_HUAWEI_AK_SAMPLE, result.text)
        types = [m["type"] for m in result.matches]
        self.assertIn("huawei_ak", types)

    def test_vendor_tokens_and_grape_ticket(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        body = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4"
        fixtures = {
            "github_pat": "ghp_" + body,
            "github_fine_pat": "github_" + "pat_" + body,
            "slack_token": "xoxb-" + body,
            "google_api_key": "AIza" + body,
            "grape_ticket": "sk-" + "grape-" + body,
        }
        engine = RedactEngine()
        for want, val in fixtures.items():
            r = engine.redact("leak: " + val)
            self.assertNotIn(val, r.text)
            self.assertIn(want, [m["type"] for m in r.matches], want)
        for legacy in ("rbt_" + body, "tkh1.abc.def.ghi"):
            r = engine.redact("ticket=" + legacy)
            self.assertNotIn(legacy, r.text)
            self.assertIn("grape_ticket", [m["type"] for m in r.matches])

    def test_private_key(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact(_PRIVATE_KEY_SAMPLE + "\nMIIEowIBAAKCAQEA...")
        self.assertNotIn("BEGIN RSA PRIVATE KEY", result.text)
        types = [m["type"] for m in result.matches]
        self.assertIn("private_key", types)

    def test_jwt(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact("Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryA68vOJZns6X5g")
        self.assertIn("[REDACTED]", result.text)
        types = [m["type"] for m in result.matches]
        self.assertIn("jwt", types)

    def test_db_connection(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact("DB: postgres://user:passw0rd@127.0.0.1:5432/db")
        self.assertNotIn("passw0rd", result.text)
        types = [m["type"] for m in result.matches]
        self.assertIn("db_connection", types)

    def test_password_pattern(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact('password=supersecretpass123')
        self.assertNotIn("supersecretpass123", result.text)
        types = [m["type"] for m in result.matches]
        self.assertIn("password", types)

    def test_ssh_path(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact("key at ~/.ssh/id_rsa")
        self.assertIn("[REDACTED]", result.text)
        types = [m["type"] for m in result.matches]
        self.assertIn("ssh_path", types)

    def test_no_false_positive_normal_text(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact("The quick brown fox jumps over the lazy dog")
        self.assertEqual(result.text, "The quick brown fox jumps over the lazy dog")
        self.assertEqual(result.redacted_count, 0)

    def test_no_false_positive_long_varname(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact("my_variable_name_is_very_long_and_ordinary")
        self.assertNotIn("[REDACTED]", result.text)


class TestOrderAndPlaceholder(unittest.TestCase):

    def test_exact_before_regex(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        secret = "sk-abcdefghijklmnopqrstuvwxyz"
        engine = RedactEngine(secret_values=[secret])
        result = engine.redact(f"key: {secret}")
        self.assertEqual(result.text, "key: [REDACTED]")
        types = [m["type"] for m in result.matches]
        self.assertIn("exact_value", types)
        self.assertNotIn("openai_key", types)

    def test_placeholder_unified(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["secret_value"])
        result = engine.redact("secret_value and sk-abcdefghijklmnopqrstuvwxyz")
        self.assertEqual(result.text.count("[REDACTED]"), 2)

    def test_idempotent(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["secret_value"])
        result1 = engine.redact("secret_value here")
        result2 = engine.redact(result1.text)
        self.assertEqual(result1.text, result2.text)
        self.assertEqual(result2.redacted_count, 0)


class TestMatchesNoLeak(unittest.TestCase):

    def test_matches_no_preview_field(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["secret_token"])
        result = engine.redact("secret_token and sk-abcdefghijklmnopqrstuvwxyz")
        for m in result.matches:
            self.assertNotIn("preview", m)
            self.assertNotIn("raw", m)
            self.assertNotIn("value", m)
            self.assertNotIn("match", m)

    def test_matches_have_required_fields(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["secret_token"])
        result = engine.redact("secret_token and sk-abcdefghijklmnopqrstuvwxyz")
        for m in result.matches:
            self.assertIn("type", m)
            self.assertIn("confidence", m)
            self.assertIn("count", m)

    def test_matches_no_plaintext_secret(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        secret = "secret_token_abcdef"
        engine = RedactEngine(secret_values=[secret])
        result = engine.redact(f"use {secret} now")
        for m in result.matches:
            for k, v in m.items():
                self.assertNotIn(secret, str(v))


class TestFailOpen(unittest.TestCase):

    def test_none_input(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact(None)
        self.assertEqual(result.text, "")
        self.assertEqual(result.redacted_count, 0)

    def test_bytes_input_decoded(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact(b"hello world")
        self.assertEqual(result.text, "hello world")
        self.assertNotIn("b'", result.text)

    def test_bytes_with_secret_decoded(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine(secret_values=["my_secret_token"])
        result = engine.redact(b"use my_secret_token here")
        self.assertIn("[REDACTED]", result.text)
        self.assertNotIn("my_secret_token", result.text)

    def test_empty_string(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        result = engine.redact("")
        self.assertEqual(result.text, "")

    def test_error_count_zero_on_normal(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine
        engine = RedactEngine()
        engine.redact("normal text")
        self.assertEqual(engine.error_count, 0)

    def test_max_input_len_truncation(self):
        from src.domains.runtime.agents.sandbox.redact import RedactEngine, _MAX_INPUT_LEN
        engine = RedactEngine()
        long_text = "a" * (_MAX_INPUT_LEN + 100)
        result = engine.redact(long_text)
        self.assertEqual(len(result.text), _MAX_INPUT_LEN)


class TestNullRedactEngine(unittest.TestCase):

    def test_returns_original(self):
        from src.domains.runtime.agents.sandbox.redact import NullRedactEngine
        engine = NullRedactEngine()
        result = engine.redact("sk-abcdefghijklmnopqrstuvwxyz")
        self.assertEqual(result.text, "sk-abcdefghijklmnopqrstuvwxyz")
        self.assertEqual(result.redacted_count, 0)

    def test_none_input(self):
        from src.domains.runtime.agents.sandbox.redact import NullRedactEngine
        engine = NullRedactEngine()
        result = engine.redact(None)
        self.assertEqual(result.text, "")

    def test_bytes_input(self):
        from src.domains.runtime.agents.sandbox.redact import NullRedactEngine
        engine = NullRedactEngine()
        result = engine.redact(b"hello")
        self.assertEqual(result.text, "hello")

    def test_clear_noop(self):
        from src.domains.runtime.agents.sandbox.redact import NullRedactEngine
        engine = NullRedactEngine()
        engine.clear()
        self.assertEqual(engine.error_count, 0)

    def test_error_count_zero(self):
        from src.domains.runtime.agents.sandbox.redact import NullRedactEngine
        engine = NullRedactEngine()
        self.assertEqual(engine.error_count, 0)


class TestRedactBackwardCompat(unittest.TestCase):

    def test_redact_with_tokens(self):
        from src.domains.runtime.agents.executor import _redact
        result = _redact("use my_secret_token here", ["my_secret_token"])
        self.assertIn("[REDACTED]", result)
        self.assertNotIn("my_secret_token", result)

    def test_redact_without_tokens(self):
        from src.domains.runtime.agents.executor import _redact
        result = _redact("sk-abcdefghijklmnopqrstuvwxyz", [])
        self.assertIn("[REDACTED]", result)

    def test_redact_none(self):
        from src.domains.runtime.agents.executor import _redact
        result = _redact(None, [])
        self.assertEqual(result, "")

    def test_redact_regex_pattern(self):
        from src.domains.runtime.agents.executor import _redact
        result = _redact("AWS: " + _AWS_AK_SAMPLE, [])
        self.assertIn("[REDACTED]", result)
        self.assertNotIn(_AWS_AK_SAMPLE, result)


class TestModuleImportSmoke(unittest.TestCase):

    def test_module_imports_cleanly(self):
        from src.domains.runtime.agents.sandbox.redact import _SensitivePatterns, _PATTERN_MAP
        self.assertTrue(hasattr(_SensitivePatterns, 'OPENAI_KEY'))
        self.assertTrue(hasattr(_SensitivePatterns, 'SSH_PATH'))
        types = [t for _p, t, _c in _PATTERN_MAP]
        self.assertEqual(len(types), len(set(types)), "duplicate pattern registration")
        for legacy in ("private_key", "openai_key", "aws_ak", "aws_sk", "huawei_ak",
                       "gitcode_pat", "jwt", "db_connection", "password", "ssh_path"):
            self.assertIn(legacy, types)

    def test_all_patterns_are_compiled(self):
        import re
        from src.domains.runtime.agents.sandbox.redact import _SensitivePatterns
        attrs = [a for a in dir(_SensitivePatterns)
                 if not a.startswith('_') and not callable(getattr(_SensitivePatterns, a, None))]
        for attr in attrs:
            val = getattr(_SensitivePatterns, attr)
            self.assertIsInstance(val, re.Pattern, f"{attr} is not re.Pattern")


if __name__ == "__main__":
    unittest.main()
