import React, { useState } from 'react';
import { StyleSheet, Text, TextInput, View } from 'react-native';
import { ApiError, api } from '../../lib/api';
import { formatDate, parseCalendarDate } from '../../lib/format';
import { mutateApi, useApi } from '../../lib/useApi';
import { colors, radius, space } from '../theme';
import { Badge, Button, ErrorView, Loading, Muted, Row, Stat, s } from '../ui';
import { TimelineSection } from './TimelineSection';
import { formatCost, standardCrewPayTerms } from './WorkPlan';

type DailyHoursRole = 'CX_SP' | 'PROJECT_MANAGER' | 'ADMIN';
type Member = { id: string; name: string; role: string };
type ReportEntry = {
  member_id: string; name: string; role: string; worked_minutes: number; regular_minutes: number;
  overtime_minutes: number; overtime_cents: number; cost_cents: number; note: string;
};
type DailyReport = {
  status: 'SUBMITTED' | 'CHANGES_REQUESTED' | 'APPROVED'; revision: string; entries: ReportEntry[];
  labor_cents: number; review_note?: string; weather_hold_note?: string;
};
type Budget = { original_cents: number; approved_labor_cents: number; pending_labor_cents: number; forecast_cents: number };
type Workday = {
  available: true; work_date: string; start_date: string; latest_date: string; schedule_version: string;
  can_enter: boolean; can_mark_weather_hold?: boolean; planned_hours: number; members: Member[]; report: DailyReport | null;
  pending_dates: string[]; changes_requested_dates?: string[]; budget: Budget | null;
};
type DailyHoursResponse = Workday | { available: false };

const reportLabels = { SUBMITTED: 'Pending PM review', CHANGES_REQUESTED: 'Changes requested', APPROVED: 'Approved' };
const reportColors = { SUBMITTED: colors.info, CHANGES_REQUESTED: colors.warn, APPROVED: colors.ok };
const regularDayMinutes = standardCrewPayTerms.workday_hours * 60;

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

function CrewHoursEditor({ day, busy, onSubmit }: {
  day: Workday; busy: boolean; onSubmit: (entries: { member_id: string; worked_minutes: number; note: string }[]) => void;
}) {
  const [fields, setFields] = useState(() => Object.fromEntries(day.members.map((member) => {
    const previous = day.report?.entries.find((entry) => entry.member_id === member.id);
    return [member.id, { hours: previous ? hoursInput(previous.worked_minutes) : '', note: previous?.note ?? '' }];
  })));
  const entries = day.members.flatMap((member) => {
    const field = fields[member.id];
    const minutes = readMinutes(field.hours);
    return minutes == null ? [] : [{ member_id: member.id, worked_minutes: minutes, note: field.note.trim() }];
  });
  const update = (id: string, field: 'hours' | 'note', value: string) =>
    setFields((previous) => ({ ...previous, [id]: { ...previous[id], [field]: value } }));

  return <View style={styles.group}>
    <Muted>Enter hours as 10 or 08:30. Mark crew members who did not work.</Muted>
    {day.members.map((member) => {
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
        {overtime > 0 || field.note ? <TextInput accessibilityLabel={`Work note for ${member.name}`}
          style={s.input} placeholder="Work note (optional)" value={field.note} maxLength={300} editable={!busy}
          onChangeText={(value) => update(member.id, 'note', value)} /> : null}
      </View>;
    })}
    <Row>
      <Button small icon="send" title={busy ? 'Sending…' : 'Send hours to Project Manager'}
        disabled={busy || entries.length !== day.members.length} onPress={() => onSubmit(entries)} />
    </Row>
  </View>;
}

function CrewHoursReport({ report, plannedHours, showCost }: { report: DailyReport; plannedHours: number; showCost: boolean }) {
  return <View style={styles.group}>
    {report.entries.map((entry) => <View key={entry.member_id} style={styles.member}>
      <Row style={styles.wrap}>
        <View style={styles.name}>
          <Text style={styles.label}>{entry.name}</Text>
          <Muted>{entry.role}</Muted>
        </View>
        {showCost ? <Text style={styles.label}>{formatCost(entry.cost_cents)}</Text> : null}
      </Row>
      <Row style={styles.wrap}>
        <Muted>{entry.worked_minutes ? `${duration(entry.worked_minutes)} worked · ${duration(entry.regular_minutes)} regular` : 'Did not work'}</Muted>
        {entry.overtime_minutes > 0 ? <Badge text={`${duration(entry.overtime_minutes)} overtime`} color={colors.warn} /> : null}
        {entry.worked_minutes > plannedHours * 60 ? <Badge text="Above planned hours" color={colors.info} /> : null}
      </Row>
      {showCost && entry.overtime_minutes > 0 ? <Muted>{`Overtime cost · ${formatCost(entry.overtime_cents)}`}</Muted> : null}
      {entry.note ? <Muted>{entry.note}</Muted> : null}
    </View>)}
    {showCost ? <Text style={styles.label}>{`Daily crew cost · ${formatCost(report.labor_cents)}`}</Text> : null}
  </View>;
}

function DailyHoursDay({ path, day, role, reload }: { path: string; day: Workday; role: DailyHoursRole; reload: () => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [returning, setReturning] = useState(false);
  const [reason, setReason] = useState('');
  const report = day.report;
  const weatherHold = !!report?.weather_hold_note;
  const [editingWeatherHold, setEditingWeatherHold] = useState(weatherHold);
  const [weatherNote, setWeatherNote] = useState(report?.weather_hold_note ?? '');
  const canSubmit = role === 'CX_SP' && day.can_enter && (!report || report.status === 'CHANGES_REQUESTED');
  const canReview = role === 'PROJECT_MANAGER' && report?.status === 'SUBMITTED';
  const send = async (action: 'submit' | 'review', payload: object) => {
    setBusy(true);
    setError(null);
    try {
      const saved = await api.post<DailyReport>(`${path}/${day.work_date}/${action}`, {
        schedule_version: day.schedule_version, revision: report?.revision ?? null, ...payload,
      });
      if (saved.status === 'APPROVED' && saved.weather_hold_note) mutateApi((url) => url === '/scheduling/sites');
      await reload();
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
    </Row>
    {report?.review_note ? <Text style={styles.label}>{`PM feedback · ${report.review_note}`}</Text> : null}
    {canSubmit ? <>
      {day.can_mark_weather_hold ? <Row style={styles.wrap}>
        <Button small kind="secondary" title={editingWeatherHold ? 'Enter crew hours' : 'Mark Weather Hold'}
          disabled={busy} onPress={() => setEditingWeatherHold(!editingWeatherHold)} />
      </Row> : null}
      <View style={editingWeatherHold ? styles.hidden : undefined}>
        <CrewHoursEditor day={day} busy={busy} onSubmit={(entries) => send('submit', { entries })} />
      </View>
      {editingWeatherHold ? <View style={styles.group}>
        <TextInput accessibilityLabel="Weather hold note" placeholder="Explain why work was on hold for the full day"
          style={s.input} multiline maxLength={400} value={weatherNote} onChangeText={setWeatherNote} editable={!busy} />
        <Row>
          <Button small icon="send" title="Send Weather Hold to Project Manager" disabled={busy || !weatherNote.trim()}
            onPress={() => send('submit', { entries: [], weather_hold_note: weatherNote.trim() })} />
        </Row>
      </View> : null}
    </> : report ? (weatherHold ? <Text style={s.body}>{report.weather_hold_note}</Text>
      : <CrewHoursReport report={report} plannedHours={day.planned_hours} showCost />)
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
            disabled={busy} onPress={() => send('review', { decision: 'APPROVED' })} />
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
  const budget = day?.budget;
  const approvedDayCost = day?.report?.status === 'APPROVED' ? day.report.labor_cents : 0;
  const needsAttention = role === 'PROJECT_MANAGER' ? !!day?.pending_dates.length
    : role === 'CX_SP' && (!!day?.changes_requested_dates?.length || day?.report?.status === 'CHANGES_REQUESTED');

  return <TimelineSection title="Daily Crew Hours" needsAttention={needsAttention}>
    {result.error ? <ErrorView error={result.error} onRetry={result.reload} /> : null}
    {!result.data && !result.error ? <Loading rows={2} /> : null}
    {result.data?.available === false ? <Muted>Daily crew hours open after work dates are approved and the crew plan is finalized.</Muted> : null}
    {day ? <>
      {budget ? <>
        <Row style={styles.wrap}>
          <Stat label="Original budget" value={formatCost(budget.original_cents)} />
          <Stat label="Approved Crew Cost" value={formatCost(approvedDayCost)} />
          <Stat label="Pending crew cost" value={formatCost(budget.pending_labor_cents)} />
          <Stat label="Actual Crew Cost So Far" value={formatCost(budget.approved_labor_cents)} />
          <Stat label="Remaining budget" value={formatCost(budget.original_cents - budget.approved_labor_cents)} />
          <Stat label="Forecast final cost" value={formatCost(budget.forecast_cents)} />
        </Row>
        <Muted>{`Approved Crew Cost is for ${formatDate(day.work_date)}. Actual Crew Cost So Far includes all approved days.`}</Muted>
        <Muted>Remaining budget deducts approved crew costs. The forecast includes approved crew costs, planned crew costs for other days, and any planned crane rental.</Muted>
      </> : null}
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
      <DailyHoursDay key={`${day.schedule_version}:${day.work_date}:${day.report?.revision ?? ''}`}
        path={path} day={day} role={role} reload={() => result.reload(true)} />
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
