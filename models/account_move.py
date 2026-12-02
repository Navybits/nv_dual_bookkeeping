import logging
from psycopg2 import errors as pgerrors
from odoo import api, fields, models, _
from odoo.exceptions import UserError, AccessError
from odoo.tools import SQL

_logger = logging.getLogger(__name__)


class AccountMove(models.Model):
    _inherit = 'account.move'

    # -------------------------------------------------------------------------
    # Fields
    # -------------------------------------------------------------------------

    is_official = fields.Boolean(
        string='Official',
        default=lambda self: self._default_is_official(),
        tracking=True,
        copy=True,
        help="When True this transaction uses the Official (O) sequence. "
             "When False it uses the Non-Official (NO) sequence. Locked after posting. "
             "Copied on duplicate/reversal so the stream is always preserved.",
    )

    is_official_set = fields.Boolean(
        string='Official Flag Explicitly Set',
        default=lambda self: bool(self.env.context.get('default_partner_id')),
        copy=False,
        help="Set when the flag was chosen: the user clicked the toggle, it came "
             "from the contact, or the document was created in code or copied "
             "(credit note, duplicate, payment, mirror). Checked at posting when "
             "'Require explicit Official/Non-Official selection' is on.",
    )

    dual_sequence_label = fields.Char(
        string='Sequence Type',
        compute='_compute_dual_sequence_label',
        store=False,
    )

    is_mirror = fields.Boolean(
        string='Mirror Entry',
        default=False,
        readonly=True,
        copy=False,
        help="Set to True by the sync engine when this record is a mirror created "
             "in the official company. Mirror entries should not be re-synced.",
    )

    source_move_ref = fields.Char(
        string='Source Reference',
        readonly=True,
        copy=False,
        help="Stores the sequence number of the original transaction in the main company "
             "(e.g. 'BLOM-O/2026/0001'). Set on mirror entries by the sync engine.",
    )

    nv_mirror_move_id = fields.Many2one(
        comodel_name='account.move',
        string='Mirror in Official Books',
        readonly=True,
        copy=False,
        index='btree_not_null',
        help="Set on a source transaction by the sync engine: its mirror in the "
             "Official Books company (D2).",
    )

    nv_mirror_outdated = fields.Boolean(
        string='Mirror Outdated',
        readonly=True,
        copy=False,
        help="Set when the source was reset to draft after it was mirrored: its "
             "mirror is rewritten when the source is synced again (D2).",
    )

    sync_log_ids = fields.One2many(
        comodel_name='nv.sync.log',
        inverse_name='source_move_id',
        string='Sync Logs',
        copy=False,
    )

    sync_state = fields.Char(
        string='Sync State',
        compute='_compute_sync_state',
        store=False,
        help="Latest sync state derived from sync_log_ids.",
    )

    company_is_official_company = fields.Boolean(
        string='Company Is Official',
        related='company_id.is_official_company',
        store=False,
        help="Passed to views to show the official-company warning banner.",
    )

    company_official_company_id = fields.Many2one(
        comodel_name='res.company',
        string='Official Company',
        related='company_id.official_company_id',
        store=False,
        help="Used in views to show/hide the manual sync button.",
    )

    show_dual_bookkeeping_ui = fields.Boolean(
        string='Show Dual Bookkeeping UI',
        compute='_compute_show_dual_bookkeeping_ui',
        store=False,
        help="True when the current user should see O/NO badges, mirror labels, and sync "
             "status. Always True in operating companies. In the Official Books company, "
             "True only for members of group_view_dual_meta.",
    )

    # -------------------------------------------------------------------------
    # Defaults
    # -------------------------------------------------------------------------

    @api.model
    def _default_is_official(self):
        """
        Priority order:
        1. Official Books company → always True.
        2. Partner flag (from default_partner_id context, e.g. when opening a new
           invoice pre-filled for a customer/vendor).
        3. System parameter fallback.
        """
        if self.env.company.is_official_company:
            return True
        partner_id = self.env.context.get('default_partner_id')
        if partner_id:
            partner = self.env['res.partner'].sudo().browse(partner_id)
            return partner.is_official
        param = self.env['ir.config_parameter'].sudo().get_param(
            'nv_dual_bookkeeping.default_is_official', 'False'
        )
        return param.strip().lower() not in ('false', '0', '')

    # -------------------------------------------------------------------------
    # Computed fields
    # -------------------------------------------------------------------------

    @api.depends('is_official')
    def _compute_dual_sequence_label(self):
        for move in self:
            move.dual_sequence_label = 'O' if move.is_official else 'NO'

    @api.depends('sync_log_ids', 'sync_log_ids.sync_state', 'sync_log_ids.sync_date')
    def _compute_sync_state(self):
        for move in self:
            # sync_date has no sub-second precision: the id orders the logs
            # written in the same second (an error, then its retry)
            logs = move.sync_log_ids.sorted(lambda log: (log.sync_date, log.id))
            move.sync_state = logs[-1].sync_state if logs else False

    @api.depends('company_id', 'company_id.is_official_company')
    @api.depends_context('uid')
    def _compute_show_dual_bookkeeping_ui(self):
        """
        Controls whether dual-bookkeeping UI elements (O/NO badge, mirror label,
        sync buttons, source reference) are visible to the current user.

        - Operating company: always visible to all users.
        - Official Books company: visible only to members of group_view_dual_meta.
          This keeps the view clean for external auditors who should see standard
          accounting records without internal classification metadata.
        """
        in_meta_group = self.env.user.has_group('nv_dual_bookkeeping.group_view_dual_meta')
        for move in self:
            if move.company_id.is_official_company:
                move.show_dual_bookkeeping_ui = in_meta_group
            else:
                move.show_dual_bookkeeping_ui = True

    # -------------------------------------------------------------------------
    # Partner → is_official onchange
    # -------------------------------------------------------------------------

    @api.onchange('partner_id')
    def _onchange_partner_id_dual_bookkeeping(self):
        """Sync is_official from the partner whenever partner changes on a draft
        document in a non-official-books company; a flag from an O/NO partner
        counts as set (D7).

        Once the entry has a number (reset to draft), a partner of the other
        Official/Non-Official type is refused: the entry would keep a number of
        the wrong stream (sequence gap)."""
        if (
            self.partner_id
            and self.state == 'draft'
            and not self.company_id.is_official_company
        ):
            if (
                self._origin.id
                and self._origin._nv_has_number()
                and self.partner_id.is_official != self._origin.is_official
            ):
                raise UserError(_(
                    "'%s' already has a number: the partner can only be changed to "
                    "one of the same Official/Non-Official type."
                ) % self._origin.name)
            self.is_official = self.partner_id.is_official
            self.is_official_set = True

    @api.onchange('is_official')
    def _onchange_is_official_dual_bookkeeping(self):
        """Form only (code creating entries - drivers, SO/PO invoicing, sync -
        is not affected): the Official toggle must match the partner's type."""
        if (
            self.partner_id
            and not self.company_id.is_official_company
            and self.is_official != self.partner_id.is_official
        ):
            raise UserError(self._nv_partner_mismatch_message(self.partner_id))

    def onchange(self, values, field_names, fields_spec):
        """EXTENDS account: a user click on the toggle marks the flag as set (D7).

        An @api.onchange on is_official cannot tell a click from a default:
        Odoo runs every onchange method on the first call of a new form
        (web/models/models.py, onchange). The first call has no field_names.
        """
        result = super().onchange(values, field_names, fields_spec)
        if field_names and 'is_official' in field_names and 'is_official_set' in fields_spec:
            result.setdefault('value', {})['is_official_set'] = True
        return result

    # -------------------------------------------------------------------------
    # Locked once numbered (avoid sequence gaps / mixed O-NO numbers)
    # -------------------------------------------------------------------------

    def _nv_has_number(self):
        """True once the entry got a number from its sequence (Odoo keeps it on
        reset to draft and repost)."""
        self.ensure_one()
        return bool(self.posted_before and self.name and self.name != '/')

    @api.model
    def _nv_partner_mismatch_message(self, partner):
        if partner.is_official:
            return _("%s is an Official customer/vendor: the document must be Official.") % partner.display_name
        return _("%s is a Non-Official customer/vendor: the document cannot be Official.") % partner.display_name

    @api.model
    def _nv_skip_dual_checks(self):
        """System code (superuser: sync engine, flag pushed from the payment)
        and the Change to Non-Official wizard (accounting managers only) are
        not subject to the user-edit checks."""
        return self.env.su or (
            self.env.context.get('nv_official_change')
            and self.env.user.has_group('account.group_account_manager')
        )

    def _nv_check_locked_after_number(self, vals):
        """User edits of existing entries in an operating company:
        - the Official flag must match the partner's type when it changes;
        - once numbered: no partner of the other type, no rename (the O/NO
          switch itself is Rule 1b in write(), for everyone).
        Not checked: Official Books companies (manual entries are their
        responsibility, mirrors are renamed by the sync), _nv_skip_dual_checks,
        and create() (drivers, wizards)."""
        if not ({'is_official', 'partner_id', 'name'} & set(vals)) or self._nv_skip_dual_checks():
            return
        new_partner = None
        if vals.get('partner_id'):
            new_partner = self.env['res.partner'].browse(vals['partner_id'])
        for move in self:
            if move.company_id.is_official_company:
                continue
            numbered = move._nv_has_number()
            if numbered and 'name' in vals and vals['name'] != move.name:
                raise UserError(_("'%s' already has a number: it cannot be renamed.") % move.name)
            if numbered and 'is_official' in vals and bool(vals['is_official']) != move.is_official:
                continue  # Rule 1b in write() gives the error
            if (
                numbered and new_partner and new_partner != move.partner_id
                and new_partner.is_official != move.is_official
            ):
                raise UserError(_(
                    "'%s' already has a number: the partner can only be changed to "
                    "one of the same Official/Non-Official type."
                ) % move.name)
            if 'is_official' in vals:
                partner = new_partner if 'partner_id' in vals else move.partner_id
                changed = (bool(vals['is_official']) != move.is_official
                           or partner != move.partner_id)
                if changed and partner and bool(vals['is_official']) != partner.is_official:
                    raise UserError(self._nv_partner_mismatch_message(partner))

    def web_save(self, vals, specification, next_id=None):
        """Form save only (code creating entries - drivers, SO/PO invoicing,
        sync engine - calls create()/write() directly, never web_save): a NEW
        entry's Official flag must match its partner, whatever the order the
        form was filled in. Existing entries are checked in write()."""
        if not self and vals.get('partner_id') and 'is_official' in vals:
            company = (self.env['res.company'].browse(vals['company_id'])
                       if vals.get('company_id') else self.env.company)
            partner = self.env['res.partner'].browse(vals['partner_id'])
            if (
                not self._nv_skip_dual_checks()
                and not company.is_official_company
                and bool(vals['is_official']) != partner.is_official
            ):
                raise UserError(self._nv_partner_mismatch_message(partner))
        # journal entries: customers / vendors of the lines checked on save
        # (create() / write() below, form only)
        return super(AccountMove, self.with_context(nv_check_entry_partners=True)).web_save(
            vals, specification, next_id=next_id)

    # -------------------------------------------------------------------------
    # Manual journal entries: customers / vendors of the lines
    # -------------------------------------------------------------------------

    def _nv_entry_partner_lines(self):
        """Customer / vendor lines (receivable / payable account, with a
        partner) of a manual journal entry of an operating company; empty for
        other documents (invoices, payments, bank statement entries, mirrors,
        the Official Books company)."""
        self.ensure_one()
        if (
            self.move_type != 'entry'
            or self.is_mirror
            or self.origin_payment_id
            or self.statement_line_id
            or self.company_id.is_official_company
        ):
            return self.env['account.move.line']
        return self.line_ids.filtered(
            lambda l: l.partner_id
            and l.account_id.account_type in ('asset_receivable', 'liability_payable'))

    def _nv_check_entry_partners(self):
        """Form save of a draft journal entry: its customers / vendors are all
        of one type (P1 or P2) and the entry has that type, so an Official
        customer's entry is never posted Non-Official (missing in the Official
        Books) and the other way round."""
        if self._nv_skip_dual_checks():
            return
        for move in self.filtered(lambda m: m.state == 'draft'):
            partners = move._nv_entry_partner_lines().partner_id
            official = partners.filtered('is_official')
            non_official = partners - official
            if official and non_official:
                raise UserError(_(
                    "Official (P1) and Non-Official (P2) customers / vendors cannot be in "
                    "the same journal entry: %(official)s / %(non_official)s.",
                    official=official[:1].display_name, non_official=non_official[:1].display_name,
                ))
            wrong = non_official if move.is_official else official
            if wrong:
                raise UserError(_(
                    "%(partner)s is %(type)s, but this journal entry is %(entry)s. "
                    "Set the entry to %(type)s with the O/NO toggle, or use another partner.",
                    partner=wrong[:1].display_name,
                    type=_("Official") if wrong[:1].is_official else _("Non-Official"),
                    entry=_("Official") if move.is_official else _("Non-Official"),
                ))

    def _nv_entry_flag_confirmed(self):
        """A manual journal entry / payment needs no toggle click before
        posting: the toggle as shown is used - Official (copied to the
        Official Books) or Non-Official (Main only), also without a customer.
        Only an entry whose customers / vendors are Official while it is
        Non-Official still asks for it (they must have the same type)."""
        self.ensure_one()
        if self.move_type != 'entry' or self.company_id.is_official_company:
            return False
        if self.is_official or self.origin_payment_id:
            # Payments: the toggle as shown is used, whatever the customer.
            return True
        partners = self._nv_entry_partner_lines().partner_id
        return not any(partners.mapped('is_official'))

    # -------------------------------------------------------------------------
    # Sequence overrides (Odoo 19 native sequence.mixin)
    # -------------------------------------------------------------------------

    def _get_last_sequence_domain(self, relaxed=False):
        """
        EXTENDS account sequence.mixin.

        Appends an is_official filter so that Odoo's pattern-matching always
        searches within the same stream (O or NO). This gives Official and
        Non-Official entries fully independent counters within the same journal.
        """
        where_string, param = super()._get_last_sequence_domain(relaxed)
        if where_string and where_string != "WHERE FALSE":
            where_string += " AND is_official = %(nv_is_official)s"
            param['nv_is_official'] = self.is_official
            # Only continue from numbers of this stream's own prefix (e.g.
            # CSH11/2/...): one entry holding a number of the other stream can
            # no longer drag every following entry into that stream.
            base_prefix = (self.journal_id.seq_prefix_o if self.is_official
                           else self.journal_id.seq_prefix_no)
            if base_prefix:
                prefix = base_prefix
                if self.move_type in ('out_refund', 'in_refund'):
                    prefix = 'R%s' % prefix  # same as _get_starting_sequence()
                where_string += " AND sequence_prefix LIKE %(nv_seq_prefix)s"
                param['nv_seq_prefix'] = (
                    prefix.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '/%'
                )
        return where_string, param

    def _get_last_sequence(self, relaxed=False, with_prefix=None):
        """
        EXTENDS sequence.mixin.

        For Official entries that have an official_journal_id mapping, also
        checks the official company's journal to find the true last sequence.
        This prevents collisions when entries are posted directly in the
        official company (bypassing the sync engine).

        Example: Operating Co has INV/1/26/000003. Someone posts
        INV/1/26/000004 directly in the Official Co. Without this override
        the next Operating Co entry would also get 000004. With this
        override it correctly gets 000005.
        """
        local_last = super()._get_last_sequence(relaxed=relaxed, with_prefix=with_prefix)

        # Only applies to Official entries with a cross-company mapping
        if not self.is_official:
            return local_last
        official_journal = self.journal_id.sudo().official_journal_id
        if not official_journal:
            return local_last

        # Determine the sequence_prefix to search in the official journal
        if with_prefix:
            seq_prefix = with_prefix
        else:
            prefix = self.journal_id.seq_prefix_o
            if not prefix:
                return local_last
            if self.move_type in ('out_refund', 'in_refund'):
                # Match _get_starting_sequence()'s R-prefixed stream for
                # Credit/Debit Notes, so this cross-company check doesn't
                # mistake the plain Invoice stream for the last sequence.
                prefix = 'R%s' % prefix
            move_date = self.date or self.invoice_date or fields.Date.context_today(self)
            seq_prefix = '%s/%02d/' % (prefix, move_date.year % 100)

        # Find the highest-numbered posted entry in the official company's journal
        official_last_move = self.env['account.move'].sudo().search([
            ('journal_id', '=', official_journal.id),
            ('sequence_prefix', '=', seq_prefix),
            ('state', '=', 'posted'),
        ], order='sequence_number desc', limit=1)

        if not official_last_move:
            return local_last
        if not local_last:
            return official_last_move.name

        # Parse the local sequence number and compare
        try:
            _, local_fmt = self._get_sequence_format_param(local_last)
            local_seq_num = int(local_fmt.get('seq') or 0)
        except Exception:
            return local_last

        if official_last_move.sequence_number > local_seq_num:
            return official_last_move.name
        return local_last

    def _get_starting_sequence(self):
        """
        EXTENDS account sequence.mixin.

        Seeds the very first name for each stream in a given journal/period.
        Returns PREFIX/YY/000000 — Odoo increments to /000001 on first post.
        2-digit year (not 4) is safe here specifically BECAUSE there is
        always a non-digit separator ('/') immediately before and after it -
        Odoo's own regex-based continuation needs that separator to reliably
        tell the year apart from the prefix/counter; this is NOT safe for a
        flag digit glued directly onto the year with no separator (e.g.
        PREFIX/126/NNNNNN) - see the numeric-sequence engine below, which
        exists specifically to handle that combined-digit case safely
        instead of relying on this regex-based approach.

        Falls back to super() if the journal has no prefix configured, so that
        journals not set up for dual bookkeeping are completely unaffected.
        """
        self.ensure_one()
        journal = self.journal_id
        base_prefix = journal.seq_prefix_o if self.is_official else journal.seq_prefix_no
        if self.move_type in ('out_refund', 'in_refund'):
            # Credit/Debit Notes reuse the SAME Official/Non-Official prefix
            # as regular Invoices/Bills (e.g. BILL/1 or BILL/2, which already
            # carries the flag) with just an R prepended - so a refund of an
            # Official bill reads RBILL/1/26/000001, matching the Official
            # flag on BILL/1/26/000001 it reverses, instead of dropping the
            # flag entirely.
            prefix = 'R%s' % (base_prefix or journal.code or 'INV')
        else:
            prefix = base_prefix
            if not prefix:
                return super()._get_starting_sequence()
        move_date = self.date or self.invoice_date or fields.Date.context_today(self)
        return '%s/%02d/000000' % (prefix, move_date.year % 100)

    def _set_next_sequence(self):
        """
        EXTENDS sequence.mixin.

        Mirror entries are the only special case: they represent the SAME
        transaction as their source, so they reuse the source name without
        consuming a new slot. Everything else is delegated to Odoo's native
        locking/incrementing mechanism via super(), which now reliably
        produces PREFIX/YY/NNNNNN since _get_starting_sequence() above keeps
        the required separator around the year.

        DISABLED (not removed) below: the numeric-only CODE/FYY/NNNNNN
        engine (a digit flag glued directly onto the year, e.g. INV/126/...,
        with no separator between them) - kept for reference/possible future
        use, but currently inactive. See _get_starting_sequence()'s
        docstring for why that combined-digit format needs this separate
        engine instead of Odoo's regex-based continuation.
        """
        self.ensure_one()
        if self.is_mirror and self.source_move_ref:
            self.name = self.source_move_ref
            return
        # if self.journal_id.use_numeric_sequence:
        #     self.name = self._get_next_numeric_sequence_number()
        #     return
        return super()._set_next_sequence()

    # -------------------------------------------------------------------------
    # DISABLED (not removed) - numeric-only sequence engine (CODE/FYY/NNNNNN,
    # e.g. INV/126/000001 with the flag digit glued directly onto the year,
    # no separator between them). Superseded by the PREFIX/YY/NNNNNN approach
    # in _get_starting_sequence() above, which gets the same effective result
    # (short year, long counter) while staying inside Odoo's native
    # regex-based continuation logic. Kept here, commented out, in case this
    # engine is needed again later.
    # -------------------------------------------------------------------------

    # @api.depends('journal_id.use_numeric_sequence', 'is_official')
    # def _compute_name_placeholder(self):
    #     """
    #     EXTENDS account.move.
    #
    #     Odoo computes the greyed-out "what the number will look like"
    #     placeholder shown on a draft move via _get_starting_sequence(),
    #     a completely separate code path from _set_next_sequence() above -
    #     so without this override, a draft on a numeric-sequence journal
    #     would misleadingly preview the OLD PREFIX/YYYY/NNNN format while
    #     actually posting with CODE/FYY/NNNNNN. This recomputes the
    #     placeholder the same way the real number will be computed,
    #     read-only (no DB write, unlike _get_next_numeric_sequence_number).
    #     """
    #     super()._compute_name_placeholder()
    #     for move in self:
    #         if not move.journal_id.use_numeric_sequence:
    #             continue
    #         if move.name and move.name != '/':
    #             continue
    #         move_date = move.date or move.invoice_date or fields.Date.context_today(move)
    #         flag_year = move._get_numeric_sequence_flag_year(move.is_official, move_date)
    #         name_prefix = move._get_numeric_sequence_name_prefix(move.journal_id, move.is_official, move_date)
    #         highest = move._find_highest_numeric_sequence(move.journal_id, move.is_official, flag_year, [move.move_type])
    #         if not highest and move_date.year == move.journal_id.numeric_seq_continue_from_year:
    #             highest = (
    #                 move.journal_id.numeric_seq_continue_from_o if move.is_official
    #                 else move.journal_id.numeric_seq_continue_from_no
    #             ) or 0
    #         move.name_placeholder = '%s%06d' % (name_prefix, highest + 1)

    # def _get_numeric_sequence_flag_year(self, is_official, move_date=None):
    #     move_date = move_date or self.date or self.invoice_date or fields.Date.context_today(self)
    #     return '%s%02d' % ('1' if is_official else '2', move_date.year % 100)

    # def _get_numeric_sequence_name_prefix(self, journal, is_official, move_date=None):
    #     flag_year = self._get_numeric_sequence_flag_year(is_official, move_date)
    #     code = journal.code or 'INV'
    #     if self.move_type in ('out_refund', 'in_refund'):
    #         code = 'R%s' % code
    #     return '%s/%s/' % (code, flag_year)

    # def _find_highest_numeric_sequence(self, journal, is_official, flag_year, move_types):
    #     """
    #     Highest existing counter for this year+flag+document-type stream,
    #     checked both in this journal and - for Official entries - the
    #     official company's mapped journal too, mirroring the cross-company
    #     collision check that _get_last_sequence() already does for the
    #     slash-based format.
    #
    #     move_types restricts to the SAME document type (e.g. ['out_invoice']
    #     or ['out_refund']) so Invoices and Credit Notes count independently
    #     even though they share the same flag_year (INV/126/... vs
    #     RINV/126/... must never share a counter).
    #
    #     Matches on '/{flag_year}/' + 6 digits ANYWHERE in the name (not
    #     anchored to a specific journal code prefix), since a mirrored entry
    #     in the Official company keeps the Operating company's own journal
    #     code, which may differ from the Official journal's own code.
    #     """
    #     like_pattern = '%%/%s/______' % flag_year
    #     domain = [
    #         ('company_id', '=', journal.company_id.id),
    #         ('journal_id', '=', journal.id),
    #         ('is_official', '=', is_official),
    #         ('move_type', 'in', move_types),
    #         ('name', '=like', like_pattern),
    #         ('state', '=', 'posted'),
    #     ]
    #     move = self.env['account.move'].sudo().search(domain, order='name desc', limit=1)
    #     highest = int(move.name[-6:]) if move else 0
    #
    #     if is_official:
    #         official_journal = journal.sudo().official_journal_id
    #         if official_journal:
    #             official_move = self.env['account.move'].sudo().search([
    #                 ('company_id', '=', official_journal.company_id.id),
    #                 ('journal_id', '=', official_journal.id),
    #                 ('is_official', '=', True),
    #                 ('move_type', 'in', move_types),
    #                 ('name', '=like', like_pattern),
    #                 ('state', '=', 'posted'),
    #             ], order='name desc', limit=1)
    #             if official_move:
    #                 highest = max(highest, int(official_move.name[-6:]))
    #     return highest

    # def _get_next_numeric_sequence_number(self):
    #     self.ensure_one()
    #     journal = self.journal_id
    #     move_date = self.date or self.invoice_date or fields.Date.context_today(self)
    #     flag_year = self._get_numeric_sequence_flag_year(self.is_official, move_date)
    #     name_prefix = self._get_numeric_sequence_name_prefix(journal, self.is_official, move_date)
    #     self.flush_recordset()
    #     highest = self._find_highest_numeric_sequence(journal, self.is_official, flag_year, [self.move_type])
    #     if not highest and move_date.year == journal.numeric_seq_continue_from_year:
    #         highest = (
    #             journal.numeric_seq_continue_from_o if self.is_official
    #             else journal.numeric_seq_continue_from_no
    #         ) or 0
    #     return self._locked_increment_numeric(name_prefix, highest)

    # def _locked_increment_numeric(self, name_prefix, highest):
    #     """
    #     Mirrors sequence.mixin._locked_increment(): a plain search-then-assign
    #     is vulnerable to two invoices computing the same "next" number when
    #     posted close together (e.g. in the same batch/transaction, before
    #     either is visible as 'posted' to the other's search) - this instead
    #     tries to claim the candidate number directly against the database and
    #     retries with the next one on a collision, exactly like Odoo's own
    #     sequence engine does for the standard PREFIX/YYYY/NNNN format.
    #     """
    #     self.ensure_one()
    #     seq = highest
    #     with self.env.cr.savepoint(flush=False) as sp:
    #         while True:
    #             seq += 1
    #             candidate = '%s%06d' % (name_prefix, seq)
    #             try:
    #                 self.env.cr.execute(SQL(
    #                     "UPDATE %(table)s SET name = %(name)s WHERE id = %(id)s",
    #                     table=SQL.identifier(self._table),
    #                     name=candidate,
    #                     id=self.id,
    #                 ), log_exceptions=False)
    #                 return candidate
    #             except (pgerrors.UniqueViolation, pgerrors.ExclusionViolation):
    #                 sp.rollback()

    # @api.model
    # def _preview_next_numeric_sequence(self, journal, is_official):
    #     """Used by account_journal.py's preview fields (read-only, no move needed)."""
    #     move_date = fields.Date.context_today(self)
    #     flag_year = '%s%02d' % ('1' if is_official else '2', move_date.year % 100)
    #     name_prefix = '%s/%s/' % (journal.code or 'INV', flag_year)
    #     highest = self._find_highest_numeric_sequence(journal, is_official, flag_year, ['out_invoice'])
    #     if not highest and move_date.year == journal.numeric_seq_continue_from_year:
    #         highest = (journal.numeric_seq_continue_from_o if is_official else journal.numeric_seq_continue_from_no) or 0
    #     return '%s%06d' % (name_prefix, highest + 1)

    # -------------------------------------------------------------------------
    # Create override — set is_official from partner when creating from SO/PO
    # -------------------------------------------------------------------------

    @api.model
    def _nv_deferral_originals(self, vals):
        """The invoices / bills of a deferral entry being created (the
        deferred_original_move_ids commands of its values)."""
        ids = []
        for command in vals.get('deferred_original_move_ids') or []:
            if isinstance(command, (list, tuple)):
                if command[0] == 6:
                    ids += list(command[2])
                elif command[0] == 4:
                    ids.append(command[1])
            elif isinstance(command, int):
                ids.append(command)
        return self.browse(ids).sudo()

    @api.model_create_multi
    def create(self, vals_list):
        """D7: only the web form sends is_official_set (a field of the form,
        False until the user clicks the toggle or picks a partner); entries
        created in code by Odoo or other modules, and copies, count as set, so
        they are never blocked by "Require explicit Official/Non-Official
        selection"."""
        for vals in vals_list:
            # Only auto-set when not already supplied and not in Official Books company.
            # This covers programmatic creation (SO/PO invoice, batch billing, etc.)
            # where partner_id is in vals but is_official is not.
            reconcile_flag = self.env.context.get('nv_reconcile_is_official')
            company = (self.env['res.company'].browse(vals['company_id'])
                       if vals.get('company_id') else self.env.company)
            journal = self.env['account.journal'].browse(vals.get('journal_id') or [])
            if (
                journal
                and journal == journal.company_id.sudo().currency_exchange_journal_id
                and not journal.company_id.is_official_company
                # a reversal keeps the flag of the entry it reverses: the
                # reversal of an old mirrored (Official) exchange entry must
                # reverse its mirror too (sync_move)
                and not vals.get('reversed_entry_id')
            ):
                # exchange difference entries of an operating company are
                # always Non-Official (never mirrored, see _nv_is_exchange_entry),
                # whatever the default Official setting
                vals['is_official'] = False
                vals['is_official_set'] = True
            if (
                reconcile_flag is not None and 'is_official' not in vals
                and not company.is_official_company
            ):
                # write-off / transfer of the reconcile screen: the flag of
                # the lines it closes (wizard/account_reconcile_wizard.py)
                vals['is_official'] = reconcile_flag
            originals = self._nv_deferral_originals(vals)
            if originals and not company.is_official_company:
                # a deferral entry has the type of its invoice / bill: only
                # an Official one's are mirrored
                vals['is_official'] = originals[:1].is_official
            if 'is_official' not in vals and not self.env.company.is_official_company:
                partner_id = vals.get('partner_id')
                if partner_id:
                    partner = self.env['res.partner'].browse(partner_id)
                    vals['is_official'] = partner.is_official
            vals.setdefault('is_official_set', True)
        moves = super().create(vals_list)
        if self.env.context.get('nv_check_entry_partners'):
            moves._nv_check_entry_partners()
        return moves

    # -------------------------------------------------------------------------
    # Write override — field locking
    # -------------------------------------------------------------------------

    def write(self, vals):
        """
        Enforce rules around is_official:
        1. Cannot be changed once a move is posted.
        2. Cannot be set to False in the Official Books company.
        3. Can only be set to False by users with the appropriate group.
        4. Must match the partner's type; once numbered no partner of the
           other type, no rename (_nv_check_locked_after_number).
        """
        self._nv_check_locked_after_number(vals)
        if 'is_official' in vals:
            for move in self:
                # Rule 1: locked after posting
                if move.state == 'posted':
                    raise UserError(_(
                        "Cannot change the Official/Non-Official status of '%s' "
                        "after it has been posted."
                    ) % move.name)

                # Rule 1b: a draft that was posted before keeps its number on
                # repost, so switching stream would leave e.g. an Official number
                # on a Non-Official entry. Clearing the name in the same write
                # (as the Change to Non-Official wizard does) is allowed.
                if (
                    bool(vals['is_official']) != move.is_official
                    and move.posted_before
                    and move.name and move.name != '/'
                    and vals.get('name', move.name) not in (False, '/')
                ):
                    raise UserError(_(
                        "'%(name)s' already holds a number from the %(stream)s sequence, "
                        "so its Official/Non-Official status cannot be switched. Use the "
                        "'Change to Non-Official' button on the posted entry instead.",
                        name=move.name,
                        stream=_('Official') if move.is_official else _('Non-Official'),
                    ))

                # Rule 2: Official Books company — all transactions must stay Official
                if vals['is_official'] is False and move.company_id.is_official_company:
                    raise UserError(_(
                        "All transactions in the Official Books company must be Official. "
                        "The Non-Official flag cannot be used here."
                    ))

            # Mark the flag as explicitly set so require_official_flag validation passes.
            # We do this regardless of the value (True or False) — both are valid explicit choices.
            vals['is_official_set'] = True

            # Rule 3: only privileged users may mark as Non-Official
            if vals['is_official'] is False:
                can_set_no = (
                    self.env.user.has_group('nv_dual_bookkeeping.group_can_set_non_official')
                    or self.env.user.has_group('account.group_account_manager')
                )
                if not can_set_no:
                    raise AccessError(_(
                        "You do not have the rights to mark transactions as Non-Official. "
                        "Please contact your accounting manager."
                    ))

        result = super().write(vals)
        if self.env.context.get('nv_check_entry_partners') and {'is_official', 'line_ids'} & set(vals):
            self._nv_check_entry_partners()
        if {'invoice_date_due', 'line_ids', 'invoice_line_ids', 'ref'} & set(vals):
            # editable on a posted document: nothing is reposted, so the
            # mirror is updated here
            self.env['nv.sync.engine'].sync_posted_edits(
                self.filtered(lambda m: m.state == 'posted' and not m.is_mirror))
        return result

    # -------------------------------------------------------------------------
    # action_post override
    # -------------------------------------------------------------------------

    def action_post(self):
        """
        Pre-posting validations; the sync itself is triggered from _post().

        1. Require explicit O/NO selection when setting is enabled.
        2. Block direct posting in official company when setting is enabled.
        """
        ICP = self.env['ir.config_parameter'].sudo()

        for move in self:
            # Validation 1: explicit flag required before posting
            # Skipped for Official Books company — the toggle does not exist there and
            # all transactions are always Official, so no conscious choice is needed.
            require_flag = ICP.get_param(
                'nv_dual_bookkeeping.require_official_flag', 'False'
            ).strip().lower() in ('true', '1')
            if (
                require_flag and not move.is_official_set
                and not move.company_id.is_official_company
                and not move._nv_entry_flag_confirmed()
            ):
                raise UserError(_(
                    "Please explicitly set Official or Non-Official on '%s' before posting, "
                    "with the O/NO toggle of the form."
                ) % (move.name or move.ref or _('this transaction')))

            # Validation 2: block direct posting in official company
            block_direct = ICP.get_param(
                'nv_dual_bookkeeping.block_direct_posting_in_official', 'False'
            ).strip().lower() in ('true', '1')
            if block_direct and move.company_id.is_official_company and not move.is_mirror:
                raise UserError(_(
                    "Direct posting is disabled in the Official Books company. "
                    "Post transactions from the main operating company — "
                    "they will sync to '%s' automatically."
                ) % move.company_id.name)

        # Core posting - the sync to the official company runs in _post()
        # (below), so it also happens for bulk posting and automatic posting.
        return super().action_post()

    def _post(self, soft=True):
        """
        Trigger the sync engine after ANY posting, not only the Confirm button:
        bulk "Confirm Entries" from the list view and auto-post call _post()
        directly and never reach action_post() - such Official moves were left
        unsynced. action_post() itself also goes through here.
        """
        posted = super()._post(soft)
        for move in posted:
            if move.is_official and not move.is_mirror and move.state == 'posted':
                if move.company_id.official_company_id:
                    try:
                        self.env['nv.sync.engine'].sync_move(move)
                    except Exception as e:
                        # Non-blocking: log error but never raise to the user here.
                        # The sync engine itself writes an error log and sends a
                        # bus notification, so the user is informed without losing the post.
                        _logger.error(
                            "nv_dual_bookkeeping: Sync failed for move %s: %s",
                            move.name, str(e),
                        )
        return posted

    # -------------------------------------------------------------------------
    # Life-cycle of the mirror (D2)
    # -------------------------------------------------------------------------

    def _nv_is_exchange_entry(self):
        """An entry of its company's Exchange Difference journal (Odoo's and
        nv_double_currencies' exchange difference entries) - never mirrored.
        Except the reversal of an exchange entry that was mirrored (before
        this rule): it is mirrored, so its mirror is reversed too."""
        self.ensure_one()
        if self.reversed_entry_id and self.reversed_entry_id.sudo().nv_mirror_move_id:
            return False
        return bool(self.journal_id) and (
            self.journal_id == self.company_id.sudo().currency_exchange_journal_id)

    # Deferral entries (account_accountant): Main is the only source. Its
    # deferral entries are mirrored like any entry and linked to the mirror
    # invoice (sync_engine._link_deferrals); a mirror invoice generates none
    # of its own (they doubled), and its reset leaves them to their sources.

    def _generate_deferred_entries(self):
        """EXTENDS account_accountant: no own deferral entries for a mirror
        invoice - the mirrors of its source's deferral entries are linked to
        it. nv_double_currencies sets the LBP rate of the deferral entries
        after Odoo posted them, so after they were mirrored: their mirrors get
        the same rate."""
        if self.is_mirror:
            return
        result = super()._generate_deferred_entries()
        engine = self.env['nv.sync.engine']
        for deferral in self.deferred_move_ids.sudo().filtered('nv_mirror_move_id'):
            mirror = deferral.nv_mirror_move_id
            if deferral.rate_main_second and mirror.rate_main_second != deferral.rate_main_second:
                mirror.with_env(engine._mirror_env(mirror.company_id)).update_second_currency_rate(
                    deferral.rate_main_second)
        return result

    def _unlink_or_reverse(self):
        """EXTENDS account: the reset of a mirror invoice (context set by the
        sync engine) leaves its deferral entries alone - they are mirrors,
        reset / deleted / reversed with their sources (else reversed twice)."""
        if self.env.context.get('nv_mirror_keep_deferrals'):
            self = self.filtered(lambda m: not (m.is_mirror and m.deferred_original_move_ids))
        return super()._unlink_or_reverse()

    def _nv_mirrored(self):
        """The sources in self that have a mirror (sudo: the link points to
        the official company)."""
        return self.filtered(lambda move: move.sudo().nv_mirror_move_id)

    def button_draft(self):
        """EXTENDS account: reset to draft resets the mirror (D2), refused
        first when the mirror's period is locked in the Official Books.
        Also reached by account.payment.action_draft."""
        sources = self._nv_mirrored()
        engine = self.env['nv.sync.engine']
        engine.check_mirror_locks(sources, _("reset to draft"))
        result = super().button_draft()
        engine.reset_mirrors(sources)
        return result

    def button_cancel(self):
        """EXTENDS account: cancelling cancels the mirror (D2); Odoo resets a
        posted entry to draft first (button_draft above). Also reached by
        account.payment.action_cancel."""
        sources = self._nv_mirrored()
        engine = self.env['nv.sync.engine']
        engine.check_mirror_locks(sources, _("cancelled"))
        result = super().button_cancel()
        engine.cancel_mirrors(sources)
        return result

    def unlink(self):
        """EXTENDS account: deleting a draft source deletes its draft mirror
        (D2); refused while the mirror is posted."""
        sources = self._nv_mirrored().filtered(lambda move: move.state != 'posted')
        engine = self.env['nv.sync.engine']
        engine.check_mirrors_deletable(sources)
        deleted = [
            (source.name, source.company_id, source.sudo().nv_mirror_move_id)
            for source in sources
        ]
        result = super().unlink()
        engine.delete_mirrors(deleted)
        return result

    # -------------------------------------------------------------------------
    # Manual sync action
    # -------------------------------------------------------------------------

    def action_change_to_non_official(self):
        """Open the Change to Non-Official wizard on a posted Official entry."""
        self.ensure_one()
        self.env['nv.official.change.wizard']._check_move(self)
        return {
            'type': 'ir.actions.act_window',
            'name': _('Change to Non-Official'),
            'res_model': 'nv.official.change.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_move_id': self.id},
        }

    def action_compare_with_mirror(self):
        """Compare with Mirror button: the differences between these
        documents and their mirror (read-only)."""
        wizard = self.env['nv.mirror.check.wizard'].with_context(
            active_model='account.move', active_ids=self.ids).create({})
        return wizard.action_check()

    def action_manual_sync(self):
        """
        Manually trigger sync to the official company for a single posted move.
        Restricted to Sync Manager group.
        """
        self.ensure_one()
        if not self.env.user.has_group('nv_dual_bookkeeping.group_sync_manager'):
            raise AccessError(_("Only Dual Bookkeeping Sync Managers can trigger manual sync."))

        if self.state != 'posted':
            raise UserError(_("Only posted transactions can be synced."))
        if not self.is_official:
            raise UserError(_("Only Official transactions are synced to the official company."))
        if self.is_mirror:
            raise UserError(_("Mirror entries cannot be re-synced."))
        if not self.company_id.official_company_id:
            raise UserError(_(
                "No Official Company is configured for '%s'. "
                "Set it in Settings > Accounting > Dual Bookkeeping."
            ) % self.company_id.name)

        self.env['nv.sync.engine'].sync_move(self, triggered_by='manual')

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Sync Triggered'),
                'message': _('Synchronisation to the official company has been triggered.'),
                'type': 'success',
                'sticky': False,
            },
        }

    # -------------------------------------------------------------------------
    # Smart button action — open sync logs
    # -------------------------------------------------------------------------

    def action_view_sync_logs(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Sync Logs'),
            'res_model': 'nv.sync.log',
            'view_mode': 'list,form',
            'domain': [('source_move_id', '=', self.id)],
            'context': {'default_source_move_id': self.id},
        }
