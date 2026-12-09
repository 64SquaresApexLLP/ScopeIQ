import React, { useState } from 'react';
import { Pressable, StyleSheet, Text, TextInput, View } from 'react-native';
import { colors, radius, space, tint } from '../theme';
import { Badge, Button, Icon, Muted, Row, s } from '../ui';

const CRANE_ROLES = new Set(['Crane operator', 'Signal persons', 'Spotter']);
const usd = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
export const formatCost = (cents: number) => usd.format(cents / 100);

export type WorkDay = {
  activity: string;
  crane: boolean;
  role_counts: Record<string, number>;
  staffing?: Record<string, number>;
};

type WorkPlanCosts = {
  roles: { role: string; rate_cents: number; person_days: number; cost_cents: number }[];
  crew_cents: number;
  crane_days: number;
  crane_cents: number;
  total_cents: number;
};

export type WorkPlan = {
  days: WorkDay[];
  role_rates_cents: Record<string, number>;
  crane_rate_cents: number | null;
  costs?: WorkPlanCosts | null;
};

export type WorkPlanDraft = { days: WorkDay[]; rates: Record<string, string>; craneRate: string };

const blankDay = (activity = ''): WorkDay => ({ activity, crane: false, role_counts: {} });

export function createWorkPlanDraft(plan: WorkPlan | null | undefined, activities: string[]): WorkPlanDraft {
  return {
    days: plan?.days.length ? plan.days : (activities.length ? activities.map(blankDay) : [blankDay()]),
    rates: Object.fromEntries(Object.entries(plan?.role_rates_cents ?? {}).map(([role, cents]) => [role, (cents / 100).toFixed(2)])),
    craneRate: plan?.crane_rate_cents == null ? '' : (plan.crane_rate_cents / 100).toFixed(2),
  };
}

function parseRate(value: string) {
  const match = /^(\d*)(?:\.(\d{0,2}))?$/.exec(value.trim());
  if (!match || (!match[1] && !match[2])) return null;
  const cents = Number(match[1]) * 100 + Number((match[2] ?? '').padEnd(2, '0'));
  return cents <= 99_999_999 ? cents : null;
}

function dayRoles(counts: Record<string, number>, crane: boolean) {
  return Object.entries(counts).filter(([role]) => crane || !CRANE_ROLES.has(role));
}

export function prepareWorkPlan(draft: WorkPlanDraft, counts: Record<string, number>, usesCrane: boolean) {
  const days = draft.days.map((day) => {
    const crane = usesCrane && day.crane;
    const role_counts = Object.fromEntries(dayRoles(counts, crane)
      .filter(([role]) => day.role_counts[role] != null)
      .map(([role, count]) => [role, Math.min(count, day.role_counts[role])]));
    return { activity: day.activity.trim(), crane, role_counts };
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
  const plan: WorkPlan = { days, role_rates_cents: rates, crane_rate_cents: craneRate };
  const craneDays = days.filter((day) => day.crane).length;
  const complete = !invalidRate && days.length > 0 && days.every((day) => day.activity)
    && Object.keys(counts).length === Object.keys(rates).length
    && (!usesCrane || (craneDays > 0 && craneRate != null));
  if (!complete) return { plan, invalidRate, costs: null };

  const roles = Object.entries(counts).map(([role, count]) => {
    const personDays = days.reduce((total, day) => (
      total + (CRANE_ROLES.has(role) && !day.crane ? 0 : day.role_counts[role] ?? count)
    ), 0);
    return { role, person_days: personDays, rate_cents: rates[role], cost_cents: personDays * rates[role] };
  });
  const crewCents = roles.reduce((total, role) => total + role.cost_cents, 0);
  const craneCents = craneDays * (craneRate ?? 0);
  const costs: WorkPlanCosts = {
    roles, crew_cents: crewCents, crane_days: craneDays, crane_cents: craneCents, total_cents: crewCents + craneCents,
  };
  return { plan, invalidRate, costs };
}

function CostBreakdown({ costs, craneRate }: { costs: WorkPlanCosts; craneRate: number | null }) {
  return (
    <View style={styles.box}>
      {costs.roles.map((entry) => (
        <Row key={entry.role} style={styles.costRow}>
          <View style={styles.costLabel}>
            <Text style={styles.title}>{entry.role}</Text>
            <Muted>{`${entry.person_days} day${entry.person_days === 1 ? '' : 's'} × ${formatCost(entry.rate_cents)}`}</Muted>
          </View>
          <Text style={styles.title}>{formatCost(entry.cost_cents)}</Text>
        </Row>
      ))}
      <Row style={styles.costRow}><Muted>Total crew cost</Muted><Text style={styles.title}>{formatCost(costs.crew_cents)}</Text></Row>
      {costs.crane_days > 0 && craneRate != null ? (
        <Row style={styles.costRow}>
          <Muted>{`Crane rental · ${costs.crane_days} day${costs.crane_days === 1 ? '' : 's'} × ${formatCost(craneRate)}`}</Muted>
          <Text style={styles.title}>{formatCost(costs.crane_cents)}</Text>
        </Row>
      ) : null}
      <Row style={styles.costRow}><Text style={styles.title}>Total estimated cost</Text><Text style={styles.total}>{formatCost(costs.total_cents)}</Text></Row>
    </View>
  );
}

export function WorkPlanFields({ draft, counts, usesCrane, busy, quote, dateForDay, onChange }: {
  draft: WorkPlanDraft;
  counts: Record<string, number>;
  usesCrane: boolean;
  busy: boolean;
  quote: ReturnType<typeof prepareWorkPlan>;
  dateForDay: (day: number) => string;
  onChange: (draft: WorkPlanDraft) => void;
}) {
  const [staffingDay, setStaffingDay] = useState<number | null>(null);
  const updateDay = (index: number, fields: Partial<WorkDay>) => onChange({
    ...draft, days: draft.days.map((day, position) => position === index ? { ...day, ...fields } : day),
  });

  return (
    <View style={styles.section}>
      <Text accessibilityRole="header" style={styles.title}>Daily Rates</Text>
      <Muted>Enter a daily rate per crew member in USD.</Muted>
      <Row style={{ alignItems: 'flex-start' }}>
        {Object.keys(counts).map((role) => (
          <View key={role} style={styles.rateField}>
            <Muted>{role}</Muted>
            <TextInput style={s.input} keyboardType="decimal-pad" placeholder="0.00" maxLength={12}
              accessibilityLabel={`${role} daily rate in USD`} value={draft.rates[role] ?? ''} editable={!busy}
              onChangeText={(value) => onChange({ ...draft, rates: { ...draft.rates, [role]: value } })} />
          </View>
        ))}
        {usesCrane ? (
          <View style={styles.rateField}>
            <Muted>Crane rental per day</Muted>
            <TextInput style={s.input} keyboardType="decimal-pad" placeholder="0.00" maxLength={12}
              accessibilityLabel="Crane rental rate in USD" value={draft.craneRate} editable={!busy}
              onChangeText={(value) => onChange({ ...draft, craneRate: value })} />
          </View>
        ) : null}
      </Row>
      {quote.invalidRate ? <Text style={styles.warning}>Use USD amounts up to 999,999.99 with no more than two decimal places.</Text> : null}

      <Text accessibilityRole="header" style={styles.title}>Day-by-Day Work Plan</Text>
      <Muted>{usesCrane ? 'Mark the days that need the crane. Rental and crane-only crew are charged on those days.' : 'List the activities and staffing for each working day.'}</Muted>
      {draft.days.map((day, index) => {
        const crane = usesCrane && day.crane;
        const available = dayRoles(counts, crane);
        const date = dateForDay(index + 1);
        return (
          <View key={index} style={styles.box}>
            <Row style={styles.costRow}>
              <Text style={styles.title}>{`Day ${index + 1}${date ? ` · ${date}` : ''}`}</Text>
              {usesCrane ? (
                <Pressable accessibilityRole="checkbox" accessibilityState={{ checked: crane }} disabled={busy}
                  accessibilityLabel={`Crane required on Day ${index + 1}`} style={styles.craneToggle}
                  onPress={() => updateDay(index, { crane: !crane })}>
                  <Icon name={crane ? 'check-square' : 'square'} size={15} color={crane ? colors.accent : colors.muted} />
                  <Text style={styles.title}>Crane required</Text>
                </Pressable>
              ) : null}
            </Row>
            <TextInput style={s.input} placeholder="Planned activity" maxLength={300} value={day.activity} editable={!busy}
              accessibilityLabel={`Day ${index + 1} activity`} onChangeText={(activity) => updateDay(index, { activity })} />
            {available.length ? (
              <Row style={{ alignItems: 'flex-start' }}>
                <Muted>{available.map(([role, count]) => `${Math.min(day.role_counts[role] ?? count, count)} ${role}`).join(' · ')}</Muted>
                <Button small kind="secondary" title={staffingDay === index ? 'Done' : 'Adjust staffing'} disabled={busy}
                  onPress={() => setStaffingDay(staffingDay === index ? null : index)} />
              </Row>
            ) : null}
            {staffingDay === index ? (
              <Row style={{ alignItems: 'flex-start' }}>
                {available.map(([role, count]) => (
                  <View key={role} style={styles.rateField}>
                    <Muted>{`${role} (up to ${count})`}</Muted>
                    <TextInput style={s.input} keyboardType="number-pad" selectTextOnFocus maxLength={3} editable={!busy}
                      accessibilityLabel={`Day ${index + 1} ${role} headcount`} value={String(Math.min(day.role_counts[role] ?? count, count))}
                      onChangeText={(value) => {
                        if (!/^\d*$/.test(value)) return;
                        updateDay(index, { role_counts: { ...day.role_counts, [role]: Math.min(Number(value), count) } });
                      }} />
                  </View>
                ))}
              </Row>
            ) : null}
          </View>
        );
      })}
      <Row>
        <Button small kind="secondary" icon="plus" title="Add working day" disabled={busy}
          onPress={() => onChange({ ...draft, days: [...draft.days, blankDay()] })} />
        {draft.days.length > 1 ? (
          <Button small kind="secondary" title="Remove last day" disabled={busy} onPress={() => {
            if (staffingDay === draft.days.length - 1) setStaffingDay(null);
            onChange({ ...draft, days: draft.days.slice(0, -1) });
          }} />
        ) : null}
      </Row>
      {quote.costs ? <CostBreakdown costs={quote.costs} craneRate={quote.plan.crane_rate_cents} />
        : <Muted>Complete the activities and rates{usesCrane ? ', and select the crane days,' : ''} to calculate the total.</Muted>}
    </View>
  );
}

export function WorkPlanReview({ plan, dateForDay }: { plan: WorkPlan; dateForDay: (day: number) => string }) {
  return (
    <View style={styles.section}>
      <Text accessibilityRole="header" style={styles.title}>Day-by-Day Work Plan</Text>
      {plan.days.map((day, index) => {
        const date = dateForDay(index + 1);
        const staffing = Object.entries(day.staffing ?? {}).filter(([, count]) => count > 0);
        return (
          <View key={index} style={styles.box}>
            <Row style={styles.costRow}>
              <Text style={styles.title}>{`Day ${index + 1}${date ? ` · ${date}` : ''}`}</Text>
              {day.crane ? <Badge text="Crane required" color={colors.accent} icon="tool" /> : null}
            </Row>
            <Text style={styles.title}>{day.activity}</Text>
            {staffing.length ? <Muted>{staffing.map(([role, count]) => `${count} ${role}`).join(' · ')}</Muted> : null}
          </View>
        );
      })}
      {plan.costs ? <CostBreakdown costs={plan.costs} craneRate={plan.crane_rate_cents} /> : null}
    </View>
  );
}

const styles = StyleSheet.create({
  section: { gap: space(2), paddingTop: space(3), borderTopWidth: 1, borderColor: colors.border },
  title: { color: colors.text, fontSize: 14, fontWeight: '600' },
  total: { color: colors.accent, fontSize: 16, fontWeight: '700' },
  box: { gap: space(2), padding: space(3), borderRadius: radius.md, borderWidth: 1, borderColor: colors.border },
  costRow: { justifyContent: 'space-between' },
  costLabel: { flexShrink: 1, gap: space(0.5) },
  rateField: { flexBasis: 165, flexGrow: 1, gap: space(1) },
  craneToggle: { flexDirection: 'row', alignItems: 'center', gap: space(2), backgroundColor: tint.info.bg, padding: space(2), borderRadius: radius.md },
  warning: { color: colors.warn },
});
