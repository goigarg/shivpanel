# Contributing to ShivPanel

Thanks for helping keep ShivPanel fast, simple, and usable on tiny servers!

## Design Principles

Before proposing a change, keep these goals in mind:

1. **Low idle RAM** — avoid persistent background daemons, heavy runtimes, or extra services.
2. **Zero external Python dependencies** — `panel/app.py` should run using only Python 3's standard library.
3. **Single-file UI** — keep `panel/index.html` build-free (no Node/bundler step required on the server).
4. **Idempotent installer** — re-running `install.sh` must never wipe existing mail configs, sites, credentials, or databases.
5. **Safe defaults** — keep Nginx and ShivPanel bound to `127.0.0.1` behind Mox, validate all user inputs, and avoid shell injection (`shell=False`).

## Local Setup & Checks

You don't need a VPS or root access to run syntax checks and unit tests:

```bash
# Shell syntax check
bash -n install.sh

# Optional: ShellCheck (installed in CI)
shellcheck -S warning install.sh

# Python syntax check
python3 -m py_compile panel/app.py tests/test_panel.py

# Unit tests (uses temporary directories, never touches /opt/shivpanel)
python3 -m unittest discover -s tests -v
```

## Pull Request Workflow

1. Fork the repo and create a branch from `main`.
2. Keep changes focused and small.
3. Add or update unit tests in `tests/test_panel.py` when changing backend logic.
4. Update `docs/` (for example `docs/api.md`) if routes, config keys, or installer flags change.
5. Run the local checks above and verify no secrets, personal domains, or server IPs are committed.
6. Open a pull request using the template.

## Reporting Bugs

Use the **Bug report** issue template and include your OS, architecture, server specs, and redacted logs.
