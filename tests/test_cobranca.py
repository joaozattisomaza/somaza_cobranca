from datetime import timedelta
from unittest.mock import MagicMock, patch

import requests

from odoo import fields
from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestSomazaCobranca(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.today = fields.Date.context_today(cls.env.user)
        cls.company = cls.env.company

        cls.income_account = cls.env["account.account"].search(
            [
                ("account_type", "=", "income"),
                ("company_ids", "in", cls.company.id),
            ],
            limit=1,
        )
        cls.sale_journal = cls.env["account.journal"].search(
            [
                ("type", "=", "sale"),
                ("company_id", "=", cls.company.id),
            ],
            limit=1,
        )

        cls.partner_ok = cls.env["res.partner"].create({
            "name": "Cliente Cobrança OK",
            "phone": "5548999990001",
            "somaza_no_auto_collection": False,
        })
        cls.partner_locked = cls.env["res.partner"].create({
            "name": "Cliente em Acordo",
            "phone": "5548999990002",
            "somaza_no_auto_collection": True,
        })

        cls.config = cls.env["somaza.collection.config"].create({
            "name": "Teste Cobrança",
            "company_id": cls.company.id,
            "n8n_webhook_url": "https://n8n.example.com/webhook/cobranca",
            "min_due_date": cls.today - timedelta(days=10),
            "days_before_due": 2,
            "max_days_overdue": 60,
            "cooldown_days": 5,
        })

    def _create_posted_invoice(self, partner, due_date, price_unit=150.0):
        move = self.env["account.move"].create({
            "move_type": "out_invoice",
            "partner_id": partner.id,
            "journal_id": self.sale_journal.id,
            "invoice_date": due_date - timedelta(days=5),
            "invoice_date_due": due_date,
            "invoice_line_ids": [
                (0, 0, {
                    "name": "Serviço Teste",
                    "account_id": self.income_account.id,
                    "price_unit": price_unit,
                }),
            ],
        })
        move.action_post()
        return move

    def test_generate_queue_filters_min_due_date_and_agreement(self):
        move_old = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=20))
        move_locked = self._create_posted_invoice(self.partner_locked, self.today - timedelta(days=2))
        move_ok = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=2))

        self.config.action_generate_queue()

        items = self.env["somaza.collection.item"].search([
            ("config_id", "=", self.config.id),
            ("move_id", "in", [move_old.id, move_locked.id, move_ok.id]),
        ])
        self.assertEqual(len(items), 1)
        self.assertEqual(items.move_id, move_ok)
        self.assertEqual(items.state, "draft")

    def test_action_mark_agreement(self):
        move = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=1))
        self.config.action_generate_queue()
        item = self.env["somaza.collection.item"].search([("move_id", "=", move.id)], limit=1)
        self.assertTrue(item)

        item.action_mark_agreement()
        self.assertEqual(item.state, "skipped")
        self.assertTrue(self.partner_ok.somaza_no_auto_collection)

    @patch("odoo.addons.somaza_cobranca.models.cobranca.requests.Session.post")
    def test_action_send_whatsapp_mocked(self, mock_post):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        move = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=3))
        self.config.action_generate_queue()
        item = self.env["somaza.collection.item"].search([("move_id", "=", move.id)], limit=1)
        self.assertTrue(item)

        initial_msg_count = len(move.message_ids)
        item.action_send_whatsapp()

        mock_post.assert_called_once()
        self.assertEqual(item.state, "sent")
        self.assertTrue(item.sent_at)
        self.assertGreater(len(move.message_ids), initial_msg_count)

    def test_generate_queue_no_duplicates_and_cooldown(self):
        move = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=2))
        self.config.action_generate_queue()
        self.config.action_generate_queue()
        items = self.env["somaza.collection.item"].search([("move_id", "=", move.id)])
        self.assertEqual(len(items), 1)

        items.write({"state": "error"})
        self.config.action_generate_queue()
        items = self.env["somaza.collection.item"].search([("move_id", "=", move.id)])
        self.assertEqual(len(items), 1)

        now = fields.Datetime.now()
        items.write({"state": "sent", "sent_at": now - timedelta(days=2)})
        self.config.action_generate_queue()
        items = self.env["somaza.collection.item"].search([("move_id", "=", move.id)])
        self.assertEqual(len(items), 1)

        items.write({"sent_at": now - timedelta(days=6)})
        self.config.action_generate_queue()
        items = self.env["somaza.collection.item"].search([("move_id", "=", move.id)])
        self.assertEqual(len(items), 2)

    @patch("odoo.addons.somaza_cobranca.models.cobranca.requests.Session.post")
    def test_action_send_whatsapp_skips_paid_and_agreement(self, mock_post):
        move_paid = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=2))
        move_agree = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=1))
        self.config.action_generate_queue()

        item_paid = self.env["somaza.collection.item"].search([("move_id", "=", move_paid.id)], limit=1)
        item_agree = self.env["somaza.collection.item"].search([("move_id", "=", move_agree.id)], limit=1)
        move_paid.write({"payment_state": "paid"})
        self.partner_ok.write({"somaza_no_auto_collection": True})

        (item_paid | item_agree).action_send_whatsapp()
        mock_post.assert_not_called()
        self.assertEqual(item_paid.state, "skipped")
        self.assertEqual(item_agree.state, "skipped")

    @patch("odoo.addons.somaza_cobranca.models.cobranca.requests.Session.post")
    def test_action_send_whatsapp_http_error(self, mock_post):
        mock_post.side_effect = requests.exceptions.RequestException("HTTP 500")
        move = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=3))
        self.config.action_generate_queue()
        item = self.env["somaza.collection.item"].search([("move_id", "=", move.id)], limit=1)

        item.action_send_whatsapp()
        self.assertEqual(item.state, "error")
        self.assertIn("HTTP 500", item.error_message)

    def test_config_validation_errors(self):
        with self.assertRaises(ValidationError):
            self.config.write({"n8n_webhook_url": "ftp://invalido.local/hook"})
        with self.assertRaises(ValidationError):
            self.config.write({"n8n_webhook_url": "https://"})
        with self.assertRaises(ValidationError):
            self.config.write({"message_template": "Olá {desconhecido}"})
        with self.assertRaises(ValidationError):
            self.config.write({"message_template": "Olá {cliente"})
        with self.assertRaises(ValidationError):
            self.config.write({"message_template": "Olá {cliente.x}"})
        for field_name in ("days_before_due", "max_days_overdue", "cooldown_days"):
            with self.assertRaises(ValidationError):
                self.config.write({field_name: -1})

    def test_render_message_br_currency(self):
        move = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=3), price_unit=1234.56)
        rendered = self.config._render_message(move, 3)
        self.assertIn("1.234,56", rendered)

    @patch("odoo.addons.somaza_cobranca.models.cobranca.requests.Session.post")
    def test_action_send_whatsapp_missing_phone_and_url(self, mock_post):
        move = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=3))
        self.config.action_generate_queue()
        item = self.env["somaza.collection.item"].search([("move_id", "=", move.id)], limit=1)

        item.write({"phone": False})
        item.action_send_whatsapp()
        self.assertEqual(item.state, "error")
        self.assertIn("telefone", item.error_message)

        item.write({"phone": "5548999990001"})
        old_url = self.config.n8n_webhook_url
        self.config.write({"n8n_webhook_url": False})
        try:
            item.action_send_whatsapp()
            self.assertEqual(item.state, "error")
            self.assertIn("Webhook", item.error_message)
        finally:
            self.config.write({"n8n_webhook_url": old_url})
        mock_post.assert_not_called()

    @patch("odoo.addons.somaza_cobranca.models.cobranca.requests.Session.post")
    def test_action_send_whatsapp_recalculates_partial_payment(self, mock_post):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        move = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=3), price_unit=200.0)
        self.config.action_generate_queue()
        item = self.env["somaza.collection.item"].search([("move_id", "=", move.id)], limit=1)
        item.write({"amount_residual": 200.0, "days_overdue": 1})

        # Simulate partial payment / updated residual by mocking amount_residual on move
        with patch.object(type(move), "amount_residual", new=75.50):
            item.action_send_whatsapp()

        self.assertEqual(item.state, "sent")
        self.assertEqual(item.amount_residual, 75.50)
        self.assertEqual(item.days_overdue, 3)
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["amount_residual"], 75.50)
        self.assertEqual(payload["days_overdue"], 3)

    @patch("odoo.addons.somaza_cobranca.models.cobranca.requests.Session.post")
    def test_permissions_account_groups(self, mock_post):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        for idx, group_xmlid in enumerate(("account.group_account_invoice", "account.group_account_user"), start=1):
            group = self.env.ref(group_xmlid)
            user = self.env["res.users"].create({
                "name": f"User {idx}",
                "login": f"somaza_test_user_{idx}",
                "company_id": self.company.id,
                "company_ids": [(4, self.company.id)],
                "groups_id": [(6, 0, [self.env.ref("base.group_user").id, group.id])],
            })
            partner_send = self.env["res.partner"].create({
                "name": f"Cliente Envio {idx}",
                "phone": f"554899999010{idx}",
            })
            partner_agree = self.env["res.partner"].create({
                "name": f"Cliente Acordo {idx}",
                "phone": f"554899999020{idx}",
            })
            move_send = self._create_posted_invoice(partner_send, self.today - timedelta(days=2))
            move_agree = self._create_posted_invoice(partner_agree, self.today - timedelta(days=2))

            self.config.with_user(user).action_generate_queue()
            item_send = self.env["somaza.collection.item"].with_user(user).search([("move_id", "=", move_send.id)], limit=1)
            item_agree = self.env["somaza.collection.item"].with_user(user).search([("move_id", "=", move_agree.id)], limit=1)
            self.assertTrue(item_send)
            self.assertTrue(item_agree)

            item_agree.with_user(user).action_mark_agreement()
            self.assertEqual(item_agree.state, "skipped")

            item_send.with_user(user).action_send_whatsapp()
            self.assertEqual(item_send.state, "sent")

    def test_action_send_whatsapp_max_30_items(self):
        move = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=1))
        items = self.env["somaza.collection.item"].create([
            {
                "company_id": self.company.id,
                "config_id": self.config.id,
                "move_id": move.id,
                "partner_id": self.partner_ok.id,
                "phone": self.partner_ok.phone,
                "date_due": move.invoice_date_due,
                "state": "draft",
            }
            for _ in range(31)
        ])
        with self.assertRaises(UserError):
            items.action_send_whatsapp()

    @patch("odoo.addons.somaza_cobranca.models.cobranca.requests.Session.post")
    def test_action_send_whatsapp_skips_draft_invoice(self, mock_post):
        move = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=2))
        self.config.action_generate_queue()
        item = self.env["somaza.collection.item"].search([("move_id", "=", move.id)], limit=1)
        move.button_draft()

        item.action_send_whatsapp()
        mock_post.assert_not_called()
        self.assertEqual(item.state, "skipped")

    def test_action_approve(self):
        move_draft = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=1))
        move_sent = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=2))
        self.config.action_generate_queue()
        item_draft = self.env["somaza.collection.item"].search([("move_id", "=", move_draft.id)], limit=1)
        item_sent = self.env["somaza.collection.item"].search([("move_id", "=", move_sent.id)], limit=1)
        item_sent.write({"state": "sent"})

        (item_draft | item_sent).action_approve()
        self.assertEqual(item_draft.state, "approved")
        self.assertEqual(item_sent.state, "sent")

    def test_generate_queue_days_before_due_and_max_days_overdue_bounds(self):
        old_min_due = self.config.min_due_date
        self.config.write({"min_due_date": self.today - timedelta(days=90)})
        try:
            move_too_early = self._create_posted_invoice(self.partner_ok, self.today + timedelta(days=3))
            move_before_due_edge = self._create_posted_invoice(self.partner_ok, self.today + timedelta(days=2))
            move_overdue_edge = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=60))
            move_too_old = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=61))

            self.config.action_generate_queue()
            items = self.env["somaza.collection.item"].search([
                ("config_id", "=", self.config.id),
                ("move_id", "in", [move_too_early.id, move_before_due_edge.id, move_overdue_edge.id, move_too_old.id]),
            ])
            self.assertEqual(set(items.mapped("move_id").ids), {move_before_due_edge.id, move_overdue_edge.id})
        finally:
            self.config.write({"min_due_date": old_min_due})

    @patch("odoo.addons.somaza_cobranca.models.cobranca.requests.Session.post")
    def test_action_send_whatsapp_preserves_manual_message_on_day_rollover(self, mock_post):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_post.return_value = mock_response

        move_manual = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=3))
        move_auto = self._create_posted_invoice(self.partner_ok, self.today - timedelta(days=3))
        self.config.action_generate_queue()

        item_manual = self.env["somaza.collection.item"].search([("move_id", "=", move_manual.id)], limit=1)
        item_auto = self.env["somaza.collection.item"].search([("move_id", "=", move_auto.id)], limit=1)

        manual_msg = "Mensagem editada manualmente pelo operador"
        item_manual.write({"days_overdue": 2, "message_text": manual_msg})
        item_auto.write({"days_overdue": 2, "message_text": self.config._render_message(move_auto, 2)})

        (item_manual | item_auto).action_send_whatsapp()

        self.assertEqual(item_manual.state, "sent")
        self.assertEqual(item_manual.days_overdue, 3)
        self.assertEqual(item_manual.message_text, manual_msg)
        self.assertEqual(item_auto.state, "sent")
        self.assertEqual(item_auto.days_overdue, 3)
        self.assertEqual(item_auto.message_text, self.config._render_message(move_auto, 3))
