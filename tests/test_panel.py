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

    def test_get_container_disk_used(self) -> None:
        d1 = self.base / "d1"
        d1.mkdir()
        (d1 / "a.bin").write_bytes(b"x" * 1000)
        (d1 / "b.bin").write_bytes(b"y" * 2500)
        self.assertEqual(self.app.get_container_disk_used([d1]), 3500)
        # Overlapping / duplicate dir entries shouldn't double count inodes
        self.assertEqual(self.app.get_container_disk_used([d1, d1]), 3500)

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

    def test_safe_unzip_and_chmod_validation(self) -> None:
        import zipfile
        self.assertEqual(self.app.validate_chmod_mode("644"), 0o644)
        self.assertEqual(self.app.validate_chmod_mode("0755"), 0o755)
        for bad in ("", "999", "rwx", "77777", "64"):
            with self.assertRaises(ValueError):
                self.app.validate_chmod_mode(bad)

        base = self.base / "www" / "zip.example.test"
        pub = base / "public"
        pub.mkdir(parents=True)

        good_zip = pub / "ok.zip"
        with zipfile.ZipFile(good_zip, "w") as zf:
            zf.writestr("hello.txt", "world")
            zf.writestr("sub/index.html", "<h1>ok</h1>")
        count = self.app.safe_unzip(good_zip, pub, base)
        self.assertEqual(count, 2)
        self.assertEqual((pub / "hello.txt").read_text(), "world")
        self.assertTrue((pub / "sub" / "index.html").exists())

        evil_zip = pub / "evil.zip"
        with zipfile.ZipFile(evil_zip, "w") as zf:
            zf.writestr("../../escape.txt", "pwn")
        with self.assertRaises(ValueError):
            self.app.safe_unzip(evil_zip, pub, base)

        fake_info = zipfile.ZipInfo("safe.txt")
        fake_info.filename = "a\x00b.txt"
        with mock.patch.object(zipfile.ZipFile, "infolist", return_value=[fake_info]):
            with self.assertRaises(ValueError):
                self.app.safe_unzip(good_zip, pub, base)

        bad_zip = pub / "corrupt.zip"
        bad_zip.write_bytes(b"not a zip archive")
        with self.assertRaises(ValueError):
            self.app.safe_unzip(bad_zip, pub, base)

        with self.assertRaises(ValueError):
            self.app.safe_unzip(good_zip, self.base / "outside", base)

    def test_sqlite_editor_ddl_and_helpers(self) -> None:
        self.assertEqual(self.app.quote_ident('a"b'), '"a""b"')
        self.assertEqual(self.app.validate_sql_ident("users_1"), "users_1")
        for bad in ("", "1bad", "a-b", "a b", "x;DROP"):
            with self.assertRaises(ValueError):
                self.app.validate_sql_ident(bad)

        ddl = self.app.sqlite_create_table_sql("users", [
            {"name": "id", "type": "INTEGER", "pk": True, "autoincrement": True},
            {"name": "email", "type": "TEXT", "notnull": True},
            {"name": "role", "type": "TEXT", "default": "user"},
        ])
        self.assertIn('CREATE TABLE "users"', ddl)
        self.assertIn('"id" INTEGER PRIMARY KEY AUTOINCREMENT', ddl)
        self.assertIn('"email" TEXT NOT NULL', ddl)
        self.assertIn('"role" TEXT DEFAULT \'user\'', ddl)

        import sqlite3
        dbp = self.base / "dbs" / "edtest.db"
        with sqlite3.connect(dbp) as c:
            c.execute(ddl)
            c.execute('INSERT INTO "users" ("email") VALUES (?)', ("a@example.test",))
            cols = self.app.sqlite_table_columns(c, "users")
            self.assertEqual([col["name"] for col in cols], ["id", "email", "role"])
            self.assertTrue(self.app.sqlite_table_exists(c, "users"))
            dump = "\n".join(c.iterdump())
            self.assertIn("a@example.test", dump)

    def test_webmail_parsing_and_attachment(self) -> None:
        import email.message
        msg = email.message.EmailMessage()
        msg["From"] = "Alice <alice@example.test>"
        msg["To"] = "bob@example.test"
        msg["Subject"] = "Hello =?UTF-8?Q?ShivPanel?="
        msg["Date"] = "Sat, 26 Dec 2026 21:00:00 +0000"
        msg.set_content("Plain text body")
        msg.add_alternative("<p>HTML <b>body</b></p>", subtype="html")
        msg.add_attachment(b"file-data", maintype="text", subtype="plain", filename="note.txt")
        raw = msg.as_bytes()

        parsed = self.app.parse_email_message(raw, uid="42", flags=["\\Seen"])
        self.assertEqual(parsed["uid"], "42")
        self.assertEqual(parsed["subject"], "Hello ShivPanel")
        self.assertIn("Plain text body", parsed["text_body"])
        self.assertIn("<b>body</b>", parsed["html_body"])
        self.assertEqual(len(parsed["attachments"]), 1)
        self.assertEqual(parsed["attachments"][0]["filename"], "note.txt")

        fname, ctype, payload = self.app.extract_email_attachment(raw, 0)
        self.assertEqual(fname, "note.txt")
        self.assertEqual(payload, b"file-data")

        self.assertEqual(
            self.app._parse_imap_list_line(b'(\\Sent) "/" Sent'),
            (["\\Sent"], "Sent"),
        )
        self.assertEqual(
            self.app._parse_imap_list_line(b'() "/" "My Folder"'),
            ([], "My Folder"),
        )

    def test_parse_mox_dns_records_and_summary(self) -> None:
        raw = (
            "$TTL 300\n"
            ";; _25._tcp.mail.example.com. TLSA 3 1 1 abc123\n"
            "example.com. MX 10 mail.example.com.\n"
            "2026a._domainkey.example.com. TXT (\n"
            '\t"v=DKIM1;h=sha256;p=AAA"\n'
            '\t"BBB"\n'
            ")\n"
            'example.com. TXT "v=spf1 ip4:1.1.1.1 mx ~all"\n'
            "autoconfig.example.com. CNAME mail.example.com.\n"
        )
        recs = self.app.parse_mox_dns_records(raw, "example.com")
        by_type = {(r["type"], r["host"]): r for r in recs}
        self.assertEqual(by_type[("MX", "@")]["priority"], "10")
        self.assertEqual(by_type[("MX", "@")]["value"], "mail.example.com")
        self.assertFalse(by_type[("MX", "@")]["optional"])
        # Multi-line DKIM merged into a single string with no quotes/parens
        self.assertEqual(by_type[("TXT", "2026a._domainkey")]["value"], "v=DKIM1;h=sha256;p=AAABBB")
        self.assertTrue(by_type[("TLSA", "_25._tcp.mail")]["optional"])
        self.assertTrue(by_type[("CNAME", "autoconfig")]["optional"])

        summary = self.app.parse_mox_dnscheck_summary("WARNING: no dnssec\nERROR: mx record mismatch\n")
        self.assertEqual(summary["status"], "error")
        self.assertEqual(len(summary["issues"]), 1)
        self.assertEqual(len(summary["warnings"]), 1)

    def test_parse_mox_queue_and_suppressions(self) -> None:
        q = self.app.parse_mox_queue("messages:\n- 42 from=a@example.com to=b@example.org hold=true\n  attempts: 2\n")
        self.assertEqual(len(q), 1)
        self.assertEqual(q[0]["id"], "42")
        self.assertTrue(q[0]["hold"])
        self.assertEqual(q[0]["details"], ["attempts: 2"])
        self.assertEqual(self.app.parse_mox_queue("messages:\n(none)\n"), [])

        sup = self.app.parse_mox_suppressions(
            "suppressions (...):\nadmin\tbounce@example.org\ttrue\t2026-12-26\tbounce@example.org\thard bounce\n"
        )
        self.assertEqual(len(sup), 1)
        self.assertEqual(sup[0]["account"], "admin")
        self.assertEqual(sup[0]["address"], "bounce@example.org")
        self.assertEqual(sup[0]["reason"], "hard bounce")

    def test_mox_ctl_imap4_preserves_coalesced_preauth_greeting(self) -> None:
        import socket
        import threading

        for packet in (
            b"ok\n* PREAUTH [CAPABILITY IMAP4rev1] mock mox\r\n",
            b"ctlv0\nok\n* PREAUTH [CAPABILITY IMAP4rev1] mock mox\r\n",
        ):
            sock_path = self.base / ("ctl-v18.sock" if b"ctlv0" in packet else "ctl-v17.sock")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(1)
            received: list[bytes] = []

            def serve(srv_sock=srv, pkt=packet, rec=received) -> None:
                conn, _ = srv_sock.accept()
                with conn:
                    rec.append(conn.recv(1024))
                    # Reproduce Mox's exact bug condition: banner/ok and `* PREAUTH` in one packet.
                    conn.sendall(pkt)
                    while True:
                        cmd = conn.recv(1024)
                        if not cmd:
                            break
                        tag = cmd.split(b" ", 1)[0]
                        if b"CAPABILITY" in cmd:
                            conn.sendall(b"* CAPABILITY IMAP4rev1\r\n" + tag + b" OK CAPABILITY done\r\n")
                        elif b"LIST" in cmd:
                            conn.sendall(b'* LIST () "/" Inbox\r\n' + tag + b" OK LIST done\r\n")
                        elif b"LOGOUT" in cmd:
                            conn.sendall(b"* BYE\r\n" + tag + b" OK LOGOUT done\r\n")
                            break
                srv_sock.close()

            t = threading.Thread(target=serve, daemon=True)
            t.start()
            imap = self.app._MoxCtlIMAP4(sock_path, "all@example.test", timeout=5.0)
            try:
                self.assertEqual(imap.state, "AUTH")
                typ, data = imap.list()
                self.assertEqual(typ, "OK")
                self.assertIn(b"Inbox", data[0])
                imap.logout()
            finally:
                t.join(timeout=3.0)
            self.assertEqual(received[0], b"imapserve\nall@example.test\n")

    def test_webmail_list_messages_sorts_newest_first(self) -> None:
        from unittest import mock

        class FakeImap:
            def select(self, folder, readonly=True):
                return "OK", [b"2"]

            def uid(self, cmd, *args):
                if cmd == "SEARCH":
                    # Intentionally unsorted UIDs (e.g. 2, 10, 5)
                    return "OK", [b"2 10 5"]
                if cmd == "FETCH":
                    return "OK", [
                        (
                            b'1 (UID 2 FLAGS () INTERNALDATE "25-Dec-2026 10:00:00 +0000" BODY[HEADER.FIELDS (...)] {20}',
                            b"Subject: Oldest\r\nDate: Fri, 25 Dec 2026 10:00:00 +0000\r\n\r\n",
                        ),
                        (
                            b'2 (UID 10 FLAGS (\\Seen) INTERNALDATE "26-Dec-2026 09:00:00 +0000" BODY[HEADER.FIELDS (...)] {20}',
                            b"Subject: Middle\r\nDate: Sat, 26 Dec 2026 09:00:00 +0000\r\n\r\n",
                        ),
                        (
                            b'3 (UID 5 FLAGS () INTERNALDATE "27-Dec-2026 12:00:00 +0000" BODY[HEADER.FIELDS (...)] {20}',
                            b"Subject: Newest\r\nDate: Sun, 27 Dec 2026 12:00:00 +0000\r\n\r\n",
                        ),
                    ]
                raise AssertionError(f"unexpected cmd {cmd}")

        fake = FakeImap()
        import core.webmail as wm_mod
        with mock.patch.object(wm_mod, "open_mox_imap") as mp:
            mp.return_value.__enter__.return_value = fake
            res = self.app.webmail_list_messages("admin@example.test", "Inbox")
        self.assertEqual([m["subject"] for m in res["messages"]], ["Newest", "Middle", "Oldest"])
        self.assertEqual([m["uid"] for m in res["messages"]], ["5", "10", "2"])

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
        import core.system as sys_mod
        with mock.patch.object(sys_mod, "run_cmd", return_value=(0, "active\n", "")) as m:
            self.assertEqual(self.app.service_state("nginx"), "active")
            m.assert_called_with(["systemctl", "is-active", "nginx"], timeout=5)
            self.app.service_action("nginx", "reload")
            m.assert_called_with(["systemctl", "reload", "nginx"], timeout=20)

        openrc_app = _load_app(self.base, {"init_system": "openrc"})
        with mock.patch.object(sys_mod, "run_cmd", return_value=(0, " * status: started\n", "")) as m:
            self.assertEqual(openrc_app.service_state("nginx"), "active")
            m.assert_called_with(["rc-service", "nginx", "status"], timeout=5)
            openrc_app.service_action("mox", "restart")
            m.assert_called_with(["rc-service", "mox", "restart"], timeout=20)

        docker_app = _load_app(self.base, {"init_system": "docker"})
        with mock.patch.object(sys_mod, "_find_service_pids", return_value=[4242]):
            self.assertEqual(docker_app.service_state("mox"), "active")
        with mock.patch.object(sys_mod, "_find_service_pids", return_value=[]):
            self.assertEqual(docker_app.service_state("unbound"), "inactive")
        with mock.patch.object(sys_mod, "run_cmd", return_value=(0, "", "")) as m:
            docker_app.service_action("nginx", "reload")
            m.assert_called_with(["nginx", "-s", "reload"], timeout=20)
        with (
            mock.patch.object(sys_mod, "_find_service_pids", return_value=[4242]),
            mock.patch.object(sys_mod.os, "kill") as mk,
        ):
            docker_app.service_action("mox", "restart")
            mk.assert_called_with(4242, sys_mod.signal.SIGTERM)

    def test_security_ip_origin_headers_and_logs(self) -> None:
        # Ignore spoofed X-Forwarded-For from non-loopback peer
        self.assertEqual(
            self.app.resolve_client_ip({"X-Forwarded-For": "1.2.3.4"}, "203.0.113.9"),
            "203.0.113.9",
        )
        # Trust rightmost non-loopback IP when proxied from loopback
        self.assertEqual(
            self.app.resolve_client_ip({"X-Forwarded-For": "9.9.9.9, 198.51.100.7"}, "127.0.0.1"),
            "198.51.100.7",
        )

        # Origin / Sec-Fetch-Site CSRF guards
        self.assertTrue(self.app.check_same_origin({"Host": "panel.example.test", "Origin": "https://panel.example.test"}))
        self.assertFalse(self.app.check_same_origin({"Host": "panel.example.test", "Origin": "https://evil.example"}))
        self.assertFalse(self.app.check_same_origin({"Host": "panel.example.test", "Sec-Fetch-Site": "cross-site"}))

        # Header injection guard in Content-Disposition
        cd = self.app.safe_content_disposition("attachment", 'bad\r\n"name\\.txt')
        self.assertNotIn("\r", cd)
        self.assertNotIn("\n", cd)
        self.assertIn('filename="badname.txt"', cd)

        # Persistent SQLite-backed login throttling
        ip = "198.51.100.42"
        t0 = 1_800_000_000
        self.assertEqual(self.app.check_login_allowed(ip, now=t0), (True, 0, ""))
        for i in range(4):
            cnt, delay = self.app.record_login_failure(ip, now=t0 + i)
            self.assertEqual(cnt, i + 1)
            self.assertGreater(delay, 0)
            self.assertTrue(self.app.check_login_allowed(ip, now=t0 + i)[0])
        self.app.record_login_failure(ip, now=t0 + 4)
        allowed, retry_after, reason = self.app.check_login_allowed(ip, now=t0 + 10)
        self.assertFalse(allowed)
        self.assertEqual(reason, "ip_locked")
        self.assertGreater(retry_after, 800)
        self.app.clear_login_failures(ip)
        self.assertTrue(self.app.check_login_allowed(ip, now=t0 + 10)[0])

        # Audit logs persistence, filtering, and clearing
        self.app.log_event("info", "login_ok", "Admin signed in", ip=ip, actor="admin")
        self.app.log_event("warn", "login_fail", "Invalid password", ip="203.0.113.5")
        self.assertEqual(len(self.app.list_logs(level="warn")), 1)
        self.assertEqual(len(self.app.list_logs(q="Admin")), 1)
        self.assertEqual(self.app.clear_logs(), 2)
        self.assertEqual(self.app.list_logs(), [])


if __name__ == "__main__":
    unittest.main()
