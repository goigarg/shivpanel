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
from unittest import mock


def _load_app(base_dir: Path, overrides: dict | None = None):
    cfg = {
        "panel_name": "TestPanel",
        "panel_domain": "panel.example.test",
        "mail_host": "mail.example.test",
        "mail_domain": "example.test",
        "server_ip": "192.0.2.10",
        "mox_dir": str(base_dir / "mox"),
        "db_dir": str(base_dir / "dbs"),
        "web_root": str(base_dir / "www"),
        "web_user": "nginx",
        "web_group": "nginx",
        "nginx_port": 8088,
        "nginx_avail_dir": str(base_dir / "nginx" / "sites-available"),
        "nginx_enabled_dir": str(base_dir / "nginx" / "sites-enabled"),
        "panel_host": "127.0.0.1",
        "panel_port": 8090,
        "init_system": "systemd",
        "mox_service": "mox",
        "nginx_service": "nginx",
        "unbound_service": "unbound",
        "php_version": "8.3",
        "php_fpm_service": "php-fpm",
        "php_fpm_sock": "/run/php-fpm/www.sock",
        "reserved_domains": ["localhost"],
    }
    if overrides:
        cfg.update(overrides)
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
        # panel_domain and mail_host are NOT auto-reserved (single-domain support)
        self.assertEqual(self.app.validate_domain("panel.example.test"), "panel.example.test")
        self.assertEqual(self.app.validate_domain("mail.example.test"), "mail.example.test")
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
        self.assertIn("fastcgi_pass unix:/run/php-fpm/www.sock;", php_conf)
        self.assertNotIn("snippets/fastcgi-php.conf", php_conf)
        self.assertIn("fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;", php_conf)
        self.assertIn("fastcgi_param HTTPS on;", php_conf)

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

    def test_app_version_exposed_and_synced(self) -> None:
        self.assertRegex(self.app.APP_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertEqual(self.app.PanelHandler.server_version, f"ShivPanel/{self.app.APP_VERSION}")

    def test_get_container_memory_cgroup_v2(self) -> None:
        cg = self.base / "cg"
        cg.mkdir()
        (cg / "memory.current").write_text("99217408\n", encoding="utf-8")
        (cg / "memory.stat").write_text("anon 54874112\ninactive_file 37859328\n", encoding="utf-8")
        (cg / "memory.max").write_text("max\n", encoding="utf-8")
        used, total = self.app.get_container_memory(4 * 1024**3, cg)
        self.assertEqual(used, 99217408 - 37859328)
        self.assertEqual(total, 4 * 1024**3)

        (cg / "memory.max").write_text(str(512 * 1024**2) + "\n", encoding="utf-8")
        used, total = self.app.get_container_memory(4 * 1024**3, cg)
        self.assertEqual(total, 512 * 1024**2)

    def test_cron_validation_and_render(self) -> None:
        self.assertEqual(self.app.validate_cron_schedule("0  3  * * *"), "0 3 * * *")
        self.assertEqual(self.app.validate_cron_schedule("*/5 * * * 1-5"), "*/5 * * * 1-5")
        self.assertEqual(self.app.validate_cron_schedule("@DAILY"), "@daily")
        for bad in ("", "0 3 * *", "* * * * * bad", "@never", "0 3 * * *\n* * * * *"):
            with self.assertRaises(ValueError):
                self.app.validate_cron_schedule(bad)

        self.assertEqual(self.app.validate_cron_command("echo hi"), "echo hi")
        for bad in ("", "echo hi\nrm -rf /", "a" * 1001):
            with self.assertRaises(ValueError):
                self.app.validate_cron_command(bad)

        existing = "0 1 * * * /usr/local/bin/user-job\n"
        jobs = [
            {"id": 1, "name": "Backup", "schedule": "0 3 * * *", "command": "echo backup", "enabled": 1},
            {"id": 2, "name": "Paused", "schedule": "*/5 * * * *", "command": "echo skip", "enabled": 0},
        ]
        rendered = self.app.render_managed_crontab(existing, jobs)
        self.assertIn("0 1 * * * /usr/local/bin/user-job", rendered)
        self.assertIn("# >>> SHIVPANEL_CRON_START", rendered)
        self.assertIn("0 3 * * * echo backup", rendered)
        self.assertNotIn("echo skip", rendered)

        cleared = self.app.render_managed_crontab(rendered, [])
        self.assertIn("0 1 * * * /usr/local/bin/user-job", cleared)
        self.assertNotIn("SHIVPANEL_CRON_START", cleared)

    def test_parse_mox_acme_and_ssl_cert_info(self) -> None:
        conf_dir = self.base / "mox" / "config"
        conf_dir.mkdir(parents=True, exist_ok=True)
        (conf_dir / "mox.conf").write_text(
            "ACME:\n"
            "\tletsencrypt:\n"
            "\t\tDirectoryURL: https://acme-v02.api.letsencrypt.org/directory\n"
            "\t\tContactEmail: admin@example.test\n"
            "\t\tIssuerDomainName: letsencrypt.org\n"
            "Listeners:\n"
            "\tpublic:\n"
            "\t\tWebserverHTTPS:\n"
            "\t\t\tEnabled: true\n",
            encoding="utf-8",
        )
        acme = self.app.parse_mox_acme()
        self.assertTrue(acme["enabled"])
        self.assertEqual(acme["provider"], "letsencrypt")
        self.assertEqual(acme["contact_email"], "admin@example.test")
        self.assertTrue(acme["webserver_https"])

        # No cached cert -> pending
        pending = self.app.inspect_site_ssl("site.example.test", live=False)
        self.assertEqual(pending["status"], "pending")

        # Generate a self-signed cert in temp ACME cache and verify parsing
        import subprocess
        acme_dir = self.base / "mox" / "data" / "acme" / "letsencrypt"
        acme_dir.mkdir(parents=True, exist_ok=True)
        cert_file = acme_dir / "site.example.test"
        key_file = self.base / "tmp.key"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key_file), "-out", str(cert_file),
                "-days", "60", "-subj", "/CN=site.example.test",
                "-addext", "subjectAltName=DNS:site.example.test",
            ],
            check=True,
            capture_output=True,
        )
        info = self.app.inspect_site_ssl("site.example.test", live=False)
        self.assertEqual(info["status"], "active")
        self.assertEqual(info["source"], "cache")
        self.assertIn("site.example.test", info["sans"])
        self.assertGreaterEqual(info["days_left"], 58)

    def test_detect_mox_mail_host_fallback(self) -> None:
        mox_conf_dir = self.base / "mox" / "config"
        mox_conf_dir.mkdir(parents=True, exist_ok=True)
        (mox_conf_dir / "domains.conf").write_text(
            "WebHandlers:\n"
            "\t-\n"
            "\t\tLogName: sp-core-admin\n"
            "\t\tDomain: mail.detected.test\n"
            "\t\tPathRegexp: ^/admin/\n",
            encoding="utf-8",
        )
        self.assertEqual(self.app._detect_mox_mail_host(self.base / "mox"), "mail.detected.test")
        app = _load_app(self.base, {"mail_host": "localhost"})
        self.assertEqual(app.CFG["mail_host"], "mail.detected.test")

    def test_resolve_server_ip_prefers_mox_global_ip(self) -> None:
        mox_conf_dir = self.base / "mox" / "config"
        mox_conf_dir.mkdir(parents=True, exist_ok=True)
        (mox_conf_dir / "mox.conf").write_text(
            "Listeners:\n"
            "\tinternal:\n"
            "\t\tIPs:\n"
            "\t\t\t- 127.0.0.1\n"
            "\tpublic:\n"
            "\t\tIPs:\n"
            "\t\t\t- 1.1.1.1\n"
            "\t\tWebserverHTTPS:\n"
            "\t\t\tEnabled: true\n",
            encoding="utf-8",
        )
        app = _load_app(self.base, {"server_ip": "127.0.0.1"})
        self.assertEqual(app.resolve_server_ip(), "1.1.1.1")

    def test_write_nginx_vhosts_symlink_mode(self) -> None:
        sites = [
            {"domain": "on.example.test", "type": "static", "root": "/var/www/on/public", "proxy_url": "", "enabled": 1},
            {"domain": "off.example.test", "type": "static", "root": "/var/www/off/public", "proxy_url": "", "enabled": 0},
        ]
        self.app.write_nginx_vhosts(sites)
        avail = self.base / "nginx" / "sites-available"
        enabled = self.base / "nginx" / "sites-enabled"
        self.assertTrue((avail / "sp-on.example.test.conf").exists())
        self.assertTrue((avail / "sp-off.example.test.conf").exists())
        self.assertTrue((enabled / "sp-on.example.test.conf").is_symlink())
        self.assertFalse((enabled / "sp-off.example.test.conf").exists())

    def test_write_nginx_vhosts_conf_d_mode(self) -> None:
        conf_d = self.base / "nginx" / "conf.d"
        app = _load_app(self.base, {"nginx_avail_dir": str(conf_d), "nginx_enabled_dir": ""})
        sites = [
            {"domain": "on.example.test", "type": "static", "root": "/var/www/on/public", "proxy_url": "", "enabled": 1},
            {"domain": "off.example.test", "type": "static", "root": "/var/www/off/public", "proxy_url": "", "enabled": 0},
        ]
        app.write_nginx_vhosts(sites)
        self.assertTrue((conf_d / "sp-on.example.test.conf").exists())
        self.assertFalse((conf_d / "sp-off.example.test.conf").exists())

        # Disabling removes the file in conf.d mode
        sites[0]["enabled"] = 0
        app.write_nginx_vhosts(sites)
        self.assertFalse((conf_d / "sp-on.example.test.conf").exists())

    def test_update_mox_webhandlers_inserts_sites_at_end(self) -> None:
        sample = (
            "Domains:\n"
            "\texample.test:\n"
            "\t\tClientSettingsDomain: example.test\n"
            "WebHandlers:\n"
            "# >>> SHIVPANEL_CORE_START\n"
            "\t-\n"
            "\t\tLogName: sp-core-admin\n"
            "\t\tDomain: example.test\n"
            "\t\tPathRegexp: ^/admin/\n"
            "\t-\n"
            "\t\tLogName: sp-core-webmail\n"
            "\t\tDomain: example.test\n"
            "\t\tPathRegexp: ^/webmail/\n"
            "\t-\n"
            "\t\tLogName: sp-core-panel\n"
            "\t\tDomain: example.test\n"
            "\t\tPathRegexp: ^/panel/\n"
            "# <<< SHIVPANEL_CORE_END\n"
            "\n"
            "# Trailing section\n"
            "MonitorDNSBLs:\n"
            "\t- zen.spamhaus.org\n"
        )
        sites = [
            {"domain": "example.test", "enabled": 1},
            {"domain": "disabled.test", "enabled": 0},
        ]
        updated = self.app.update_mox_webhandlers(sample, sites, 8088)
        self.assertIn("# >>> SHIVPANEL_SITES_START", updated)
        self.assertIn("LogName: sp-example.test", updated)
        self.assertNotIn("sp-disabled.test", updated)
        # Core routes must appear BEFORE sites block, and sites block BEFORE MonitorDNSBLs:
        self.assertLess(updated.index("sp-core-admin"), updated.index("SHIVPANEL_SITES_START"))
        self.assertLess(updated.index("sp-core-webmail"), updated.index("SHIVPANEL_SITES_START"))
        self.assertLess(updated.index("sp-core-panel"), updated.index("SHIVPANEL_SITES_START"))
        self.assertLess(updated.index("SHIVPANEL_CORE_END"), updated.index("SHIVPANEL_SITES_START"))
        self.assertLess(updated.index("SHIVPANEL_SITES_END"), updated.index("# Trailing section"))
        self.assertLess(updated.index("SHIVPANEL_SITES_END"), updated.index("MonitorDNSBLs:"))

        # Re-running with no active sites cleanly removes the sites block
        cleared = self.app.update_mox_webhandlers(updated, [], 8088)
        self.assertNotIn("SHIVPANEL_SITES_START", cleared)
        self.assertIn("sp-core-panel", cleared)
        self.assertIn("MonitorDNSBLs:", cleared)

    def test_service_helpers_systemd_and_openrc(self) -> None:
        with mock.patch.object(self.app, "run_cmd", return_value=(0, "active\n", "")) as m:
            self.assertEqual(self.app.service_state("nginx"), "active")
            m.assert_called_with(["systemctl", "is-active", "nginx"], timeout=5)
            self.app.service_action("nginx", "reload")
            m.assert_called_with(["systemctl", "reload", "nginx"], timeout=20)

        openrc_app = _load_app(self.base, {"init_system": "openrc"})
        with mock.patch.object(openrc_app, "run_cmd", return_value=(0, " * status: started\n", "")) as m:
            self.assertEqual(openrc_app.service_state("nginx"), "active")
            m.assert_called_with(["rc-service", "nginx", "status"], timeout=5)
            openrc_app.service_action("mox", "restart")
            m.assert_called_with(["rc-service", "mox", "restart"], timeout=20)

        docker_app = _load_app(self.base, {"init_system": "docker"})
        with mock.patch.object(docker_app, "_find_service_pids", return_value=[4242]):
            self.assertEqual(docker_app.service_state("mox"), "active")
        with mock.patch.object(docker_app, "_find_service_pids", return_value=[]):
            self.assertEqual(docker_app.service_state("unbound"), "inactive")
        with mock.patch.object(docker_app, "run_cmd", return_value=(0, "", "")) as m:
            docker_app.service_action("nginx", "reload")
            m.assert_called_with(["nginx", "-s", "reload"], timeout=20)
        with (
            mock.patch.object(docker_app, "_find_service_pids", return_value=[4242]),
            mock.patch.object(docker_app.os, "kill") as mk,
        ):
            docker_app.service_action("mox", "restart")
            mk.assert_called_with(4242, docker_app.signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()
