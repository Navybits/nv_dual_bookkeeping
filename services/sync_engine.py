import logging
from odoo import Command, api, fields, models, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

RECONCILABLE_TYPES = ('asset_receivable', 'liability_payable')


class NvSyncEngine(models.AbstractModel):
    """
    Dual Bookkeeping Sync Engine.

    Responsibilities:
    1. Mirror posted Official journal entries / invoices / payments from the
       main operating company into the Official Books company, and keep the
       mirror in step with its source's life-cycle: reset, re-post, cancel,
       delete (D2). The source points to its mirror (nv_mirror_move_id).
    2. Mirror payment–invoice reconciliations so that the official books stay
       fully reconciled automatically.

    All public entry points are NON-BLOCKING: each step runs in a savepoint,
    exceptions are caught, logged to nv.sync.log, and reported via bus
    notification — they never propagate to the user during normal posting or
    reconciliation. Only a change refused because the mirror's period is
    locked in the Official Books company raises, before anything happens.
    """

    _name = 'nv.sync.engine'
    _description = 'NV Dual Bookkeeping Sync Engine'

    # =========================================================================
    # Public entry points — move sync
    # =========================================================================

    @api.model
    def sync_move(self, source_move, triggered_by='auto'):
        """
        Create or update the mirror of a posted Official transaction.

        Uses a database SAVEPOINT (_run_step) so that any DB-level error inside
        the sync (constraint violation, duplicate key, etc.) only rolls back the
        sync work — never the caller's transaction (e.g. the payment posting that
        triggered us).  Without a savepoint a DB error would mark the whole
        PostgreSQL transaction as aborted, causing every subsequent SQL command
        in the same request to fail with InFailedSqlTransaction.
        """
        if not (
            source_move.is_official
            and not source_move.is_mirror
            and source_move.state == 'posted'
            and source_move.company_id.official_company_id
            # exchange difference entries are never mirrored: the official
            # company makes its own when it reconciles the mirrors (a copy
            # counted the difference twice, and copied the differences of
            # Non-Official invoices)
            and not source_move._nv_is_exchange_entry()
        ):
            return None
        operation = 'update' if source_move.sudo().nv_mirror_move_id else 'create'
        return self._run_step(
            source_move,
            operation,
            lambda: self._do_sync(source_move),
            triggered_by=triggered_by,
        )

    @api.model
    def sync_payment_memo(self, source_payments):
        """The memo of a posted payment, edited without a reset to draft,
        copied to its mirror payment (non-blocking, like the sync on post)."""
        for payment in source_payments:
            mirror_payment = payment.move_id.sudo().nv_mirror_move_id.origin_payment_id
            if not mirror_payment or mirror_payment.memo == payment.memo:
                continue
            try:
                with self.env.cr.savepoint():
                    mirror_payment.with_company(mirror_payment.company_id).write(
                        {'memo': payment.memo})
            except Exception as e:
                _logger.error(
                    "nv_dual_bookkeeping: memo of %s not copied to its mirror: %s",
                    payment.move_id.name, e,
                )

    @api.model
    def sync_posted_edits(self, source_moves):
        """Fields Odoo lets the user edit on a posted invoice or entry, without
        a reset to draft (so nothing is reposted), copied to its up-to-date
        mirror: the due date of an invoice without payment term, the analytic
        distribution of its lines, the due date of an entry's lines.
        Non-blocking: a failure (e.g. a missing analytic account, a locked
        period) is logged as an update error."""
        for source in source_moves:
            source_sudo = source.sudo()
            mirror = source_sudo.nv_mirror_move_id
            if (
                source.state != 'posted' or source.is_mirror or source.origin_payment_id
                or not mirror or source_sudo.nv_mirror_outdated or mirror.state == 'cancel'
            ):
                continue
            official_co = mirror.company_id
            # no chatter trace on the mirror for these edits
            mirror = mirror.with_env(self._mirror_env(official_co)).with_context(
                tracking_disable=True, mail_notrack=True)
            try:
                move_vals, line_vals = self._posted_edit_vals(source, mirror, official_co)
            except Exception as e:
                # e.g. an analytic account missing in the official company
                _logger.error("nv_dual_bookkeeping: update of %s failed: %s", source.name, e)
                self._log(source, 'update', 'error', 'auto', target=mirror, error=str(e))
                self._notify_sync_failure(source.name, str(e))
                continue
            if not move_vals and not line_vals:
                continue

            def step(mirror=mirror, move_vals=move_vals, line_vals=line_vals):
                if move_vals:
                    mirror.write(move_vals)
                for line, vals in line_vals:
                    line.write(vals)
                return mirror
            self._run_step(source, 'update', step, target=mirror)

    def _posted_edit_vals(self, source, mirror, official_co):
        """(mirror move values, [(mirror line, values)]) bringing the mirror in
        line with the edits of its posted source. The lines are paired in
        creation order (the mirror's lines were created from the source's in
        that order) and only while their accounts still correspond."""
        move_vals = {}
        # the reference (Bill Reference) can be edited on a posted document
        if (source.ref or False) != (mirror.ref or False):
            move_vals['ref'] = source.ref
        if source.is_invoice(include_receipts=True):
            if (
                not source.invoice_payment_term_id
                and source.invoice_date_due != mirror.invoice_date_due
            ):
                move_vals['invoice_date_due'] = source.invoice_date_due
            source_lines = source.invoice_line_ids
            mirror_lines = mirror.invoice_line_ids
        else:
            source_lines = source.line_ids
            mirror_lines = mirror.line_ids
        source_lines = source_lines.sorted('id')
        mirror_lines = mirror_lines.sorted('id')
        if len(source_lines) != len(mirror_lines):
            return move_vals, []
        line_vals = []
        for line, mirror_line in zip(source_lines, mirror_lines):
            if line.display_type in ('line_section', 'line_subsection', 'line_note'):
                continue
            if self._get_mirror_account(line.account_id, official_co) != mirror_line.account_id:
                return move_vals, []
            vals = {}
            distribution = self._map_analytic_distribution(
                line.analytic_distribution, official_co) if line.analytic_distribution else False
            if (distribution or False) != (mirror_line.analytic_distribution or False):
                vals['analytic_distribution'] = distribution
            if not source.is_invoice(include_receipts=True) and line.date_maturity != mirror_line.date_maturity:
                vals['date_maturity'] = line.date_maturity
            if vals:
                line_vals.append((mirror_line, vals))
        if source.is_invoice(include_receipts=True) and not source.invoice_payment_term_id:
            # the due date of the receivable/payable line(s), set from the
            # header's due date when the document has no payment term
            source_terms = source.line_ids.filtered(lambda l: l.display_type == 'payment_term').sorted('id')
            mirror_terms = mirror.line_ids.filtered(lambda l: l.display_type == 'payment_term').sorted('id')
            if len(source_terms) == len(mirror_terms):
                line_vals += [
                    (mirror_line, {'date_maturity': line.date_maturity})
                    for line, mirror_line in zip(source_terms, mirror_terms)
                    if line.date_maturity != mirror_line.date_maturity
                ]
        return move_vals, line_vals

    @api.model
    def check_mirror_locks(self, source_moves, action):
        """D2: refuse a change of these sources before it happens when the
        period of their posted mirror is locked in the Official Books company
        (the lock dates the current user is subject to)."""
        for source in source_moves:
            mirror = source.sudo().nv_mirror_move_id
            if mirror.state != 'posted':
                continue
            company = mirror.company_id
            violated = company._get_violated_lock_dates(
                mirror.date,
                bool(mirror.line_ids.tax_ids or mirror.line_ids.tax_line_id),
                mirror.journal_id,
            )
            if violated:
                raise UserError(_(
                    "%(document)s cannot be %(action)s: its mirror in the Official "
                    "Books company %(company)s is in a locked period (%(locks)s)."
                ) % {
                    'document': source.name,
                    'action': action,
                    'company': company.name,
                    'locks': company._format_lock_dates(violated),
                })

    @api.model
    def check_mirrors_deletable(self, source_moves):
        """D2: a draft source can be deleted with its mirror only when the
        mirror is not posted (it was reset with the source)."""
        self.check_mirror_locks(source_moves, _("deleted"))
        for source in source_moves:
            mirror = source.sudo().nv_mirror_move_id
            if mirror.state == 'posted':
                raise UserError(_(
                    "%(document)s cannot be deleted: its mirror %(mirror)s in "
                    "%(company)s is posted. Sync %(document)s again or reset the "
                    "mirror to draft first."
                ) % {
                    'document': source.name,
                    'mirror': mirror.name,
                    'company': mirror.company_id.name,
                })

    @api.model
    def reset_mirrors(self, source_moves):
        """D2: a source reset to draft resets its posted (or cancelled) mirror
        to draft, without its reconciliations; a draft mirror is kept. The
        mirror is rewritten when the source is posted again."""
        for source in source_moves:
            self._run_step(source, 'reset', lambda source=source: self._reset(source))

    @api.model
    def cancel_mirrors(self, source_moves):
        """D2: a cancelled source cancels its mirror."""
        for source in source_moves:
            self._run_step(source, 'cancel', lambda source=source: self._cancel(source))

    @api.model
    def delete_mirrors(self, deleted):
        """D2: the mirrors of deleted draft sources are deleted.

        :param deleted: list of (source name, source company, mirror), read
            before the sources were deleted.
        """
        for source_ref, source_company, mirror in deleted:
            self._run_step(
                self.env['account.move'],
                'delete',
                lambda mirror=mirror: self._delete(mirror),
                source_ref=source_ref,
                source_company=source_company,
                target=mirror,
            )

    # =========================================================================
    # Public entry points — reconciliation sync
    # =========================================================================

    @api.model
    def sync_reconcile(self, partial_reconcile):
        """
        Mirror a reconciliation from the main company to the official company.
        Called from account.partial.reconcile.create().  Non-blocking.
        Run as superuser: the user who matches in the operating company may
        not be allowed in the official company.
        """
        try:
            self.sudo()._do_reconcile_sync(partial_reconcile.sudo())
        except Exception as e:
            _logger.error(
                "nv_dual_bookkeeping: Reconcile sync failed for partial id=%s: %s",
                partial_reconcile.id, str(e),
            )

    @api.model
    def sync_unreconcile(self, partial_reconcile):
        """
        Remove the mirror reconciliation when the source is unreconciled.
        Called from account.partial.reconcile.unlink().  Non-blocking.
        Run as superuser: the user who unmatches in the operating company may
        not be allowed in the official company (the copy stayed matched).
        """
        try:
            self.sudo()._do_reconcile_unsync(partial_reconcile.sudo())
        except Exception as e:
            _logger.error(
                "nv_dual_bookkeeping: Reconcile unsync failed for partial id=%s: %s",
                partial_reconcile.id, str(e),
            )

    # =========================================================================
    # Steps and logs
    # =========================================================================

    def _run_step(self, source, operation, step, triggered_by='auto',
                  source_ref=None, source_company=None, target=None):
        """Run one step in a savepoint and log it (nv.sync.log, with its
        operation). Returns the step's result (the mirror) or None when it
        failed."""
        source_ref = source_ref or source.name
        source_company = source_company or source.company_id
        try:
            with self.env.cr.savepoint():
                result = step()
        except Exception as e:
            _logger.error(
                "nv_dual_bookkeeping: %s of %s failed: %s",
                operation, source_ref, str(e),
            )
            self._log(
                source, operation, 'error', triggered_by,
                target=target, error=str(e),
                source_ref=source_ref, source_company=source_company,
            )
            self._notify_sync_failure(source_ref, str(e))
            return None
        self._log(
            source, operation, 'synced', triggered_by,
            target=result if isinstance(result, models.BaseModel) else target,
            source_ref=source_ref, source_company=source_company,
        )
        return result

    def _log(self, source, operation, state, triggered_by, target=None,
             error=None, source_ref=None, source_company=None):
        """Write the log in a fresh savepoint so the log write itself cannot be
        affected by the aborted state of a previous savepoint."""
        source_company = source_company or source.company_id
        try:
            with self.env.cr.savepoint():
                self.env['nv.sync.log'].sudo().create({
                    'source_move_id': source.id,
                    'source_ref': source_ref or source.name,
                    'target_move_id': target.exists().id if target else False,
                    'source_company_id': source_company.id,
                    'target_company_id': source_company.official_company_id.id or False,
                    'sync_date': fields.Datetime.now(),
                    'operation': operation,
                    'sync_state': state,
                    'error_message': error or False,
                    'triggered_by': triggered_by,
                })
        except Exception:
            _logger.exception("nv_dual_bookkeeping: could not write the sync log")

    # =========================================================================
    # Core move-sync logic
    # =========================================================================

    def _do_sync(self, source_move):
        """Core sync — separated from the savepoint wrapper for clean tracebacks.

        D2: the source's mirror link replaces the "synced" log search: an
        up-to-date mirror is left as it is (a manual retry), a mirror marked
        outdated (the source was reset to draft) is rewritten in place,
        otherwise a mirror is created."""
        official_co = source_move.company_id.official_company_id

        # ------------------------------------------------------------------
        # Validate journal mapping
        # ------------------------------------------------------------------
        # Use sudo() so the multi-company record rule does not block reading
        # the official company's journal when the current user only has the
        # main company in their allowed_company_ids context.
        official_journal = source_move.journal_id.sudo().official_journal_id
        if not official_journal:
            raise UserError(_(
                "Journal '%(journal)s' has no Official Company Journal mapped.\n\n"
                "Please use Accounting > Dual Bookkeeping > Link Official Journals "
                "to link each journal in '%(company)s' to its counterpart in '%(official)s'."
            ) % {
                'journal': source_move.journal_id.name,
                'company': source_move.company_id.name,
                'official': official_co.name,
            })

        source_sudo = source_move.sudo()
        mirror_move = source_sudo.nv_mirror_move_id
        # a posted source whose mirror was left in draft without being marked
        # outdated (e.g. both were drafts) is rewritten and posted, not skipped
        stale_draft = (
            mirror_move and source_move.state == 'posted' and mirror_move.state == 'draft'
            and (source_move.origin_payment_id or self._auto_post_enabled())
        )
        if mirror_move and not source_sudo.nv_mirror_outdated and not stale_draft:
            # up to date (a manual retry): only its reconciliations follow
            self._sync_existing_reconciliations(source_move, mirror_move, official_co)
            return mirror_move

        # ------------------------------------------------------------------
        # Create or rewrite the mirror — payment or plain journal entry
        # ------------------------------------------------------------------
        if mirror_move and mirror_move.origin_payment_id:
            mirror_move = self._update_mirror_payment(
                source_move, mirror_move, official_co, official_journal)
        elif mirror_move:
            mirror_move = self._update_mirror_entry(
                source_move, mirror_move, official_co, official_journal)
        elif source_move.origin_payment_id:
            mirror_move = self._create_mirror_payment(source_move, official_co, official_journal)
        else:
            mirror_move = self._create_mirror_entry(source_move, official_co, official_journal)
        self._align_term_accounts(source_move, mirror_move, official_co)
        self._align_tax_lines(source_move, mirror_move, official_co)
        source_sudo.write({'nv_mirror_move_id': mirror_move.id, 'nv_mirror_outdated': False})
        self._link_deferrals(source_move, mirror_move)
        self._post_mirror(mirror_move)

        # ------------------------------------------------------------------
        # After syncing, check for existing reconciliations to mirror
        # ------------------------------------------------------------------
        self._sync_existing_reconciliations(source_move, mirror_move, official_co)

        return mirror_move

    def _link_deferrals(self, source_move, mirror_move):
        """Deferral entries (account_accountant): the mirror of a deferral
        entry is linked to the mirror of its invoice / bill, and a mirror
        invoice to the mirrors of its source's deferral entries (Odoo posts
        them before the invoice is mirrored) - as in Main."""
        if 'deferred_original_move_ids' not in source_move._fields:
            return
        source = source_move.sudo()
        mirror = mirror_move.sudo()
        originals = source.deferred_original_move_ids.nv_mirror_move_id
        if originals and originals != mirror.deferred_original_move_ids:
            mirror.deferred_original_move_ids = [Command.set(originals.ids)]
        deferrals = source.deferred_move_ids.nv_mirror_move_id - mirror.deferred_move_ids
        if deferrals:
            mirror.deferred_move_ids = [Command.link(move.id) for move in deferrals]

    def _mirror_env(self, official_co):
        """The environment the mirrors are written in: sudo (the user may have
        no access to the official company), the official company."""
        return self.env(
            su=True,
            context=dict(self.env.context, allowed_company_ids=official_co.ids),
        )

    def _align_term_accounts(self, source_move, mirror_move, official_co):
        """Invoices / bills: the receivable / payable (due) lines of the mirror
        take the account of the source's due lines (same code). Odoo computes
        that account itself, first from the account the move's due lines
        already had: a rewritten mirror kept its old account, and a new mirror
        took the partner's account in the official company, which can differ
        from the operating company's."""
        if not source_move.is_invoice(include_receipts=True) or mirror_move.state != 'draft':
            return
        accounts = source_move.line_ids.filtered(lambda l: l.display_type == 'payment_term').account_id
        if len(accounts) != 1:
            return
        target = self._get_mirror_account(accounts, official_co)
        terms = mirror_move.line_ids.filtered(
            lambda l: l.display_type == 'payment_term' and l.account_id != target)
        if terms:
            terms.with_context(skip_invoice_sync=True).write({'account_id': target.id})

    def _align_tax_lines(self, source_move, mirror_move, official_co):
        """Invoices / bills: the tax lines and the due (receivable / payable)
        lines of the mirror take the amounts of the source's: balance, amount
        in currency and second currency amount. The mirror is built from the
        invoice lines and Odoo computes its taxes: a tax edited by hand on the
        source (e.g. a bill's VAT set to the supplier's 12.00 instead of the
        computed 12.14, in the Debit / second currency columns) was computed
        again in the mirror, so its total and its payable line differed.

        The product lines are the same, so copying both kinds of lines keeps
        the mirror balanced, as its source is. Written without the invoice
        sync (it would compute them again). Only when the tax lines pair one
        to one (same tax, same account code) and the due lines are as many;
        otherwise the mirror keeps the amounts Odoo computed."""
        if not source_move.is_invoice(include_receipts=True) or mirror_move.state != 'draft':
            return
        source = source_move.sudo()

        def key(line, tax):
            return (tax.name, round(tax.amount, 4), tax.amount_type,
                    line.account_id.with_company(line.company_id).code)

        source_taxes = source.line_ids.filtered('tax_repartition_line_id')
        mirror_taxes = mirror_move.line_ids.filtered('tax_repartition_line_id')
        if not source_taxes or len(source_taxes) != len(mirror_taxes):
            return
        mirror_by_key = {}
        for line in mirror_taxes:
            mirror_by_key.setdefault(key(line, line.tax_line_id), []).append(line)
        pairs = []
        for line in source_taxes:
            tax = self._get_mirror_taxes(line.tax_line_id, official_co)
            candidates = mirror_by_key.get(key(line, tax), [])
            if len(candidates) != 1:
                return
            pairs.append((line, candidates[0]))
        if len({mirror_line.id for __, mirror_line in pairs}) != len(pairs):
            return
        order = lambda l: (l.date_maturity or fields.Date.today(), l.id)  # noqa: E731
        source_terms = source.line_ids.filtered(lambda l: l.display_type == 'payment_term').sorted(order)
        mirror_terms = mirror_move.line_ids.filtered(lambda l: l.display_type == 'payment_term').sorted(order)
        if len(source_terms) != len(mirror_terms):
            return
        pairs += list(zip(source_terms, mirror_terms))

        names = ['balance', 'amount_currency']
        if 'second_currency_amount' in source.line_ids._fields:
            names.append('second_currency_amount')
        currency = official_co.currency_id
        changes = []
        for source_line, mirror_line in pairs:
            vals = {name: source_line[name] for name in names
                    if currency.compare_amounts(source_line[name], mirror_line[name])}
            if vals:
                changes.append((mirror_line, vals))
        if not changes or not any(
                currency.compare_amounts(s[n], m[n]) for s, m in pairs[:len(source_taxes)] for n in names):
            return  # the taxes are the same: nothing was edited by hand
        mirror_move.with_context(skip_invoice_sync=True, check_move_validity=False).write({
            'line_ids': [Command.update(line.id, vals) for line, vals in changes],
        })
        _logger.info(
            "nv_dual_bookkeeping: tax amounts of %s (edited by hand) copied to its mirror.",
            source_move.name)

    def _post_mirror(self, mirror_move):
        """Payment mirrors are always posted; other mirrors when "Auto-post
        mirrored transactions" is on (off by default: drafts for review)."""
        if mirror_move.state != 'draft':
            return
        if mirror_move.origin_payment_id:
            mirror_move.origin_payment_id.action_post()
            return
        if self._auto_post_enabled():
            mirror_move.action_post()
            _logger.info("nv_dual_bookkeeping: Mirror entry %s auto-posted.", mirror_move.name)

    def _auto_post_enabled(self):
        return self.env['ir.config_parameter'].sudo().get_param(
            'nv_dual_bookkeeping.auto_post_mirror', 'False'
        ).strip().lower() in ('true', '1')

    # =========================================================================
    # Mirror creation / rewrite — plain entry / invoice
    # =========================================================================

    def _mirror_move_vals(self, source_move, official_co):
        """
        Header and lines of the mirror of an invoice or an entry, shared by its
        creation and its rewrite (D2).

        Strategy differs by move_type because Odoo 19's invoice machinery
        hard-sets balance=0 on invoice lines via _compute_balance (precompute=True).
        Any attempt to write raw debit/credit on invoice-type lines is overridden
        by that precompute, causing "The entry is not balanced."

        INVOICE / BILL / CREDIT NOTE / REFUND (move_type != 'entry'):
          invoice_line_ids containing price+quantity+remapped taxes.
          Odoo computes tax lines and the receivable/payable line from scratch —
          identical to what happens when a user creates a draft invoice. Amounts
          match the source as long as tax rates are the same in both companies
          (which they must be for legal mirroring, D6).

        PLAIN JOURNAL ENTRY (move_type == 'entry'):
          all lines with explicit balance + skip_invoice_sync=True.
          _compute_balance does NOT reset balance to 0 for non-invoice moves, so
          the raw values persist and the entry is balanced.
        """
        mirror_partner = self._map_partner(source_move.partner_id, official_co)
        vals = {
            'date': source_move.date,
            'partner_id': mirror_partner.id if mirror_partner else False,
            'currency_id': source_move.currency_id.id,
            'ref': source_move.ref or False,
            'narration': source_move.narration or False,
            'is_mirror': True,
            'is_official': True,
            'is_official_set': True,
            'source_move_ref': source_move.name,
            # ── nv_double_currencies move fields ─────────────────────
            # rate_main_second: drives second_currency_amount on all
            # invoice lines via _sync_invoice; must match source so the
            # totals are identical and the second_currency_total==0 check
            # in nv_double_currencies._post() passes.
            'rate_main_second': source_move.rate_main_second,
            'set_manual_vat_rate': source_move.set_manual_vat_rate,
            'manual_rate_vat': source_move.manual_rate_vat,
        }
        if source_move.move_type != 'entry':
            # ── Invoice / bill / credit note / refund ────────────────────────
            invoice_line_vals = []
            for line in source_move.invoice_line_ids:
                if line.display_type in ('line_section', 'line_note'):
                    invoice_line_vals.append(Command.create({
                        'display_type': line.display_type,
                        'name': line.name or '',
                        'sequence': line.sequence,
                    }))
                    continue
                mirror_account = self._get_mirror_account(line.account_id, official_co)
                mirror_taxes = self._get_mirror_taxes(line.tax_ids, official_co)
                mp = self._map_partner(line.partner_id, official_co) if line.partner_id else None
                invoice_line_vals.append(Command.create({
                    'account_id': mirror_account.id,
                    'name': line.name or '',
                    'quantity': line.quantity,
                    'product_uom_id': line.product_uom_id.id,
                    'price_unit': line.price_unit,
                    'discount': line.discount,
                    'tax_ids': [Command.set(mirror_taxes.ids)],
                    'partner_id': mp.id if mp else False,
                    'display_type': line.display_type,
                    'sequence': line.sequence,
                    **self._mirror_line_extra_vals(line, official_co),
                }))
            # The payment term is always set (False included): left out, the
            # mirror took the official partner's default term, whose dates
            # overrode the source's due date and its change on repost.
            payment_term = self._map_payment_term(source_move.invoice_payment_term_id, official_co)
            vals.update({
                'invoice_date': source_move.invoice_date or source_move.date,
                'invoice_payment_term_id': payment_term.id,
                'invoice_date_due': source_move.invoice_date_due,
                'fiscal_position_id': False,  # avoid tax remapping by fiscal position
                'payment_reference': source_move.payment_reference,
                'invoice_line_ids': invoice_line_vals,
            })
        else:
            # ── Plain journal entry ──────────────────────────────────────────
            line_vals = []
            for line in source_move.line_ids:
                mirror_account = self._get_mirror_account(line.account_id, official_co)
                mp = self._map_partner(line.partner_id, official_co) if line.partner_id else None
                line_vals.append(Command.create({
                    'account_id': mirror_account.id,
                    'name': line.name or '',
                    'balance': line.balance,
                    'amount_currency': line.amount_currency,
                    'currency_id': line.currency_id.id,
                    'partner_id': mp.id if mp else False,
                    'display_type': line.display_type,
                    'date_maturity': line.date_maturity,
                    # ── nv_double_currencies line fields ─────────────────────
                    # second_currency_amount / rate_main_second_line: copied
                    # directly from source so second_currency_total sums to 0
                    # (passing nv_double_currencies._post() balance check) and
                    # amount_currency == second_currency_amount for second-
                    # currency lines (passing the discrepancy check).
                    'second_currency_amount': line.second_currency_amount,
                    'rate_main_second_line': line.rate_main_second_line,
                    'receivable_payable_line': line.receivable_payable_line,
                    **self._mirror_line_extra_vals(line, official_co),
                }))
            vals['line_ids'] = line_vals
        return vals

    def _mirror_line_extra_vals(self, line, official_co):
        """Line values every mirror line carries over: its analytic
        distribution (mapped to the official company) and its deferral period
        (account_accountant: the official company generates the deferral
        entries of the mirror when it posts it, by its own deferral settings)."""
        vals = {}
        if line.analytic_distribution:
            vals['analytic_distribution'] = self._map_analytic_distribution(
                line.analytic_distribution, official_co)
        for name in ('deferred_start_date', 'deferred_end_date'):
            if name in line._fields and line[name]:
                vals[name] = line[name]
        return vals

    def _create_mirror_entry(self, source_move, official_co, official_journal):
        """Create a mirror account.move in the official company (draft; posted
        by _post_mirror)."""
        vals = self._mirror_move_vals(source_move, official_co)
        vals.update({
            'move_type': source_move.move_type,
            'journal_id': official_journal.id,
            'company_id': official_co.id,
        })
        mirror_move = (
            self._mirror_env(official_co)['account.move']
            .with_context(skip_invoice_sync=source_move.move_type == 'entry')
            .create(vals)
        )
        _logger.info(
            "nv_dual_bookkeeping: Mirror %s created in '%s' for source %s.",
            source_move.move_type, official_co.name, source_move.name,
        )
        return mirror_move

    def _update_mirror_entry(self, source_move, mirror_move, official_co, official_journal):
        """D2: the mirror of a re-posted source is rewritten in place: its lines
        are replaced, its header and rates updated, its number kept (or set to
        the source's new number)."""
        mirror_move = mirror_move.with_env(self._mirror_env(official_co))
        self._reset_mirror_move(mirror_move)
        vals = self._mirror_move_vals(source_move, official_co)
        line_field = 'invoice_line_ids' if 'invoice_line_ids' in vals else 'line_ids'
        vals[line_field] = [
            Command.delete(line.id) for line in mirror_move[line_field]
        ] + vals[line_field]
        if mirror_move.name not in (source_move.name, '/', False):
            vals['name'] = source_move.name
        is_invoice = source_move.move_type != 'entry'
        mirror_move.with_context(
            skip_invoice_sync=not is_invoice, check_move_validity=False
        ).write(vals)
        _logger.info(
            "nv_dual_bookkeeping: Mirror of %s rewritten in '%s'.",
            source_move.name, official_co.name,
        )
        return mirror_move

    # =========================================================================
    # Mirror creation / rewrite — payment
    # =========================================================================

    def _mirror_payment_vals(self, source_move, official_co, official_journal):
        """
        Values of a mirror account.payment in the official company, shared by
        its creation and its rewrite (D2).

        create() is used instead of copy() to avoid cross-company account leakage:
        copy() carries over stored computed account fields (destination_account_id,
        outstanding_account_id, etc.) from the source payment before Odoo's computes
        can rerun for the new company, triggering Odoo's check_company constraint.
        With create() all account fields are computed fresh in the official company
        context from the journal and partner — no cross-company contamination.

        is_mirror and source_move_ref are set on the payment itself; our
        account.payment.action_post() override forwards them to move_id in a
        single write before calling super(), so _set_next_sequence() sees
        is_mirror=True and reuses the source name without consuming a new slot.
        """
        source_payment = source_move.origin_payment_id
        mirror_partner = self._map_partner(source_payment.partner_id, official_co)

        # payment_method_line_id must be supplied explicitly — Odoo does not
        # auto-select it on create() when journal_id is set programmatically.
        # The matching line, not the journal's first one: a "Manual Payment
        # LBP" source must not become "Manual Payment USD" (another outstanding
        # account) in the official books.
        official_journal_sudo = official_journal.sudo().with_company(official_co)
        method_line = self._map_payment_method_line(
            source_payment.payment_method_line_id,
            official_journal_sudo,
            source_payment.payment_type,
        )

        vals = {
            'payment_type': source_payment.payment_type,
            'partner_type': source_payment.partner_type,
            'partner_id': mirror_partner.id if mirror_partner else False,
            'amount': source_payment.amount,
            'currency_id': source_payment.currency_id.id,
            'date': source_payment.date,
            'memo': source_payment.memo or False,
            'is_official': True,
            'is_official_set': True,
            'is_mirror': True,
            'source_move_ref': source_move.name,
            # ── nv_double_currencies fields ───────────────────────────────────
            # rate_main_second / source_currency_id: control currency conversion
            # and which _prepare_move_line_default_vals branch runs (direct vs
            # standard). Must match the source so amounts are identical.
            'rate_main_second': source_payment.rate_main_second,
            'source_currency_id': source_payment.source_currency_id.id if source_payment.source_currency_id else False,
            # partner_amount / partner_currency_id: used by
            # _prepare_move_line_default_vals_direct() to build the counterpart
            # line amount.  Without these, the line balance would be 0.
            'partner_amount': source_payment.partner_amount,
            'partner_currency_id': source_payment.partner_currency_id.id if source_payment.partner_currency_id else False,
            # rate_main_transaction: fallback rate for non-standard currencies
            'rate_main_transaction': source_payment.rate_main_transaction,
            # is_vat_payment / invoice_rate: affect rate selection in get_vat_rate()
            'is_vat_payment': source_payment.is_vat_payment,
            'invoice_rate': source_payment.invoice_rate,
            # bank_fees_amount intentionally NOT synced: bank charges are
            # incurred at the source company's bank — not in the official books.
            'partner_bank_id': self._map_partner_bank(
                source_payment.partner_bank_id, mirror_partner, official_co).id or False,
        }
        if method_line:
            vals['payment_method_line_id'] = method_line.id
        # Optional fields of other modules, copied when the payment has them:
        # nv_double_currencies (advance payment, manual VAT rate) and e.g.
        # nv_pr_prunelle's analytic distribution (analytic.mixin).
        for name in ('is_advance_payment', 'set_manual_vat_rate', 'manual_rate_vat'):
            if name in source_payment._fields:
                vals[name] = source_payment[name]
        if 'analytic_distribution' in source_payment._fields:
            vals['analytic_distribution'] = self._map_analytic_distribution(
                source_payment.analytic_distribution, official_co)

        # destination_account_id: always resolve explicitly from the source so
        # that manual payments (no partner) get a valid account. Odoo can only
        # auto-compute this from partner.property_account_receivable/payable_id,
        # which is null when there is no partner — leaving account_id=null on the
        # counterpart line and triggering the check_accountable_required_fields
        # constraint. With create() (unlike copy()) the account belongs to the
        # official company, so no cross-company constraint is raised.
        #
        # Also set receivable_payable_account_id (nv_double_currencies field):
        # when enable_second_currency_for_company=True and source_currency_id is
        # empty, _prepare_move_line_default_vals_direct() uses
        # receivable_payable_account_id (not destination_account_id) for the
        # counterpart line. Both must be set regardless of which path runs.
        #
        # The two can differ: the user picks receivable_payable_account_id on
        # the payment form (its counterpart line); each is mapped on its own so
        # a changed receivable / payable account reaches the mirror.
        if source_payment.destination_account_id:
            official_dest = self._get_mirror_account(
                source_payment.destination_account_id, official_co
            )
            vals['destination_account_id'] = official_dest.id
            vals['receivable_payable_account_id'] = official_dest.id
        source_rp_account = (
            'receivable_payable_account_id' in source_payment._fields
            and source_payment.receivable_payable_account_id
        )
        if source_rp_account:
            vals['receivable_payable_account_id'] = self._get_mirror_account(
                source_rp_account, official_co
            ).id

        # difference_account_id (nv_double_currencies): exchange diff account.
        # Map it if set on the source; if not, the code falls back to the
        # company's loss/gain exchange difference accounts automatically.
        if source_payment.difference_account_id:
            try:
                official_diff = self._get_mirror_account(
                    source_payment.difference_account_id, official_co
                )
                vals['difference_account_id'] = official_diff.id
            except Exception:
                pass  # fallback to company defaults is safe
        return vals

    def _create_mirror_payment(self, source_move, official_co, official_journal):
        """Create and post a mirror account.payment in the official company
        (its journal entry is created when it is posted)."""
        vals = self._mirror_payment_vals(source_move, official_co, official_journal)
        vals.update({'journal_id': official_journal.id, 'company_id': official_co.id})
        mirror_payment = self._mirror_env(official_co)['account.payment'].create(vals)
        self._copy_payment_lines(source_move, mirror_payment, official_co)
        mirror_payment.action_post()

        _logger.info(
            "nv_dual_bookkeeping: Mirror payment %s created and posted in '%s' for source %s.",
            mirror_payment.move_id.name, official_co.name, source_move.name,
        )
        return mirror_payment.move_id

    def _update_mirror_payment(self, source_move, mirror_move, official_co, official_journal):
        """D2: the mirror payment of a re-posted payment is reset (without its
        reconciliations), rewritten (amount, date, partner, rates, accounts)
        and posted again by _post_mirror."""
        mirror_payment = mirror_move.origin_payment_id.with_env(self._mirror_env(official_co))
        if mirror_payment.state != 'draft':
            self._remove_mirror_reconciliations(mirror_payment.move_id)
            mirror_payment.action_draft()
        vals = self._mirror_payment_vals(source_move, official_co, official_journal)
        mirror_entry = mirror_payment.move_id
        if mirror_payment.journal_id != official_journal or (
            mirror_entry.name not in (source_move.name, '/', False)
        ):
            # The source moved to another journal (its official journal follows)
            # or got another number: the mirror's number is cleared first (Odoo
            # refuses a journal change on an entry posted once that keeps its
            # name) and posting gives it the source's number again.
            if mirror_entry:
                mirror_entry.write({'name': False})
            vals['journal_id'] = official_journal.id
        mirror_payment.write(vals)
        self._copy_payment_lines(source_move, mirror_payment, official_co)
        return mirror_payment.move_id

    def _copy_payment_lines(self, source_move, mirror_payment, official_co):
        """The mirror payment's entry gets the lines of its source's entry
        (accounts mapped by code), as a plain entry's mirror does: the source
        entry may have been edited directly (an account changed on a line),
        which the payment's own fields do not carry.

        Not when the source payment has bank fees: they are deliberately left
        out of the official books (see _mirror_payment_vals), so the mirror
        keeps the lines Odoo generates from its fields."""
        mirror_entry = mirror_payment.move_id
        source_payment = source_move.origin_payment_id
        if not mirror_entry or mirror_entry.state != 'draft':
            return
        if getattr(source_payment, 'bank_fees_amount', 0.0):
            return
        line_vals = [Command.delete(line.id) for line in mirror_entry.line_ids]
        for line in source_move.line_ids:
            mp = self._map_partner(line.partner_id, official_co) if line.partner_id else None
            line_vals.append(Command.create({
                'account_id': self._get_mirror_account(line.account_id, official_co).id,
                'name': line.name or '',
                'balance': line.balance,
                'amount_currency': line.amount_currency,
                'currency_id': line.currency_id.id,
                'partner_id': mp.id if mp else False,
                'date_maturity': line.date_maturity,
                'display_type': line.display_type,
                'second_currency_amount': line.second_currency_amount,
                'rate_main_second_line': line.rate_main_second_line,
                'receivable_payable_line': line.receivable_payable_line,
                **self._mirror_line_extra_vals(line, official_co),
            }))
        # skip_account_move_synchronization: the payment's fields are already
        # those of the source; Odoo must not rebuild them from these lines
        mirror_entry.with_context(
            skip_account_move_synchronization=True,
            skip_invoice_sync=True,
            check_move_validity=False,
        ).write({'line_ids': line_vals})

    # =========================================================================
    # Life-cycle (D2)
    # =========================================================================

    def _reset(self, source_move):
        source_move.sudo().nv_mirror_outdated = True
        mirror_move = source_move.sudo().nv_mirror_move_id
        mirror_move = mirror_move.with_env(self._mirror_env(mirror_move.company_id))
        if mirror_move.origin_payment_id and mirror_move.state != 'draft':
            self._remove_mirror_reconciliations(mirror_move)
            mirror_move.origin_payment_id.action_draft()
        else:
            self._reset_mirror_move(mirror_move)
        return mirror_move

    def _reset_mirror_move(self, mirror_move):
        if mirror_move.state == 'posted':
            self._remove_mirror_reconciliations(mirror_move)
        if mirror_move.state in ('posted', 'cancel'):
            # its deferral entries are mirrors: they follow their sources
            mirror_move.with_context(nv_mirror_keep_deferrals=True).button_draft()

    def _cancel(self, source_move):
        mirror_move = source_move.sudo().nv_mirror_move_id
        mirror_move = mirror_move.with_env(self._mirror_env(mirror_move.company_id))
        if mirror_move.state != 'cancel':
            mirror_move.button_cancel()
        return mirror_move

    def _delete(self, mirror_move):
        mirror_move = mirror_move.with_env(self._mirror_env(mirror_move.company_id))
        if not mirror_move.exists():
            return
        (mirror_move.origin_payment_id or mirror_move).unlink()

    def _remove_mirror_reconciliations(self, mirror_move):
        """Before a mirror is reset or rewritten: its reconciliations go (they
        are redone from the source's after it is posted again). Odoo 19's
        button_draft keeps the reconciliations of an entry, so they are
        removed here."""
        mirror_move.line_ids.remove_move_reconcile()

    # =========================================================================
    # Reconciliation sync
    # =========================================================================

    def _do_reconcile_sync(self, partial_reconcile):
        """
        When a reconciliation is created in the main company between two Official
        non-mirror lines, find the corresponding mirror lines in the official
        company and reconcile them there too.
        """
        debit_line = partial_reconcile.debit_move_id
        credit_line = partial_reconcile.credit_move_id
        debit_move = debit_line.move_id
        credit_move = credit_line.move_id

        # Only sync Official, non-mirror reconciliations
        if not (debit_move.is_official and credit_move.is_official):
            return
        # Guard against infinite loops — mirrors reconciling mirrors
        if debit_move.is_mirror or credit_move.is_mirror:
            return

        # Both moves must target the same official company
        official_co = debit_move.company_id.official_company_id
        if not official_co:
            return
        if credit_move.company_id.official_company_id != official_co:
            return

        mirror_debit_move = self._find_mirror_move(debit_move, official_co)
        mirror_credit_move = self._find_mirror_move(credit_move, official_co)

        if not mirror_debit_move or not mirror_credit_move:
            _logger.debug(
                "nv_dual_bookkeeping: Mirror move(s) not found for reconcile sync "
                "(debit_move=%s, credit_move=%s). Skipping.",
                debit_move.name, credit_move.name,
            )
            return

        self._reconcile_mirror_lines(
            mirror_debit_move, mirror_credit_move, official_co,
            source_debit_line=debit_line, source_credit_line=credit_line,
            source_partial=partial_reconcile)

    def _do_reconcile_unsync(self, partial_reconcile):
        """
        When a reconciliation is removed in the main company, find and remove
        the corresponding mirror reconciliation in the official company.
        """
        debit_line = partial_reconcile.debit_move_id
        credit_line = partial_reconcile.credit_move_id
        debit_move = debit_line.move_id
        credit_move = credit_line.move_id

        if not (debit_move.is_official and credit_move.is_official):
            return
        if debit_move.is_mirror or credit_move.is_mirror:
            return

        official_co = debit_move.company_id.official_company_id
        if not official_co:
            return

        mirror_debit_move = self._find_mirror_move(debit_move, official_co)
        mirror_credit_move = self._find_mirror_move(credit_move, official_co)

        if not mirror_debit_move or not mirror_credit_move:
            return

        # The partial reconcile that links the copies of these two lines (an
        # entry with several customers, e.g. an opening entry, has several
        # receivable lines: the one of this customer, not the first one).
        mirror_partial = self.env['account.partial.reconcile'].sudo().search([
            ('debit_move_id', 'in', self._mirror_lines_of(debit_line, mirror_debit_move, official_co).ids),
            ('credit_move_id', 'in', self._mirror_lines_of(credit_line, mirror_credit_move, official_co).ids),
        ], limit=1)

        if mirror_partial:
            mirror_partial.sudo().unlink()
            _logger.info(
                "nv_dual_bookkeeping: Mirror reconcile removed in '%s' "
                "(debit_move=%s, credit_move=%s).",
                official_co.name, mirror_debit_move.name, mirror_credit_move.name,
            )

    def _sync_existing_reconciliations(self, source_move, mirror_move, official_co):
        """
        After a move is synced, check whether it is already reconciled with
        other Official moves that also have mirrors.  If so, reconcile the
        mirrors in the official company so the reconciliation state stays in sync.

        This handles the case where the invoice was reconciled before the
        payment was synced (or vice-versa), and the reconciliations removed from
        a mirror that was reset and rewritten (D2).
        """
        if mirror_move.state != 'posted':
            return
        for line in source_move.line_ids:
            for partial in (line.matched_debit_ids | line.matched_credit_ids):
                other_line = (
                    partial.debit_move_id
                    if partial.credit_move_id == line
                    else partial.credit_move_id
                )
                other_move = other_line.move_id

                if not other_move.is_official or other_move.is_mirror:
                    continue

                mirror_other = self._find_mirror_move(other_move, official_co)
                if not mirror_other:
                    continue

                # Determine which mirror is debit and which is credit
                if line == partial.debit_move_id:
                    self._reconcile_mirror_lines(
                        mirror_move, mirror_other, official_co,
                        source_debit_line=line, source_credit_line=other_line,
                        source_partial=partial)
                else:
                    self._reconcile_mirror_lines(
                        mirror_other, mirror_move, official_co,
                        source_debit_line=other_line, source_credit_line=line,
                        source_partial=partial)

    def _reconcile_mirror_lines(self, mirror_debit_move, mirror_credit_move, official_co,
                                source_debit_line=None, source_credit_line=None,
                                source_partial=None):
        """
        Reconcile, in the official company, the copies of the two source
        lines that were reconciled (source_debit_line / source_credit_line):
        the mirror line of the same customer, account and amount
        (_mirror_lines_of). An entry with several customers (an opening
        entry, a write-off for many customers) has one receivable line per
        customer: taking "the first open receivable line" matched the
        payment of a customer with the line of another one.

        Without source lines (old callers): the first open receivable /
        payable line of each mirror.

        source_partial (the match in the operating company): the copies are
        matched for exactly its amount, never more. Odoo would match as much
        as both copies have open: a payment that paid only part of a line
        there (the rest of the line paid by another payment) paid the whole
        copy, and the copies of its other matches - and of the other
        payment's - found nothing left to match.

        Non-blocking: logs a warning and returns if lines cannot be found or
        if they are already fully reconciled.
        """
        if source_debit_line and source_credit_line:
            debit_lines = self._mirror_lines_of(source_debit_line, mirror_debit_move, official_co)
            credit_lines = self._mirror_lines_of(source_credit_line, mirror_credit_move, official_co)
            if debit_lines and credit_lines and self.env['account.partial.reconcile'].sudo().search_count([
                ('debit_move_id', 'in', debit_lines.ids),
                ('credit_move_id', 'in', credit_lines.ids),
            ], limit=1):
                return  # already reconciled together
            debit_line = debit_lines.filtered(lambda l: not l.reconciled)[:1]
            credit_line = credit_lines.filtered(lambda l: not l.reconciled)[:1]
            if not debit_lines or not credit_lines:
                _logger.warning(
                    "nv_dual_bookkeeping: no line of %s / %s copies the reconciled line "
                    "(customer, account, amount). Skipping reconciliation sync.",
                    mirror_debit_move.name, mirror_credit_move.name,
                )
                return
        else:
            debit_line = self._get_reconcilable_line(mirror_debit_move, want_debit=True)
            credit_line = self._get_reconcilable_line(mirror_credit_move, want_debit=False)

        if not debit_line or not credit_line:
            # the copy of a match cannot be made: the copied line has nothing
            # left open (another match took it), the Official Books differ
            _log = _logger.warning if source_partial else _logger.debug
            _log(
                "nv_dual_bookkeeping: Mirror lines already reconciled or not found "
                "(%s / %s): the match of %s is not copied.",
                mirror_debit_move.name, mirror_credit_move.name,
                source_partial and '%s / %s (%s)' % (
                    source_debit_line.move_id.name, source_credit_line.move_id.name, source_partial.amount),
            )
            return

        lines = (debit_line | credit_line).sudo().with_company(official_co)
        if source_partial and source_partial.company_currency_id == official_co.currency_id:
            lines = lines.with_context(nv_mirror_partial_cap={
                'debit_line_id': debit_line.id,
                'credit_line_id': credit_line.id,
                'amount': source_partial.amount,
                'debit_amount_currency': source_partial.debit_amount_currency,
                'credit_amount_currency': source_partial.credit_amount_currency,
            })
        try:
            lines.reconcile()
            _logger.info(
                "nv_dual_bookkeeping: Mirror reconciliation created in '%s' "
                "between %s and %s.",
                official_co.name, mirror_debit_move.name, mirror_credit_move.name,
            )
        except Exception as e:
            _logger.warning(
                "nv_dual_bookkeeping: Could not reconcile mirror lines (%s / %s): %s",
                mirror_debit_move.name, mirror_credit_move.name, str(e),
            )

    # =========================================================================
    # Helpers
    # =========================================================================

    def _find_mirror_move(self, source_move, official_co):
        """Return the posted mirror of source_move (its mirror link), or empty."""
        mirror_move = source_move.sudo().nv_mirror_move_id
        if mirror_move.state == 'posted' and mirror_move.company_id == official_co:
            return mirror_move
        return self.env['account.move']

    def _mirror_lines_of(self, source_line, mirror_move, official_co):
        """The receivable / payable lines of mirror_move that copy
        source_line: same account (code) and same customer (mapped as the sync
        maps it), the same amount when one has it. The line at the same
        position comes first: entries are copied line by line, in order.
        Empty when no line copies it (never another customer's line)."""
        Line = self.env['account.move.line']
        # customer / vendor lines, and every line Odoo can match: accounts that
        # allow reconciliation and cash / bank lines (an entry and its
        # reversal are matched there too)
        candidates = mirror_move.line_ids.filtered(
            lambda l: l.account_id.account_type in RECONCILABLE_TYPES
            or l.account_id.reconcile
            or l.account_id.account_type in ('asset_cash', 'liability_credit_card'))
        if not candidates or not source_line:
            return Line
        code = source_line.account_id.with_company(source_line.company_id).code
        partner = self._map_partner(source_line.partner_id, official_co, create=False)
        same_account = candidates.filtered(
            lambda l: l.account_id.with_company(official_co).code == code)
        # the same contact only: never a parent, child or sibling branch
        same = same_account.filtered(lambda l: l.partner_id == partner)
        currency = mirror_move.company_currency_id
        same_amount = same.filtered(
            lambda l: currency.compare_amounts(l.balance, source_line.balance) == 0)
        source_lines = source_line.move_id.line_ids.sorted('id')
        mirror_lines = mirror_move.line_ids.sorted('id')
        if len(source_lines) == len(mirror_lines) and source_line.id in source_lines.ids:
            twin = mirror_lines[source_lines.ids.index(source_line.id)]
            if twin in same_amount:
                return twin
        return same_amount or same

    @api.model
    def relink_mirror_reconciliations(self, source_moves):
        """Repair the reconciliations of the mirrors of source_moves (posted
        Official documents of an operating company): a reconciliation in the
        official company between two mirrors that copies no reconciliation of
        the operating company - e.g. the opening entry's line of one customer
        matched with the payment of another customer - is removed, then the
        reconciliations of the documents concerned are copied again, line to
        line. The documents themselves are never changed.

        :return: {source name: (removed, added)} reconciliations of its mirror
        """
        Partial = self.env['account.partial.reconcile'].sudo()
        Move = self.env['account.move'].sudo()
        results = {}
        to_resync = Move
        for source in source_moves.sudo().filtered(lambda m: not m.is_mirror):
            official_co = source.company_id.official_company_id
            mirror = official_co and self._find_mirror_move(source, official_co)
            if not mirror:
                continue
            keep = Partial
            for line in source.line_ids:
                for partial in (line.matched_debit_ids | line.matched_credit_ids):
                    other_line = partial.debit_move_id if partial.credit_move_id == line else partial.credit_move_id
                    mirror_other = self._find_mirror_move(other_line.move_id, official_co)
                    if not other_line.move_id.is_official or not mirror_other:
                        continue
                    debit_line, credit_line = (
                        (line, other_line) if partial.debit_move_id == line else (other_line, line))
                    debit_mirror, credit_mirror = (
                        (mirror, mirror_other) if partial.debit_move_id == line else (mirror_other, mirror))
                    keep |= Partial.search([
                        ('debit_move_id', 'in', self._mirror_lines_of(debit_line, debit_mirror, official_co).ids),
                        ('credit_move_id', 'in', self._mirror_lines_of(credit_line, credit_mirror, official_co).ids),
                    ])
            mirror_partials = mirror.line_ids.matched_debit_ids | mirror.line_ids.matched_credit_ids
            wrong = (mirror_partials - keep).filtered(
                lambda p: p.debit_move_id.move_id.is_mirror and p.credit_move_id.move_id.is_mirror)
            # the other documents of the removed reconciliations are re-copied too
            to_resync |= source | Move.search([
                ('nv_mirror_move_id', 'in', (wrong.debit_move_id.move_id | wrong.credit_move_id.move_id).ids)])
            results[source.name] = [len(wrong), 0]
            wrong.unlink()
        for source in to_resync:
            official_co = source.company_id.official_company_id
            mirror = self._find_mirror_move(source, official_co)
            if not mirror:
                continue
            before = len(mirror.line_ids.matched_debit_ids | mirror.line_ids.matched_credit_ids)
            self._sync_existing_reconciliations(source, mirror, official_co)
            mirror.line_ids.invalidate_recordset(['matched_debit_ids', 'matched_credit_ids'])
            added = len(mirror.line_ids.matched_debit_ids | mirror.line_ids.matched_credit_ids) - before
            results.setdefault(source.name, [0, 0])[1] += max(added, 0)
        return {name: tuple(counts) for name, counts in results.items()}

    @api.model
    def repair_match_amounts(self, source_moves):
        """Make the matches of the mirrors of source_moves (posted Official
        documents of an operating company) exactly those of the documents:
        each match copies one match of the operating company, between the
        copies of the same two lines, for the same amount.

        Copies made before the amounts were copied could pay a whole line
        that a payment paid only part of (its other payment then found
        nothing left), and leave the payment's other copies unmade.

        1. for every match of these documents: its copy is kept when it has
           the same amount, removed otherwise; copies of no match (between
           two mirrors) are removed. All documents first, so that what one
           removes is free for the copies of the others;
        2. the missing copies are made, for exactly the matched amount - of
           these documents and of the other documents of the removed copies.

        Only matches in the official company change: no entry, no number, and
        the documents are never changed. Copies that still cannot be made
        (a line taken by a document not given) are reported.

        :return: {source id: {'removed': n, 'added': n, 'not_copied': [text]}}
        """
        Partial = self.env['account.partial.reconcile'].sudo()
        Move = self.env['account.move'].sudo()
        results = {}
        plans = []  # (source, mirror, official_co)
        to_resync = Move

        def official_match(partial):
            moves = partial.debit_move_id.move_id | partial.credit_move_id.move_id
            return all(m.is_official and not m.is_mirror for m in moves)

        # 1. remove the copies with another amount and the copies of nothing
        for source in source_moves.sudo().filtered(lambda m: not m.is_mirror and m.state == 'posted'):
            official_co = source.company_id.official_company_id
            mirror = official_co and self._find_mirror_move(source, official_co)
            if not mirror:
                continue
            currency = official_co.currency_id
            keep = wrong = Partial
            for partial in (source.line_ids.matched_debit_ids | source.line_ids.matched_credit_ids):
                if not official_match(partial):
                    continue
                debit_line, credit_line = partial.debit_move_id, partial.credit_move_id
                debit_mirror = self._find_mirror_move(debit_line.move_id, official_co)
                credit_mirror = self._find_mirror_move(credit_line.move_id, official_co)
                if not debit_mirror or not credit_mirror:
                    continue
                copies = Partial.search([
                    ('debit_move_id', 'in', self._mirror_lines_of(debit_line, debit_mirror, official_co).ids),
                    ('credit_move_id', 'in', self._mirror_lines_of(credit_line, credit_mirror, official_co).ids),
                ])
                if copies and (partial.company_currency_id != currency or currency.compare_amounts(
                        sum(copies.mapped('amount')), partial.amount) == 0):
                    # another currency in the Official Books: amounts not compared
                    keep |= copies
                else:
                    wrong |= copies
            mirror_partials = mirror.line_ids.matched_debit_ids | mirror.line_ids.matched_credit_ids
            extra = (mirror_partials - keep - wrong).filtered(
                lambda p: p.debit_move_id.move_id.is_mirror and p.credit_move_id.move_id.is_mirror)
            remove = wrong | extra
            # the other documents of the removed copies are copied again too
            to_resync |= Move.search([
                ('nv_mirror_move_id', 'in', (remove.debit_move_id.move_id | remove.credit_move_id.move_id).ids)])
            results[source.id] = {'removed': len(remove), 'added': 0, 'not_copied': []}
            plans.append((source, mirror, official_co))
            remove.unlink()

        # 2. copy the missing matches, for exactly the matched amounts
        sources = {source for source, __, __ in plans}
        for source in list(sources) + [m for m in to_resync if m not in sources]:
            official_co = source.company_id.official_company_id
            mirror = self._find_mirror_move(source, official_co)
            if not mirror:
                continue
            lines = mirror.line_ids
            before = len(lines.matched_debit_ids | lines.matched_credit_ids)
            self._sync_existing_reconciliations(source, mirror, official_co)
            lines.invalidate_recordset(['matched_debit_ids', 'matched_credit_ids', 'amount_residual'])
            added = len(lines.matched_debit_ids | lines.matched_credit_ids) - before
            if source.id in results:
                results[source.id]['added'] += max(added, 0)

        # 3. what still differs: a line taken by a document not given
        for source, mirror, official_co in plans:
            for partial in (source.line_ids.matched_debit_ids | source.line_ids.matched_credit_ids):
                if not official_match(partial):
                    continue
                debit_line, credit_line = partial.debit_move_id, partial.credit_move_id
                debit_mirror = self._find_mirror_move(debit_line.move_id, official_co)
                credit_mirror = self._find_mirror_move(credit_line.move_id, official_co)
                if not debit_mirror or not credit_mirror:
                    continue
                copies = Partial.search([
                    ('debit_move_id', 'in', self._mirror_lines_of(debit_line, debit_mirror, official_co).ids),
                    ('credit_move_id', 'in', self._mirror_lines_of(credit_line, credit_mirror, official_co).ids),
                ])
                if partial.company_currency_id == official_co.currency_id and                         official_co.currency_id.compare_amounts(sum(copies.mapped('amount')), partial.amount):
                    results[source.id]['not_copied'].append(_(
                        "%(debit)s / %(credit)s: %(amount)s matched, %(copied)s in the Official Books",
                        debit=debit_line.move_id.name, credit=credit_line.move_id.name,
                        amount=partial.amount, copied=sum(copies.mapped('amount'))))
        return results

    def _get_reconcilable_line(self, move, want_debit=True):
        """
        Return the first unreconciled receivable/payable line in move.
        Prefer the debit side when want_debit=True, credit side otherwise.
        Falls back to whichever side is available.
        """
        candidates = move.line_ids.filtered(
            lambda l: l.account_id.account_type in RECONCILABLE_TYPES and not l.reconciled
        )
        if not candidates:
            return self.env['account.move.line']
        preferred = candidates.filtered(lambda l: (l.debit > 0) == want_debit)
        return (preferred or candidates)[:1]

    # =========================================================================
    # Account and tax mapping
    # =========================================================================

    def _get_mirror_taxes(self, taxes, target_company):
        """
        D6: the taxes of target_company matching these, each by name and type
        (sale / purchase), else by amount, amount type and type when exactly
        one tax fits. A tax without a single match fails the sync with a
        UserError naming it (it used to be dropped silently: the official
        books then showed another VAT); sync_move logs the error and Retry
        syncs again once the tax exists.
        """
        Tax = self.env['account.tax'].sudo()
        mirror_taxes = Tax
        for tax in taxes.sudo():
            same_type = [
                ('company_id', '=', target_company.id),
                ('type_tax_use', '=', tax.type_tax_use),
            ]
            same_amount = same_type + [
                ('amount_type', '=', tax.amount_type),
                ('amount', '=', tax.amount),
            ]
            matches = Tax.search(same_type + [('name', '=', tax.name)])
            if len(matches) > 1:
                matches = matches.filtered_domain(same_amount)
            if not matches:
                matches = Tax.search(same_amount)
            if len(matches) != 1:
                type_labels = dict(tax._fields['type_tax_use']._description_selection(self.env))
                raise UserError(_(
                    "Tax '%(tax)s' (%(type)s, %(amount)s) has %(problem)s in the "
                    "Official Books company '%(company)s'.\n\n"
                    "Create (or rename) the tax there with the same name and type, "
                    "then sync again."
                ) % {
                    'tax': tax.name,
                    'type': type_labels.get(tax.type_tax_use, tax.type_tax_use),
                    'amount': tax.amount,
                    'problem': _("several matches") if matches else _("no match"),
                    'company': target_company.name,
                })
            mirror_taxes |= matches
        return mirror_taxes

    def _get_mirror_account(self, account, target_company):
        """
        Find the corresponding account in target_company by matching account code.
        with_company() is required in Odoo 18 for correct company scoping.
        """
        if not account:
            raise UserError(_("A move line has no account set. Cannot create mirror entry."))

        mirror_account = (
            self.env['account.account']
            .sudo()
            .with_company(target_company)
            .search([('code', '=', account.code)], limit=1)
        )

        if not mirror_account:
            raise UserError(_(
                "Account '%(code)s - %(name)s' was not found in the official company "
                "'%(company)s'.\n\nPlease ensure the Chart of Accounts is synchronised "
                "between '%(source)s' and '%(company)s' before syncing transactions."
            ) % {
                'code': account.code,
                'name': account.name,
                'company': target_company.name,
                'source': account.company_ids[:1].name if account.company_ids else '?',
            })

        return mirror_account

    def _map_analytic_distribution(self, distribution, target_company):
        """Analytic distribution of a mirror line / payment.

        Keys are analytic account ids, or several ids joined by ',' (one per
        plan). An account shared between companies (no company) or of the
        official company is kept; another company's account is matched in the
        official company by code, then name, within the same plan. A missing
        account fails the sync with its name, as a missing tax does (D6): an
        analytic split is never dropped silently."""
        if not distribution:
            return False
        Analytic = self.env['account.analytic.account'].sudo()
        mapped = {}
        for key, percentage in distribution.items():
            ids = []
            for account in Analytic.browse(int(i) for i in str(key).split(',')):
                if not account.exists():
                    continue
                if account.company_id and account.company_id != target_company:
                    domain = [
                        ('plan_id', '=', account.plan_id.id),
                        ('company_id', 'in', (target_company.id, False)),
                    ]
                    match = account.code and Analytic.search(
                        domain + [('code', '=', account.code)], limit=1)
                    match = match or Analytic.search(domain + [('name', '=', account.name)], limit=1)
                    if not match:
                        raise UserError(_(
                            "Analytic account '%(account)s' was not found in the official "
                            "company '%(company)s'. Create it there (same plan, code or "
                            "name), or share it between the companies, then retry the sync.",
                            account=account.display_name, company=target_company.name,
                        ))
                    account = match
                ids.append(str(account.id))
            if ids:
                mapped[','.join(ids)] = percentage
        return mapped or False

    def _map_payment_term(self, term, target_company):
        """Payment term of a mirror invoice: a shared term (no company) or one
        of the official company is kept, another company's term is matched
        there by name; a missing one fails the sync (the due dates would
        differ)."""
        term = term.sudo()
        if not term or not term.company_id or term.company_id == target_company:
            return term
        match = term.search([
            ('name', '=', term.name),
            ('company_id', 'in', (target_company.id, False)),
        ], limit=1)
        if not match:
            raise UserError(_(
                "Payment term '%(term)s' was not found in the official company "
                "'%(company)s'. Create it there with the same name, or share it "
                "between the companies, then retry the sync.",
                term=term.display_name, company=target_company.name,
            ))
        return match

    def _map_partner_bank(self, bank, mirror_partner, target_company):
        """The partner bank account of a mirror payment: the same record when
        it is shared with the official company, else the mirror partner's
        account with the same number; none when it does not exist there."""
        if not bank:
            return self.env['res.partner.bank']
        bank = bank.sudo()
        if not bank.company_id or bank.company_id == target_company:
            return bank
        return self.env['res.partner.bank'].sudo().search([
            ('partner_id', '=', mirror_partner.id),
            ('sanitized_acc_number', '=', bank.sanitized_acc_number),
            ('company_id', 'in', (target_company.id, False)),
        ], limit=1)

    def _map_payment_method_line(self, source_line, official_journal, payment_type):
        """The official journal's payment method line matching the source's:
        same payment method and name (e.g. "Manual Payment LBP"), else the
        same payment method, else the journal's first one."""
        lines = (
            official_journal.inbound_payment_method_line_ids
            if payment_type == 'inbound'
            else official_journal.outbound_payment_method_line_ids
        )
        if source_line:
            same_method = lines.filtered(
                lambda line: line.payment_method_id == source_line.payment_method_id)
            return (
                same_method.filtered(lambda line: line.name == source_line.name)[:1]
                or same_method[:1]
                or lines[:1]
            )
        return lines[:1]

    # =========================================================================
    # Partner mapping
    # =========================================================================

    def _map_partner(self, partner, target_company, create=True):
        """
        The partner of a mirror document / line in target_company: always the
        SAME contact (same partner_id), never another one found by VAT or name
        (that returned e.g. another branch of a group sharing one VAT: Wonders
        - SALAMEH JBEIL -> Wonders - ADMA) and never a stub.

        The contact must be available in target_company:
        - its Company is empty or target_company;
        - its companies (company_ids, nv_pr_prunelle) are empty (all
          companies) or include target_company - they are NOT completed by
          the sync: the user adds the Official Books company to the contact.
        Otherwise the sync stops with an error (the document is not mirrored,
        the sync log shows why) until the contact is fixed.

        With create=False (previews, reconciliation copy) nothing is raised:
        an empty recordset is returned for a contact not available there.
        """
        Partner = self.env['res.partner'].sudo()
        if not partner:
            return Partner
        partner = partner.sudo()
        available = (
            (not partner.company_id or partner.company_id == target_company)
            and (
                'company_ids' not in partner._fields
                or not partner.company_ids
                or target_company in partner.company_ids
            )
        )
        if available:
            return partner
        if not create:
            return Partner
        raise UserError(_(
            "The contact '%(partner)s' is not available in '%(company)s': add "
            "'%(company)s' to its companies (and leave its Company empty), then "
            "retry the sync.",
            partner=partner.display_name, company=target_company.name,
        ))

    # =========================================================================
    # Repair: partners of existing mirrors (Fix Mirror Partners wizard)
    # =========================================================================

    # Stored fields Odoo recomputes when the partner of a document changes:
    # their current value is written along with the partner, so the posted
    # mirror only changes partner (its term lines, fiscal position, terms
    # text... stay as they are).
    _PARTNER_KEPT_MOVE_FIELDS = (
        'fiscal_position_id', 'invoice_payment_term_id', 'narration',
        'partner_bank_id', 'preferred_payment_method_line_id', 'invoice_user_id',
    )

    def mirror_partner_changes(self, source, apply=False):
        """What fixing the partners of the mirror of `source` changes:
        (mirror, document values, [(mirror line, values)], payment values).
        Raises UserError when a contact has no counterpart in the official
        company. Nothing is written unless `apply` (then a shared contact
        restricted by company_ids gets the official company, see
        _map_partner; no stub is ever created here)."""
        mirror = source.sudo().nv_mirror_move_id
        official_co = mirror.company_id
        mirror = mirror.with_env(self._mirror_env(official_co))

        def mapped(partner):
            match = self._map_partner(partner, official_co, create=False)
            if apply and match == partner:
                self._map_partner(partner, official_co)  # company_ids
            if partner and not match:
                raise UserError(_(
                    "Contact '%(partner)s' has no counterpart in '%(company)s'.",
                    partner=partner.display_name, company=official_co.name,
                ))
            return match

        def current(record, names):
            return {
                name: record._fields[name].convert_to_write(record[name], record)
                for name in names if name in record._fields
            }

        move_vals = {}
        partner = mapped(source.partner_id)
        if mirror.partner_id != partner:
            move_vals = {'partner_id': partner.id, **current(mirror, self._PARTNER_KEPT_MOVE_FIELDS)}
            if mirror.is_invoice(include_receipts=True):
                move_vals['partner_shipping_id'] = (
                    mapped(source.partner_shipping_id) or partner).id

        line_vals = []
        for mirror_line, source_partner in self._paired_line_partners(source, mirror, official_co):
            partner = mapped(source_partner)
            if mirror_line.partner_id != partner:
                # the account is written too: changing the partner of a
                # receivable/payable line makes Odoo recompute its account,
                # which would break the line's reconciliation
                line_vals.append((mirror_line, {
                    'partner_id': partner.id,
                    'account_id': mirror_line.account_id.id,
                }))

        payment_vals = {}
        mirror_payment, source_payment = mirror.origin_payment_id, source.origin_payment_id
        if mirror_payment and source_payment:
            partner = mapped(source_payment.partner_id)
            if mirror_payment.partner_id != partner:
                payment_vals = {'partner_id': partner.id}
        return mirror, move_vals, line_vals, payment_vals

    def _paired_line_partners(self, source, mirror, official_co):
        """[(mirror line, partner of its source line)]. The lines are paired
        in creation order when both entries have the same lines (accounts
        corresponding); otherwise the invoice lines are paired in order and
        the other lines (taxes, receivable/payable...) take the partner the
        source's lines of the same kind all have."""
        source_lines = source.line_ids.sorted('id')
        mirror_lines = mirror.line_ids.sorted('id')

        def same_account(line, mirror_line):
            try:
                return self._get_mirror_account(line.account_id, official_co) == mirror_line.account_id
            except UserError:
                return False

        if len(source_lines) == len(mirror_lines) and all(
            same_account(line, mirror_line)
            for line, mirror_line in zip(source_lines, mirror_lines)
        ):
            return [(mirror_line, line.partner_id) for line, mirror_line in zip(source_lines, mirror_lines)]

        pairs = []
        source_products = source.invoice_line_ids.sorted('id')
        mirror_products = mirror.invoice_line_ids.sorted('id')
        if mirror_products and len(source_products) == len(mirror_products):
            pairs += [
                (mirror_line, line.partner_id)
                for line, mirror_line in zip(source_products, mirror_products)
                if line.display_type not in ('line_section', 'line_subsection', 'line_note')
            ]
        else:
            mirror_products = mirror_lines.browse()
        for mirror_line in mirror_lines - mirror_products:
            partners = source_lines.filtered(
                lambda line: line.display_type == mirror_line.display_type).partner_id
            if len(partners) == 1:
                pairs.append((mirror_line, partners))
        return pairs

    @api.model
    def fix_mirror_partners(self, source_moves):
        """Give the mirrors of `source_moves` the partners of their sources,
        without resetting anything to draft. Each document is fixed in its
        own savepoint; a locked period or a hashed (secured) mirror entry
        refuses the change and is reported.

        :return: {source id: (state, message)}, state 'fixed', 'ok' (nothing
            to change) or 'error'
        """
        results = {}
        for source in source_moves:
            try:
                with self.env.cr.savepoint():
                    mirror, move_vals, line_vals, payment_vals = self.mirror_partner_changes(
                        source, apply=True)
                    if not (move_vals or line_vals or payment_vals):
                        results[source.id] = ('ok', False)
                        continue
                    if payment_vals:
                        # low-level: write() would rebuild the posted entry's
                        # lines from the payment (_synchronize_to_moves, no
                        # context to skip it in 19.0); the entry and its lines
                        # are fixed below
                        payment = mirror.origin_payment_id
                        payment._write(payment_vals)
                        payment.invalidate_recordset(list(payment_vals))
                    if move_vals:
                        # partner_id is refused on a posted move unless
                        # skip_readonly_check (used by Odoo itself); lock
                        # dates and hashes are still checked on the lines
                        mirror.with_context(skip_readonly_check=True).write(move_vals)
                    for line, vals in line_vals:
                        line.write(vals)
            except Exception as e:
                results[source.id] = ('error', str(e))
                continue
            results[source.id] = ('fixed', False)
            self._log(source, 'update', 'synced', 'manual', target=mirror)
        return results

    # =========================================================================
    # Repair: differences found by Compare with Mirror
    # =========================================================================

    @api.model
    def repair_mirror(self, source, fix):
        """Repair the mirror of `source` (Compare with Mirror), the source is
        never changed. Raises on failure; the caller runs it in a savepoint.

        - 'light': in place, no reset: status (post / cancel / reset to draft
          as its source), partners, the fields editable on a posted entry
          (analytic, due date without term, entry due dates, references,
          payment memo) and missing reconciliations;
        - 'rewrite': the mirror is rewritten from its source as on a repost
          (reset, lines and header rewritten, same number, posted again,
          reconciliations redone), or created when it is missing;
        - 'matches': the matches of the mirror are redone with the amounts of
          the source's matches (repair_match_amounts), then the light repair.
          The wizard redoes the matches of all ticked documents together
          first and passes matches_done=True.
        """
        source = source.sudo()
        if fix == 'matches' and not self.env.context.get('matches_done'):
            self.repair_match_amounts(source)
        if fix == 'rewrite':
            if source.nv_mirror_move_id:
                source.nv_mirror_outdated = True
            if not self.sync_move(source, triggered_by='manual'):
                log = self.env['nv.sync.log'].sudo().search(
                    [('source_move_id', '=', source.id)], order='id desc', limit=1)
                raise UserError(log.error_message or _("The mirror could not be rewritten."))
            return

        mirror = source.nv_mirror_move_id
        official_co = mirror.company_id
        mirror = mirror.with_env(self._mirror_env(official_co))
        if source.state == 'cancel':
            if mirror.state != 'cancel':
                self._cancel(source)
            return
        if source.state == 'draft':
            if mirror.state == 'posted':
                self._reset(source)
            return

        if mirror.state == 'draft':
            if mirror.origin_payment_id:
                mirror.origin_payment_id.action_post()
            else:
                mirror.action_post()
        self._repair_mirror_dates(source, mirror, official_co)
        mirror, move_vals, line_vals, payment_vals = self.mirror_partner_changes(source, apply=True)
        if move_vals or line_vals or payment_vals:
            result = self.fix_mirror_partners(source)[source.id]
            if result[0] == 'error':
                raise UserError(result[1])
        refs = {
            name: source[name] for name in ('ref', 'payment_reference')
            if (source[name] or False) != (mirror[name] or False)
        }
        if refs:
            mirror.write(refs)
        self.sync_posted_edits(source)
        if source.origin_payment_id:
            self.sync_payment_memo(source.origin_payment_id)
        self._sync_existing_reconciliations(source, mirror, official_co)

    def _repair_mirror_dates(self, source, mirror, official_co):
        """Light repair of the dates of a posted mirror: accounting date (its
        journal items follow), invoice date, payment term and the dates of
        its due lines, in place. Only reached when its number still fits the
        date and the installments are the same (nv.mirror.checker.classify),
        so no amount and no line changes.

        skip_readonly_check: Odoo refuses these fields on a posted entry
        otherwise (used by Odoo itself); lock dates and hashes are still
        checked. skip_invoice_sync: without it the new term would make Odoo
        delete and recreate the due lines (breaking their reconciliation)."""
        vals = {}
        if mirror.date != source.date:
            vals['date'] = source.date
        if source.is_invoice(include_receipts=True):
            if mirror.invoice_date != source.invoice_date:
                vals['invoice_date'] = source.invoice_date
            term = self._map_payment_term(source.invoice_payment_term_id, official_co)
            if mirror.invoice_payment_term_id != term:
                vals['invoice_payment_term_id'] = term.id
        if vals:
            mirror.with_context(skip_readonly_check=True, skip_invoice_sync=True).write(vals)
        if not source.is_invoice(include_receipts=True):
            return
        by_date = lambda move: move.line_ids.filtered(  # noqa: E731
            lambda l: l.display_type == 'payment_term').sorted(lambda l: (l.date_maturity, l.balance))
        source_due, mirror_due = by_date(source), by_date(mirror)
        if len(source_due) == len(mirror_due):
            for line, mirror_line in zip(source_due, mirror_due):
                if mirror_line.date_maturity != line.date_maturity:
                    mirror_line.with_context(skip_invoice_sync=True).write(
                        {'date_maturity': line.date_maturity})
        if mirror.invoice_date_due != source.invoice_date_due:
            mirror.with_context(skip_invoice_sync=True).write(
                {'invoice_date_due': source.invoice_date_due})

    # =========================================================================
    # Bus notification
    # =========================================================================

    def _notify_sync_failure(self, source_ref, error_message):
        """Non-blocking bus notification so the user sees a warning without a modal."""
        try:
            message = _(
                "Transaction '%s' posted successfully, but synchronisation to the "
                "official company failed. Please check the Sync Dashboard."
            ) % (source_ref or '?')

            self.env['bus.bus']._sendone(
                self.env.user.partner_id,
                'simple_notification',
                {
                    'title': _('Dual Bookkeeping Sync Warning'),
                    'message': message,
                    'warning': True,
                    'sticky': True,
                },
            )
        except Exception as notify_exc:
            _logger.debug(
                "nv_dual_bookkeeping: Could not send bus notification: %s", str(notify_exc),
            )
