"""Zero-dependency unit tests for ShivPanel backend helpers and security guards.

Run with:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path


def _load_app(base_dir: Path):
    cfg = {
        "panel_name": "TestPanel",
        "panel_domain": "panel.example.test",
        "mail_host": "mail.example.test",
        "mail_domain": "example.test",
        "server_ip": "192.0.2.10",
        "mox_dir": str(base_dir / "mox"),
        "db_dir": str(base_dir / "dbs"),
        "web_root": str(base_dir / "www"),
        "nginx_port": 8088,
        "panel_host": "127.0.0.1",
        "panel_port": 8090,
        "php_version": "8.3",
        "php_fpm_service": "php8.3-fpm",
        "php_fpm_sock": "/run/php/php8.3-fpm.sock",
        "reserved_domains": ["panel.example.test", "mail.example.test", "localhost"],
    }
    (base_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    os.environ["SHIVPANEL_BASE_DIR"] = str(base_dir)

    app_path = Path(__file__).resolve().parent.parent / "panel" / "app.py"
    spec = importlib.util.spec_from_file_location("shivpanel_app_test", app_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ShivPanelTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.app = _load_app(self.base)
        self.app.init_db()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_password_hash_and_verify(self) -> None:
        hashed = self.app.hash_password("S3cur3-P@ss!")
        self.assertTrue(self.app.verify_password("S3cur3-P@ss!", hashed))
        self.assertFalse(self.app.verify_password("wrong-password", hashed))
        self.assertFalse(self.app.verify_password("S3cur3-P@ss!", "malformed"))

    def test_session_signing_and_verification(self) -> None:
        token = self.app.sign_session("admin")
        self.assertTrue(self.app.verify_session(token))
        self.assertFalse(self.app.verify_session(token + "x"))
        self.assertFalse(self.app.verify_session("admin:1:deadbeef"))

    def test_validate_domain(self) -> None:
        self.assertEqual(self.app.validate_domain(" App.Example.COM. "), "app.example.com")
        with self.assertRaises(ValueError):
            self.app.validate_domain("panel.example.test")
        self.assertEqual(
            self.app.validate_domain("panel.example.test", allow_reserved=True),
            "panel.example.test",
        )
        for bad in ("", "localhost", "bad domain.com", "http://example.com", "-a.com"):
            with self.assertRaises(ValueError):
                self.app.validate_domain(bad, allow_reserved=True)

    def test_safe_site_path_blocks_traversal(self) -> None:
        site_dir = self.base / "www" / "site.example.test" / "public"
        site_dir.mkdir(parents=True)
        resolved = self.app.safe_site_path("site.example.test", "public/index.php")
        self.assertEqual(resolved, (site_dir / "index.php").resolve())

        with self.assertRaises(ValueError):
            self.app.safe_site_path("site.example.test", "../../etc/passwd")

    def test_safe_db_path_validation(self) -> None:
        self.assertEqual(self.app.safe_db_path("MyApp.db"), self.base / "dbs" / "myapp.db")
        self.assertEqual(self.app.safe_db_path("app_01-prod"), self.base / "dbs" / "app_01-prod.db")
        for bad in ("../evil", "a/b", "", ".hidden", "name;drop"):
            with self.assertRaises(ValueError):
                self.app.safe_db_path(bad)

    def test_render_nginx_vhost_modes(self) -> None:
        php_conf = self.app.render_nginx_vhost({
            "domain": "php.example.test",
            "type": "php",
            "root": "/var/www/php.example.test/public",
            "proxy_url": "",
        })
        self.assertIn("listen 127.0.0.1:8088;", php_conf)
        self.assertIn("fastcgi_pass unix:/run/php/php8.3-fpm.sock;", php_conf)

        static_conf = self.app.render_nginx_vhost({
            "domain": "static.example.test",
            "type": "static",
            "root": "/var/www/static.example.test/public",
            "proxy_url": "",
        })
        self.assertIn("try_files $uri $uri/ =404;", static_conf)
        self.assertNotIn("fastcgi_pass", static_conf)

        proxy_conf = self.app.render_nginx_vhost({
            "domain": "api.example.test",
            "type": "proxy",
            "root": "",
            "proxy_url": "http://127.0.0.1:3000",
        })
        self.assertIn("proxy_pass http://127.0.0.1:3000;", proxy_conf)

    def test_parse_mox_domains(self) -> None:
        conf_dir = self.base / "mox" / "config"
        conf_dir.mkdir(parents=True)
        (conf_dir / "domains.conf").write_text(
            "Domains:\n"
            "\texample.test:\n"
            "\t\tClientSettingsDomain: mail.example.test\n"
            "\tdisabled.test:\n"
            "\t\tDisabled: true\n"
            "WebHandlers:\n",
            encoding="utf-8",
        )
        parsed = self.app.parse_mox_domains()
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["name"], "example.test")
        self.assertFalse(parsed[0]["disabled"])
        self.assertEqual(parsed[0]["client_settings_domain"], "mail.example.test")
        self.assertEqual(parsed[1]["name"], "disabled.test")
        self.assertTrue(parsed[1]["disabled"])

    def test_init_db_is_idempotent(self) -> None:
        pw1, key1 = self.app.init_db()
        self.assertIsNone(pw1)
        self.assertIsNone(key1)
        self.assertTrue((self.base / "data" / "panel.db").exists())


if __name__ == "__main__":
    unittest.main()
