"""فاز ۱۰ استقرار: پوشش کامل متغیرهای env در .env.example و سلامت Dockerfile/Procfile/DEPLOY."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# SHOP_TIMEZONE فقط برای هشدار «دیگر پشتیبانی نمی‌شود» خوانده می‌شود (timeutil) — در نمونه لازم نیست.
ENV_ALLOWLIST = {"SHOP_TIMEZONE"}


SKIP_DIRS = {".git", ".hg", ".venv", "venv", "__pycache__", "tests",
             "node_modules", ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".hypothesis"}


def _code_env_names() -> set[str]:
    names = set()
    for path in ROOT.rglob("*.py"):
        if SKIP_DIRS.intersection(path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        names.update(re.findall(r"""getenv\(\s*["']([A-Z_0-9]+)["']""", text))
        names.update(re.findall(r"""environ\.get\(\s*["']([A-Z_0-9]+)["']""", text))
        names.update(re.findall(r"""environ\[\s*["']([A-Z_0-9]+)["']""", text))
    return names


def test_env_example_covers_every_var_the_code_reads():
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    documented = set(re.findall(r"^#?\s*([A-Z_0-9]+)=", example, flags=re.M))
    missing = _code_env_names() - documented - ENV_ALLOWLIST
    assert missing == set(), f"متغیر خوانده‌شده در کد ولی غایب از .env.example: {sorted(missing)}"


def test_dockerfile_runs_as_nonroot_with_pinned_deps():
    src = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in src
    assert "pip install --no-cache-dir -r requirements.txt" in src
    assert "USER app" in src
    assert 'CMD ["python", "main.py"]' in src
    assert "/data/products" in src


def test_procfile_matches_dockerfile_command():
    assert (ROOT / "Procfile").read_text(encoding="utf-8").strip() == "worker: python main.py"


def test_dockerignore_excludes_env_and_local_data():
    lines = {ln.strip() for ln in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()}
    assert ".env" in lines
    assert "storage/" in lines
    assert "*.db" in lines


def test_deploy_guide_has_stack_smoke_rollback_and_r2_check():
    doc = (ROOT / "DEPLOY.md").read_text(encoding="utf-8")
    for needle in ("`${{Postgres.DATABASE_URL}}`", "Postgres", "اسموک تست پس از دیپلوی",
                   "سناریوی Rollback", "چک‌کردن R2", "R2_ACCOUNT_ID", "فقط یک replica"):
        assert needle in doc, needle
