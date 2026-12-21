import * as DocumentPicker from 'expo-document-picker';
import React, { useState } from 'react';
import { Linking, Platform, Pressable, StyleSheet, Text, TextInput, useWindowDimensions, View } from 'react-native';
import { api, ApiError, authedUrl } from '../../lib/api';
import { appendDocumentFile } from '../../lib/documentUpload';
import { formatDate, label, roleLabel, when } from '../../lib/format';
import { colors, font, radius, space, tint } from '../theme';
import { Badge, Banner, Button, Chips, ErrorView, Icon, IconBadge, Muted, Row, s } from '../ui';
import { certificateExpiryLabel, CrewDirectoryPicker } from './CrewDirectoryPicker';
import type { DirectoryMember } from './CrewDirectoryPicker';
import { isPhaseComplete, PhaseStaffing } from './PhaseStaffing';
import { TimelineSection } from './TimelineSection';
import { compareCrewRoles, CostBreakdown, createWorkPlanDraft, defaultCraneRentalRateCents, formatCost, nonCraneRoles, parseRate, prepareWorkPlan, standardCrewPayTerms, UsdDailyRateInput, WorkPlanEstimate } from './WorkPlan';
import type { WorkPhase, WorkPlan } from './WorkPlan';

type Rates = Record<string, number>;
type CrewPayTerms = { workday_hours: number; overtime_premium_percent: number };
type Member = { name: string; role: string; qualifications: string; documents?: {
  document_id?: string; name: string; url: string; expires_on?: string | null; non_expiring?: boolean;
}[] };
type SubmittedRoster = { members: Member[]; submitted_at?: string; submitted_by?: string };
type CrewMemberDraft = {
  name?: string;
  qualifications?: string;
  directoryMember?: DirectoryMember;
  documents?: DocumentPicker.DocumentPickerAsset[];
};
type Availability = { material_date?: string; crew_date?: string; crane_date?: string; mos_ready?: boolean; notes?: string };
type Scope = {
  access_method?: string;
  estimated_work_days?: number | null;
  roles?: { name: string; count: number | null }[];
  crane_roles?: { name: string; count: number | null }[];
  tasks?: { phase: number; title: string; detail: string; duration_days?: number | null }[];
};
type Offer = {
  id: string;
  is_revised?: boolean;
  access_method: string;
  role_counts: Record<string, number>;
  role_rates_cents: Rates;
  crane_rate_cents: number | null;
  crew_pay_terms?: CrewPayTerms | null;
  work_plan?: WorkPlan | null;
  note?: string;
};
type Event = {
  id: string; action: string; at: string; by: string; role: string;
  role_counts?: Offer['role_counts']; role_rates_cents?: Rates; crane_rate_cents?: number | null;
  note?: string; reason?: string; members?: Member[]; availability?: Availability; budget_cents?: number | null;
  start_date?: string; work_end_date?: string; review_note?: string;
  estimated_budget_cents?: number | null; planned_work_days?: number | null;
};
type ConversationParticipant = 'PROJECT_MANAGER' | 'SCOPER' | 'CX_SP';
type ProjectMessage = { id: string; at: string; by: string; role: string; message: string; participant_role?: ConversationParticipant };
type OfferMessage = {
  id: string; at: string; role: string; message: string; reply_to_id?: string | null;
  action: 'RATE_CHANGE_REQUEST' | 'RATE_CHANGE_DECLINED' | 'RATE_OFFER';
};
export type Handoff = {
  scope_id?: string;
  revision?: string;
  action?: string;
  scope?: Scope | null;
  scope_preview?: Scope | null;
  offer?: Offer | null;
  rates_accepted?: boolean;
  approved_budget?: WorkPlan | null;
  rate_request?: { role_rates_cents: Rates; crane_rate_cents?: number | null; reason: string; crew_change_requested?: boolean } | null;
  offer_messages?: OfferMessage[];
  roster?: SubmittedRoster | null;
  history?: Event[];
  messages?: ProjectMessage[];
  reply_to_message_id?: string | null;
};

type Reload = (silent?: boolean) => Promise<void>;
type Role = 'ADMIN' | ConversationParticipant;
const conversationOptions: { key: ConversationParticipant; label: string }[] = [
  { key: 'PROJECT_MANAGER', label: 'Project Manager' },
  { key: 'SCOPER', label: 'Scoper' },
  { key: 'CX_SP', label: 'CX Service Provider' },
];
const providerActions = ['RATE_OFFER', 'RATE_CHANGE_DECLINED', 'RATE_ACCEPTED', 'CREW_RETURNED'];
const maxCrewHeadcount = 100;
// The TXAD0405 seven-day plan marks the two crane lifts on workdays 3 and 4.
const txad0405CraneWorkdays = [3, 4] as const;
// Regular hourly rates from US_5G_Crew_and_Crane_Rate_Summary, Texas non-union baseline.
const defaultHourlyCrewRatesCents: Rates = {
  'Site Supervisor': 9_500,
  'Tower Technicians/Riggers': 8_000,
  'Ground Technicians': 6_000,
  'Crane operator': 11_500,
  'Signal persons': 7_000,
  Spotter: 6_500,
};
const defaultDailyCrewRatesCents = Object.fromEntries(Object.entries(defaultHourlyCrewRatesCents)
  .map(([name, cents]) => [name, cents * standardCrewPayTerms.workday_hours]));
const title = { fontFamily: font.heading, color: colors.text, fontSize: 16, fontWeight: '700' as const };
const panel = { gap: space(1.5), padding: space(3), borderRadius: radius.md, backgroundColor: colors.surfaceAlt };
const eventTitles: Record<string, string> = {
  SCHEDULING_READY: 'Construction schedule sent to Project Manager', RATE_OFFER: 'Rate offer sent to CX SP',
  RATE_CHANGE_REQUEST: 'CX SP requested changes', RATE_CHANGE_DECLINED: 'Requested changes declined',
  RATE_ACCEPTED: 'CX SP accepted crew rates',
  CREW_RETURNED: 'Crew returned for changes',
  CXSP_PLAN: 'CX SP sent availability to Scoper',
  WORK_DATES_PROPOSED: 'Scoper sent work dates for PM review',
  WORK_DATES_CHANGES_REQUESTED: 'Project Manager requested revised work dates',
  WORK_DATES_APPROVED: 'Project Manager approved work dates and notified Admin',
};

function useSchedulingAction(siteId: string, reload: Reload) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const send = async (action: string, body: object) => {
    if (busy) return false;
    setBusy(true);
    setError(null);
    try {
      const path = `/scheduling/sites/${siteId}/${action}`;
      if (body instanceof FormData) await api.upload(path, body);
      else await api.post(path, body);
      await reload(true);
      return true;
    } catch (e) {
      setError(e as ApiError);
      return false;
    } finally {
      setBusy(false);
    }
  };
  return { busy, error, send };
}

function ConstructionSchedulePhases({ siteId, scope, preview, role, hasProvider, reload }: {
  siteId: string; scope?: Scope | null; preview?: Scope | null; role: Role; hasProvider: boolean; reload: Reload;
}) {
  const [estimates, setEstimates] = useState<Record<number, string>>({});
  const { busy, error, send } = useSchedulingAction(siteId, reload);
  const tasks = (scope ?? preview)?.tasks ?? [];
  if (!tasks.length) return null;

  const canPrepare = role === 'SCOPER' && !scope;
  const pending = tasks.filter((task) => task.duration_days == null);
  const phaseDays = Object.fromEntries(pending.flatMap(({ phase }) => {
    const value = estimates[phase] ?? '';
    return /^\d{1,3}$/.test(value) && Number(value) <= 366 ? [[phase, Number(value)] as const] : [];
  }));
  const phases = tasks.map((task) => ({ ...task, days: task.duration_days == null
    ? phaseDays[task.phase] : Math.ceil(task.duration_days) }));
  const total = scope?.estimated_work_days ?? (phases.every(({ days }) => days != null)
    ? phases.reduce((sum, { days }) => sum + (days ?? 0), 0) : null);
  const dayLabel = (days: number) => `${days} ${days === 1 ? 'day' : 'days'}`;
  const canSend = total != null && total > 0 && total <= 366 && hasProvider && !busy;

  return <TimelineSection title="Construction Schedule Phases" bodyStyle={{ padding: 0, gap: 0 }}
    needsAttention={canPrepare && hasProvider}
    summary={total == null ? undefined : <Muted>{dayLabel(total)}</Muted>}>
    <View style={{ padding: space(4), borderBottomWidth: 1, borderBottomColor: colors.border }}>
      <Muted>{canPrepare && pending.length ? 'Enter estimated days for each pending phase.'
        : 'Each phase is rounded up to a full working day.'}</Muted>
    </View>
    {phases.map(({ phase, title: activity, detail, duration_days, days }) => (
      <Row key={phase} style={{ flexWrap: 'wrap', gap: space(3), padding: space(3.5),
        borderBottomWidth: 1, borderBottomColor: colors.border }}>
        <View style={{ width: 28, height: 28, borderRadius: 14, backgroundColor: tint.info.bg,
          alignItems: 'center', justifyContent: 'center' }}>
          <Text style={{ fontSize: 12, fontWeight: '700', color: colors.accent }}>{phase}</Text>
        </View>
        <View style={{ flex: 1, minWidth: 120 }}>
          <Text style={{ fontSize: 13.5, fontWeight: '600', color: colors.text }}>{activity}</Text>
          <Muted>{detail}</Muted>
        </View>
        {canPrepare && duration_days == null ? (
          <TextInput style={[s.input, { width: 82 }]} accessibilityLabel={`Estimated days for ${activity}`}
            placeholder="Days" value={estimates[phase] ?? ''} keyboardType="number-pad" maxLength={3} editable={!busy}
            onChangeText={(value) => setEstimates((previous) => ({ ...previous, [phase]: value }))} />
        ) : <Text style={{ ...title, fontSize: 13.5 }}>{days == null ? 'Pending' : dayLabel(days)}</Text>}
      </Row>
    ))}
    <View style={{ padding: space(4), gap: space(2) }}>
      <Row style={{ justifyContent: 'space-between', flexWrap: 'wrap', gap: space(2) }}>
        <Text style={title}>Total estimated working days</Text>
        <Text style={{ ...title, color: colors.accent }}>{total == null ? 'Pending' : dayLabel(total)}</Text>
      </Row>
      {canPrepare ? <>
        {!hasProvider ? <Muted>Assign a CX service provider before sending the schedule.</Muted> : null}
        {total != null && (total < 1 || total > 366) ? <Muted>Use a total of 1 to 366 working days.</Muted> : null}
        {error ? <ErrorView error={error} /> : null}
        <Button small icon="send" title="Send schedule phases to Project Manager" disabled={!canSend}
          onPress={() => send('ready', { estimated_work_days: total, phase_days: phaseDays })} />
      </> : role === 'SCOPER' ? <Muted>Sent to Project Manager.</Muted> : null}
    </View>
  </TimelineSection>;
}

function suggestedActivities(scope?: Scope | null) {
  const phases = scope?.tasks?.flatMap((task) => Array.from(
    { length: Math.ceil(task.duration_days ?? 0) }, () => task.title,
  )) ?? [];
  const workingDays = scope?.estimated_work_days;
  return workingDays && workingDays !== phases.length ? Array.from({ length: workingDays }, () => 'Construction work') : phases;
}

function RatesSummary({ rates, counts, crane }: { rates: Rates; counts?: Offer['role_counts']; crane?: number | null }) {
  return <View style={{ gap: space(1) }}>
    {Object.entries(rates).map(([role, rate]) => <Muted key={role}>
      {`${counts?.[role] ? `${counts[role]} × ` : ''}${role} · ${formatCost(rate)} per person/day`}
    </Muted>)}
    {crane != null ? <Muted>{`Crane rental · ${formatCost(crane)} per day`}</Muted> : null}
  </View>;
}

function offerCosts(offer: Offer, proposedRates?: Rates, craneRate = offer.crane_rate_cents) {
  const plan = offer.work_plan;
  if (!plan?.days.length) return null;
  if (!proposedRates && plan.costs) return plan.costs;

  const draft = createWorkPlanDraft({
    ...plan,
    role_rates_cents: proposedRates ?? offer.role_rates_cents,
    crane_rate_cents: craneRate,
  }, []);
  const counts = Object.fromEntries(Object.entries(offer.role_counts).filter(([, count]) => count > 0));
  return prepareWorkPlan(draft, counts, offer.access_method === 'CRANE').costs;
}

const offerMessageTitles: Record<OfferMessage['action'], string> = {
  RATE_CHANGE_REQUEST: 'Requested changes',
  RATE_CHANGE_DECLINED: 'Changes declined',
  RATE_OFFER: 'Offer reply',
};

function OfferMessages({ messages, waitingForReply }: { messages: OfferMessage[]; waitingForReply: boolean }) {
  return <View style={{ gap: space(2) }}>
    <Text accessibilityRole="header" style={title}>Offer messages</Text>
    {messages.map((entry) => <View key={entry.id} style={[panel, entry.reply_to_id && { marginLeft: space(3) }]}>
      <Text style={title}>{entry.action === 'RATE_OFFER' && !entry.reply_to_id ? 'Offer note' : offerMessageTitles[entry.action]}</Text>
      <Muted>{`${roleLabel(entry.role)} · ${when(entry.at)}`}</Muted>
      <Text style={s.body}>{entry.message}</Text>
    </View>)}
    {waitingForReply ? <Muted>Change request sent. Waiting for the Project Manager to respond.</Muted> : null}
  </View>;
}

function RosterHeader({ children }: { children: string }) {
  return <Row style={rosterStyles.header}>
    <IconBadge name="users" size={36} />
    <Text accessibilityRole="header" style={rosterStyles.heading}>{children}</Text>
  </Row>;
}

export function Roster({ members, inlineDocuments = false }: { members: Member[]; inlineDocuments?: boolean }) {
  const sortedMembers = [...members].sort((first, second) => compareCrewRoles(first.role, second.role));

  return <View style={rosterStyles.list}>
    {sortedMembers.map((member, index) => <View key={`${member.role}:${index}`} style={[rosterStyles.member, index > 0 && rosterStyles.divider]}>
      <View style={rosterStyles.memberDetails}>
        <Text style={rosterStyles.memberTitle}>{member.name}</Text>
        <Muted>{`${member.role}${member.qualifications ? ` · ${member.qualifications}` : ''}`}</Muted>
      </View>
      {member.documents?.map((document) => <Row key={document.document_id ?? document.url} style={{ gap: space(2) }}>
        <Button small kind="secondary" icon="file-text" title={document.name} style={rosterStyles.documentAction}
          onPress={() => Linking.openURL(authedUrl(inlineDocuments ? `${document.url}?inline=true` : document.url))} />
        {document.expires_on !== undefined || document.non_expiring !== undefined ? <Muted>{certificateExpiryLabel(document)}</Muted> : null}
      </Row>)}
    </View>)}
  </View>;
}

export function SchedulingActivity({ history, scopeId }: { history: Event[]; scopeId?: string }) {
  const visibleHistory = history.filter((event) => Object.hasOwn(eventTitles, event.action));
  const first = visibleHistory.find((event) => event.id === scopeId)
    ?? visibleHistory.find((event) => event.action === 'SCHEDULING_READY') ?? visibleHistory[0];
  const entries = first ? [first, ...visibleHistory.filter((event) => event.id !== first.id)] : [];

  return <TimelineSection title="Scheduling activity">
    {entries.length ? entries.map((event) => <Row key={event.id} style={offerStyles.activityEntry}>
      <View style={offerStyles.activityIcon}>
        <Icon name={event.action === 'SCHEDULING_READY' ? 'send' : 'clock'} size={15} color={colors.accent} />
      </View>
      <View style={{ flex: 1, minWidth: 0, gap: space(1) }}>
        <Text style={title}>{eventTitles[event.action]}</Text>
        <Muted>{`${roleLabel(event.role)} · ${event.by} · ${when(event.at)}`}</Muted>
        {event.role_rates_cents ? <RatesSummary rates={event.role_rates_cents} counts={event.role_counts} crane={event.crane_rate_cents} /> : null}
        {event.reason || event.note ? <Text style={{ color: colors.text }}>{event.reason || event.note}</Text> : null}
        {event.members ? <Roster members={event.members} inlineDocuments /> : null}
        {event.availability ? <Muted>{`Crew available ${formatDate(event.availability.crew_date) ?? '—'} · Material ${formatDate(event.availability.material_date) ?? '—'}${event.availability.crane_date ? ` · Equipment ${formatDate(event.availability.crane_date) ?? '—'}` : ''}`}</Muted> : null}
        {event.availability?.notes ? <Muted>{event.availability.notes}</Muted> : null}
        {event.start_date ? <Muted>{`Work dates · ${formatDate(event.start_date) ?? '—'} to ${formatDate(event.work_end_date ?? event.start_date) ?? '—'}`}</Muted> : null}
        {event.review_note ? <Muted>{event.review_note}</Muted> : null}
        {event.estimated_budget_cents != null ? <Muted>{`Estimated offer · ${event.planned_work_days} working day(s) · ${formatCost(event.estimated_budget_cents)}`}</Muted> : null}
        {event.budget_cents != null ? <Text style={title}>{`Final budget · ${formatCost(event.budget_cents)}`}</Text> : null}
      </View>
    </Row>) : <Muted>Waiting for the Scoper to send the construction schedule.</Muted>}
  </TimelineSection>;
}

function CrewHeadcountInput({ name, count, busy, onChange }: {
  name: string; count: number; busy: boolean; onChange: (update: (count: number) => number) => void;
}) {
  const [focused, setFocused] = useState(false);
  const decreaseDisabled = busy || count === 0;
  const increaseDisabled = busy || count >= maxCrewHeadcount;

  return <View style={[offerStyles.headcountInput, focused && { borderColor: colors.accent }]}>
    <Pressable accessibilityRole="button" accessibilityLabel={`Decrease ${name} headcount`}
      accessibilityState={{ disabled: decreaseDisabled }} disabled={decreaseDisabled}
      onPress={() => onChange((previous) => previous - 1)}
      style={({ pressed }) => [offerStyles.headcountButton, pressed && offerStyles.headcountPressed]}>
      <Icon name="minus" size={14} color={decreaseDisabled ? colors.faint : colors.text} />
    </Pressable>
    <TextInput style={offerStyles.headcountValue} accessibilityLabel={`${name} headcount`}
      value={String(count)} keyboardType="number-pad" selectTextOnFocus editable={!busy} maxLength={3}
      onFocus={() => setFocused(true)} onBlur={() => setFocused(false)}
      onChangeText={(value) => { if (/^\d{0,3}$/.test(value)) onChange(() => Number(value)); }} />
    <Pressable accessibilityRole="button" accessibilityLabel={`Increase ${name} headcount`}
      accessibilityState={{ disabled: increaseDisabled }} disabled={increaseDisabled}
      onPress={() => onChange((previous) => previous + 1)}
      style={({ pressed }) => [offerStyles.headcountButton, pressed && offerStyles.headcountPressed]}>
      <Icon name="plus" size={14} color={increaseDisabled ? colors.faint : colors.text} />
    </Pressable>
  </View>;
}

function CrewRateFields({ names, counts, rates, busy, onCountChange, onRateChange, craneRental }: {
  names: string[]; counts?: Record<string, number>; rates: Record<string, string>; busy: boolean;
  onCountChange: (name: string, update: (count: number) => number) => void;
  onRateChange: (name: string, value: string) => void;
  craneRental?: { value: string; onChange: (value: string) => void };
}) {
  const { width } = useWindowDimensions();
  const compact = width < 420;
  const roleColumn = compact ? offerStyles.stackedRoleColumn : offerStyles.roleColumn;
  const rateColumn = compact ? offerStyles.stackedRateColumn : offerStyles.rateColumn;
  return <View style={offerStyles.table}>
    <Row style={offerStyles.tableHeader}>
      <Muted style={roleColumn}>{craneRental ? 'Crew / equipment' : 'Crew role'}</Muted>
      {counts ? <Muted style={offerStyles.countColumn}>Headcount</Muted> : null}
      <Muted style={rateColumn}>Daily rate (USD)</Muted>
    </Row>
    {names.map((name) => <Row key={name} style={offerStyles.rateRow}>
      <Text style={[roleColumn, offerStyles.rateRole]}>{name}</Text>
      {counts ? <View style={offerStyles.countColumn}>
        <CrewHeadcountInput name={name} count={counts[name]} busy={busy} onChange={(update) => onCountChange(name, update)} />
      </View> : null}
      <View style={rateColumn}>
        <UsdDailyRateInput value={rates[name] ?? ''} label={`${name} daily rate in USD`} disabled={busy}
          onChange={(value) => onRateChange(name, value)} />
      </View>
    </Row>)}
    {craneRental ? <Row style={offerStyles.rateRow}>
      <Text style={[roleColumn, offerStyles.rateRole]}>Crane rental</Text>
      <View style={rateColumn}>
        <UsdDailyRateInput value={craneRental.value} label="Crane rental rate in USD per day" disabled={busy}
          onChange={craneRental.onChange} />
      </View>
    </Row> : null}
  </View>;
}

function ProjectMessageThread({ siteId, toRole, contact, messages, replyTo, reload }: {
  siteId: string; toRole: Role; contact: string; messages: ProjectMessage[]; replyTo?: string | null; reload: Reload;
}) {
  const [message, setMessage] = useState('');
  const [sentReply, setSentReply] = useState<string | null>(null);
  const { busy, error, send } = useSchedulingAction(siteId, reload);
  const isReply = toRole === 'ADMIN';
  const canCompose = !isReply || (!!replyTo && replyTo !== sentReply);
  const sendMessage = async () => {
    if (!canCompose) return;
    if (await send('project-messages', { message: message.trim(), to_role: toRole, reply_to_message_id: replyTo ?? undefined })) {
      setMessage('');
      if (replyTo) setSentReply(replyTo);
    }
  };
  return <View style={{ gap: space(2) }}>
    {messages.length === 0 ? <Muted>No messages yet.</Muted> : null}
    {messages.map((item) => <View key={item.id} style={panel}>
      <Muted>{`${roleLabel(item.role)} · ${item.by} · ${when(item.at)}`}</Muted>
      <Text style={{ color: colors.text }}>{item.message}</Text>
    </View>)}
    {canCompose ? <>
      <TextInput style={s.input} accessibilityLabel={isReply ? 'Reply to Admin' : `Message to ${contact}`}
        placeholder={isReply ? 'Write a reply' : 'Write a message'} multiline
        maxLength={1000} value={message} onChangeText={setMessage} editable={!busy} />
      {error ? <ErrorView error={error} /> : null}
      <Button small icon="send" title={isReply ? 'Send reply' : 'Send message'} disabled={busy || !message.trim()} onPress={sendMessage} />
    </> : null}
  </View>;
}

export function TimelineConversation({ siteId, role, provider, initialThread, messages, replyTo, unread, reload }: {
  siteId: string; role: Role; provider?: string; initialThread?: string; messages: ProjectMessage[]; replyTo?: string | null;
  unread?: boolean; reload: Reload;
}) {
  const options = conversationOptions.filter(({ key }) => key !== 'CX_SP' || !!provider);
  const [selection, setSelection] = useState(() => options.find(({ key }) => key === initialThread)?.key ?? 'PROJECT_MANAGER');
  const selected = options.find(({ key }) => key === selection) ?? options[0];
  const participant = role === 'ADMIN' ? selected.key : role;
  const contact = role === 'ADMIN' ? selected.label : 'Admin';
  const thread = messages.filter((item) => (item.participant_role ?? 'PROJECT_MANAGER') === participant);
  if (role !== 'ADMIN' && !thread.some((item) => item.role === 'ADMIN')) return null;
  return <TimelineSection title={role === 'ADMIN' ? 'Timeline conversations' : 'Conversation with Admin'}
    openOnLink={!!initialThread} needsAttention={unread || !!replyTo}>
    {role === 'ADMIN' ? <Chips options={options} value={selected.key} onChange={setSelection} /> : null}
    <ProjectMessageThread key={`${participant}:${replyTo ?? ''}`} siteId={siteId} toRole={role === 'ADMIN' ? participant : 'ADMIN'}
      contact={contact} messages={thread} replyTo={replyTo} reload={reload} />
  </TimelineSection>;
}

export function CrewHandoffCard({ siteId, role, handoff, hasProvider, crewPlan, documentedCrewCount, plannedCraneDays, workEnd, activities, reload,
  renderSubmittedRoster, openSubmittedRoster = false, certificatesNeedReview = false }: {
  siteId: string; role: Role; handoff: Handoff; hasProvider: boolean;
  crewPlan?: { finalized?: boolean; crew_approved?: boolean; version?: string | null; work_plan?: WorkPlan | null } | null;
  documentedCrewCount?: number;
  plannedCraneDays?: number | null; workEnd?: string | null; activities: string[]; reload: Reload;
  renderSubmittedRoster?: (roster: SubmittedRoster | null | undefined) => React.ReactNode;
  openSubmittedRoster?: boolean;
  certificatesNeedReview?: boolean;
}) {
  const { scope, offer, rate_request: request, revision, roster, approved_budget: approvedBudget } = handoff;
  const crewFinalized = crewPlan?.finalized === true;
  const pm = role === 'PROJECT_MANAGER';
  const submittedRoster = renderSubmittedRoster && (roster || crewFinalized) ? renderSubmittedRoster(roster)
    : roster ? <Roster members={roster.members} /> : null;
  const [note, setNote] = useState('');
  const [reason, setReason] = useState('');
  const [countering, setCountering] = useState(false);
  const [editingOffer, setEditingOffer] = useState(false);
  const method = offer?.access_method ?? scope?.access_method ?? 'CLIMB';
  const templates = scope?.crane_roles ?? scope?.roles ?? [];
  const [counts, setCounts] = useState<Record<string, number>>(() =>
    Object.fromEntries(templates.map(({ name, count }) => [name, offer?.role_counts[name] ?? count ?? 0])));
  const [rates, setRates] = useState<Record<string, string>>(() => {
    const handoffRates = request?.role_rates_cents ?? offer?.role_rates_cents ?? {};
    const initialRates = pm ? { ...defaultDailyCrewRatesCents, ...offer?.role_rates_cents, ...handoffRates } : handoffRates;
    return Object.fromEntries(Object.entries(initialRates).map(([name, cents]) => [name, (cents / 100).toFixed(2)]));
  });
  const requestedCraneRate = request?.crane_rate_cents ?? offer?.crane_rate_cents ?? null;
  const [craneRate, setCraneRate] = useState(() => ((requestedCraneRate ?? defaultCraneRentalRateCents) / 100).toFixed(2));
  const [planDraft, setPlanDraft] = useState(() => createWorkPlanDraft(offer?.work_plan, suggestedActivities(scope)));
  const [members, setMembers] = useState<Record<string, CrewMemberDraft>>({});
  const [directorySlot, setDirectorySlot] = useState<{ key: string; role: string } | null>(null);
  const [pickingDocuments, setPickingDocuments] = useState(false);
  const [documentError, setDocumentError] = useState<Error | null>(null);
  const { busy, error, send } = useSchedulingAction(siteId, reload);
  const provider = role === 'CX_SP';
  const pmCanOffer = pm && !!scope && !!revision && !roster;
  const pmNeedsOffer = pmCanOffer && (!offer || !!request);
  const pmMayOffer = pmNeedsOffer || (pmCanOffer && (editingOffer || handoff.action === 'CREW_RETURNED'));
  const payTerms = pmMayOffer ? standardCrewPayTerms : offer?.crew_pay_terms;
  const providerMayRespond = provider && !!offer && providerActions.includes(handoff.action ?? '');
  const crane = method === 'CRANE';
  const offeredRoles = Object.keys(counts).filter((name) => crane || nonCraneRoles.has(name));
  const pricedRoles = pm ? offeredRoles.filter((key) => counts[key] > 0) : Object.keys(offer?.role_rates_cents ?? {});
  const planningCounts = Object.fromEntries(pricedRoles.map((name) => [name, counts[name]]));
  const pricedDraft = { ...planDraft, rates, craneRate, plannedWorkdayHours: String(standardCrewPayTerms.workday_hours) };
  const cranePlan = siteId === 'TXAD0405' && scope?.estimated_work_days === 7 ? txad0405CraneWorkdays : plannedCraneDays ?? 0;
  const quote = pmMayOffer ? prepareWorkPlan(pricedDraft, planningCounts, crane, cranePlan) : null;
  const pmCanFinalize = pm && offer && roster && revision && !crewFinalized;
  const proposed = pricedRoles.flatMap((name) => {
    const rate = parseRate(rates[name] ?? '');
    return rate == null ? [] : [[name, rate] as const];
  });
  const proposedCraneRate = crane ? parseRate(craneRate) : null;
  const proposalComplete = pricedRoles.length === proposed.length && (!crane || proposedCraneRate != null);
  const proposalChanged = proposed.some(([name, rate]) => rate !== offer?.role_rates_cents[name])
    || (crane && proposedCraneRate !== offer?.crane_rate_cents);
  const displayedPlan = crewFinalized ? crewPlan.work_plan : approvedBudget ?? offer?.work_plan;
  const showSentOffer = !!offer && !crewFinalized && (provider || (pmCanOffer && !pmMayOffer));
  const displayedCosts = crewFinalized || approvedBudget ? displayedPlan?.costs : showSentOffer ? offerCosts(offer) : null;
  const displayedDays = displayedPlan?.days.length;
  const requestedCosts = request && !request.crew_change_requested && offer
    ? offerCosts(offer, request.role_rates_cents, requestedCraneRate) : null;
  const proposedCosts = providerMayRespond && countering && offer && proposalComplete
    ? offerCosts(offer, Object.fromEntries(proposed), proposedCraneRate) : null;
  const crewSlots = Object.entries(offer?.role_counts ?? {}).flatMap(([role, count]) => Array.from(
    { length: count }, (_, index) => ({ key: `${role}:${index}`, role, index })));
  const crewCount = roster?.members.length ?? crewSlots.length;
  const membersWithDocuments = roster
    ? documentedCrewCount ?? roster.members.filter((member) => member.documents?.length).length
    : crewSlots.filter(({ key }) => members[key]?.documents?.length || members[key]?.directoryMember?.certificates.length).length;
  const documentsComplete = crewCount > 0 && membersWithDocuments === crewCount;
  const documentStatus = documentsComplete ? (roster ? 'Documents uploaded' : 'Documents attached')
    : membersWithDocuments > 0 ? `Documents pending (${membersWithDocuments}/${crewCount})` : 'Documents pending';
  const filled = crewSlots.flatMap(({ key, role }) => {
    const draft = members[key];
    const name = draft?.directoryMember?.name ?? draft?.name?.trim();
    return name ? [{
      member: { name, role, qualifications: draft.qualifications?.trim() ?? '', directory_member_id: draft.directoryMember?.id },
      documents: draft.documents ?? [],
    }] : [];
  });
  const updateMember = (key: string, fields: CrewMemberDraft) => {
    setMembers((previous) => ({ ...previous, [key]: { ...previous[key], ...fields } }));
  };
  const pickCrewDocuments = async (key: string) => {
    const nativePicker = Platform.OS !== 'web';
    if (nativePicker) setPickingDocuments(true);
    setDocumentError(null);
    try {
      const result = await DocumentPicker.getDocumentAsync({ multiple: true, copyToCacheDirectory: true, base64: false });
      if (!result.canceled) setMembers((previous) => ({ ...previous, [key]: {
        ...previous[key], documents: [...(previous[key]?.documents ?? []), ...result.assets],
      } }));
    } catch {
      setDocumentError(new Error('Could not open the document picker. Try attaching the documents again.'));
    } finally {
      if (nativePicker) setPickingDocuments(false);
    }
  };
  const submitRoster = () => {
    if (!handoff.rates_accepted || filled.length !== crewSlots.length || pickingDocuments) return;
    const roster = { revision, members: filled.map(({ member }) => member) };
    const files = filled.flatMap(({ documents }, index) => documents.map((file) => ({ index, file })));
    if (!files.length) return send('submit-crew', roster);
    const form = new FormData();
    form.append('roster', JSON.stringify({ ...roster, file_member_indexes: files.map(({ index }) => index) }));
    for (const { file } of files) appendDocumentFile(form, 'files', file);
    return send('submit-crew-with-documents', form);
  };

  return <>
    {!provider && (scope || handoff.scope_preview) ? <ConstructionSchedulePhases siteId={siteId}
      scope={scope} preview={handoff.scope_preview} role={role} hasProvider={hasProvider} reload={reload} /> : null}

    {(pm || provider) ? <TimelineSection title={crewFinalized ? 'Finalized crew and budget' : 'Crew rate offer'}
      bodyStyle={{ gap: space(4) }} defaultOpen={providerMayRespond || !!pmCanFinalize}
      needsAttention={providerMayRespond || (!crewFinalized && (pmNeedsOffer || !!pmCanFinalize))}
      summary={crewCount > 0 ? <Row style={offerStyles.statusBadges}>
        <Badge text={roster ? 'Crew details submitted' : 'Crew details pending'} color={roster ? colors.ok : colors.warn} />
        <Badge text={documentStatus} color={documentsComplete ? (roster ? colors.ok : colors.info) : colors.warn} />
      </Row> : undefined}>
      {!scope && !offer && !crewFinalized ? <Muted>{pm ? 'Waiting for the Scoper’s crew plan and estimated working days.' : 'Waiting for a rate offer from the Project Manager.'}</Muted> : null}
      {scope || offer ? <Row>
        <Text style={title}>Access method</Text>
        <Muted>{label(method)}</Muted>
      </Row> : null}
      {pm && offer && handoff.action === 'RATE_OFFER' && !editingOffer ? (
        <Banner kind="info" title={offer.is_revised ? 'Revised offer sent to CX SP' : 'Offer sent to CX SP'}>
          Waiting for CX SP to review and accept the rates.
        </Banner>
      ) : null}
      {handoff.rates_accepted && !roster && !request && !editingOffer ? <Banner kind="ok" title="Rates accepted">
        {provider ? 'You can return to submit the crew when it’s ready.' : 'Waiting for CX SP to submit the crew.'}
      </Banner> : null}
      {!crewFinalized && crewPlan?.crew_approved ? <Banner kind="ok" title="Crew approved">
        Budget approval is pending.
      </Banner> : null}
      {payTerms ? <Banner kind="info" icon="clock" title={`${payTerms.workday_hours}-hour standard workday`}>
        <Text style={s.body}>
          {`Each hour worked beyond ${payTerms.workday_hours} hours in a day is paid at `}
          <Text style={offerStyles.overtimePremium}>{`${payTerms.overtime_premium_percent}% extra`}</Text>
          {` (${1 + payTerms.overtime_premium_percent / 100}× the regular hourly rate).`}
        </Text>
      </Banner> : null}
      {crewFinalized || showSentOffer ? <>
        {displayedDays ? <Muted>{`${crewFinalized || approvedBudget ? 'Working days' : 'Offered working days'} · ${displayedDays}`}</Muted> : null}
        {displayedPlan?.planned_workday_hours != null ? <Muted>{`Planned crew hours per workday · ${displayedPlan.planned_workday_hours}`}</Muted> : null}
        {displayedCosts ? <TimelineSection title="Budget breakdown" defaultOpen={provider && handoff.action === 'RATE_OFFER'}>
          <CostBreakdown costs={displayedCosts} craneRate={displayedPlan?.crane_rate_cents ?? null}
            days={displayedPlan?.days} roleCounts={offer?.role_counts} finalized={crewFinalized}
            totalLabel={approvedBudget && !crewFinalized ? 'Approved budget' : undefined} />
        </TimelineSection>
          : offer ? <RatesSummary rates={offer.role_rates_cents} counts={offer.role_counts} crane={offer.crane_rate_cents} /> : null}
      </> : null}
      {request && !request.crew_change_requested ? <View style={panel}>
        <Text style={title}>Proposed pricing</Text>
        {requestedCosts
          ? <CostBreakdown costs={requestedCosts} craneRate={requestedCraneRate}
            days={offer?.work_plan?.days} roleCounts={offer?.role_counts} totalLabel="Proposed total" />
          : <RatesSummary rates={request.role_rates_cents} crane={requestedCraneRate} />}
      </View> : null}
      {offer && pmCanOffer && !request && handoff.action !== 'CREW_RETURNED' ? <Row style={offerStyles.offerActions}>
        {handoff.rates_accepted && !approvedBudget && !editingOffer && displayedCosts ? <Button small icon="check-circle" title="Approve budget"
          disabled={busy} onPress={() => send('approve-offered-budget', { offer_id: offer.id })} /> : null}
        <Button small kind="secondary" title={editingOffer ? 'Hide offer editor' : 'Revise offer'} disabled={busy}
          onPress={() => setEditingOffer((open) => !open)} />
      </Row> : null}
      {pmMayOffer || (providerMayRespond && countering) ? <>
        {pm && !offer ? <Muted>Default crew rates are per person per day and use the Texas non-union baseline.</Muted> : null}
        <Row style={offerStyles.offerColumns}>
          <View style={offerStyles.ratesPanel}>
            <CrewRateFields names={pm ? offeredRoles : pricedRoles} counts={pm ? counts : undefined} rates={rates} busy={busy}
              craneRental={provider && crane ? { value: craneRate, onChange: setCraneRate } : undefined}
              onCountChange={(name, update) => setCounts((previous) => ({
                ...previous, [name]: Math.max(0, Math.min(maxCrewHeadcount, update(previous[name]))),
              }))}
              onRateChange={(name, value) => setRates((previous) => ({ ...previous, [name]: value }))} />
          </View>
          {pm && quote ? <View style={offerStyles.estimateColumn}>
            <WorkPlanEstimate draft={pricedDraft} usesCrane={crane} busy={busy} quote={quote}
              onCraneRateChange={setCraneRate} onChange={setPlanDraft} showPlannedHoursInput={false} />
          </View> : null}
        </Row>
        {proposedCosts ? <CostBreakdown costs={proposedCosts} craneRate={proposedCraneRate}
          days={offer?.work_plan?.days} roleCounts={offer?.role_counts} totalLabel="Proposed total" /> : null}
      </> : null}
      {handoff.offer_messages?.length ? <OfferMessages messages={handoff.offer_messages} waitingForReply={provider && !!request} /> : null}
      {pm && quote ? <View style={offerStyles.offerFooter}>
        <TextInput style={[s.input, offerStyles.offerNote]} accessibilityLabel="Offer note" placeholder="Add a note for CX SP" multiline value={note}
          onChangeText={setNote} maxLength={500} editable={!busy} />
        <Button small icon="send" title={offer ? 'Send revised offer to CX SP' : 'Send offer to CX SP'}
          style={{ alignSelf: 'flex-end' }}
          disabled={busy || !pricedRoles.length || !quote.costs}
          onPress={() => send('rate-offer', { revision, access_method: method,
            role_counts: Object.fromEntries(offeredRoles.map((name) => [name, counts[name]])),
            role_rates_cents: quote.plan.role_rates_cents,
            crew_pay_terms: standardCrewPayTerms,
            crane_rate_cents: quote.plan.crane_rate_cents, work_days: quote.plan.days,
            planned_workday_hours: quote.plan.planned_workday_hours, note })} />
      </View> : null}
      {providerMayRespond && offer ? <>
        <Row style={offerStyles.offerActions}>
          {!handoff.rates_accepted && !countering ? <Button small icon="check" title="Accept rates" disabled={busy}
            onPress={() => send('accept-rates', { offer_id: offer.id })} /> : null}
          <Button small kind="secondary" title={countering ? 'Cancel change request' : 'Request changes'} disabled={busy}
            onPress={() => setCountering(!countering)} />
        </Row>
        {countering ? <>
          <TextInput style={s.input} accessibilityLabel="Requested changes" placeholder="Describe what you’d like to change"
            value={reason} onChangeText={setReason} maxLength={500} multiline editable={!busy} />
          <Button small icon="send" title="Send change request" disabled={busy || !reason.trim() || !proposalComplete}
            onPress={() => send('rate-change', { revision, role_rates_cents: Object.fromEntries(proposed),
              ...(crane ? { crane_rate_cents: proposedCraneRate } : {}),
              ...(!proposalChanged ? { crew_change_requested: true } : {}), reason })} />
        </> : <View style={rosterStyles.section}>
          <RosterHeader>Crew roster</RosterHeader>
          {crewSlots.map(({ key, role, index }, position) => {
            const draft = members[key];
            const member = draft?.directoryMember;
            const positionLabel = `${role} ${index + 1}`;
            const documents = draft?.documents ?? [];
            const editingDisabled = busy || pickingDocuments;
            return <View key={key} style={[rosterStyles.member, position > 0 && rosterStyles.divider]}>
              <Row style={rosterStyles.selectionRow}>
                <Text style={[rosterStyles.memberTitle, rosterStyles.roleLabel]}>{positionLabel}</Text>
                <Row style={offerStyles.offerActions}>
                  {member ? <Button small kind="secondary" title="Enter manually" disabled={editingDisabled}
                    onPress={() => setMembers((previous) => ({ ...previous, [key]: {} }))} /> : null}
                  <Button small kind="secondary" icon="users" title={member ? 'Change selection' : 'Select from Crew Directory'}
                    disabled={editingDisabled} onPress={() => setDirectorySlot({ key, role })} />
                </Row>
              </Row>
              {member ? <View style={rosterStyles.memberDetails}>
                <Text style={rosterStyles.memberTitle}>{member.name}</Text>
                <Muted>{member.id}</Muted>
                {member.certificates.length ? member.certificates.map((certificate) => (
                  <Row key={certificate.id} style={rosterStyles.certificatePreview}>
                    <Icon name="file-text" size={15} color={colors.accent} />
                    <Muted style={rosterStyles.certificateLabel}>{`${certificate.name} · ${certificateExpiryLabel(certificate)}`}</Muted>
                  </Row>
                )) : <Muted>No saved certificates</Muted>}
              </View> : null}
              <Row style={rosterStyles.fields}>
                {!member ? <TextInput style={[s.input, rosterStyles.field]} accessibilityLabel={`${positionLabel} name`}
                  placeholder={`${positionLabel} name`} placeholderTextColor={colors.muted}
                  value={draft?.name ?? ''} maxLength={120} editable={!editingDisabled}
                  onChangeText={(name) => updateMember(key, { name })} /> : null}
                <TextInput style={[s.input, rosterStyles.field]} accessibilityLabel={`${positionLabel} qualifications`}
                  placeholder="Qualifications / certifications" placeholderTextColor={colors.muted}
                  value={draft?.qualifications ?? ''} maxLength={400}
                  editable={!editingDisabled} onChangeText={(qualifications) => updateMember(key, { qualifications })} />
              </Row>
              {documents.map((file, fileIndex) => <Row key={`${file.uri}:${fileIndex}`} style={rosterStyles.certificatePreview}>
                <Icon name="file-text" size={15} color={colors.accent} />
                <Muted style={rosterStyles.certificateLabel}>{file.name}</Muted>
                <Button small kind="ghost" title="Remove" disabled={editingDisabled}
                  onPress={() => updateMember(key, { documents: documents.filter((_, i) => i !== fileIndex) })} />
              </Row>)}
              <Button small kind="secondary" icon="upload" title="Attach documents" style={rosterStyles.documentAction}
                disabled={editingDisabled} onPress={() => void pickCrewDocuments(key)} />
            </View>;
          })}
          {directorySlot ? <CrewDirectoryPicker role={directorySlot.role} workEnd={workEnd}
            taken={Object.entries(members).flatMap(([key, draft]) => key !== directorySlot.key && draft.directoryMember ? [draft.directoryMember.id] : [])}
            memberId={members[directorySlot.key]?.directoryMember?.id}
            close={() => setDirectorySlot(null)} choose={(member) => {
              setMembers((previous) => {
                const current = previous[directorySlot.key];
                const enteredName = current?.name?.trim().toLowerCase();
                const keepDetails = current?.directoryMember ? current.directoryMember.id === member?.id
                  : !enteredName || enteredName === member?.name.toLowerCase();
                const details = keepDetails ? current : {};
                return { ...previous, [directorySlot.key]: member ? { ...details, directoryMember: member } : {} };
              });
              setDirectorySlot(null);
            }} /> : null}
          <View style={[rosterStyles.footer, rosterStyles.divider]}>
            {documentError ? <ErrorView error={documentError} /> : null}
            {!handoff.rates_accepted ? <Muted>Accept the rates before submitting the crew.</Muted> : null}
            <Row style={rosterStyles.submitRow}>
              <Button icon="send" title="Submit crew"
                disabled={busy || pickingDocuments || !handoff.rates_accepted || filled.length !== crewSlots.length}
                onPress={submitRoster} />
            </Row>
          </View>
        </View>}
      </> : null}
      {pmCanFinalize ? (
        <ProjectWorkPlanEditor key={crewPlan?.version ?? 'initial'} siteId={siteId} offer={offer} rosterVersion={revision}
          crewVersion={crewPlan?.version} workPlan={crewPlan?.work_plan} members={roster.members}
          approvedBudget={approvedBudget} crewApproved={crewPlan?.crew_approved} activities={activities} reload={reload} />
      ) : null}
      {pm && (request || (roster && !crewFinalized)) ? <>
        <TextInput style={s.input} accessibilityLabel={request ? 'Reason for declining changes' : 'Reason for returning the crew'}
          placeholder={request ? 'Explain why you’re declining the requested changes' : 'Reason for returning the crew'}
          value={reason} onChangeText={setReason} maxLength={500} multiline editable={!busy} />
        <Button small kind="secondary" title={request ? 'Decline change' : 'Return crew for changes'}
          disabled={busy || !reason.trim()} onPress={() => send(request ? 'decline-rate-change' : 'return-crew', { revision, reason })} />
      </> : null}
      {error ? <ErrorView error={error} /> : null}
    </TimelineSection> : null}
    {(pm || provider) && submittedRoster ? <TimelineSection title={pm ? 'Received certificates' : 'Submitted Documents'}
      openOnLink={openSubmittedRoster} needsAttention={certificatesNeedReview} bodyStyle={{ padding: 0 }}>
      {submittedRoster}
    </TimelineSection> : null}

  </>;
}

const offerStyles = StyleSheet.create({
  offerActions: { flexWrap: 'wrap' },
  statusBadges: { flexShrink: 1, maxWidth: '70%', flexWrap: 'wrap', justifyContent: 'flex-end', gap: space(1) },
  overtimePremium: { color: tint.info.fg, fontWeight: '700' },
  activityEntry: {
    alignItems: 'flex-start', gap: space(3), padding: space(3), borderRadius: radius.md, backgroundColor: colors.surfaceAlt,
  },
  activityIcon: { width: 32, height: 32, borderRadius: radius.md, alignItems: 'center', justifyContent: 'center', backgroundColor: tint.info.bg },
  offerColumns: { flexWrap: 'wrap', alignItems: 'flex-start', gap: space(4) },
  ratesPanel: { flexBasis: 410, flexGrow: 3, flexShrink: 1, minWidth: 0 },
  estimateColumn: { flexBasis: 300, flexGrow: 2, flexShrink: 1, minWidth: 0 },
  table: { borderWidth: 1, borderColor: colors.border, borderRadius: radius.md, overflow: 'hidden' },
  tableHeader: { gap: space(2), padding: space(2.5), backgroundColor: colors.surfaceAlt },
  rateRow: { gap: space(2), padding: space(2.5), borderTopWidth: 1, borderTopColor: colors.border },
  roleColumn: { flex: 1, minWidth: 0 },
  stackedRoleColumn: { flexBasis: '100%' },
  stackedRateColumn: { flex: 1, minWidth: 0 },
  countColumn: { width: 104 },
  headcountInput: { ...s.input, flexDirection: 'row', alignItems: 'stretch', paddingHorizontal: 0 },
  headcountButton: { width: 33, alignItems: 'center', justifyContent: 'center', borderRadius: radius.sm },
  headcountPressed: { backgroundColor: colors.surfaceAlt },
  headcountValue: { flex: 1, minWidth: 0, textAlign: 'center', paddingHorizontal: 0,
    paddingVertical: 0, color: colors.text, fontSize: 14, fontVariant: ['tabular-nums'],
    borderLeftWidth: 1, borderRightWidth: 1, borderColor: colors.border },
  rateColumn: { flexBasis: 102, flexShrink: 1, flexGrow: 0.8, minWidth: 75, maxWidth: 145 },
  rateRole: { color: colors.text, fontSize: 13.5, fontWeight: '600' },
  offerFooter: { gap: space(2), paddingTop: space(3), borderTopWidth: 1, borderTopColor: colors.border },
  offerNote: { minHeight: 56, paddingTop: space(2), textAlignVertical: 'top' },
});

const rosterStyles = StyleSheet.create({
  section: {
    borderWidth: 1, borderColor: colors.border, borderRadius: radius.lg,
    backgroundColor: colors.surface, overflow: 'hidden',
  },
  header: {
    flexWrap: 'nowrap', gap: space(3), padding: space(4), backgroundColor: colors.surfaceAlt,
    borderBottomWidth: 1, borderBottomColor: colors.border,
  },
  heading: { ...title, color: colors.accent, fontSize: 18, lineHeight: 24, flex: 1 },
  list: { backgroundColor: colors.surface, borderRadius: radius.md },
  member: { gap: space(2.5), paddingHorizontal: space(4), paddingVertical: space(3.5) },
  memberDetails: { gap: space(0.5) },
  memberTitle: { ...title, fontSize: 14, lineHeight: 20 },
  roleLabel: { color: colors.accent },
  divider: { borderTopWidth: 1, borderTopColor: colors.border },
  selectionRow: { justifyContent: 'space-between', flexWrap: 'wrap', gap: space(2) },
  fields: { alignItems: 'flex-start', flexWrap: 'wrap', gap: space(3) },
  field: { flexGrow: 1, flexShrink: 1, flexBasis: 220, minWidth: 0, maxWidth: '100%' },
  certificatePreview: { flexWrap: 'nowrap', gap: space(1.5) },
  certificateLabel: { flex: 1, minWidth: 0 },
  documentAction: { alignSelf: 'flex-start' },
  footer: { gap: space(2), padding: space(4), backgroundColor: colors.surfaceAlt },
  submitRow: { justifyContent: 'flex-end' },
});

function ProjectWorkPlanEditor({ siteId, offer, rosterVersion, crewVersion, workPlan, members, approvedBudget, crewApproved,
  activities, reload }: {
  siteId: string; offer: Offer; rosterVersion: string; crewVersion?: string | null;
  workPlan?: WorkPlan | null; members: Member[]; approvedBudget?: WorkPlan | null; crewApproved?: boolean;
  activities: string[]; reload: Reload;
}) {
  const initialPlan = workPlan ?? approvedBudget ?? offer.work_plan;
  const [draft, setDraft] = useState(() => createWorkPlanDraft({
    days: initialPlan?.days ?? [], role_rates_cents: offer.role_rates_cents, crane_rate_cents: offer.crane_rate_cents,
    planned_workday_hours: initialPlan?.planned_workday_hours,
  }, activities));
  const { busy, error, send } = useSchedulingAction(siteId, reload);
  const usesCrane = offer.access_method === 'CRANE';
  const counts = Object.fromEntries(Object.entries(offer.role_counts).filter(([, count]) => count > 0));
  const quote = prepareWorkPlan(draft, counts, usesCrane);
  const incompletePhases = quote.plan.days.some((day) => day.phases?.some((phase) => !isPhaseComplete(phase)));
  const updatePhases = (dayIndex: number, phases: WorkPhase[]) => setDraft((previous) => ({
    ...previous,
    days: (previous.days.length ? previous.days : quote.plan.days)
      .map((day, i) => i === dayIndex ? { ...day, phases } : day),
  }));
  const bothApprovalsPending = !crewApproved && !approvedBudget;
  const canFinalize = !busy && !incompletePhases && !quote.invalidCraneWorkdays && !!quote.costs;
  const save = (approval?: 'CREW' | 'BUDGET' | 'BOTH') => send('crew-plan', {
    roster_version: rosterVersion, crew_version: crewVersion, work_plan: quote.plan, approval,
  });
  return <View style={offerStyles.offerFooter}>
    <Text accessibilityRole="header" style={title}>Finalize crew, work plan and budget</Text>
    {!quote.costs ? <RatesSummary rates={offer.role_rates_cents} counts={offer.role_counts} crane={offer.crane_rate_cents} /> : null}
    {approvedBudget?.costs ? <>
      <Muted>{`Planned crew hours per workday · ${approvedBudget.planned_workday_hours}`}</Muted>
      <CostBreakdown costs={approvedBudget.costs} craneRate={approvedBudget.crane_rate_cents}
        days={approvedBudget.days} roleCounts={offer.role_counts} totalLabel="Approved budget" />
    </> : <WorkPlanEstimate draft={draft} usesCrane={usesCrane} busy={busy} quote={quote} onChange={setDraft} showFullBreakdown />}
    <PhaseStaffing days={quote.plan.days} members={members} busy={busy} onChange={updatePhases} />
    {incompletePhases ? <Muted>Enter an activity, valid times and crew members for every added phase.</Muted> : null}
    {!crewApproved && approvedBudget ? <Muted>Finalizing will approve the crew and notify CX SP.</Muted> : null}
    {error ? <ErrorView error={error} /> : null}
    <Row style={{ ...rosterStyles.submitRow, ...offerStyles.offerActions }}>
      <Button small kind="secondary" title="Save draft"
        disabled={busy || incompletePhases || quote.invalidCraneWorkdays || !quote.plan.days.length || quote.plan.planned_workday_hours == null}
        onPress={() => save()} />
      {bothApprovalsPending ? <>
        <Button small kind="secondary" title="Approve crew"
          disabled={busy || incompletePhases || quote.invalidCraneWorkdays} onPress={() => save('CREW')} />
        <Button small kind="secondary" title="Approve budget" disabled={!canFinalize} onPress={() => save('BUDGET')} />
      </> : null}
      <Button small icon="check-circle" title="Finalize and notify CX SP" disabled={!canFinalize}
        onPress={() => save(bothApprovalsPending ? 'BOTH' : crewApproved ? 'BUDGET' : 'CREW')} />
    </Row>
  </View>;
}
