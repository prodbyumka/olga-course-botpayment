"""Independent Prodamus payments. No bot imports or import-time database/network work.

Only call PaymentStore.process_notification AFTER verifying the Sign HTTP header
against signature(parsed_payload, secret), using hmac.compare_digest in the app.
Official field reference:
https://help.prodamus.ru/payform/tekhnicheskaya-dokumentaciya/webhook-ob-oplate
Outgoing order_id is the local ID; incoming order_num is local, order_id provider.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import hashlib
import hmac
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4
from collections.abc import Mapping

__all__ = ["PaymentError", "parse_price", "signature", "parse_bracket_form",
           "flatten_form", "create_payment_link", "PaymentStore"]


class PaymentError(ValueError):
    """Safe payment validation/transport error; contains no secrets or URLs."""


def parse_price(text: str) -> int:
    """Parse positive rubles (optional руб/руб./₽, spaces, dot or comma)."""
    if not isinstance(text, str):
        raise PaymentError("Price must be text")
    value = re.sub(r"\s+", "", text).lower()
    value = re.sub(r"(?:руб\.?|₽)$", "", value)
    if not re.fullmatch(r"[0-9]+(?:[.,][0-9]{1,2})?", value):
        raise PaymentError("Invalid price")
    with localcontext() as ctx:
        ctx.prec = max(28, len(value) + 4)
        amount = int(Decimal(value.replace(",", ".")) * 100)
    if amount <= 0:
        raise PaymentError("Price must be positive")
    return amount


def _scalar(value):
    # PHP strval semantics for JSON boolean/null scalars.
    if value is None or value is False:
        return ""
    if value is True:
        return "1"
    return str(value)


def _canonical(value):
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    return _scalar(value)


def signature(data, secret: str) -> str:
    """Official Hmac: string scalars, recursively sorted objects, preserved lists."""
    message = json.dumps(_canonical(data), ensure_ascii=False, separators=(",", ":")).replace("/", "\\/")
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def flatten_form(data) -> list[tuple[str, str]]:
    """Flatten nested structures AFTER calculating the nested signature."""
    result = []

    def visit(value, prefix):
        if isinstance(value, Mapping):
            for key, child in value.items():
                visit(child, f"{prefix}[{key}]" if prefix else str(key))
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                visit(child, f"{prefix}[{index}]")
        else:
            result.append((prefix, _scalar(value)))
    visit(data, "")
    return result


def parse_bracket_form(form) -> dict:
    """Parse raw URL-encoded body, mapping (incl. MultiDict), or key/value pairs.

    Contiguous canonical numeric keys 0..n become lists, preserving list order.
    Reject duplicate/conflicting paths rather than silently discarding signed data.
    Empty [] indexes append, as in PHP. Sparse numeric keys remain dictionaries.
    """
    if isinstance(form, bytes):
        form = form.decode("utf-8", errors="strict")
    if isinstance(form, str):
        pairs = parse_qsl(form, keep_blank_values=True, encoding="utf-8", errors="strict", max_num_fields=2000)
    elif hasattr(form, "items"):
        pairs = form.items()
    else:
        pairs = form
    root = {}
    for key, value in pairs:
        if not isinstance(key, str) or not re.fullmatch(r"[^\[\]]+(?:\[[^\[\]]*\])*", key):
            raise PaymentError("Invalid form field")
        parts = re.findall(r"(^[^\[\]]+)|\[([^\[\]]*)\]", key)
        parts = [a or b for a, b in parts]
        if len(parts) > 32:
            raise PaymentError("Form nesting too deep")
        node = root
        for index, part in enumerate(parts):
            if part == "":
                numeric = [int(k) for k in node if re.fullmatch(r"0|[1-9][0-9]*", k)]
                part = str(max(numeric, default=-1) + 1)
            if index == len(parts) - 1:
                if part in node:
                    raise PaymentError("Duplicate or conflicting form field")
                if isinstance(value, (Mapping, list, tuple)):
                    raise PaymentError("Form value must be scalar")
                node[part] = _scalar(value)
            else:
                child = node.setdefault(part, {})
                if not isinstance(child, dict):
                    raise PaymentError("Conflicting form fields")
                node = child

    def convert(node, top=False):
        if not isinstance(node, dict):
            return node
        if not top and node and set(node) == {str(i) for i in range(len(node))}:
            return [convert(node[str(i)]) for i in range(len(node))]
        return {key: convert(value) for key, value in node.items()}
    return convert(root, top=True)


def _https_host(url):
    try:
        if not isinstance(url, str) or any(ch.isspace() or ord(ch) < 32 for ch in url) or "\\" in url:
            raise ValueError
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError
        if parsed.fragment or parsed.port not in (None, 443):
            raise ValueError
        return parsed.hostname.lower()
    except (ValueError, TypeError):
        raise PaymentError("Invalid HTTPS URL") from None


def _amount(amount):
    if type(amount) is not int or not 0 < amount <= 9223372036854775807:
        raise PaymentError("Invalid amount in kopecks")
    return f"{amount // 100}.{amount % 100:02d}"


async def create_payment_link(form_url, secret, sys, notification_url, order: dict) -> str:
    """Create a link with aiohttp; 20s timeout, no redirects, safe errors."""
    import aiohttp

    host = _https_host(form_url)
    _https_host(notification_url)
    if not isinstance(sys, str) or not sys.strip():
        raise PaymentError("Integration sys is required")
    if not isinstance(secret, str) or not secret:
        raise PaymentError("Payment secret is required")
    try:
        data = {"do": "link", "order_id": str(order["id"]), "currency": "rub",
                "callbackType": "json", "sys": sys, "urlNotification": notification_url,
                "payments_limit": "1", "products": [{"name": order["title"],
                "price": _amount(order["amount"]), "quantity": "1",
                "sku": str(order["course_id"]), "type": "course"}]}
    except (KeyError, TypeError):
        raise PaymentError("Invalid order") from None
    data["signature"] = signature(data, secret)
    body = urlencode(flatten_form(data))
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(form_url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}, allow_redirects=False) as response:
                if response.status != 200:
                    raise PaymentError("Payment service rejected request")
                # Bound response size and explicitly decode UTF-8 (service may advertise cp1251).
                raw = await response.content.read(8193)
                if len(raw) > 8192:
                    raise PaymentError("Invalid payment service response")
                link = raw.decode("utf-8").strip()
        link_host = _https_host(link)
        if link_host != host and link_host != "payform.ru" and not link_host.endswith(".payform.ru"):
            raise PaymentError("Invalid payment link host")
        return link
    except PaymentError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError, ValueError):
        raise PaymentError("Payment service unavailable or invalid response") from None


class PaymentStore:
    """SQLite order snapshots; each operation owns and closes its connection."""

    def __init__(self, path):
        self.path = str(Path(path))

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self, conn=None):
        """Add access_url to existing courses, without rebuilding/deleting data.

        Optional caller connection is neither committed nor closed by this method.
        Otherwise this method owns its transaction and connection.
        """
        if conn is None:
            with closing(self._connect()) as owned, owned:
                self.init_schema(owned)
            return
        columns = [row[1] for row in conn.execute("PRAGMA table_info(courses)")]
        if not columns:
            conn.execute("CREATE TABLE courses (id INTEGER PRIMARY KEY, title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', price TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1, access_url TEXT)")
        elif "access_url" not in columns:
            conn.execute("ALTER TABLE courses ADD COLUMN access_url TEXT")
        columns = [row[1] for row in conn.execute("PRAGMA table_info(courses)")]
        if "channel_id" not in columns:
            conn.execute("ALTER TABLE courses ADD COLUMN channel_id INTEGER")
        conn.execute("""CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, course_id INTEGER NOT NULL,
            title TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount > 0),
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','paid')),
            payment_id TEXT UNIQUE, payment_url TEXT, created_at TEXT NOT NULL,
            paid_at TEXT, notified INTEGER NOT NULL DEFAULT 0 CHECK(notified IN (0,1))
        )""")

    def create_order(self, user_id, course_id, title, amount):
        _amount(amount)
        if not isinstance(title, str) or not title.strip():
            raise PaymentError("Order title required")
        order_id = uuid4().hex
        with closing(self._connect()) as conn, conn:
            conn.execute("INSERT INTO orders(id,user_id,course_id,title,amount,created_at) VALUES (?,?,?,?,?,?)",
                         (order_id, user_id, course_id, title, amount, self._now()))
            return dict(conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone())

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat()

    def save_link(self, order_id, url):
        _https_host(url)
        with closing(self._connect()) as conn, conn:
            if conn.execute("UPDATE orders SET payment_url=? WHERE id=?", (url, order_id)).rowcount != 1:
                raise PaymentError("Unknown order")

    def get_order(self, order_id, user_id=None):
        with closing(self._connect()) as conn:
            query = "SELECT * FROM orders WHERE id=?"
            params = [order_id]
            if user_id is not None:
                query += " AND user_id=?"
                params.append(user_id)
            row = conn.execute(query, params).fetchone()
            return dict(row) if row else None

    def paid_courses(self, user_id):
        with closing(self._connect()) as conn:
            return [dict(row) for row in conn.execute("""SELECT o.*, c.access_url, c.channel_id
                FROM orders o LEFT JOIN courses c ON c.id=o.course_id
                WHERE o.user_id=? AND o.status='paid'
                AND o.id=(SELECT x.id FROM orders x WHERE x.user_id=o.user_id
                    AND x.course_id=o.course_id AND x.status='paid'
                    ORDER BY x.paid_at,x.id LIMIT 1)
                ORDER BY o.paid_at,o.id""", (user_id,))]

    def owns(self, user_id, course_id):
        with closing(self._connect()) as conn:
            return conn.execute("SELECT 1 FROM orders WHERE user_id=? AND course_id=? AND status='paid' LIMIT 1", (user_id, course_id)).fetchone() is not None

    def pending_notifications(self):
        with closing(self._connect()) as conn:
            return [dict(row) for row in conn.execute("""SELECT o.*, c.access_url, c.channel_id
                FROM orders o LEFT JOIN courses c ON c.id=o.course_id
                WHERE o.status='paid' AND o.notified=0 ORDER BY o.paid_at,o.id""")]

    def mark_notified(self, order_id):
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE orders SET notified=1 WHERE id=? AND status='paid'", (order_id,))

    def process_notification(self, payload):
        """Process ONLY authenticated payloads. Commit paid before app sends access.

        Require all payment identity/value fields. Ignore explicit non-success
        statuses. Replays must match original provider ID and snapshot amount.
        """
        if not isinstance(payload, Mapping):
            raise PaymentError("Invalid notification")
        status = payload.get("payment_status")
        if not isinstance(status, str) or not status:
            raise PaymentError("Missing payment status")
        if status != "success":
            return None
        required = ("order_num", "order_id", "sum", "currency")
        if any(key not in payload for key in required):
            raise PaymentError("Missing payment fields")
        local_id, tx, total, currency = (payload[k] for k in required)
        if not isinstance(local_id, str) or not re.fullmatch(r"[a-f0-9]{32}", local_id):
            raise PaymentError("Invalid local order ID")
        if type(tx) not in (str, int) or not re.fullmatch(r"[1-9][0-9]*", str(tx)):
            raise PaymentError("Invalid provider payment ID")
        tx = str(tx)
        if currency != "rub":
            raise PaymentError("Invalid payment currency")
        # Webhook amounts are strict decimal rubles, without display suffixes/spaces.
        if not isinstance(total, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", total):
            raise PaymentError("Invalid payment sum")
        amount = parse_price(total)
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM orders WHERE id=?", (local_id,)).fetchone()
            if row is None:
                raise PaymentError("Unknown order")
            order = dict(row)
            if order["amount"] != amount:
                raise PaymentError("Payment amount mismatch")
            reused = conn.execute("SELECT id FROM orders WHERE payment_id=?", (tx,)).fetchone()
            if reused and reused["id"] != local_id:
                raise PaymentError("Provider payment already used")
            if order["status"] == "paid":
                if order["payment_id"] != tx:
                    raise PaymentError("Conflicting payment replay")
                return order
            conn.execute("UPDATE orders SET status='paid',payment_id=?,paid_at=? WHERE id=?",
                         (tx, self._now(), local_id))
            return dict(conn.execute("SELECT * FROM orders WHERE id=?", (local_id,)).fetchone())
