import React, { useState } from 'react';
import { StyleSheet, Text, TextInput, View } from 'react-native';
import { ApiError, api } from '../../lib/api';
import { formatDate, toIsoDate } from '../../lib/format';
import { CalendarDateInput } from '../CalendarDateInput';
import { colors, radius, space } from '../theme';
import { Badge, Button, ConfirmDialog, ErrorView, Muted, Row, Section, Stat, s } from '../ui';
import { formatCost } from './WorkPlan';

export type LaborCost = { regular_cents: number; overtime_cents: number; labor_cents: number };
export type Budget = { original_cents: number; approved_labor_cents: number; pending_labor_cents: number; forecast_cents: number };
export type BudgetDetails = {
  original_regular_cents: number; original_overtime_cents: number; original_crane_cents: number;
  approved_at: string | null; has_planned_crane: boolean; approved_overtime_cents: number; pending_overtime_cents: number;
  report_version: string; unapproved_dates: string[];
};
export type BudgetCloseout = {
  revision: string; status: 'AWAITING_INVOICE' | 'INVOICED' | 'PAID' | 'NO_PAYMENT_DUE';
  payee: string; finalized_at: string; original_cents: number; final_cents: number; variance_cents: number;
  regular_cents: number; overtime_cents: number; crane_cents: number; adjustment_cents: number; adjustment_note: string;
  labor_variance_cents: number; crane_variance_cents: number; paid_cents: number; outstanding_cents: number;
  invoice: { reference: string; invoice_date: string; amount_cents: number } | null;
  payments: { reference: string; payment_date: string; amount_cents: number }[];
  days: (LaborCost & { work_date: string })[];
};

const statusLabels = { AWAITING_INVOICE: 'Awaiting invoice', INVOICED: 'Invoiced', PAID: 'Paid', NO_PAYMENT_DUE: 'No payment due' };

export function formatVariance(cents: number) {
  return `${cents > 0 ? '+' : cents < 0 ? '−' : ''}${formatCost(Math.abs(cents))}`;
}

function budgetVariance(cents: number) {
  return cents ? `${formatCost(Math.abs(cents))} ${cents > 0 ? 'over' : 'under'}` : 'On budget';
}

function readMoney(value: string) {
  const match = /^(-?)(\d+)(?:\.(\d{1,2}))?$/.exec(value.trim());
  if (!match) return null;
  const cents = Number(match[2]) * 100 + Number((match[3] ?? '').padEnd(2, '0'));
  return Number.isSafeInteger(cents) ? (match[1] ? -cents : cents) : null;
}

function AmountInput({ label, value, onChange, busy, adjustment = false }: {
  label: string; value: string; onChange: (value: string) => void; busy: boolean; adjustment?: boolean;
}) {
  return (
    <View style={styles.field}>
      <Text style={styles.label}>{label}</Text>
      <TextInput accessibilityLabel={label} placeholder={adjustment ? '0.00 or -25.00 for a credit' : '0.00'}
        value={value} onChangeText={onChange} editable={!busy} inputMode={adjustment ? 'text' : 'decimal'}
        style={s.input} maxLength={16} />
    </View>
  );
}

function CostLine({ label, value, signed = false }: { label: string; value: number; signed?: boolean }) {
  return <Row style={styles.line}>
    <Muted style={styles.grow}>{label}</Muted>
    <Text style={styles.label}>{signed ? formatVariance(value) : formatCost(value)}</Text>
  </Row>;
}

export function OriginalBudget({ budget, details }: { budget: Budget; details: BudgetDetails }) {
  return <Section title="Original budget" style={{ marginTop: 0 }}
    subtitle={details.approved_at ? `Work plan approved ${formatDate(details.approved_at)}` : 'Approved work plan'}>
    <Row style={styles.wrap}>
      <Stat label="Approved budget" value={formatCost(budget.original_cents)} />
      <Stat label="Planned regular crew" value={formatCost(details.original_regular_cents)} />
      <Stat label="Planned overtime" value={formatCost(details.original_overtime_cents)} />
      <Stat label="Planned crane rental" value={formatCost(details.original_crane_cents)} />
    </Row>
  </Section>;
}

function BudgetAction({ action, path, scheduleVersion, budget, details, closeout, onClose, reload }: {
  action: 'finalize' | 'invoice' | 'payment'; path: string; scheduleVersion: string; budget: Budget | null; details: BudgetDetails | null;
  closeout: BudgetCloseout | null; onClose: () => void; reload: () => Promise<void>;
}) {
  const [crane, setCrane] = useState('');
  const [adjustment, setAdjustment] = useState('');
  const [note, setNote] = useState('');
  const [reference, setReference] = useState('');
  const [dateText, setDateText] = useState('');
  const [amount, setAmount] = useState('');
  const [confirmation, setConfirmation] = useState<{ reportVersion: string; amount: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const craneCents = crane.trim() ? readMoney(crane) : details?.has_planned_crane ? null : 0;
  const adjustmentCents = adjustment.trim() ? readMoney(adjustment) : 0;
  const amountCents = readMoney(amount);
  const isoDate = toIsoDate(dateText);
  const finalizing = action === 'finalize';
  const invoicing = action === 'invoice';
  const finalPreview = budget && craneCents != null && adjustmentCents != null
    ? budget.approved_labor_cents + craneCents + adjustmentCents : null;
  const canFinalize = details && craneCents != null && craneCents >= 0 && finalPreview != null && finalPreview >= 0
    && (!adjustmentCents || !!note.trim());
  const canRecord = closeout && reference.trim() && isoDate && amountCents != null && amountCents > 0
    && (invoicing ? amountCents === closeout.final_cents : amountCents <= closeout.outstanding_cents);

  const save = async () => {
    if (finalizing ? !canFinalize || !confirmation : !canRecord) return;
    setConfirmation(null);
    setError(null);
    setBusy(true);
    try {
      await api.post(`${path}/budget/${action}`, finalizing ? {
        schedule_version: scheduleVersion, report_version: confirmation?.reportVersion,
        crane_cents: craneCents, adjustment_cents: adjustmentCents, adjustment_note: note.trim(),
      } : {
        schedule_version: scheduleVersion, revision: closeout?.revision, reference: reference.trim(),
        [invoicing ? 'invoice_date' : 'payment_date']: isoDate, amount_cents: amountCents,
      });
      await reload();
      onClose();
    } catch (e) {
      setError(e instanceof ApiError ? e : new ApiError(0, 'CLIENT', String(e)));
    } finally {
      setBusy(false);
    }
  };

  return <View style={styles.panel}>
    {finalizing ? <>
      {details?.has_planned_crane ? <AmountInput label="Actual crane rental (USD)" value={crane} onChange={setCrane} busy={busy} /> : null}
      <AmountInput label="Other approved adjustments (USD)" value={adjustment} onChange={setAdjustment} busy={busy} adjustment />
      {adjustmentCents ? <TextInput accessibilityLabel="Adjustment reason" placeholder="Explain the adjustment"
        value={note} onChangeText={setNote} editable={!busy} style={s.input} maxLength={400} /> : null}
      <Muted>Enter credits as negative amounts.</Muted>
      {finalPreview != null ? <CostLine label="Final amount for CX SP" value={finalPreview} /> : null}
    </> : <>
      <TextInput accessibilityLabel={invoicing ? 'CX SP invoice reference' : 'Payment reference'}
        placeholder={invoicing ? 'CX SP invoice reference' : 'Payment reference'} value={reference}
        onChangeText={setReference} editable={!busy} style={s.input} maxLength={120} />
      <CalendarDateInput label={invoicing ? 'Invoice date' : 'Payment date'} value={dateText} onChange={setDateText}
        minCalendarDate={invoicing ? undefined : closeout?.invoice?.invoice_date} disabled={busy} />
      <AmountInput label={invoicing ? 'Invoice amount (USD)' : 'Amount paid (USD)'} value={amount} onChange={setAmount} busy={busy} />
      {closeout ? <Muted>{invoicing ? `Invoice must match the approved amount of ${formatCost(closeout.final_cents)}.`
        : `Outstanding invoice balance ${formatCost(closeout.outstanding_cents)}.`}</Muted> : null}
    </>}
    {error ? <ErrorView error={error} onRetry={error.status === 409 ? () => void reload() : undefined} /> : null}
    <Row style={styles.wrap}>
      <Button small kind="secondary" title="Cancel" onPress={onClose} disabled={busy} />
      <Button small title={busy ? 'Saving…' : finalizing ? 'Finalize budget' : invoicing ? 'Save CX SP invoice' : 'Save payment'}
        disabled={busy || !(finalizing ? canFinalize : canRecord)} onPress={() => {
          if (details && finalizing && finalPreview != null) setConfirmation({ reportVersion: details.report_version, amount: finalPreview });
          else void save();
        }} />
    </Row>
    <ConfirmDialog open={!!confirmation} title="Finalize the budget?" confirmText="Finalize budget"
      message={`This locks the daily reports and approves ${formatCost(confirmation?.amount ?? 0)} payable to CX SP.`}
      onConfirm={() => void save()} onCancel={() => setConfirmation(null)} />
  </View>;
}

export function FinalBudget({ path, scheduleVersion, budget, details, closeout, payee,
  latestDate, windowEnded, canManage, reload, onOpenDay }: {
  path: string; scheduleVersion: string; budget: Budget | null; details: BudgetDetails | null; closeout: BudgetCloseout | null;
  payee: string | null; latestDate: string; windowEnded: boolean; canManage: boolean;
  reload: () => Promise<void>; onOpenDay: (date: string) => void;
}) {
  const [action, setAction] = useState<'finalize' | 'invoice' | 'payment' | null>(null);
  const [showDays, setShowDays] = useState(false);
  if ((!budget || !details) && !closeout?.invoice) return null;
  const nextApproval = details?.unapproved_dates[0];
  const nextAction = closeout ? !closeout.final_cents ? null : !closeout.invoice ? 'invoice'
    : closeout.outstanding_cents ? 'payment' : null : 'finalize';
  return <Section title={budget ? 'Final budget & CX SP payment' : 'CX SP invoice'}><View style={styles.group}>
    {closeout ? <>
      <Row style={styles.wrap}>
        <Stat label="Final approved cost" value={formatCost(closeout.final_cents)} />
        <Stat label="Over / under budget" value={budgetVariance(closeout.variance_cents)} />
        <Stat label="Paid to CX SP" value={formatCost(closeout.paid_cents)} />
        <Stat label="Amount still to pay" value={formatCost(closeout.outstanding_cents)} />
      </Row>
      <View style={styles.panel}>
        <Text style={styles.label}>Budget reconciliation</Text>
        <CostLine label="Original budget" value={closeout.original_cents} />
        <CostLine label="Approved daily crew differences" value={closeout.labor_variance_cents} signed />
        <CostLine label="Crane rental difference" value={closeout.crane_variance_cents} signed />
        <CostLine label="Other approved adjustments" value={closeout.adjustment_cents} signed />
        {closeout.adjustment_note ? <Muted>{closeout.adjustment_note}</Muted> : null}
        <Muted>{`Finalized ${formatDate(closeout.finalized_at)}`}</Muted>
      </View>
      <View style={styles.panel}>
        <Row style={styles.wrap}>
          <Text style={[styles.label, styles.grow]}>CX SP invoice breakdown</Text>
          <Badge text={statusLabels[closeout.status]} color={closeout.outstanding_cents ? colors.info : colors.ok} />
        </Row>
        <Muted>{`Payee · ${closeout.payee}`}</Muted>
        <CostLine label="Regular crew work" value={closeout.regular_cents} />
        <CostLine label="Approved overtime" value={closeout.overtime_cents} />
        {closeout.crane_cents ? <CostLine label="Crane rental" value={closeout.crane_cents} /> : null}
        {closeout.adjustment_cents ? <CostLine label="Other approved adjustments" value={closeout.adjustment_cents} signed /> : null}
        <CostLine label="Invoice total" value={closeout.final_cents} />
        {closeout.invoice ? <Muted>{`Invoice ${closeout.invoice.reference} · ${formatDate(closeout.invoice.invoice_date)}`}</Muted> : null}
        {closeout.payments.map((payment) => <CostLine key={payment.reference}
          label={`Payment ${payment.reference} · ${formatDate(payment.payment_date)}`} value={payment.amount_cents} />)}
        {closeout.days.length ? <Row>
          <Button small kind="secondary" title={showDays ? 'Hide daily breakdown' : 'Show daily breakdown'} onPress={() => setShowDays(!showDays)} />
        </Row> : null}
        {showDays ? closeout.days.map((day) => <Row key={day.work_date} style={styles.wrap}>
          <Muted style={styles.grow}>{`${formatDate(day.work_date)} · Regular ${formatCost(day.regular_cents)} · OT ${formatCost(day.overtime_cents)}`}</Muted>
          <Button small kind="secondary" title={`View ${formatDate(day.work_date)} report`} onPress={() => onOpenDay(day.work_date)} />
        </Row>) : null}
      </View>
    </> : budget && details ? <>
      <Row style={styles.wrap}>
        <Stat label="Forecast final cost" value={formatCost(budget.forecast_cents)} />
        <Stat label="Approved crew cost to date" value={formatCost(budget.approved_labor_cents)}
          hint={`Includes ${formatCost(details.approved_overtime_cents)} overtime`} />
        <Stat label="Pending crew cost" value={formatCost(budget.pending_labor_cents)}
          hint={`Includes ${formatCost(details.pending_overtime_cents)} overtime`} />
      </Row>
      {windowEnded && nextApproval ? <Row style={styles.wrap}>
        <Muted>{`${details.unapproved_dates.length} daily report(s) still need approval before closing the budget.`}</Muted>
        {nextApproval <= latestDate ? <Button small kind="secondary" title={`Open ${formatDate(nextApproval)}`}
          onPress={() => onOpenDay(nextApproval)} /> : null}
      </Row> : null}
    </> : null}
    {canManage && nextAction && (nextAction !== 'finalize' || (details && payee && windowEnded && !nextApproval)) ? (
      action === nextAction ? <BudgetAction key={action} action={action} path={path} scheduleVersion={scheduleVersion}
        budget={budget} details={details} closeout={closeout} reload={reload} onClose={() => setAction(null)} /> : <Row>
        <Button small title={nextAction === 'finalize' ? 'Review final budget' : nextAction === 'invoice' ? 'Record CX SP invoice' : 'Record payment'}
          onPress={() => setAction(nextAction)} />
      </Row>
    ) : null}
  </View></Section>;
}

const styles = StyleSheet.create({
  wrap: { flexWrap: 'wrap', alignItems: 'center', gap: space(2) },
  line: { justifyContent: 'space-between', gap: space(3) },
  panel: { gap: space(2), padding: space(3), borderWidth: 1, borderColor: colors.border, borderRadius: radius.lg },
  group: { gap: space(3) },
  field: { gap: space(1) },
  grow: { flex: 1, minWidth: 0 },
  label: { color: colors.text, fontSize: 14, fontWeight: '600' },
});
