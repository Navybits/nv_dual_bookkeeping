"""Reconciliations copied to the Official Books line to line: an entry with
several customers (an opening entry) has one receivable line per customer,
and a payment must be matched with the copy of ITS customer's line, not with
the first open receivable line of the copy."""

from odoo import Command
from odoo.tests import tagged

from .common import RATE, DualBookkeepingCommon


@tagged("post_install", "-at_install")
class TestReconcileLines(DualBookkeepingCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].sudo().set_param(
            "nv_dual_bookkeeping.auto_post_mirror", "True"
        )
        cls.partner_c = cls.env["res.partner"].create({"name": "Customer C"})
        # an account both books have (same code)
        cls.receivable = cls.company_data["default_account_receivable"]
        for partner in (cls.partner_a, cls.partner_b, cls.partner_c):
            partner.with_company(cls.company).property_account_receivable_id = cls.receivable

    def _opening(self):
        """Opening entry: A 100, B 50, C 30 on the receivable account."""
        lines = [
            Command.create({"name": p.name, "partner_id": p.id,
                            "account_id": self.receivable.id, "debit": amount})
            for p, amount in ((self.partner_a, 100.0), (self.partner_b, 50.0), (self.partner_c, 30.0))
        ]
        lines.append(Command.create({
            "name": "opening", "credit": 180.0,
            "account_id": self.company_data["default_account_revenue"].id}))
        move = self._env_for(self.accountant)["account.move"].create({
            "move_type": "entry", "date": "2026-01-10", "journal_id": self.misc_journal.id,
            "rate_main_second": RATE, "line_ids": lines,
        })
        move.action_post()
        return move

    def _line(self, move, partner):
        return move.line_ids.filtered(
            lambda l: l.partner_id == partner and l.account_id.account_type == "asset_receivable")

    def _match(self, opening, partner, amount):
        payment = self._payment(amount=amount, partner=partner)
        (self._line(opening, partner) | self._line(payment.move_id, partner)).reconcile()
        return payment

    def _mirror_pairs(self, mirror):
        partials = mirror.line_ids.matched_debit_ids | mirror.line_ids.matched_credit_ids
        return {(p.debit_move_id.partner_id.name, p.credit_move_id.partner_id.name) for p in partials}

    def test_payment_matched_with_its_customer_line(self):
        opening = self._opening()
        mirror = self._mirror(opening)
        self.assertTrue(mirror)
        self._match(opening, self.partner_c, 30.0)
        self._match(opening, self.partner_b, 50.0)

        self.assertEqual(self._mirror_pairs(mirror), {
            (self.partner_c.name, self.partner_c.name),
            (self.partner_b.name, self.partner_b.name),
        })
        self.assertEqual(self._line(mirror, self.partner_a).amount_residual, 100.0,
                         "the first customer's line stays open")
        self.assertTrue(self._line(mirror, self.partner_b).reconciled)
        self.assertTrue(self._line(mirror, self.partner_c).reconciled)

    def test_unreconcile_removes_the_right_copy(self):
        opening = self._opening()
        mirror = self._mirror(opening)
        payment_b = self._match(opening, self.partner_b, 50.0)
        self._match(opening, self.partner_c, 30.0)

        payment_b.move_id.line_ids.remove_move_reconcile()
        self.assertEqual(self._mirror_pairs(mirror), {(self.partner_c.name, self.partner_c.name)})
        self.assertEqual(self._line(mirror, self.partner_b).amount_residual, 50.0)

    def test_reversal_matched_on_cash_lines_too(self):
        """An entry and its reversal are matched on their cash lines in the
        operating company (Odoo's reversal): the same match in the Official
        Books (only customer / vendor lines were copied before)."""
        cash = self.company_data["default_journal_bank"].default_account_id
        self.assertEqual(cash.account_type, "asset_cash")
        move = self._env_for(self.accountant)["account.move"].create({
            "move_type": "entry", "date": "2026-01-10", "journal_id": self.misc_journal.id,
            "rate_main_second": RATE, "is_official": True,
            "line_ids": [
                Command.create({"name": "to cash", "account_id": cash.id, "debit": 140.16}),
                Command.create({"name": "from", "account_id": self.company_data["default_account_revenue"].id,
                                "credit": 140.16}),
            ],
        })
        move.action_post()
        reversal = move._reverse_moves([{"date": move.date}], cancel=True)
        main_cash = (move | reversal).line_ids.filtered(lambda l: l.account_id == cash)
        self.assertTrue(all(main_cash.mapped("reconciled")), "matched in the operating company")

        mirror_cash = (self._mirror(move) | self._mirror(reversal)).line_ids.filtered(
            lambda l: l.account_id.account_type == "asset_cash")
        self.assertEqual(len(mirror_cash), 2)
        self.assertTrue(all(mirror_cash.mapped("reconciled")), "and matched the same way in the Official Books")

    def test_rewrite_takes_the_source_due_account(self):
        """A bill whose mirror has another payable account (the partner's
        account differed in the official company): the rewrite gives the
        mirror the source's payable account (Odoo kept the mirror's old one)."""
        bill = self._invoice(move_type="in_invoice", post=True)
        mirror = self._mirror(bill)
        payable = bill.line_ids.filtered(lambda l: l.display_type == "payment_term").account_id
        other = self.env["account.account"].sudo().create({
            "name": "Old payable", "code": "401999", "account_type": "liability_payable",
            "reconcile": True, "company_ids": self.official.ids})
        mirror_term = mirror.line_ids.filtered(lambda l: l.display_type == "payment_term")
        self.env.cr.execute("UPDATE account_move_line SET account_id = %s WHERE id IN %s",
                            [other.id, tuple(mirror_term.ids)])
        mirror_term.invalidate_recordset(["account_id"])
        self.assertEqual(mirror_term.account_id, other)

        self.env["nv.sync.engine"].repair_mirror(bill, "rewrite")
        mirror = self._mirror(bill)
        term = mirror.line_ids.filtered(lambda l: l.display_type == "payment_term")
        self.assertEqual(term.account_id.with_company(self.official).code,
                         payable.with_company(self.company).code)
        self.assertEqual(mirror.state, "posted")

    def test_relink_repairs_wrong_copies(self):
        """A copy made by the old code (C's payment on A's line) is removed
        and C's payment is matched with C's line again."""
        opening = self._opening()
        mirror = self._mirror(opening)
        payment_c = self._match(opening, self.partner_c, 30.0)
        mirror_payment = self._mirror(payment_c.move_id)
        official_env = self.env(context=dict(self.env.context, allowed_company_ids=self.official.ids))
        # as the old code did it: undo the right copy, match with A's line
        (mirror.line_ids.matched_debit_ids | mirror.line_ids.matched_credit_ids).sudo().unlink()
        (self._line(mirror, self.partner_a) | self._line(mirror_payment, self.partner_c)).with_env(
            official_env).sudo().reconcile()
        self.assertEqual(self._mirror_pairs(mirror), {(self.partner_a.name, self.partner_c.name)})

        result = self.env["nv.sync.engine"].relink_mirror_reconciliations(opening)
        self.assertEqual(result[opening.name], (1, 1))
        self.assertEqual(self._mirror_pairs(mirror), {(self.partner_c.name, self.partner_c.name)})
        self.assertEqual(self._line(mirror, self.partner_a).amount_residual, 100.0)

        # nothing left to repair
        self.assertEqual(
            self.env["nv.sync.engine"].relink_mirror_reconciliations(opening)[opening.name], (0, 0))

    # ------------------------------------------------------------------
    # Matched amounts: the copy of a match is for exactly its amount
    # ------------------------------------------------------------------

    def _partial(self, debit_line, credit_line):
        return self.env["account.partial.reconcile"].sudo().search([
            ("debit_move_id", "=", debit_line.id), ("credit_move_id", "=", credit_line.id)])

    def _split_payments(self):
        """A's payment of 120 pays A's line (100) and 20 of B's line; B's
        payment of 30 pays the rest of B's line (as Stories' payments did on
        the opening entry)."""
        opening = self._opening()
        line_a, line_b = self._line(opening, self.partner_a), self._line(opening, self.partner_b)
        pay_1 = self._payment(amount=120.0, partner=self.partner_a)
        pay_2 = self._payment(amount=30.0, partner=self.partner_b)
        pay_1_line = self._line(pay_1.move_id, self.partner_a)
        pay_2_line = self._line(pay_2.move_id, self.partner_b)
        (line_a | pay_1_line).reconcile()
        (line_b | pay_1_line).reconcile()
        (line_b | pay_2_line).reconcile()
        self.assertEqual(self._partial(line_b, pay_1_line).amount, 20.0)
        self.assertEqual(self._partial(line_b, pay_2_line).amount, 30.0)
        return opening, pay_1, pay_2

    def _mirror_state(self, opening, pay_1, pay_2):
        mirror, m1, m2 = self._mirror(opening), self._mirror(pay_1.move_id), self._mirror(pay_2.move_id)
        m_a, m_b = self._line(mirror, self.partner_a), self._line(mirror, self.partner_b)
        m_1, m_2 = self._line(m1, self.partner_a), self._line(m2, self.partner_b)
        return {
            "A-1": self._partial(m_a, m_1).amount,
            "B-1": self._partial(m_b, m_1).amount,
            "B-2": self._partial(m_b, m_2).amount,
            "open B": m_b.amount_residual,
            "open 1": m_1.amount_residual,
            "open 2": m_2.amount_residual,
        }

    def test_partial_amounts_copied_exactly(self):
        opening, pay_1, pay_2 = self._split_payments()
        self.assertEqual(self._mirror_state(opening, pay_1, pay_2), {
            "A-1": 100.0, "B-1": 20.0, "B-2": 30.0, "open B": 0.0, "open 1": 0.0, "open 2": 0.0})

    def test_partial_amounts_copied_exactly_in_any_order(self):
        """The copies made again in another order (a resync): B's line is not
        paid in full by A's payment (it was: B's payment then found nothing)."""
        opening, pay_1, pay_2 = self._split_payments()
        mirror = self._mirror(opening)
        (mirror.line_ids.matched_debit_ids | mirror.line_ids.matched_credit_ids).sudo().unlink()

        engine = self.env["nv.sync.engine"].sudo()
        line_a, line_b = self._line(opening, self.partner_a), self._line(opening, self.partner_b)
        pay_1_line = self._line(pay_1.move_id, self.partner_a)
        pay_2_line = self._line(pay_2.move_id, self.partner_b)
        for debit, credit, payment in ((line_b, pay_1_line, pay_1), (line_a, pay_1_line, pay_1),
                                       (line_b, pay_2_line, pay_2)):
            engine._reconcile_mirror_lines(
                mirror, self._mirror(payment.move_id), self.official,
                source_debit_line=debit, source_credit_line=credit,
                source_partial=self._partial(debit, credit))

        self.assertEqual(self._mirror_state(opening, pay_1, pay_2), {
            "A-1": 100.0, "B-1": 20.0, "B-2": 30.0, "open B": 0.0, "open 1": 0.0, "open 2": 0.0})
        self.assertEqual(self.env["nv.mirror.checker"].compare(pay_1.move_id), [])

    def test_check_reports_a_different_matched_amount(self):
        """Copies made by the old code (as much as possible): Compare with
        Mirror reports the amount, though the same documents are matched."""
        opening, pay_1, pay_2 = self._split_payments()
        mirror = self._mirror(opening)
        (mirror.line_ids.matched_debit_ids | mirror.line_ids.matched_credit_ids).sudo().unlink()
        official_env = self.env(context=dict(self.env.context, allowed_company_ids=self.official.ids))
        m_a, m_b = self._line(mirror, self.partner_a), self._line(mirror, self.partner_b)
        m_1 = self._line(self._mirror(pay_1.move_id), self.partner_a)
        (m_b | m_1).with_env(official_env).sudo().reconcile()  # 50 instead of 20
        (m_a | m_1).with_env(official_env).sudo().reconcile()  # the 70 left
        self.assertEqual(self._partial(m_b, m_1).amount, 50.0)

        diffs = self.env["nv.mirror.checker"].compare(pay_1.move_id)
        self.assertIn(("reconciliation", "amount"), [(d["group"], d["key"]) for d in diffs])
        fix, _reason = self.env["nv.mirror.checker"].classify(pay_1.move_id, diffs)
        self.assertEqual(fix, "matches")

    def test_fix_matches_redoes_the_amounts(self):
        """Fix Matches on the payment whose copy took too much: its matches
        and those of the entry it freed (B's payment) are copied again for
        the matched amounts; nothing else differs."""
        opening, pay_1, pay_2 = self._split_payments()
        mirror = self._mirror(opening)
        (mirror.line_ids.matched_debit_ids | mirror.line_ids.matched_credit_ids).sudo().unlink()
        official_env = self.env(context=dict(self.env.context, allowed_company_ids=self.official.ids))
        m_a, m_b = self._line(mirror, self.partner_a), self._line(mirror, self.partner_b)
        m_1 = self._line(self._mirror(pay_1.move_id), self.partner_a)
        (m_b | m_1).with_env(official_env).sudo().reconcile()  # 50 instead of 20
        (m_a | m_1).with_env(official_env).sudo().reconcile()  # the 70 left

        results = self.env["nv.sync.engine"].sudo().repair_match_amounts(pay_1.move_id)
        self.assertEqual(results[pay_1.move_id.id]["not_copied"], [])
        self.assertEqual(self._mirror_state(opening, pay_1, pay_2), {
            "A-1": 100.0, "B-1": 20.0, "B-2": 30.0, "open B": 0.0, "open 1": 0.0, "open 2": 0.0})
        checker = self.env["nv.mirror.checker"]
        for move in (opening, pay_1.move_id, pay_2.move_id):
            self.assertEqual(checker.compare(move), [], move.name)
