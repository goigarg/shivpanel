# Changelog

All notable changes to ShivPanel are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-12-23

### Added
- Idempotent all-in-one Ubuntu/Debian installer (`install.sh`) for Mox, `nginx-light`, on-demand PHP-FPM, SQLite 3, optional Unbound DNSSEC resolver, and ShivPanel.
- Unattended installation support via CLI flags and `config.env` (`config.example.env`).
- Portable zero-dependency Python 3 stdlib backend and REST API (`panel/app.py`) configured via `/opt/shivpanel/config.json`.
- Single-file responsive web UI (`panel/index.html`) covering system overview, Mox mail management, websites + file editor/uploads, SQLite query/backup tools, and API/password settings.
- Custom light/dark Mox themes (`themes/webadmin.css`, `themes/webmail.css`).
- Repository documentation (`docs/architecture.md`, `docs/api.md`, `docs/dns-setup.md`), contributing/security guides, GNU GPLv3 license, GitHub Actions CI, issue/PR templates, and `unittest` suite (`tests/test_panel.py`).
