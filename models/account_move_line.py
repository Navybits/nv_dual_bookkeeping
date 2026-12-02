from odoo import api, models


class AccountMoveLine(models.Model):
    _inherit = 'account.move.line'

    def write(self, vals):
        """EXTENDS account: the analytic distribution and the due date of a
        line can be edited on a posted entry (e.g. from Journal Items); the
        mirror is updated, as nothing is reposted."""
        result = super().write(vals)
        if {'analytic_distribution', 'date_maturity'} & set(vals):
            self.env['nv.sync.engine'].sync_posted_edits(
                self.move_id.filtered(lambda m: m.state == 'posted' and not m.is_mirror))
        return result

    @api.model
    def _prepare_reconciliation_single_partial(self, debit_values, credit_values, shadowed_aml_values=None):
        """EXTENDS account: when the sync engine copies a match of the
        operating company to the Official Books (context
        nv_mirror_partial_cap), match exactly the amount matched there,
        never more. Odoo matches as much as both lines have open: a payment
        that paid part of a line in the operating company could pay the whole
        copy of it, leaving nothing for the copies of its other matches.
        Whether a line is fully reconciled is still decided by Odoo from the
        lines' real open amounts. Only the two copied lines are capped (not
        e.g. an exchange difference matched within the same call)."""
        cap = self.env.context.get('nv_mirror_partial_cap')
        if cap and debit_values['aml'].id == cap['debit_line_id'] \
                and credit_values['aml'].id == cap['credit_line_id']:
            debit_values = dict(
                debit_values,
                amount_residual=min(debit_values['amount_residual'], cap['amount']),
                amount_residual_currency=min(
                    debit_values['amount_residual_currency'], cap['debit_amount_currency']),
            )
            credit_values = dict(
                credit_values,
                amount_residual=max(credit_values['amount_residual'], -cap['amount']),
                amount_residual_currency=max(
                    credit_values['amount_residual_currency'], -cap['credit_amount_currency']),
            )
        return super()._prepare_reconciliation_single_partial(
            debit_values, credit_values, shadowed_aml_values=shadowed_aml_values)
