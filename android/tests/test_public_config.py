import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("android_public_build", ROOT / "build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


class PublicConfigTests(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((ROOT / "config.example.json").read_text("utf8"))

    def parse(self, changes):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text(json.dumps({**self.config, **changes}), "utf8")
            return build.configuration(path)

    def test_default_is_reserved_and_untrusted(self):
        value = self.parse({})
        self.assertTrue(value["wechat_origin"].endswith(".invalid"))
        self.assertEqual(value["module_signer_sha256"], "0" * 64)
        self.assertEqual(value["companion_signer_sha256"], "0" * 64)

    def test_private_credentials_are_not_build_settings(self):
        for key in ("token", "api_key", "client_secret", "password", "device_serial"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.parse({key: "synthetic-denied"})

    def test_url_boundaries(self):
        for url in ("http://example.invalid", "https://user:password@example.invalid",
                    "https://example.invalid?token=synthetic", "https://example.invalid#fragment",
                    "https://example.invalid/path", "https://example.invalid/", "https://example.invalid:0",
                    "https://example.invalid\n"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.parse({"wechat_origin": url})

    def test_gateways_stay_same_origin(self):
        with self.assertRaises(ValueError):
            self.parse({"voice_observation_endpoint": "https://other.invalid/event"})

    def test_fingerprints_stay_explicit(self):
        for value in ("", "a" * 63, "A" * 64, "g" * 64, "aa:bb", True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.parse({"module_signer_sha256": value})
        self.assertEqual(self.parse({"module_signer_sha256": "a" * 64})["module_signer_sha256"], "a" * 64)


if __name__ == "__main__":
    unittest.main()
