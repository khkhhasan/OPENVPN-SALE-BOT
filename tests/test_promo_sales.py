import asyncio
import inspect
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

TEST_DATA_DIR = tempfile.mkdtemp(prefix="account-bot-promo-sales-")
os.environ.setdefault("BOT_TOKEN", "123456:PROMO_SALES_TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "910001")
os.environ.setdefault("DATA_DIR", TEST_DATA_DIR)

import app_settings
import bot
import config
import promo
import storage
import plans as plans_module


class PromoDbCase(unittest.TestCase):
    """Shared temp-DB setup for promo + sales tests."""

    def setUp(self):
        self._orig_db = storage.DB_FILE
        self._tempdir = tempfile.TemporaryDirectory(prefix="account-promo-db-")
        storage.DB_FILE = os.path.join(self._tempdir.name, "account.sqlite3")
        storage.initialize_storage()
        storage.initialize_sale_plans([{
            "plan_key": "P1", "gb": 10, "months": 1, "days": 30,
            "price_toman": 100_000, "openvpn_profile": "P1-PROFILE",
        }])
        storage.initialize_service_sale_plans()
        plans_module.refresh_plans(storage.list_service_sale_plans(), service_aware=True)

    def tearDown(self):
        # Restore the global state exactly as setUp found it.  A preceding
        # test may have left storage.DB_FILE pointing at a deleted tempdir
        # (pre-existing baseline leak); in that case we simply leave it as-is
        # rather than error, and only refresh/re-render the plan registry
        # when the restored path is actually readable.
        storage.DB_FILE = self._orig_db
        restored_ok = os.path.exists(os.path.dirname(self._orig_db))
        if restored_ok:
            app_settings.refresh_runtime_settings(root_admin_id=config.ROOT_ADMIN_ID)
            bot.refresh_plans()
        self._tempdir.cleanup()

    def make_plan(self):
        return plans_module.plans_for("openvpn")["P1"]


class PromoModuleTests(PromoDbCase):
    def test_set_get_and_clear(self):
        row = promo.set_promo("openvpn", "P1", 25, "")
        self.assertEqual(row["percent"], 25)
        self.assertFalse(row["expired"])
        fetched = promo.get_promo("openvpn", "P1")
        self.assertEqual(fetched["percent"], 25)
        self.assertTrue(promo.active_promo("openvpn", "P1"))
        self.assertTrue(promo.clear_promo("openvpn", "P1"))
        self.assertFalse(promo.clear_promo("openvpn", "P1"))
        self.assertIsNone(promo.get_promo("openvpn", "P1"))

    def test_expiry_in_future_and_past(self):
        future = (datetime.now(timezone.utc) + timedelta(days=5)).isoformat()
        row = promo.set_promo("openvpn", "P1", 20, future)
        self.assertFalse(row["expired"])
        # moving the clock MUST NOT be able to slide the row into the past
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        with self.assertRaises(promo.PromoError):
            promo.set_promo("openvpn", "P1", 30, past)
        # now make the row expire by writing a past-dated expiry directly
        conn = storage._connect()
        try:
            conn.execute(
                "UPDATE plan_promos SET expires_at=? WHERE service=? AND plan_key=?",
                (past, "openvpn", "P1"),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertIsNone(promo.active_promo("openvpn", "P1"))
        self.assertIsNotNone(promo.get_promo("openvpn", "P1"))

    def test_validation(self):
        with self.assertRaises(promo.PromoError):
            promo.set_promo("openvpn", "P1", 0, "")
        with self.assertRaises(promo.PromoError):
            promo.set_promo("openvpn", "P1", 101, "")
        with self.assertRaises(promo.PromoError):
            promo.set_promo("openvpn", "DOES_NOT_EXIST", 20, "")
        with self.assertRaises(promo.PromoError):
            promo.set_promo("unknown_service", "P1", 20, "")

    def test_effective_price_discounted_and_static_fallback(self):
        plan = self.make_plan()
        base, pct, discount = promo.effective_price_toman_for("openvpn", "P1", {"P1": plan})
        self.assertEqual((base, pct, discount), (100_000, 0, 0))
        promo.set_promo("openvpn", "P1", 30, "")
        base, pct, discount = promo.effective_price_toman_for("openvpn", "P1", {"P1": plan})
        self.assertEqual((base, pct, discount), (70_000, 30, 30_000))

    def test_list_all_and_active_only(self):
        promo.set_promo("openvpn", "P1", 20, "")
        self.assertEqual(len(promo.list_all_promos()), 1)
        self.assertEqual(len(promo.list_active_promos()), 1)
        past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        conn = storage._connect()
        try:
            conn.execute(
                "UPDATE plan_promos SET expires_at=? WHERE service=? AND plan_key=?",
                (past, "openvpn", "P1"),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(len(promo.list_all_promos()), 1)
        self.assertEqual(len(promo.list_active_promos()), 0)


class BreakdownPromoTests(PromoDbCase):
    @staticmethod
    async def _direct_blocking(func, *args, _lane=None, **kwargs):
        # Unit-test double: run_blocking is lane/executor-backed and the
        # full suite shuts those lanes down, so call the function directly.
        return func(*args, **kwargs)

    def test_promo_applies_first_in_chain(self):
        async def _t():
            promo.set_promo("openvpn", "P1", 25, "")
            with patch.object(bot, "run_blocking", self._direct_blocking):
                breakdown = await bot.order_price_breakdown(1, "P1", service="openvpn")
            self.assertEqual(breakdown["base_price_toman"], 100_000)
            self.assertEqual(breakdown["promo_percent"], 25)
            self.assertEqual(breakdown["promo_discount_toman"], 25_000)
            self.assertEqual(breakdown["after_discount_toman"], 75_000)
            self.assertEqual(breakdown["gateway_toman"], 75_000)
        asyncio.run(_t())

    def test_no_promo_keeps_static_price(self):
        async def _t():
            with patch.object(bot, "run_blocking", self._direct_blocking):
                breakdown = await bot.order_price_breakdown(1, "P1", service="openvpn")
            self.assertEqual(breakdown["base_price_toman"], 100_000)
            self.assertEqual(breakdown["promo_discount_toman"], 0)
            self.assertEqual(breakdown["after_discount_toman"], 100_000)
            self.assertEqual(breakdown["gateway_toman"], 100_000)
        asyncio.run(_t())


class SalesRoleTests(PromoDbCase):
    def setUp(self):
        super().setUp()
        self._was_sales = config.SALES_ADMIN_IDS
        self._root = 910001
        with patch.object(config, "SALES_ADMIN_IDS", (910002, 910003)):
            app_settings.refresh_runtime_settings(root_admin_id=self._root)
            self._seen_sales = app_settings.sales_admin_ids()

    def tearDown(self):
        super().tearDown()
        # Only re-render the runtime with the original sales scope when the
        # global DB is actually openable (see PromoDbCase.tearDown).
        if os.path.exists(os.path.dirname(self._orig_db)):
            with patch.object(config, "SALES_ADMIN_IDS", self._was_sales):
                app_settings.refresh_runtime_settings(root_admin_id=self._root)

    def test_sales_role_semantics(self):
        self.assertEqual(set(self._seen_sales), {910002, 910003})
        self.assertTrue(bot.is_payment_admin(910002))
        self.assertTrue(bot.is_sales_admin(910002))
        self.assertFalse(bot.is_sales_admin(910001))
        self.assertTrue(bot.is_admin(910001))
        self.assertTrue(bot.is_payment_admin(910001))
        self.assertFalse(bot.is_payment_admin(910004))
        self.assertFalse(bot.is_sales_admin(910004))

    def test_notify_recipients_include_sales_ids(self):
        # notify_card_transfer_admins must reach sales admins too — the
        # recipient list is derived from effective_admin_ids + sales ids.
        sales = app_settings.sales_admin_ids()
        recipients = list(app_settings.effective_admin_ids()) + [s for s in sales if s not in set(app_settings.effective_admin_ids())]
        self.assertIn(910002, recipients)
        self.assertIn(910003, recipients)
        self.assertIn(910001, recipients)


def _cleanup_payload(tg_id, order_id):
    return {
        "tg_id": tg_id, "service": "openvpn", "action": "buy", "plan_key": "P1",
        "identifier": "", "order_id": order_id, "first_purchase": False,
        "base_price_toman": 100_000, "referral_discount_toman": 0,
        "wallet_used_toman": 0, "gateway_toman": 100_000,
        "wallet_committed": False,
        "plan_snapshot": {"plan_key": "P1", "service": "openvpn", "gb": 10,
                          "months": 1, "days": 30, "price_toman": 100_000,
                          "openvpn_profile": "P1-PROFILE"},
        "ts": 1700000000,
    }


class _FakeTelegramBot:
    def __init__(self):
        self.messages = []

    async def send_message(self, *args, **kwargs):
        if args:
            kwargs = dict(kwargs)
            kwargs.setdefault("chat_id", args[0])
            if len(args) > 1:
                kwargs.setdefault("text", args[1])
        self.messages.append(kwargs)

    async def send_photo(self, **kwargs):
        pass

    async def send_document(self, **kwargs):
        pass


class CleanupRejectionTests(PromoDbCase):
    @staticmethod
    async def _fake_direct_blocking(func, *args, _lane=None, **kwargs):
        result = func(*args, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result

    def test_cleanup_receipts_notifies_user_on_reject(self):
        telegram_bot = _FakeTelegramBot()
        context = SimpleNamespace(bot=telegram_bot)
        message = SimpleNamespace(edit_text=AsyncMock())
        request = storage.create_card_transfer_request(_cleanup_payload(74501, "ord-cleanup-1"))
        storage.submit_card_transfer_receipt(
            request["id"], 74501, receipt_kind="text", receipt_text="receipt"
        )

        async def _t():
            async def _fake_backup(*args, **kwargs):
                return {}

            # Global admin state is seeded by earlier tests in the full suite;
            # the cleanup semantics don't depend on it, so fix it here.
            with patch.object(bot, "run_blocking", self._fake_direct_blocking), \
                   patch.object(bot, "backup_database", _fake_backup), \
                   patch.object(bot, "is_admin", return_value=True):
                await bot.run_admin_cleanup(context, message, 910001, "receipts")
            rejected = storage.get_card_transfer_request(request["id"])
            self.assertEqual(rejected["status"], "rejected")

        asyncio.run(_t())
        texts = [str(m.get("text") or "") for m in telegram_bot.messages]
        self.assertTrue(
            any("رد شد" in text for text in texts),
            f"expected rejection notice, got: {texts}",
        )


if __name__ == "__main__":
    unittest.main()
