"""فاز ۹ امنیت: گارد مالک روی همه هندلرهای مالک، نبود کلید خصوصی/سکریت هاردکد، گارد بایند MCP."""
import ast
import re
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import handlers.menu as menu_mod
import handlers.owner as owner_mod
import handlers.panel as panel_mod
import handlers.support as support_mod

ROOT = Path(__file__).resolve().parent.parent
OWNER = 555009

GUARD_TOKENS = ("_is_owner(", "is_owner(", "_deny_if_not_owner(", "_owner_cb_guard(", "_owner_only(")

# هندلرهایی که عمداً خریدارند (فلوهای عمومی) — بقیه در این ماژول‌ها باید گارد داشته باشند.
BUYER_INTENTIONAL = {
    ("issues", "start_issue"), ("issues", "receive_issue_hash"),
    ("menu", "cmd_start"), ("menu", "cmd_menu"), ("menu", "show_help"), ("menu", "show_shop"),
    ("menu", "ask_search"), ("menu", "run_search"), ("menu", "start_ai"), ("menu", "back_to_menu"),
    ("support", "start_support"), ("support", "cancel_support"),
    ("support", "forward_to_owner"), ("support", "buyer_close"),
    ("panel", "on_broadcast_optout"),  # دکمه‌ی «عدم دریافت» پیام همگانی؛ عمداً برای خریدار است
}


def test_all_owner_handlers_are_guarded():
    """هر هندلر در ماژول‌های مالک‌دار باید is_owner (یا هلپرهای گارد) را در بدنه داشته باشد.

    رگرسیون‌نگهبان: هندلر مالک جدیدی که بدون گارد اضافه شود این تست را می‌شکند.
    """
    missing = []
    for module in ("owner", "panel", "sales", "issues", "support", "menu"):
        src = (ROOT / "handlers" / f"{module}.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if not isinstance(node, ast.AsyncFunctionDef):
                continue
            decos = [ast.unparse(d) for d in node.decorator_list]
            if not any("router." in d for d in decos):
                continue
            if (module, node.name) in BUYER_INTENTIONAL:
                continue
            body = ast.unparse(node)
            if not any(tok in body for tok in GUARD_TOKENS):
                missing.append(f"{module}.{node.name}")
    assert missing == [], f"هندلر بدون گارد مالک: {missing}"


def _message(user_id: int, text: str = "x"):
    m = MagicMock()
    m.text = text
    m.from_user = SimpleNamespace(id=user_id)
    m.answer = AsyncMock()
    return m


def _state():
    s = MagicMock()
    s.get_data = AsyncMock(return_value={})
    s.get_state = AsyncMock(return_value=None)
    s.update_data = AsyncMock()
    s.set_state = AsyncMock()
    s.clear = AsyncMock()
    return s


def _answered_texts(message) -> list[str]:
    return [c.args[0] for c in message.answer.await_args_list if c.args]


async def test_fsm_step_denied_for_non_owner(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    msg = _message(999999, text="نام محصول")
    state = _state()
    await owner_mod.on_name(msg, state)
    assert any("فقط برای مالک" in t for t in _answered_texts(msg))
    state.update_data.assert_not_awaited()   # هیچ پردازشی روی فرم انجام نشد


async def test_fsm_step_passes_for_owner(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    msg = _message(OWNER, text="نام محصول")
    state = _state()
    await owner_mod.on_name(msg, state)
    state.update_data.assert_awaited()
    assert not any("فقط برای مالک" in t for t in _answered_texts(msg))


async def test_cancel_denied_for_non_owner(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    msg = _message(999999)
    state = _state()
    await owner_mod.cmd_cancel(msg, state)
    assert any("فقط برای مالک" in t for t in _answered_texts(msg))
    state.clear.assert_not_awaited()


async def test_panel_treasury_denied_for_non_owner(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    msg = _message(999999)
    await panel_mod.show_treasury(msg, _state())
    assert any("فقط برای مالک" in t for t in _answered_texts(msg))


async def test_menu_owner_add_denied_for_non_owner(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    msg = _message(999999)
    await menu_mod.owner_add(msg, _state())
    assert any("فقط برای مالک" in t for t in _answered_texts(msg))


async def test_send_canned_denied_for_non_owner(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    deliver = AsyncMock(return_value=True)
    monkeypatch.setattr(support_mod, "deliver_to_ticket", deliver)
    cb = SimpleNamespace(data="sk:1:0", from_user=SimpleNamespace(id=999999),
                         answer=AsyncMock(), message=MagicMock())
    await support_mod.send_canned(cb)
    deliver.assert_not_awaited()
    assert "فقط برای مالک" in cb.answer.await_args.args[0]


def test_mcp_nonlocal_http_bind_is_refused():
    import mcp_server

    with pytest.raises(SystemExit):
        mcp_server.assert_bind_allowed("streamable-http", "0.0.0.0")
    with pytest.raises(SystemExit):
        mcp_server.assert_bind_allowed("http", "192.168.1.5")
    mcp_server.assert_bind_allowed("streamable-http", "127.0.0.1")   # لوکال مجاز
    mcp_server.assert_bind_allowed("stdio", "0.0.0.0")               # stdio هاست ندارد


SKIP_DIRS = {".git", ".hg", ".venv", "venv", "__pycache__", "tests",
             "node_modules", ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".hypothesis"}


def _repo_files(suffixes: tuple[str, ...]) -> list[Path]:
    out = []
    for path in ROOT.rglob("*"):
        if SKIP_DIRS.intersection(path.parts):
            continue
        if path.is_file() and path.suffix in suffixes:
            out.append(path)
    return out


def test_no_wallet_private_key_in_code():
    """کلید خصوصی ولت هرگز در کد/محیط بات نیست (فقط آدرس عمومی دریافت)."""
    offenders = [str(p.relative_to(ROOT)) for p in _repo_files((".py",))
                 if "PRIVATE_KEY" in p.read_text(encoding="utf-8", errors="ignore")
                 or "private_key" in p.read_text(encoding="utf-8", errors="ignore")]
    assert offenders == []


def test_no_hardcoded_secrets():
    token_re = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")
    openai_re = re.compile(r"sk-(?:proj-)?[A-Za-z0-9_-]{24,}")
    offenders = []
    for p in _repo_files((".py", ".md", ".example", ".ini", ".txt")):
        text = p.read_text(encoding="utf-8", errors="ignore")
        if token_re.search(text) or openai_re.search(text) or "BEGIN" in text and "PRIVATE KEY" in text:
            offenders.append(str(p.relative_to(ROOT)))
    assert offenders == []


def test_config_secrets_come_from_env_only():
    src = (ROOT / "config.py").read_text(encoding="utf-8")
    assert 'BOT_TOKEN = os.getenv("BOT_TOKEN")' in src
    assert 'OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")' in src
    assert not re.search(r'^\s*(BOT_TOKEN|OPENAI_API_KEY)\s*=\s*"[^"]', src, flags=re.M)


def test_env_file_is_gitignored():
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env" in [ln.strip() for ln in lines]


async def test_encryption_key_never_enters_backup_archive(tmp_path, monkeypatch):
    from backup import _build_archive_impl

    sentinel = "SENTINEL-KEY-DO-NOT-LEAK-12345"
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", sentinel)
    db_json = tmp_path / "db.json"
    db_json.write_text('{"tables": {"products": []}}', encoding="utf-8")
    prod_dir = tmp_path / "products"
    img_dir = tmp_path / "images"
    prod_dir.mkdir()
    img_dir.mkdir()
    (prod_dir / "p.zip").write_bytes(b"zip")
    out = tmp_path / "backup.tar.gz"
    _build_archive_impl(db_json, out, prod_dir, img_dir, include_files=True)

    with tarfile.open(out, "r:gz") as tar:
        for member in tar.getmembers():
            if member.isfile():
                assert sentinel.encode() not in tar.extractfile(member).read(), member.name
