import React, { useState } from 'react';
import { StyleSheet, Text, TextInput, View } from 'react-native';
import { ApiError, api } from '../../lib/api';
import { formatDate, parseCalendarDate } from '../../lib/format';
import { mutateApi, useApi } from '../../lib/useApi';
import { colors, radius, space } from '../theme';
import { Badge, Banner, Button, ErrorView, Loading, Muted, Row, Section, Stat, s } from '../ui';
import { FinalBudget, formatVariance, OriginalBudget } from './DailyCrewBudget';
import type { Budget, BudgetCloseout, BudgetDetails, LaborCost } from './DailyCrewBudget';
import { TimelineSection } from './TimelineSection';
import { formatCost, standardCrewPayTerms } from './WorkPlan';

type DailyHoursRole = 'CX_SP' | 'PROJECT_MANAGER' | 'ADMIN';
type Member = { id: string; name: string; role: string };
type ReportEntry = {
  member_id: string; name: string; role: string; worked_minutes: number; regular_minutes: number;
  overtime_minutes: number; overtime_cents: number; cost_cents: number; rate_cents: number; note: string;
};
type DailyReport = {
  status: 'SUBMITTED' | 'CHANGES_REQUESTED' | 'APPROVED'; revision: string; entries: ReportEntry[];
  labor_cents: number; review_note?: string; weather_hold_note?: string;
};
type Workday = {
  available: true; work_date: string; start_date: string; latest_date: string; schedule_version: string;
  window_ended: boolean; payee: string | null;
  can_enter: boolean; can_mark_weather_hold?: boolean; planned_hours: number; members: Member[]; report: DailyReport | null;
  can_edit_submission?: boolean;
  unscheduled_crane_member_ids?: string[]; crane_hours_outside_plan?: boolean;
  pending_dates: string[]; changes_requested_dates?: string[]; budget: Budget | null;
  day_cost?: { planned: LaborCost; reported: LaborCost | null };
  budget_details: BudgetDetails | null; closeout: BudgetCloseout | null;
};
type DailyHoursResponse = Workday | { available: false };

const reportLabels = { SUBMITTED: 'Pending PM review', CHANGES_REQUESTED: 'Changes requested', APPROVED: 'Approved' };
const reportColors = { SUBMITTED: colors.info, CHANGES_REQUESTED: colors.warn, APPROVED: colors.ok };
const regularDayMinutes = standardCrewPayTerms.workday_hours * 60;
const overtimeMultiplier = 1 + standardCrewPayTerms.overtime_premium_percent / 100;

function readMinutes(value: string) {
  const match = /^(\d{1,2})(?::([0-5]\d))?$/.exec(value.trim());
  if (!match) return null;
  const minutes = Number(match[1]) * 60 + Number(match[2] ?? 0);
  return minutes <= 1440 ? minutes : null;
}

const hoursInput = (minutes: number) => `${String(Math.floor(minutes / 60)).padStart(2, '0')}:${String(minutes % 60).padStart(2, '0')}`;
const duration = (minutes: number) => `${Math.floor(minutes / 60)}h${minutes % 60 ? ` ${minutes % 60}m` : ''}`;

function adjacentDate(isoDate: string, offset: number) {
  const day = parseCalendarDate(isoDate)!;
  day.setUTCDate(day.getUTCDate() + offset);
  return day.toISOString().slice(0, 10);
}

function CrewHoursEditor({ day, busy, resubmitting, onSubmit }: {
  day: Workday; busy: boolean; resubmitting: boolean;
  onSubmit: (entries: { member_id: string; worked_minutes: number; note: string }[]) => void;
}) {
  const unscheduled = new Set(day.unscheduled_crane_member_ids ?? []);
  const [fields, setFields] = useState(() => Object.fromEntries(day.members.map((member) => {
    const previous = day.report?.entries.find((entry) => entry.member_id === member.id);
    return [member.id, { hours: previous ? hoursInput(previous.worked_minutes) : '', note: previous?.note ?? '' }];
  })));
  const entries = day.members.flatMap((member) => {
    if (unscheduled.has(member.id)) return [{ member_id: member.id, worked_minutes: 0, note: '' }];
    const field = fields[member.id];
    const minutes = readMinutes(field.hours);
    return minutes == null ? [] : [{ member_id: member.id, worked_minutes: minutes, note: field.note.trim() }];
  });
  const missingReason = entries.some((entry) => entry.worked_minutes > regularDayMinutes && !entry.note);
  const missingHours = entries.length !== day.members.length;
  const submitHint = missingReason ? 'Add a reason for each overtime entry to send the report.'
    : missingHours && entries.length > unscheduled.size ? 'Enter hours for the remaining crew members.' : null;
  const update = (id: string, field: 'hours' | 'note', value: string) =>
    setFields((previous) => ({ ...previous, [id]: { ...previous[id], [field]: value } }));

  return <View style={styles.group}>
    {day.members.filter((member) => !unscheduled.has(member.id)).map((member) => {
      const field = fields[member.id];
      const minutes = readMinutes(field.hours);
      const overtime = Math.max(0, (minutes ?? 0) - regularDayMinutes);
      return <View key={member.id} style={styles.member}>
        <Row style={styles.wrap}>
          <View style={styles.name}>
            <Text style={styles.label}>{member.name}</Text>
            <Muted>{member.role}</Muted>
          </View>
          {overtime > 0 ? <Badge text={`${duration(overtime)} overtime`} color={colors.warn} /> : null}
        </Row>
        <Row style={styles.wrap}>
          <TextInput accessibilityLabel={`Actual hours for ${member.name}`} placeholder="Hours worked"
            style={[s.input, styles.hours]} value={field.hours} maxLength={5} editable={!busy}
            onChangeText={(value) => update(member.id, 'hours', value)} />
          <Button small kind="secondary" title="Did not work" disabled={busy || minutes === 0}
            onPress={() => update(member.id, 'hours', '00:00')} />
        </Row>
        {minutes === 0 ? <Muted>Did not work</Muted> : null}
        {field.hours && minutes == null ? <Text style={styles.warning}>Enter a duration from 00:00 to 24:00.</Text> : null}
        {overtime > 0 || field.note ? <TextInput accessibilityLabel={overtime > 0 ? `Overtime reason for ${member.name}` : `Work note for ${member.name}`}
          style={s.input} placeholder={overtime > 0 ? 'Overtime reason (required)' : 'Work note'} value={field.note} maxLength={300} editable={!busy}
          onChangeText={(value) => update(member.id, 'note', value)} /> : null}
      </View>;
    })}
    {submitHint ? <Text accessibilityLiveRegion="polite" style={styles.warning}>{submitHint}</Text> : null}
    <Row>
      <Button small icon="send" title={busy ? 'Sending…' : resubmitting ? 'Resubmit hours for PM review' : 'Send hours to Project Manager'}
        disabled={busy || missingHours || missingReason} onPress={() => onSubmit(entries)} />
    </Row>
  </View>;
}

function CrewHoursReport({ report, plannedHours }: { report: DailyReport; plannedHours: number }) {
  return <View style={styles.group}>
    {report.entries.map((entry) => <View key={entry.member_id} style={styles.member}>
      <Row style={styles.wrap}>
        <View style={styles.name}>
          <Text style={styles.label}>{entry.name}</Text>
          <Muted>{entry.role}</Muted>
        </View>
        <Text style={styles.label}>{formatCost(entry.cost_cents)}</Text>
      </Row>
      <Row style={styles.wrap}>
        <Muted>{entry.worked_minutes ? `${duration(entry.worked_minutes)} worked · ${duration(entry.regular_minutes)} regular` : 'Did not work'}</Muted>
        {entry.overtime_minutes > 0 ? <Badge text={`${duration(entry.overtime_minutes)} overtime`} color={colors.warn} /> : null}
        {entry.worked_minutes > plannedHours * 60 ? <Badge text="Above planned hours" color={colors.info} /> : null}
      </Row>
      {entry.overtime_minutes > 0 ? <Muted>{`Overtime charge · ${duration(entry.overtime_minutes)} × (${formatCost(entry.rate_cents)} ÷ ${standardCrewPayTerms.workday_hours}h) × ${overtimeMultiplier} = ${formatCost(entry.overtime_cents)}`}</Muted> : null}
      {entry.overtime_minutes > 0 ? <Muted>{`Regular crew charge · ${formatCost(entry.cost_cents - entry.overtime_cents)}`}</Muted> : null}
      {entry.note ? <Muted>{entry.overtime_minutes ? `Overtime reason · ${entry.note}` : entry.note}</Muted> : null}
    </View>)}
  </View>;
}

function DailyHoursDay({ path, day, role, reload }: { path: string; day: Workday; role: DailyHoursRole; reload: () => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [returning, setReturning] = useState(false);
  const [reason, setReason] = useState('');
  const [editingSubmission, setEditingSubmission] = useState(false);
  const report = day.report;
  const weatherHold = !!report?.weather_hold_note;
  const [editingWeatherHold, setEditingWeatherHold] = useState(weatherHold);
  const [weatherNote, setWeatherNote] = useState(report?.weather_hold_note ?? '');
  const canEdit = !day.closeout && role === 'CX_SP' && !!day.can_edit_submission;
  const canSubmit = !day.closeout && role === 'CX_SP' && day.can_enter
    && (!report || report.status === 'CHANGES_REQUESTED' || (canEdit && editingSubmission));
  const canReview = !day.closeout && role === 'PROJECT_MANAGER' && report?.status === 'SUBMITTED';
  const send = async (action: 'submit' | 'review', payload: object) => {
    setBusy(true);
    setError(null);
    try {
      const saved = await api.post<DailyReport>(`${path}/${day.work_date}/${action}`, {
        schedule_version: day.schedule_version, revision: report?.revision ?? null, ...payload,
      });
      if (saved.status === 'APPROVED' && saved.weather_hold_note) mutateApi((url) => url === '/scheduling/sites');
      await reload();
      setEditingSubmission(false);
      mutateApi('/workflow/inbox');
    } catch (e) {
      setError(e instanceof ApiError ? e : new ApiError(0, 'CLIENT', String(e)));
    } finally {
      setBusy(false);
    }
  };

  if (!day.can_enter) return <Muted>{`Daily entry opens on ${formatDate(day.start_date)}.`}</Muted>;

  return <View style={styles.group}>
    <Row style={styles.wrap}>
      <Muted>{`Planned crew hours per workday · ${day.planned_hours}`}</Muted>
      {weatherHold ? <Badge text="Weather Hold" color={colors.warn} /> : null}
      <Badge text={report ? reportLabels[report.status] : 'Not submitted'} color={report ? reportColors[report.status] : colors.neutral} />
      {canEdit ? <Button small kind="secondary" disabled={busy}
        title={editingSubmission ? 'Cancel edit' : weatherHold ? 'Edit submitted weather hold' : 'Edit submitted hours'}
        onPress={() => {
          if (!editingSubmission) {
            setEditingWeatherHold(weatherHold);
            setWeatherNote(report?.weather_hold_note ?? '');
          }
          setError(null);
          setEditingSubmission(!editingSubmission);
        }} /> : null}
    </Row>
    {report?.status === 'SUBMITTED' && day.crane_hours_outside_plan ? <Banner kind="warn" title="Crane hours outside the approved plan">
      {canEdit ? 'Crane work is not scheduled for this date. Edit and resubmit the report to correct the crane crew hours.'
        : 'Crane work is not scheduled for this date. The Project Manager can return the report for correction.'}
    </Banner> : null}
    {report?.review_note ? <Text style={styles.label}>{`PM feedback · ${report.review_note}`}</Text> : null}
    {canSubmit ? <>
      {day.can_mark_weather_hold ? <Row style={styles.wrap}>
        <Button small kind="secondary" title={editingWeatherHold ? 'Enter crew hours' : 'Mark Weather Hold'}
          disabled={busy} onPress={() => setEditingWeatherHold(!editingWeatherHold)} />
      </Row> : null}
      <View style={editingWeatherHold ? styles.hidden : undefined}>
        <CrewHoursEditor day={day} busy={busy} resubmitting={!!report} onSubmit={(entries) => send('submit', { entries })} />
      </View>
      {editingWeatherHold ? <View style={styles.group}>
        <TextInput accessibilityLabel="Weather hold note" placeholder="Explain why work was on hold for the full day"
          style={s.input} multiline maxLength={400} value={weatherNote} onChangeText={setWeatherNote} editable={!busy} />
        <Row>
          <Button small icon="send" title={report ? 'Resubmit weather hold for PM review' : 'Send Weather Hold to Project Manager'} disabled={busy || !weatherNote.trim()}
            onPress={() => send('submit', { entries: [], weather_hold_note: weatherNote.trim() })} />
        </Row>
      </View> : null}
    </> : report ? (weatherHold ? <Text style={s.body}>{report.weather_hold_note}</Text>
      : <CrewHoursReport report={report} plannedHours={day.planned_hours} />)
        : <Muted>The service provider has not submitted hours for this date.</Muted>}
    {canReview ? <>
      {returning ? <TextInput accessibilityLabel="Reason for requesting changes"
        placeholder={weatherHold ? 'Describe what to correct about the weather hold' : 'Describe which hours to correct'}
        style={s.input} multiline maxLength={400} value={reason} onChangeText={setReason} editable={!busy} /> : null}
      <Row style={styles.wrap}>
        {returning ? <>
          <Button small kind="secondary" title="Cancel" disabled={busy} onPress={() => setReturning(false)} />
          <Button small title="Send change request" disabled={busy || !reason.trim()}
            onPress={() => send('review', { decision: 'CHANGES_REQUESTED', note: reason.trim() })} />
        </> : <>
          <Button small title={weatherHold ? 'Approve Weather Hold' : 'Approve daily hours'}
            disabled={busy || !!day.crane_hours_outside_plan} onPress={() => send('review', { decision: 'APPROVED' })} />
          <Button small kind="secondary" title="Request changes" disabled={busy} onPress={() => setReturning(true)} />
        </>}
      </Row>
    </> : null}
    {error ? <ErrorView error={error} onRetry={error.status === 409 ? () => void reload() : undefined} /> : null}
  </View>;
}

export function DailyCrewHours({ siteId, role }: { siteId: string; role: DailyHoursRole }) {
  const [selected, setSelected] = useState<string | null>(null);
  const path = `/scheduling/sites/${siteId}/daily-hours`;
  const result = useApi<DailyHoursResponse>(selected ? `${path}?work_date=${selected}` : path, {
    pollMs: 15_000, keepPolling: () => true,
  });
  const day = result.data?.available ? result.data : null;
  const planned = day?.day_cost?.planned;
  const reported = day?.day_cost?.reported;
  const reload = () => result.reload(true);
  const needsAttention = role === 'PROJECT_MANAGER' ? !!day?.pending_dates.length
    : role === 'CX_SP' && (!!day?.changes_requested_dates?.length || day?.report?.status === 'CHANGES_REQUESTED');

  return <TimelineSection title="Daily Crew Hours" needsAttention={needsAttention}>
    {result.error ? <ErrorView error={result.error} onRetry={result.reload} /> : null}
    {!result.data && !result.error ? <Loading rows={2} /> : null}
    {result.data?.available === false ? <Muted>Daily crew hours open after work dates are approved and the crew plan is finalized.</Muted> : null}
    {day ? <>
      {day.budget && day.budget_details ? <OriginalBudget budget={day.budget} details={day.budget_details} /> : null}
      <Section title="Daily overtime & pay" style={!day.budget ? { marginTop: 0 } : undefined}>
        <View style={styles.group}>
          <Row style={styles.wrap}>
            <Button small kind="secondary" title="Previous day" disabled={day.work_date <= day.start_date}
              onPress={() => setSelected(adjacentDate(day.work_date, -1))} />
            <Text style={styles.label} accessibilityLiveRegion="polite">{formatDate(day.work_date)}</Text>
            <Button small kind="secondary" title="Next day" disabled={day.work_date >= day.latest_date}
              onPress={() => setSelected(adjacentDate(day.work_date, 1))} />
            {day.work_date < day.latest_date ? <Button small kind="secondary" title="Go to latest day"
              onPress={() => setSelected(day.latest_date)} /> : null}
            {day.pending_dates.length ? <Muted>{`${day.pending_dates.length} awaiting review`}</Muted> : null}
            {day.pending_dates.length > 0 && day.pending_dates[0] !== day.work_date ? <Button small kind="secondary"
              title="Go to oldest pending report" onPress={() => setSelected(day.pending_dates[0])} /> : null}
          </Row>
          {planned ? <Row style={styles.wrap}>
            <Stat label="Planned crew cost" value={formatCost(planned.labor_cents)} hint={`Includes ${formatCost(planned.overtime_cents)} planned overtime`} />
            <Stat label={day.report?.status === 'APPROVED' ? 'Approved crew cost' : 'Reported crew cost'}
              value={reported ? formatCost(reported.labor_cents) : '—'} />
            <Stat label="Overtime charge" value={reported ? formatCost(reported.overtime_cents) : '—'} />
            <Stat label="Difference vs plan" value={reported ? formatVariance(reported.labor_cents - planned.labor_cents) : '—'} />
          </Row> : null}
          <DailyHoursDay key={`${day.schedule_version}:${day.work_date}:${day.report?.revision ?? ''}`}
            path={path} day={day} role={role} reload={reload} />
        </View>
      </Section>
      {day.day_cost ? <FinalBudget path={path} scheduleVersion={day.schedule_version} budget={day.budget} details={day.budget_details}
        closeout={day.closeout} payee={day.payee} latestDate={day.latest_date}
        windowEnded={day.window_ended} canManage={role === 'PROJECT_MANAGER'} reload={reload} onOpenDay={setSelected} /> : null}
    </> : null}
  </TimelineSection>;
}

const styles = StyleSheet.create({
  group: { gap: space(3) },
  hidden: { display: 'none' },
  label: { color: colors.text, fontSize: 14, fontWeight: '600' },
  member: { gap: space(2), borderColor: colors.border, borderWidth: 1, borderRadius: radius.md, padding: space(3) },
  name: { flex: 1, minWidth: 140 },
  wrap: { flexWrap: 'wrap', gap: space(2) },
  hours: { width: 145 },
  warning: { color: colors.warn },
});
