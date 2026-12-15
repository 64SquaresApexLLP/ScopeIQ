import React, { useState } from 'react';
import { Pressable, StyleSheet, Text, TextInput, View } from 'react-native';
import { colors, font, radius, space, tint } from '../theme';
import { Button, Icon, Muted, Row, s } from '../ui';

const CRANE_ROLES = new Set(['Crane operator', 'Signal persons', 'Spotter']);
export const nonCraneRoles = new Set(['Site Supervisor', 'Tower Technicians/Riggers', 'Ground Technicians']);
const crewRoleOrder = new Map([...nonCraneRoles, ...CRANE_ROLES].map((role, index) => [role, index]));
export const compareCrewRoles = (first: string, second: string) =>
  (crewRoleOrder.get(first) ?? crewRoleOrder.size) - (crewRoleOrder.get(second) ?? crewRoleOrder.size);
// Standard hydraulic crane rental from US_5G_Crew_and_Crane_Rate_Summary.
export const defaultCraneRentalRateCents = 320_000;
const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
export const formatCost = (cents: number) => usd.format(cents / 100);
export const standardCrewPayTerms = { workday_hours: 8, overtime_premium_percent: 50 };

export type WorkPhase = {
  activity: string;
  start_time: string;
  end_time: string;
  crew_indices: number[];
};

export type WorkDay = {
  activity: string;
  crane: boolean;
  role_counts: Record<string, number>;
  staffing?: Record<string, number>;
  phases?: WorkPhase[];
};

type WorkPlanCosts = {
  roles: { role: string; rate_cents: number; person_days: number; cost_cents: number; overtime_cents?: number }[];
  crew_cents: number;
  crane_days: number;
  crane_cents: number;
  total_cents: number;
};

export type WorkPlan = {
  days: WorkDay[];
  role_rates_cents: Record<string, number>;
  crane_rate_cents: number | null;
  planned_workday_hours?: number;
  costs?: WorkPlanCosts | null;
};

export type WorkPlanDraft = {
  days: WorkDay[];
  rates: Record<string, string>;
  craneRate: string;
  craneWorkdays: string | null;
  fallbackWorkdays: string;
  plannedWorkdayHours: string;
};

const blankDay = (activity: string): WorkDay => ({ activity, crane: false, role_counts: {} });

export function createWorkPlanDraft(plan: WorkPlan | null | undefined, activities: string[]): WorkPlanDraft {
  const savedDays = plan?.days.length ? plan.days : null;
  return {
    days: savedDays ?? activities.map(blankDay),
    rates: Object.fromEntries(Object.entries(plan?.role_rates_cents ?? {}).map(([role, cents]) => [role, (cents / 100).toFixed(2)])),
    craneRate: plan?.crane_rate_cents == null ? '' : (plan.crane_rate_cents / 100).toFixed(2),
    craneWorkdays: savedDays?.flatMap((day, index) => day.crane ? [index + 1] : []).join(', ') ?? null,
    fallbackWorkdays: '',
    plannedWorkdayHours: String(plan?.planned_workday_hours ?? standardCrewPayTerms.workday_hours),
  };
}

export function parseRate(value: string) {
  const match = /^(\d*)(?:\.(\d{0,2}))?$/.exec(value.trim());
  if (!match || (!match[1] && !match[2])) return null;
  const cents = Number(match[1]) * 100 + Number((match[2] ?? '').padEnd(2, '0'));
  return cents <= 99_999_999 ? cents : null;
}

function craneWorkdayNumbers(value: string, totalDays: number) {
  const parts = value.split(',').map((part) => part.trim());
  if (!parts.every((part) => /^\d{1,3}$/.test(part) && Number(part) >= 1 && Number(part) <= totalDays)) return null;
  const numbers = new Set(parts.map(Number));
  return numbers.size === parts.length ? numbers : null;
}

export function prepareWorkPlan(draft: WorkPlanDraft, counts: Record<string, number>, usesCrane: boolean,
  plannedCraneDays: number | readonly number[] = 0) {
  const fallback = /^\d{1,3}$/.test(draft.fallbackWorkdays) && Number(draft.fallbackWorkdays) <= 366
    ? Number(draft.fallbackWorkdays) : 0;
  const source = draft.days.length ? draft.days : Array.from({ length: fallback }, () => blankDay('Construction work'));
  const defaultWorkdays = typeof plannedCraneDays === 'number'
    ? source.flatMap((_, index) => index < plannedCraneDays ? [index + 1] : []) : plannedCraneDays;
  const craneWorkdays = !usesCrane ? null : draft.craneWorkdays == null ? new Set(defaultWorkdays)
    : craneWorkdayNumbers(draft.craneWorkdays, source.length);
  const days = source.map((day, index) => {
    const crane = craneWorkdays?.has(index + 1) ?? false;
    const role_counts = Object.fromEntries(Object.entries(counts)
      .filter(([role]) => (crane || !CRANE_ROLES.has(role)) && day.role_counts[role] != null)
      .map(([role, count]) => [role, Math.min(count, day.role_counts[role])]));
    return { activity: day.activity.trim() || 'Construction work', crane, role_counts,
      ...(day.phases?.length ? { phases: day.phases } : {}) };
  });
  const rates: Record<string, number> = {};
  let invalidRate = false;
  for (const role of Object.keys(counts)) {
    const value = draft.rates[role]?.trim();
    if (!value) continue;
    const rate = parseRate(value);
    if (rate == null) invalidRate = true;
    else rates[role] = rate;
  }
  const craneRate = usesCrane && draft.craneRate.trim() ? parseRate(draft.craneRate) : null;
  if (usesCrane && draft.craneRate.trim() && craneRate == null) invalidRate = true;
  const hoursInput = draft.plannedWorkdayHours.trim();
  const hours = Number(hoursInput);
  const plannedHours = /^\d{1,2}(?:\.\d{1,2})?$/.test(hoursInput) && hours >= 1 && hours <= 24
    && Number.isInteger(hours * 4) ? hours : undefined;
  const plan: WorkPlan = { days, role_rates_cents: rates, crane_rate_cents: craneRate, planned_workday_hours: plannedHours };
  const craneDays = days.filter((day) => day.crane).length;
  const invalidCraneWorkdays = usesCrane && !!draft.craneWorkdays?.trim() && !craneWorkdays;
  const complete = !invalidRate && days.length > 0 && Object.keys(counts).length > 0
    && Object.keys(counts).length === Object.keys(rates).length
    && (!usesCrane || (craneDays > 0 && craneRate != null));
  if (!complete || plannedHours == null) return { plan, invalidCraneWorkdays, costs: null };

  const { workday_hours: regularHours, overtime_premium_percent: premium } = standardCrewPayTerms;
  const overtimeHours = Math.max(0, plannedHours - regularHours);
  const roles = Object.entries(counts).map(([role, count]) => {
    const personDays = days.reduce((total, day) => (
      total + (CRANE_ROLES.has(role) && !day.crane ? 0 : day.role_counts[role] ?? count)
    ), 0);
    const rate = rates[role];
    const overtimePerDay = Math.round(rate * overtimeHours * (1 + premium / 100) / regularHours);
    const overtimeCents = personDays * overtimePerDay;
    return { role, person_days: personDays, rate_cents: rate, overtime_cents: overtimeCents,
      cost_cents: personDays * rate + overtimeCents };
  });
  const crewCents = roles.reduce((total, role) => total + role.cost_cents, 0);
  const craneCents = craneDays * (craneRate ?? 0);
  const costs: WorkPlanCosts = {
    roles, crew_cents: crewCents, crane_days: craneDays, crane_cents: craneCents, total_cents: crewCents + craneCents,
  };
  return { plan, invalidCraneWorkdays, costs };
}

export function CostBreakdown({ costs, craneRate, showTotal = true, finalized = false }: {
  costs: WorkPlanCosts; craneRate: number | null; showTotal?: boolean; finalized?: boolean;
}) {
  const roles = [...costs.roles].sort((first, second) => compareCrewRoles(first.role, second.role));
  return (
    <View style={styles.box}>
      {roles.map((entry) => (
        <Row key={entry.role} style={styles.costRow}>
          <View style={styles.costLabel}>
            <Text style={styles.title}>{entry.role}</Text>
            <Muted>{`${entry.person_days} person-day${entry.person_days === 1 ? '' : 's'} × ${formatCost(entry.rate_cents)}`}</Muted>
            {entry.overtime_cents ? <Muted>{`Planned overtime · ${formatCost(entry.overtime_cents)}`}</Muted> : null}
          </View>
          <Text style={styles.costAmount}>{formatCost(entry.cost_cents)}</Text>
        </Row>
      ))}
      <Row style={styles.costRow}>
        <Muted style={styles.costDescription}>Total crew cost</Muted>
        <Text style={styles.costAmount}>{formatCost(costs.crew_cents)}</Text>
      </Row>
      {costs.crane_days > 0 && craneRate != null ? (
        <Row style={styles.costRow}>
          <Muted style={styles.costDescription}>{`Crane rental · ${costs.crane_days} day${costs.crane_days === 1 ? '' : 's'} × ${formatCost(craneRate)}`}</Muted>
          <Text style={styles.costAmount}>{formatCost(costs.crane_cents)}</Text>
        </Row>
      ) : null}
      {showTotal ? <Row style={styles.costTotalRow}>
        <Text style={[styles.title, styles.costDescription]}>{finalized ? 'Total cost' : 'Total estimated cost'}</Text>
        <Text style={styles.total}>{formatCost(costs.total_cents)}</Text>
      </Row> : null}
    </View>
  );
}

function CraneWorkdayStepper({ count, max, disabled, onStep }: {
  count: number; max: number; disabled: boolean; onStep: (delta: 1 | -1) => void;
}) {
  return <View style={styles.dayStepper}>
    <Text style={styles.dayCount} accessibilityLiveRegion="polite" accessibilityLabel={`Crane workdays, ${count}`}>{count}</Text>
    <View style={styles.dayArrows}>
      {([1, -1] as const).map((delta) => {
        const increases = delta === 1;
        const unavailable = disabled || (increases ? count >= max : count === 0);
        return <Pressable key={delta} accessibilityRole="button"
          accessibilityLabel={`${increases ? 'Increase' : 'Decrease'} crane workdays`}
          accessibilityState={{ disabled: unavailable }} disabled={unavailable} onPress={() => onStep(delta)}
          style={({ pressed }) => [styles.dayArrow, !increases && styles.dayArrowDivider, pressed && styles.dayArrowPressed]}>
          <Icon name={increases ? 'chevron-up' : 'chevron-down'} size={17} color={unavailable ? colors.faint : colors.accent} />
        </Pressable>;
      })}
    </View>
  </View>;
}

export function UsdDailyRateInput({ value, label, disabled, onChange, showUnit = false }: {
  value: string; label: string; disabled: boolean; onChange: (value: string) => void; showUnit?: boolean;
}) {
  const [focused, setFocused] = useState(false);

  return <Row style={{ ...styles.currencyField, borderColor: focused ? colors.accent : colors.borderStrong }}>
    <Muted>$</Muted>
    <TextInput style={styles.currencyInput} accessibilityLabel={label}
      placeholder="0.00" placeholderTextColor={colors.faint} value={value} onChangeText={onChange}
      onFocus={() => setFocused(true)} onBlur={() => setFocused(false)}
      keyboardType="decimal-pad" maxLength={12} editable={!disabled} />
    {showUnit ? <Muted style={styles.currencyUnit}>USD / day</Muted> : null}
  </Row>;
}

export function WorkPlanEstimate({ draft, usesCrane, busy, quote, onChange, onCraneRateChange, showFullBreakdown = false }: {
  draft: WorkPlanDraft;
  usesCrane: boolean;
  busy: boolean;
  quote: ReturnType<typeof prepareWorkPlan>;
  onChange: React.Dispatch<React.SetStateAction<WorkPlanDraft>>;
  onCraneRateChange?: (value: string) => void;
  showFullBreakdown?: boolean;
}) {
  const [showBreakdown, setShowBreakdown] = useState(false);
  const { plan, costs, invalidCraneWorkdays } = quote;
  const workdays = plan.days.length;
  const selectedCount = plan.days.filter((day) => day.crane).length;
  const craneRate = plan.crane_rate_cents;
  const stepCraneDays = (delta: 1 | -1) => onChange((previous) => {
    const days = previous.craneWorkdays == null
      ? plan.days.flatMap((day, index) => day.crane ? [index + 1] : [])
      : [...(craneWorkdayNumbers(previous.craneWorkdays, workdays) ?? [])];
    const count = Math.max(0, Math.min(workdays, days.length + delta));
    const kept = days.sort((a, b) => a - b).slice(0, count);
    const selected = new Set(kept);
    const last = kept[kept.length - 1] ?? 0;
    for (let day = last + 1; selected.size < count && day <= workdays; day += 1) selected.add(day);
    for (let day = last - 1; selected.size < count && day > 0; day -= 1) selected.add(day);
    return { ...previous, craneWorkdays: [...selected].sort((a, b) => a - b).join(', ') };
  });
  const pendingMessage = !workdays ? 'Enter the estimated workdays.'
    : usesCrane && !selectedCount ? 'Set the number of days that need a crane.'
      : usesCrane && plan.crane_rate_cents == null ? 'A crane rental rate is required.'
        : 'Daily rates are required for each staffed role.';

  return (
    <View style={showFullBreakdown ? styles.fullEstimate : styles.estimate}>
      <View style={showFullBreakdown ? styles.fullEstimateControls : styles.estimateBody}>
        <Row style={styles.estimateRow}>
          <Text accessibilityRole="header" style={styles.estimateTitle}>Cost estimate</Text>
          {workdays ? <Muted>{`${workdays} ${workdays === 1 ? 'workday' : 'workdays'}`}</Muted> : null}
        </Row>
        {!draft.days.length ? <View style={styles.field}>
          <Text style={styles.title}>Estimated working days</Text>
          <TextInput style={s.input} keyboardType="number-pad" accessibilityLabel="Estimated working days"
            value={draft.fallbackWorkdays} maxLength={3} editable={!busy}
            onChangeText={(value) => onChange((previous) => ({ ...previous, fallbackWorkdays: value }))} />
        </View> : null}
        <View style={styles.field}>
          <Text style={styles.title}>Planned crew hours per workday</Text>
          <TextInput style={s.input} keyboardType="decimal-pad" accessibilityLabel="Planned crew hours per workday"
            value={draft.plannedWorkdayHours} maxLength={5} editable={!busy}
            onChangeText={(value) => onChange((previous) => ({ ...previous, plannedWorkdayHours: value.replace(',', '.') }))} />
          {plan.planned_workday_hours == null ? <Text style={styles.workdayError}>
            Enter 1 to 24 hours in 15-minute increments.
          </Text> : null}
        </View>
        {usesCrane && onCraneRateChange ? <View style={styles.field}>
          <Text style={styles.title}>Crane rental rate</Text>
          <UsdDailyRateInput value={draft.craneRate} label="Crane rental rate in USD per day"
            onChange={onCraneRateChange} disabled={busy} showUnit />
          <Muted>{`Standard hydraulic crane reference rate is ${formatCost(defaultCraneRentalRateCents)} per day.`}</Muted>
        </View> : null}
        {usesCrane && workdays > 0 ? <View style={styles.field}>
          <Text style={styles.title}>Crane workdays</Text>
          <CraneWorkdayStepper count={selectedCount} max={workdays} disabled={busy} onStep={stepCraneDays} />
          {invalidCraneWorkdays ? <Text style={styles.workdayError}>Set the crane workday count for the updated schedule.</Text> : null}
        </View> : null}
      </View>
      {showFullBreakdown && costs ? <CostBreakdown costs={costs} craneRate={craneRate} /> : <View style={styles.estimateSummary}>
        {usesCrane && selectedCount > 0 && craneRate != null ? <Row style={styles.estimateRow}>
          <Muted>{`Crane rental · ${selectedCount} ${selectedCount === 1 ? 'day' : 'days'} × ${formatCost(craneRate)}`}</Muted>
          <Text accessibilityLiveRegion="polite" style={styles.title}>{formatCost(selectedCount * craneRate)}</Text>
        </Row> : null}
        <Row style={styles.estimateRow}>
          <Text style={styles.title}>Estimated total</Text>
          {costs ? <Text accessibilityLiveRegion="polite" style={styles.estimateAmount}>{formatCost(costs.total_cents)}</Text>
            : <Muted>Pending</Muted>}
        </Row>
        {costs ? <Button small kind="ghost" style={styles.breakdownButton}
          iconRight={showBreakdown ? 'chevron-up' : 'chevron-down'} title={showBreakdown ? 'Hide breakdown' : 'View breakdown'}
          onPress={() => setShowBreakdown((current) => !current)} />
          : !invalidCraneWorkdays && plan.planned_workday_hours != null ? <Muted style={styles.pending}>{pendingMessage}</Muted> : null}
        {costs && showBreakdown ? <CostBreakdown costs={costs} craneRate={plan.crane_rate_cents} showTotal={false} /> : null}
      </View>}
    </View>
  );
}

export function WorkPlanCostSummary({ plan, finalized }: { plan: WorkPlan; finalized: boolean }) {
  if (!plan.costs) return null;
  return (
    <View style={styles.section}>
      <Text accessibilityRole="header" style={styles.title}>Budget breakdown</Text>
      <CostBreakdown costs={plan.costs} craneRate={plan.crane_rate_cents} finalized={finalized} />
    </View>
  );
}

const styles = StyleSheet.create({
  section: { gap: space(2), paddingTop: space(3), borderTopWidth: 1, borderColor: colors.border },
  title: { color: colors.text, fontSize: 14, fontWeight: '600' },
  total: { color: colors.accent, fontSize: 16, fontWeight: '700', fontVariant: ['tabular-nums'] },
  box: { gap: space(2), padding: space(3), borderRadius: radius.md, borderWidth: 1, borderColor: colors.border,
    backgroundColor: colors.surface },
  costRow: { flexWrap: 'nowrap', gap: space(3) },
  costTotalRow: { flexWrap: 'nowrap', gap: space(3), borderTopWidth: 1,
    borderTopColor: colors.border, paddingTop: space(2), marginTop: space(1) },
  costLabel: { flex: 1, minWidth: 0, gap: space(0.5) },
  costDescription: { flex: 1, minWidth: 0 },
  costAmount: { color: colors.text, fontSize: 14, fontWeight: '600', textAlign: 'right', fontVariant: ['tabular-nums'] },
  estimate: { borderWidth: 1, borderColor: colors.border, borderRadius: radius.lg, backgroundColor: colors.surface },
  estimateBody: { padding: space(4), gap: space(4) },
  fullEstimate: { gap: space(3) },
  fullEstimateControls: { gap: space(3) },
  estimateTitle: { fontFamily: font.heading, color: colors.text, fontSize: 17, fontWeight: '700' },
  estimateRow: { flexWrap: 'wrap', justifyContent: 'space-between', gap: space(2) },
  field: { gap: space(2) },
  currencyField: { ...s.input, paddingVertical: 0, paddingHorizontal: space(3), gap: space(2), flexWrap: 'nowrap' },
  currencyInput: { flex: 1, minWidth: 0, color: colors.text, fontFamily: font.family, fontSize: 15,
    paddingVertical: space(2.5), paddingHorizontal: 0, fontVariant: ['tabular-nums'] },
  currencyUnit: { borderLeftWidth: 1, borderLeftColor: colors.border, paddingLeft: space(2), fontSize: 12 },
  dayStepper: { alignSelf: 'flex-start', flexDirection: 'row', alignItems: 'center', width: 112,
    borderWidth: 1, borderColor: colors.borderStrong, borderRadius: radius.md, backgroundColor: colors.surface },
  dayCount: { flex: 1, textAlign: 'center', color: colors.text, fontSize: 16, fontVariant: ['tabular-nums'] },
  dayArrows: { width: 44, borderLeftWidth: 1, borderLeftColor: colors.border },
  dayArrow: { minHeight: 32, alignItems: 'center', justifyContent: 'center' },
  dayArrowDivider: { borderTopWidth: 1, borderTopColor: colors.border },
  dayArrowPressed: { backgroundColor: colors.surfaceAlt },
  workdayError: { color: tint.warn.fg, fontSize: 13 },
  estimateSummary: { padding: space(4), gap: space(1), borderTopWidth: 1, borderTopColor: colors.border,
    borderBottomLeftRadius: radius.lg, borderBottomRightRadius: radius.lg, backgroundColor: colors.surfaceAlt },
  estimateAmount: { fontFamily: font.heading, color: colors.accent, fontSize: 23, fontWeight: '800', fontVariant: ['tabular-nums'] },
  pending: { fontSize: 12 },
  breakdownButton: { alignSelf: 'flex-start', paddingHorizontal: 0 },
});
