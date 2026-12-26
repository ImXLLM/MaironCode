"""منوی خریدار/مالک، حالت گفتگوی AI، و استانداردسازی عکس محصول."""

import pytest
from PIL import Image

from handlers import keyboards as kb
from payments.catalog import ImageError, normalize_image

OWNER = 424242


def _texts(markup):
    return [b.text for row in markup.keyboard for b in row]


def test_buyer_menu_has_no_owner_buttons(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    texts = _texts(kb.main_menu_keyboard(user_id=1))
    assert kb.BTN_AI in texts and kb.BTN_SHOP in texts
    for owner_btn in kb.OWNER_BUTTONS:
        assert owner_btn not in texts


def test_owner_menu_shows_only_panel_button(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    texts = _texts(kb.main_menu_keyboard(user_id=OWNER))
    assert kb.BTN_PANEL in texts
    assert kb.BTN_AI in texts
    for owner_btn in kb.OWNER_BUTTONS:
        if owner_btn != kb.BTN_PANEL:
            assert owner_btn not in texts  # مدیریت به پنل منتقل شده است


def test_panel_holds_all_owner_actions(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    texts = _texts(kb.panel_keyboard())
    for owner_btn in kb.OWNER_BUTTONS:
        if owner_btn != kb.BTN_PANEL:
            assert owner_btn in texts
    assert kb.BTN_BACK in texts


def test_menu_rows_are_compact(monkeypatch):
    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    buyer_rows = kb.main_menu_keyboard(user_id=1).keyboard
    assert all(len(row) <= 2 for row in buyer_rows)
    owner_rows = kb.main_menu_keyboard(user_id=OWNER).keyboard
    assert all(len(row) <= 2 for row in owner_rows)


@pytest.mark.asyncio
async def test_owner_only_handler_rejects_buyer(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from handlers import menu

    monkeypatch.setenv("OWNER_TELEGRAM_ID", str(OWNER))
    msg = MagicMock()
    msg.from_user.id = 999
    msg.answer = AsyncMock()
    assert await menu._owner_only(msg) is False
    assert "فقط برای مالک" in msg.answer.await_args.args[0]


def _png(path, size, color=(20, 90, 200)):
    Image.new("RGB", size, color).save(path, "PNG")
    return path


def test_wide_image_is_cropped_to_allowed_aspect(tmp_path):
    out = normalize_image(_png(tmp_path / "w.png", (2400, 600)), tmp_path / "w.jpg")
    w, h = Image.open(out).size
    assert w / h <= 2.0 + 1e-9


def test_hd_image_keeps_16_9_and_fits_max_side(tmp_path):
    out = normalize_image(_png(tmp_path / "h.png", (1600, 900)), tmp_path / "h.jpg")
    w, h = Image.open(out).size
    assert max(w, h) <= 1280
    assert abs(w / h - 16 / 9) < 0.01


def test_tiny_image_is_refused(tmp_path):
    with pytest.raises(ImageError) as exc:
        normalize_image(_png(tmp_path / "s.png", (200, 150)), tmp_path / "s.jpg")
    assert "۳۲۰" in str(exc.value)  # متن خطا حداقل اندازه را می‌گوید


def test_broken_file_is_refused(tmp_path):
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not an image")
    with pytest.raises(ImageError):
        normalize_image(bad, tmp_path / "bad.jpg")


def test_image_prompt_states_exact_size():
    from handlers.owner import _prompt_image
    text, _ = _prompt_image()
    assert "۱۲۸۰×۷۲۰" in text and "۱۶:۹" in text
