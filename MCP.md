# MCP کاتالوگ فروشگاه (فقط خواندنی)

`mcp_server.py` دیتابیس فروشگاه را به صورت یک **MCP Server** در اختیار هر ایجنتی
می‌گذارد که پروتکل MCP را پشتیبانی کند (Claude Desktop، Cursor، ایجنت‌های LangChain و...).
ایجنت با این سرور می‌فهمد فروشگاه چه دسته‌ها و محصولاتی دارد، چقدر موجودی و قیمت دارند.

## ابزارها

| ابزار | ورودی | خروجی |
|---|---|---|
| `list_categories` | — | همه‌ی دسته‌بندی‌ها |
| `list_products` | `category` (اختیاری), `in_stock_only` (اختیاری), `limit` | لیست محصولات فعال |
| `search_products` | `query`, `limit` | جستجو در نام و توضیح محصولات |
| `get_product` | `product_id` | جزئیات یک محصول |

هر محصول شامل: `id`, `name`, `description`, `price`, `currency`, `stock`, `in_stock`, `category`.

> امنیت: این سرور هیچ ابزار نوشتنی ندارد و اطلاعات خریداران (`user_id`, آدرس، سفارش‌ها) را نشان نمی‌دهد.

## نصب

```bash
pip install -r requirements.txt
```

## اجرا

**۱. stdio (برای Claude Desktop / Cursor):**
```bash
python mcp_server.py
```

**۲. HTTP (برای دیپلوی روی Railway یا اتصال از راه دور):**
```bash
MCP_TRANSPORT=streamable-http MCP_HOST=127.0.0.1 PORT=8001 python mcp_server.py  # MCP احراز هویت ندارد؛ فقط localhost یا پشت پروکسی با احراز هویت
# آدرس: http://<host>:8001/mcp
```

## اتصال به ایجنت

**Claude Desktop** — در `claude_desktop_config.json` اضافه کن:
```json
{
  "mcpServers": {
    "maironshop": {
      "command": "python",
      "args": ["/absolute/path/to/MaironCode/mcp_server.py"],
      "env": {
        "DATABASE_URL": "sqlite+aiosqlite:////absolute/path/to/MaironCode/shop.db"
      }
    }
  }
}
```

**Cursor** — در `.cursor/mcp.json`:
```json
{
  "mcpServers": {
    "maironshop": {
      "command": "python",
      "args": ["/absolute/path/to/MaironCode/mcp_server.py"]
    }
  }
}
```

## نکته‌ها

- سرور از **همان دیتابیس** بات استفاده می‌کند (`DATABASE_URL` یا `shop.db`). اگر روی Railway
  بات و MCP را جدا دیپلوی می‌کنی، هر دو باید به یک PostgreSQL وصل باشند.
- برای تست سریع داده نمونه: `python seed_demo.py`
