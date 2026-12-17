import logging
from datetime import timedelta
from urllib.parse import urlparse

import psycopg2.errors
import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)

DEFAULT_MESSAGE_TEMPLATE = (
    "Olá {cliente}, lembramos que a fatura {fatura} no valor de R$ {valor} "
    "vence/venceu em {vencimento} ({dias_atraso} dias de atraso)."
)


class ResPartner(models.Model):
    _inherit = "res.partner"

    somaza_no_auto_collection = fields.Boolean(
        string="Não Cobrar Automático (Acordo)",
        default=False,
    )
    somaza_collection_note = fields.Char(string="Obs. de Acordo")


class SomazaCollectionConfig(models.Model):
    _name = "somaza.collection.config"
    _description = "Configuração de Cobrança WhatsApp"

    name = fields.Char(
        string="Nome",
        required=True,
        default="Regra de Cobrança WhatsApp",
    )
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        "res.company",
        string="Empresa",
        required=True,
        default=lambda self: self.env.company,
    )
    n8n_webhook_url = fields.Char(
        string="Webhook n8n (Evolution API)",
        groups="base.group_system",
    )
    n8n_webhook_token = fields.Char(
        string="Token Webhook n8n",
        groups="base.group_system",
    )
    min_due_date = fields.Date(
        string="Vencimento Mínimo",
        required=True,
        default="2026-12-01",
        help="Ignora passivo anterior a esta data",
    )
    days_before_due = fields.Integer(string="Dias Antes do Vencimento", default=2)
    max_days_overdue = fields.Integer(string="Máximo de Dias em Atraso", default=60)
    cooldown_days = fields.Integer(string="Intervalo entre Cobranças (dias)", default=5)
    message_template = fields.Text(
        string="Modelo de Mensagem",
        default=DEFAULT_MESSAGE_TEMPLATE,
    )

    @api.constrains("n8n_webhook_url")
    def _check_n8n_webhook_url(self):
        for rec in self:
            url = (rec.n8n_webhook_url or "").strip()
            if not url:
                continue
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValidationError(
                    _("A URL do Webhook n8n deve começar com http:// ou https:// e conter um host válido.")
                )

    @api.constrains("message_template")
    def _check_message_template(self):
        for rec in self:
            if rec.message_template:
                rec._render_message(None, 5, raise_on_error=True)

    @api.constrains("days_before_due", "max_days_overdue", "cooldown_days")
    def _check_non_negative_days(self):
        for rec in self:
            if rec.days_before_due < 0 or rec.max_days_overdue < 0 or rec.cooldown_days < 0:
                raise ValidationError(
                    _("Os campos de dias devem ser números inteiros não negativos.")
                )

    def _render_message(self, move, days_overdue, raise_on_error=False):
        template = self.message_template or DEFAULT_MESSAGE_TEMPLATE
        if move:
            due_str = move.invoice_date_due.strftime("%d/%m/%Y") if move.invoice_date_due else ""
            values = {
                "cliente": move.partner_id.name or "",
                "fatura": move.name or "",
                "valor": f"{move.amount_residual:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
                "vencimento": due_str,
                "dias_atraso": days_overdue,
            }
        else:
            values = {
                "cliente": "Cliente Exemplo",
                "fatura": "FAT/2026/0001",
                "valor": "150,00",
                "vencimento": "01/12/2026",
                "dias_atraso": days_overdue,
            }
        try:
            return template.format(**values)
        except (KeyError, ValueError, IndexError, AttributeError, TypeError) as exc:
            if raise_on_error:
                raise ValidationError(
                    _("Modelo de mensagem inválido (%s). Use apenas: {cliente}, {fatura}, {valor}, {vencimento}, {dias_atraso}.")
                    % exc
                ) from exc
            return template

    def action_generate_queue(self):
        if self.ids:
            self.env.cr.execute(
                "SELECT id FROM somaza_collection_config WHERE id = ANY(%s) FOR UPDATE NOWAIT",
                (self.ids,),
            )
        Item = self.env["somaza.collection.item"]
        Move = self.env["account.move"]
        now = fields.Datetime.now()

        for config in self:
            if not config.active:
                continue
            today = fields.Date.context_today(config)
            max_due = today + timedelta(days=config.days_before_due)
            min_overdue_due = today - timedelta(days=config.max_days_overdue)
            effective_min_due = max(config.min_due_date, min_overdue_due)

            moves = Move.search([
                ("company_id", "=", config.company_id.id),
                ("move_type", "=", "out_invoice"),
                ("state", "=", "posted"),
                ("payment_state", "in", ("not_paid", "partial")),
                ("invoice_date_due", ">=", effective_min_due),
                ("invoice_date_due", "<=", max_due),
                ("partner_id.somaza_no_auto_collection", "=", False),
            ])
            if not moves:
                continue

            active_items = Item.search([
                ("move_id", "in", moves.ids),
                ("state", "in", ("draft", "approved", "error")),
            ])
            blocked_move_ids = set(active_items.mapped("move_id").ids)

            if config.cooldown_days > 0:
                cooldown_cutoff = now - timedelta(days=config.cooldown_days)
                recent_items = Item.search([
                    ("move_id", "in", moves.ids),
                    ("state", "=", "sent"),
                    ("sent_at", ">=", cooldown_cutoff),
                ])
                blocked_move_ids.update(recent_items.mapped("move_id").ids)

            vals_list = []
            for move in moves:
                if move.id in blocked_move_ids:
                    continue
                phone = (move.partner_id.mobile or move.partner_id.phone or "").strip()
                if not phone:
                    continue
                days_overdue = max(0, (today - move.invoice_date_due).days)
                vals_list.append({
                    "company_id": config.company_id.id,
                    "config_id": config.id,
                    "move_id": move.id,
                    "partner_id": move.partner_id.id,
                    "phone": phone,
                    "date_due": move.invoice_date_due,
                    "days_overdue": days_overdue,
                    "amount_residual": move.amount_residual,
                    "message_text": config._render_message(move, days_overdue),
                    "state": "draft",
                })
            if vals_list:
                Item.create(vals_list)

        return {
            "type": "ir.actions.act_window",
            "name": _("Fila de Revisão"),
            "res_model": "somaza.collection.item",
            "view_mode": "list,form",
        }


class SomazaCollectionItem(models.Model):
    _name = "somaza.collection.item"
    _description = "Item de Cobrança WhatsApp"
    _order = "date_due asc, id desc"

    company_id = fields.Many2one(
        "res.company",
        string="Empresa",
        required=True,
        default=lambda self: self.env.company,
    )
    config_id = fields.Many2one(
        "somaza.collection.config",
        string="Configuração",
        required=True,
        ondelete="cascade",
    )
    move_id = fields.Many2one(
        "account.move",
        string="Fatura",
        required=True,
        ondelete="cascade",
    )
    partner_id = fields.Many2one(
        "res.partner",
        string="Cliente",
        required=True,
    )
    currency_id = fields.Many2one(
        related="move_id.currency_id",
        store=True,
        readonly=True,
    )
    phone = fields.Char(string="Telefone/WhatsApp")
    date_due = fields.Date(string="Vencimento")
    days_overdue = fields.Integer(string="Dias em Atraso")
    amount_residual = fields.Monetary(
        string="Valor em Aberto",
        currency_field="currency_id",
    )
    message_text = fields.Text(string="Mensagem")
    state = fields.Selection(
        [
            ("draft", "Para Revisar"),
            ("approved", "Aprovado"),
            ("sent", "Enviado"),
            ("skipped", "Acordo/Ignorado"),
            ("error", "Erro"),
        ],
        string="Status",
        default="draft",
        required=True,
    )
    sent_at = fields.Datetime(string="Enviado em", readonly=True)
    error_message = fields.Char(string="Erro", readonly=True)

    def action_mark_agreement(self):
        self.mapped("partner_id").write({"somaza_no_auto_collection": True})
        self.filtered(lambda r: r.state != "sent").write({"state": "skipped"})

    def action_approve(self):
        self.filtered(lambda r: r.state == "draft").write({"state": "approved"})

    def _mark_error(self, message):
        self.write({
            "state": "error",
            "error_message": (message or "")[:250],
        })
        if not self.env.registry.in_test_mode():
            self.env.cr.commit()

    def action_send_whatsapp(self):
        if len(self) > 30:
            raise UserError(_("Selecione no máximo 30 cobranças por envio para evitar timeout."))

        with requests.Session() as session:
            for item in self:
                try:
                    self.env.cr.execute(
                        "SELECT id FROM somaza_collection_item WHERE id = %s FOR UPDATE NOWAIT",
                        (item.id,),
                    )
                except psycopg2.errors.LockNotAvailable as exc:
                    raise UserError(_("Outro usuário está enviando esta cobrança no momento.")) from exc
                item.invalidate_recordset(["state"])

                if item.state not in ("draft", "approved", "error"):
                    continue
                if (
                    item.move_id.state != "posted"
                    or item.move_id.payment_state not in ("not_paid", "partial")
                    or item.partner_id.somaza_no_auto_collection
                ):
                    item.write({"state": "skipped"})
                    continue

                config = item.config_id.sudo()
                url = (config.n8n_webhook_url or "").strip()
                if not url:
                    item._mark_error(_("URL do Webhook n8n não configurada."))
                    continue
                if not item.phone:
                    item._mark_error(_("Cliente sem telefone/WhatsApp."))
                    continue

                today = fields.Date.context_today(item)
                days_overdue = max(0, (today - item.move_id.invoice_date_due).days) if item.move_id.invoice_date_due else 0
                amount_residual = item.move_id.amount_residual
                if days_overdue != item.days_overdue or amount_residual != item.amount_residual:
                    vals = {
                        "days_overdue": days_overdue,
                        "amount_residual": amount_residual,
                    }
                    if item.message_text == config._render_message(item.move_id, item.days_overdue):
                        vals["message_text"] = config._render_message(item.move_id, days_overdue)
                    item.write(vals)

                headers = {"Content-Type": "application/json"}
                token = (config.n8n_webhook_token or "").strip()
                if token:
                    headers["Authorization"] = f"Bearer {token}"

                payload = {
                    "item_id": item.id,
                    "partner_id": item.partner_id.id,
                    "partner_name": item.partner_id.name,
                    "phone": item.phone,
                    "move_id": item.move_id.id,
                    "invoice_name": item.move_id.name,
                    "date_due": str(item.date_due or ""),
                    "days_overdue": item.days_overdue,
                    "amount_residual": item.amount_residual,
                    "message": item.message_text or "",
                }

                try:
                    response = session.post(url, json=payload, headers=headers, timeout=15)
                    response.raise_for_status()
                except requests.RequestException as exc:
                    _logger.warning("Erro ao enviar cobrança %s: %s", item.id, exc)
                    item._mark_error(str(exc))
                    continue

                now = fields.Datetime.now()
                item.write({
                    "state": "sent",
                    "sent_at": now,
                    "error_message": False,
                })
                item.move_id.message_post(
                    body=_("Cobrança WhatsApp enviada para %s: %s") % (item.phone, item.message_text or "")
                )
                if not self.env.registry.in_test_mode():
                    self.env.cr.commit()
