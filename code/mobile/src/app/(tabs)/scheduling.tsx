// @refresh reset
// Remount Timeline after development edits so stale form instances are discarded.
// Construction Scheduling screen:
// Scoper submits scope, Project Manager finalizes scheduling, and CX SP supplies the crew and dates.
import * as DocumentPicker from 'expo-document-picker';
import { router, useLocalSearchParams } from 'expo-router';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Linking, Platform, Pressable, RefreshControl, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { CalendarDateInput } from '../../components/CalendarDateInput';
import { ProviderSiteCard } from '../../components/ProviderHome';
import type { ProviderSiteSummary } from '../../components/ProviderHome';
import { compareCrewRoles, formatCost, WorkPlanCostSummary } from '../../components/scheduling/WorkPlan';
import { CrewHandoffCard, Roster, SchedulingActivity, TimelineConversation } from '../../components/scheduling/CrewHandoff';
import { certificateStatus } from '../../components/scheduling/CrewDirectoryPicker';
import { DailyCrewHours } from '../../components/scheduling/DailyCrewHours';
import { SiteWeather } from '../../components/scheduling/SiteWeather';
import { TimelineSection } from '../../components/scheduling/TimelineSection';
import type { Handoff } from '../../components/scheduling/CrewHandoff';
import type { WorkPlan } from '../../components/scheduling/WorkPlan';
import { colors, radius, space, tint } from '../../components/theme';
import { Badge, Banner, Button, Card, Chips, Dialog, EmptyState, ErrorView, Icon, IconBadge, Loading, Muted, PageHeader, Row, s, SegmentedTabs, Stat } from '../../components/ui';
import { api, ApiError, authedUrl } from '../../lib/api';
import { appendDocumentFile } from '../../lib/documentUpload';
import { useAuth } from '../../lib/auth';
import { clean, formatDate, parseCalendarDate, roleLabel, toIsoDate, when } from '../../lib/format';
import { useApi } from '../../lib/useApi';

const ROOFTOP_HOIST_NOTICE = 'Rooftop hoist over occupied building - crane lift plan and street closure permit';

interface ReqItem {
  key: string;
  label: string;
  responsible_role: string;
  description: string;
  complete?: boolean;
  requested?: { by?: string; at?: string; to_role?: string; message?: string } | null;
}

interface CxspPlan {
  version?: string;
  roster_version?: string | null;
  mos_ready?: boolean;
  material_date?: string | null;
  crew_date?: string | null;
  crane_date?: string | null;
  notes?: string | null;
  finalized?: boolean;
  equipment_method?: string | null;
  submitted_by?: string | null;
  submitted_at?: string | null;
}

interface SchedulingDocument {
  name: string;
  url: string;
  document_id?: string;
  uploaded_at?: string | null;
  uploaded_by?: string | null;
  expires_on?: string | null;
  non_expiring?: boolean;
}

interface PermitItem extends SchedulingDocument {
  crew_member_id?: string;
  sent_at?: string | null;
}

interface AdminDecision {
  start_date: string;
  work_end_date?: string | null;
  handoff_version?: string | null;
  note?: string | null;
  decided_by?: string | null;
  decided_at?: string | null;
  weather_hold_history?: {
    work_date: string; previous_end_date: string; work_end_date: string;
    note: string; approved_at: string; approved_by: string;
  }[];
}

interface WorkDateReview {
  id: string;
  status: 'PENDING' | 'CHANGES_REQUESTED' | 'APPROVED';
  start_date: string;
  work_end_date: string;
  note?: string | null;
  review_note?: string | null;
}

type WorkDatePreview = { formKey: string; start_date: string; work_end_date: string };

const ACCESS_METHODS = ['CRANE', 'CLIMB', 'CLIMB_GIN_POLE', 'MANLIFT', 'STAIR_HOIST'] as const;
type AccessMethod = typeof ACCESS_METHODS[number];
interface CxspReply {
  key: string;
  label?: string | null;
  message: string;
  replied_by?: string | null;
  replied_at?: string | null;
}

interface CrewSummary {
  scope_run_id: string | null;
  confirmed_access_method: AccessMethod | null;
  dedicated_spotter: boolean | null;
  lift_plan_reference?: string | null;
  finalized?: boolean;
  crew_approved?: boolean;
  version?: string | null;
  crew_count_change?: { reason: string | null; changes: { role: string; before: number; after: number }[] } | null;
  work_plan?: WorkPlan | null;
  planned_work_days?: number | null;
  members: CrewMember[];
  core_headcount: number;
  crane_headcount_before_spotter: number | null;
  peak_headcount: number | null;
  pending_reason: string | null;
  roles: { name: string; count: number | null; status?: string | null }[];
}

interface CrewQualification {
  qualifications: string;
  valid_from?: string | null;
  valid_through?: string | null;
  non_expiring?: boolean;
}

interface CrewMember {
  id: string;
  name: string;
  role: string;
  qualifications?: string;
  qualification?: CrewQualification;
  qualification_window_mismatch?: boolean;
  documents?: SchedulingDocument[];
  certificate_feedback?: CertificateFeedback;
}

interface CertificateRequest {
  at?: string | null;
  message?: string | null;
  crew_member_ids?: string[];
  requested_member_ids?: string[];
  received_member_ids?: string[];
}

type ReviewDecision = 'APPROVED' | 'CHANGES_REQUESTED';

interface SubmissionReview {
  decision: ReviewDecision;
  note?: string | null;
}

interface InformationReply {
  id?: string;
  message: string;
  replied_at: string;
}

interface InformationRequest {
  id: string;
  to_role: string;
  message: string;
  requested_at: string;
  reply?: InformationReply | null;
  replies?: InformationReply[];
}

type CertificateChangeAction = 'CORRECT_CERTIFICATE' | 'REPLACE_MEMBER';

interface CertificateFeedback extends InformationRequest {
  certificate_change: { action: CertificateChangeAction };
  status: 'CORRECTION_REQUESTED' | 'RESUBMITTED' | 'REPLACEMENT_REQUESTED' | 'REPLACEMENT_PROPOSED';
  returned_document_ids: string[];
}

interface SiteSchedule {
  site_id: string;
  site_name?: string;
  market?: string;
  structure_type: string;
  height_ft: number;
  cx_sp?: string;
  workflow_state?: string;
  fba_ready: boolean;
  has_bom: boolean;
  bom_lines_count: number;
  design_items_count: number;
  new_devices: number;
  removed_devices: number;
  estimated_load_lb: number;
  access_method: string;
  crane_days?: number | null;
  crew?: CrewSummary;
  rigging_class: string;
  sa_fail: boolean;
  ehs_alert?: string | null;
  rule_id?: string;
  rule_description?: string;
  tasks: { phase: number; title: string; owner: string; detail: string; duration_days?: number | null }[];
  duration_breakdown?: { weather_days: number | null; sa_hold_days: number | null } | null;
  duration_pending_reason?: string | null;
  requirements: ReqItem[];
  cxsp_plan?: CxspPlan | null;
  crew_handoff?: Handoff;
  handoff_version?: string | null;
  submission_review?: SubmissionReview | null;
  information_requests?: InformationRequest[];
  conversation_documents?: SchedulingDocument[];
  qualification_request?: CertificateRequest | null;
  work_readiness_pending?: string[];
  permits?: PermitItem[];
  admin_decision?: AdminDecision | null;
  work_dates_ready?: boolean;
  work_date_review?: WorkDateReview | null;
  cxsp_replies?: CxspReply[];
}

type TimelineNotice = { ENTITY_TYPE: string; ENTITY_ID?: string | null };

function formatDays(days: number) {
  return `${days.toLocaleString()} ${days === 1 ? 'day' : 'days'}`;
}

function isWeekend(date: Date) {
  const day = date.getUTCDay();
  return day === 0 || day === 6;
}

function countWorkdays(start: Date | null, end: Date | null) {
  if (!start || !end || end < start) return null;
  const calendarDays = (end.getTime() - start.getTime()) / 86_400_000 + 1;
  let workdays = Math.floor(calendarDays / 7) * 5;
  for (let offset = 0; offset < calendarDays % 7; offset++) {
    const weekday = (start.getUTCDay() + offset) % 7;
    if (weekday >= 1 && weekday <= 5) workdays++;
  }
  return workdays;
}

function estimatedWorkEndDate(start: Date | null, workingDays: number | null) {
  if (!start || isWeekend(start) || workingDays == null || workingDays < 1) return '';
  const elapsedWorkdays = workingDays - 1;
  const weekends = Math.floor((start.getUTCDay() - 1 + elapsedWorkdays) / 5);
  const end = new Date(start);
  end.setUTCDate(end.getUTCDate() + elapsedWorkdays + 2 * weekends);
  return Number.isFinite(end.getTime()) && end.getUTCFullYear() <= 9999 ? end.toISOString().slice(0, 10) : '';
}

function useWebDisclosureDismiss(open: boolean, close: () => void, trigger: React.RefObject<View | null>, panel?: React.RefObject<View | null>) {
  useEffect(() => {
    if (!open || Platform.OS !== 'web' || typeof document === 'undefined') return;
    const handleOutsidePress = (event: PointerEvent) => {
      const target = event.target;
      if (!(target instanceof Node)) return;
      const triggerElement = trigger.current as unknown as HTMLElement | null;
      const panelElement = panel?.current as unknown as HTMLElement | null;
      if (!triggerElement?.contains(target) && !panelElement?.contains(target)) close();
    };
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') close();
    };
    document.addEventListener('pointerdown', handleOutsidePress, true);
    document.addEventListener('keydown', handleEscape);
    return () => {
      document.removeEventListener('pointerdown', handleOutsidePress, true);
      document.removeEventListener('keydown', handleEscape);
    };
  }, [close, open, panel, trigger]);
}

function WorkingDaysStat({ days, hasWorkDates }: { days: number | null; hasWorkDates: boolean }) {
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const [pinned, setPinned] = useState(false);
  const trigger = useRef<View>(null);
  const isWeb = Platform.OS === 'web';
  const open = pinned || (isWeb && (hovered || focused));
  const close = useCallback(() => {
    setHovered(false);
    setFocused(false);
    setPinned(false);
  }, []);
  useWebDisclosureDismiss(open, close, trigger);

  const value = days == null ? 'Pending' : formatDays(days);
  const title = hasWorkDates ? 'Working days' : 'Estimated Duration';
  const note = 'The schedule may be extended depending on weather conditions.';

  return (
    <>
      <Pressable ref={trigger} accessibilityRole="button" accessibilityLabel={`${title}, ${value}`}
        accessibilityState={{ expanded: open }}
        style={{ position: 'relative', flexDirection: 'row', flexBasis: 150, flexGrow: 1, zIndex: isWeb && open ? 1 : undefined }}
        onHoverIn={() => setHovered(true)} onHoverOut={() => setHovered(false)}
        onFocus={() => setFocused(true)} onBlur={() => setFocused(false)} onPress={() => setPinned(true)}>
        <Stat label={title} value={value} icon="calendar" color={days == null ? colors.warn : colors.accent} />
        {isWeb && open ? (
          <View style={{ position: 'absolute', top: '100%', left: 0, right: 0, borderRadius: radius.md,
            backgroundColor: colors.card, borderWidth: 1, borderColor: colors.border, padding: space(2.5) }}
            accessibilityLiveRegion="polite">
            <Muted>{note}</Muted>
          </View>
        ) : null}
      </Pressable>
      {!isWeb && open ? <Dialog open onClose={close} title={title} width={380}><Muted>{note}</Muted></Dialog> : null}
    </>
  );
}

function crewMemberDocuments(member: Pick<CrewMember, 'documents'> & { id?: string }, permits: PermitItem[] = [], roster?: Handoff['roster']) {
  const attachments = (member.documents ?? []).map((document) => ({
    ...document, uploaded_at: document.uploaded_at ?? roster?.submitted_at, uploaded_by: document.uploaded_by ?? roster?.submitted_by,
  }));
  return member.id ? [...attachments, ...permits.filter((document) => document.crew_member_id === member.id)] : attachments;
}

function CrewRoleCounts({ crew, showCountChanges, crewPermits }: {
  crew: CrewSummary; showCountChanges: boolean; crewPermits?: PermitItem[];
}) {
  const [hoveredRole, setHoveredRole] = useState<string | null>(null);
  const [focusedRole, setFocusedRole] = useState<string | null>(null);
  const [pinnedRole, setPinnedRole] = useState<string | null>(null);
  const activeTile = useRef<View>(null);
  const namesPanel = useRef<View>(null);
  const isWeb = Platform.OS === 'web';
  const openRole = pinnedRole ?? (isWeb ? hoveredRole ?? focusedRole : null);
  const members = crew.members ?? [];
  const visibleMembers = members.filter((member) => member.role === openRole);
  const countChange = showCountChanges ? crew.crew_count_change : null;
  const visibleChange = countChange?.changes.find(({ role }) => role === pinnedRole);
  const close = useCallback(() => {
    setHoveredRole(null);
    setFocusedRole(null);
    setPinnedRole(null);
  }, []);

  useWebDisclosureDismiss(!!openRole, close, activeTile, namesPanel);

  const details = (
    <>
      {visibleMembers.length > 0 && crewPermits ? (
        <View style={{ gap: space(2) }}>
          {visibleMembers.map((member) => {
            const documents = crewMemberDocuments(member, crewPermits);
            return <View key={member.id} style={crewRoleStyles.memberDocuments}>
              <Text style={requestStyles.itemTitle}>{member.name}</Text>
              {documents.length ? <SchedulingDocumentList documents={documents} compact /> : null}
            </View>;
          })}
        </View>
      ) : visibleMembers.length ? (
        <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
          {visibleMembers.map((member) => (
            <Text key={member.id} style={crewRoleStyles.member}>{member.name}</Text>
          ))}
        </Row>
      ) : null}
      {visibleChange ? (
        <View style={{ gap: space(1) }}>
          <Text style={requestStyles.itemTitle}>Last crew count change</Text>
          <Muted>{`${visibleChange.role} ${visibleChange.before} → ${visibleChange.after}`}</Muted>
          {countChange?.reason ? <Muted>{countChange.reason}</Muted> : null}
        </View>
      ) : null}
    </>
  );

  return (
    <View style={{ gap: space(2) }}>
      <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
        {crew.roles.map(({ name, count, status }) => {
          const value = status ?? String(count ?? 0);
          const valueColor = status === 'Pending' ? colors.warn : status === 'Not required' ? colors.muted : colors.text;
          const hasNames = members.some((member) => member.role === name);
          const hasDetails = hasNames || countChange?.changes.some(({ role }) => role === name);
          const expanded = openRole === name && Boolean(hasNames || visibleChange);
          const tileContent = (
            <>
              <Row style={{ justifyContent: 'space-between', gap: space(1.5) }}>
                <Text style={{ fontSize: 12, color: colors.muted, flexShrink: 1 }}>{name}</Text>
                {hasDetails ? <Icon name={expanded ? 'chevron-up' : 'chevron-down'} size={13} color={colors.muted} /> : null}
              </Row>
              <Text style={{ fontSize: 14, fontWeight: '700', color: valueColor, marginTop: 2 }}>{value}</Text>
            </>
          );
          if (!hasDetails) return <View key={name} style={crewRoleStyles.tile}>{tileContent}</View>;
          return (
            <Pressable key={name} ref={expanded ? activeTile : undefined} accessibilityRole="button"
              accessibilityLabel={`${name}, ${value}`} accessibilityState={{ expanded }}
              style={[crewRoleStyles.tile, expanded && crewRoleStyles.activeTile]}
              onHoverIn={hasNames ? () => setHoveredRole(name) : undefined}
              onHoverOut={() => setHoveredRole((value) => value === name ? null : value)}
              onFocus={hasNames ? () => setFocusedRole(name) : undefined}
              onBlur={() => setFocusedRole((value) => value === name ? null : value)}
              onPress={() => setPinnedRole(name)}>
              {tileContent}
            </Pressable>
          );
        })}
      </Row>
      {openRole && (visibleMembers.length > 0 || visibleChange) ? (
        isWeb ? (
          <View ref={namesPanel} style={[crewRoleStyles.panel, crewPermits && crewRoleStyles.documentPanel]} accessibilityLiveRegion="polite">
            <Text style={requestStyles.itemTitle}>{openRole}</Text>
            {details}
          </View>
        ) : (
          <Dialog open onClose={close} title={openRole} width={380}>
            <ScrollView style={{ maxHeight: 320 }} contentContainerStyle={{ gap: space(2) }}>{details}</ScrollView>
          </Dialog>
        )
      ) : null}
    </View>
  );
}

function CrewRequirementsCard({ crew, crewPermits }: { crew: CrewSummary; crewPermits?: PermitItem[] }) {
  return <TimelineSection title="Crew requirements" defaultOpen>
    <CrewRoleCounts crew={crew} showCountChanges crewPermits={crewPermits} />
    {crew.pending_reason && !crew.finalized ? <Muted>{crew.pending_reason}</Muted> : null}
  </TimelineSection>;
}

function ProviderSubmissionCard({ site, canReview, forwardedByScoper = false, showCosts = false, showBudgetBreakdown = true,
  showCrewDocuments = false, needsAttention = false, reload }: {
  site: SiteSchedule; canReview: boolean; showCosts?: boolean; showBudgetBreakdown?: boolean; showCrewDocuments?: boolean;
  forwardedByScoper?: boolean; needsAttention?: boolean;
  reload: () => Promise<void>;
}) {
  const version = site.handoff_version;
  const review = site.submission_review;
  const plan = canReview && !version ? null : site.cxsp_plan;
  const members = version ? (site.crew?.members ?? []) : [];
  const workPlan = showCosts && version ? site.crew?.work_plan : null;
  const availabilityReceived = !!plan?.finalized;
  const proposal = forwardedByScoper ? site.work_date_review : null;
  const onlyReplies = !plan && !canReview && !workPlan && !!site.cxsp_replies?.length;
  const [requestNote, setRequestNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);

  const reviewSubmission = async (decision: ReviewDecision) => {
    if (!canReview || !version || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.post(`/scheduling/sites/${site.site_id}/submission-review`, {
        handoff_version: version, decision, note: decision === 'CHANGES_REQUESTED' ? requestNote?.trim() : undefined,
      });
      setRequestNote(null);
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  return <>
    <TimelineSection title={proposal ? 'Scheduling Plan from Scoper' : canReview ? 'CX SP Submission Review'
        : onlyReplies ? 'CX SP replies' : 'CX SP Scheduling Plan'}
      alwaysOpen={!proposal && !canReview && !onlyReplies}
      needsAttention={needsAttention || (canReview && !!version && !review)}
      subtitle={plan?.submitted_at ? `${proposal ? 'CX SP submitted' : 'Submitted'} ${when(plan.submitted_at)}` : undefined}
      summary={proposal ? <Badge text={proposal.status === 'APPROVED' ? 'Dates approved'
        : proposal.status === 'CHANGES_REQUESTED' ? 'Date changes requested' : 'Ready for date review'}
        color={proposal.status === 'APPROVED' ? colors.ok : proposal.status === 'CHANGES_REQUESTED' ? colors.warn : colors.info} />
        : onlyReplies ? undefined : <Badge text={!showCosts && availabilityReceived ? 'Availability received'
          : review?.decision === 'APPROVED' ? 'Approved' : review?.decision === 'CHANGES_REQUESTED' ? 'Changes requested'
            : version ? 'Ready for review' : availabilityReceived ? 'Availability received' : 'Awaiting submission'}
          color={review?.decision === 'APPROVED' || availabilityReceived ? colors.ok : colors.warn} />}>
      {canReview && !version ? <Muted>Availability, assigned crew, and the priced work plan will appear here when CX SP finalizes the submission.</Muted> : null}
      {plan ? (
        <Row style={schedulingPlanStyles.tiles}>
          {[
            [plan.mos_ready ? 'Material on Site Since' : 'Expected MOS Date', formatDate(plan.material_date)],
            ['Material Status', plan.mos_ready ? 'On site' : 'Pending delivery'],
            ['Crew Available', formatDate(plan.crew_date)],
            ['Equipment Available', formatDate(plan.crane_date) ?? (plan.equipment_method === 'CLIMB' ? 'Optional for climb' : null)],
          ].map(([label, value]) => (
            <View key={label} style={schedulingPlanStyles.tile}>
              <Muted>{label}</Muted>
              <Text style={requestStyles.itemTitle}>{value || '—'}</Text>
            </View>
          ))}
        </Row>
      ) : null}
      {plan?.notes ? <Muted>{`CX SP notes · ${plan.notes}`}</Muted> : null}
      {showCosts && version && !workPlan?.costs ? (
        <Banner kind="warn" title="Crew pricing missing">The priced work plan has not been recorded.</Banner>
      ) : null}
      {showCosts && members.length ? (
        <View style={{ gap: space(2) }}>
          <Text style={requestStyles.itemTitle}>Assigned Crew</Text>
          <View style={requestStyles.list}>
            <View style={crewReviewStyles.row}>
              <Text style={[requestStyles.itemTitle, crewReviewStyles.role]}>Crew Role</Text>
              <Text style={[requestStyles.itemTitle, crewReviewStyles.name]}>Crew Member</Text>
              <Text style={[requestStyles.itemTitle, crewReviewStyles.rate]}>Daily Rate</Text>
            </View>
            {members.map((member) => {
              const rate = workPlan?.role_rates_cents[member.role];
              const documents = showCrewDocuments ? crewMemberDocuments(member, site.permits) : [];
              return (
                <View key={member.id} style={[crewReviewStyles.row, requestStyles.itemDivider]}>
                  <Muted style={crewReviewStyles.role}>{member.role}</Muted>
                  <View style={[crewReviewStyles.name, { gap: space(1.5) }]}>
                    <Text style={requestStyles.itemTitle}>{member.name}</Text>
                    {documents.length ? <SchedulingDocumentList documents={documents} compact /> : null}
                  </View>
                  <Text style={[requestStyles.itemTitle, crewReviewStyles.rate]}>{rate == null ? '—' : formatCost(rate)}</Text>
                </View>
              );
            })}
          </View>
        </View>
      ) : null}
      {review?.note ? <Muted>{`Review feedback · ${review.note}`}</Muted> : null}
      {(site.cxsp_replies ?? []).map((reply, index) => (
        <View key={`${reply.key}-${index}`} style={{ padding: space(2.5), borderRadius: radius.md, backgroundColor: colors.surfaceAlt, gap: space(1) }}>
          <Text style={requestStyles.itemTitle}>{reply.label || reply.key}</Text>
          <Muted>{`${reply.replied_by || 'CX SP'} · ${when(reply.replied_at)}`}</Muted>
          <Text style={{ color: colors.text, fontSize: 13 }}>{reply.message}</Text>
        </View>
      ))}
      {canReview && version ? (
        <>
          {requestNote === null ? (
            <Row style={{ flexWrap: 'wrap', gap: space(2) }}>
              <Button small kind="secondary" title="Request Changes from CX SP" disabled={busy} onPress={() => setRequestNote('')} />
              {review?.decision !== 'APPROVED' ? <Button small icon="check-circle" title="Approve CX SP Submission"
                disabled={busy} onPress={() => reviewSubmission('APPROVED')} /> : null}
            </Row>
          ) : (
            <>
              <TextInput style={[s.input, { minHeight: 64, textAlignVertical: 'top' }]} multiline value={requestNote}
                onChangeText={setRequestNote} accessibilityLabel="Requested changes" placeholder="Describe what CX SP should update"
                maxLength={500} editable={!busy} />
              <Row style={{ flexWrap: 'wrap', gap: space(2) }}>
                <Button small kind="secondary" title="Cancel" disabled={busy} onPress={() => setRequestNote(null)} />
                <Button small icon="send" title="Send Change Request" disabled={busy || !requestNote.trim()}
                  onPress={() => reviewSubmission('CHANGES_REQUESTED')} />
              </Row>
            </>
          )}
        </>
      ) : null}
      {error ? <ErrorView error={error} /> : null}
    </TimelineSection>
    {showBudgetBreakdown && workPlan ? <WorkPlanCostSummary plan={workPlan} finalized={site.crew?.finalized === true} /> : null}
  </>;
}

function CrewConversationThread({ request, canReply, replacement = false, reload }: {
  request: InformationRequest;
  canReply: boolean;
  replacement?: boolean;
  reload: (silent?: boolean) => Promise<void>;
}) {
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const replies = request.replies ?? (request.reply ? [request.reply] : []);
  const recipient = roleLabel(request.to_role);

  const sendReply = async () => {
    if (!canReply || busy || !message.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await api.post(`/scheduling/information-requests/${request.id}/reply`, { message: message.trim() });
      setMessage('');
      await reload(true);
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  return (
    <View style={{ gap: space(2), padding: space(3), borderRadius: radius.md, backgroundColor: colors.surfaceAlt }}>
      <Row style={{ justifyContent: 'space-between' }}>
        <Text style={requestStyles.itemTitle}>{canReply ? 'Project Manager' : `Project Manager to ${recipient}`}</Text>
        <Badge text={replies.length ? 'Replied' : 'Awaiting reply'} color={replies.length ? colors.ok : colors.warn} />
      </Row>
      <Text style={{ color: colors.text, fontSize: 13 }}>{request.message}</Text>
      <Muted>{when(request.requested_at)}</Muted>
      {replies.map((reply, index) => (
        <View key={reply.id ?? index} style={[requestStyles.itemDivider, { gap: space(1), paddingTop: space(2) }]}>
          <Muted>{`${canReply ? 'You' : recipient} · ${when(reply.replied_at)}`}</Muted>
          <Text style={{ color: colors.text, fontSize: 13 }}>{reply.message}</Text>
        </View>
      ))}
      {canReply ? (
        <>
          <TextInput style={[s.input, { minHeight: 64, textAlignVertical: 'top' }]} multiline value={message}
            onChangeText={setMessage} accessibilityLabel={replacement ? 'Proposed replacement details' : 'Reply to Project Manager'}
            placeholder={replacement ? 'Enter the replacement name and qualifications' : 'Write your reply'}
            maxLength={1000} editable={!busy} />
          <Button small icon="send" title={busy ? 'Sending…' : replacement ? 'Propose replacement' : 'Reply to Project Manager'} disabled={!message.trim() || busy}
            onPress={sendReply} style={{ alignSelf: 'flex-start' }} />
        </>
      ) : null}
      {error ? <ErrorView error={error} /> : null}
    </View>
  );
}

function CrewConversationCard({ site, role, unread, reload }: {
  site: SiteSchedule; role: 'ADMIN' | 'PROJECT_MANAGER' | 'CX_SP'; unread?: boolean; reload: (silent?: boolean) => Promise<void>;
}) {
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const isProvider = role === 'CX_SP';
  const canSend = role === 'PROJECT_MANAGER' && !!site.handoff_version && site.submission_review?.decision === 'APPROVED';
  const requests = site.information_requests ?? [];
  const documents = site.conversation_documents ?? [];

  const send = async () => {
    if (!canSend || !message.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.post(`/scheduling/sites/${site.site_id}/information-requests`, {
        handoff_version: site.handoff_version, to_role: 'CX_SP', message: message.trim(),
      });
      setMessage('');
      await reload(true);
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  const upload = async () => {
    if (!isProvider || busy) return;
    setBusy(true);
    setError(null);
    try {
      const form = await pickSchedulingDocument();
      if (!form) return;
      await api.upload(`/scheduling/sites/${site.site_id}/conversation-documents`, form);
      await reload(true);
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  if (!requests.length && (isProvider || (!canSend && !documents.length))) return null;
  return (
    <TimelineSection title={isProvider ? 'Crew Conversation with Project Manager' : 'Crew Information Requests'}
      needsAttention={unread || (isProvider && requests.some((request) => !request.reply && !request.replies?.length))}>
      {canSend ? (
        <>
          <Muted>To CX Service Provider</Muted>
          <TextInput style={[s.input, { minHeight: 64, textAlignVertical: 'top' }]} multiline value={message}
            onChangeText={setMessage} accessibilityLabel="Required crew information" placeholder="Describe the crew information you need"
            maxLength={500} editable={!busy} />
          <Button small icon="send" title={busy ? 'Sending…' : 'Send to CX SP'} disabled={!message.trim() || busy}
            onPress={send} style={{ alignSelf: 'flex-start' }} />
        </>
      ) : null}
      {requests.map((request) => (
        <CrewConversationThread key={request.id} request={request} canReply={isProvider} reload={reload} />
      ))}
      {isProvider || documents.length ? (
        <View style={{ gap: space(2) }}>
          <Row style={{ justifyContent: 'space-between' }}>
            <Text accessibilityRole="header" style={requestStyles.itemTitle}>Shared Documents</Text>
            {isProvider ? <Button small kind="secondary" icon="upload" title={busy ? 'Uploading…' : 'Upload Document'}
              disabled={busy} onPress={upload} /> : null}
          </Row>
          {documents.length ? <SchedulingDocumentList documents={documents} /> : null}
        </View>
      ) : null}
      {error ? <ErrorView error={error} /> : null}
    </TimelineSection>
  );
}

function WorkDatesCard({ site, role, workingDays, formKey, onWeatherPreview, reload }: {
  site: SiteSchedule; role: 'SCOPER' | 'PROJECT_MANAGER'; workingDays: number | null;
  formKey: string; onWeatherPreview: (preview: WorkDatePreview | null) => void;
  reload: (silent?: boolean) => Promise<void>;
}) {
  const proposal = site.work_date_review;
  const [startDate, setStartDate] = useState(formatDate(proposal?.start_date) ?? '');
  const [endDateOverride, setEndDateOverride] = useState<string | null>(formatDate(proposal?.work_end_date));
  const [note, setNote] = useState(proposal?.note ?? '');
  const [reason, setReason] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const canPropose = role === 'SCOPER' && site.work_dates_ready && proposal?.status !== 'PENDING';
  const canReview = role === 'PROJECT_MANAGER' && proposal?.status === 'PENDING' && site.work_dates_ready;
  const isoStart = toIsoDate(startDate);
  const selectedStart = parseCalendarDate(isoStart ?? '');
  const weekendStart = selectedStart != null && isWeekend(selectedStart);
  const estimatedEnd = estimatedWorkEndDate(selectedStart, workingDays);
  const workEndDate = endDateOverride ?? formatDate(estimatedEnd) ?? '';
  const isoEnd = toIsoDate(workEndDate);
  const canSendDate = !!selectedStart && !weekendStart && !!site.handoff_version && (!workEndDate.trim() || !!isoEnd);
  const previewEnd = isoEnd ?? (estimatedEnd || isoStart);
  const previewStart = canPropose && canSendDate && isoStart && previewEnd
    && previewEnd >= (estimatedEnd || isoStart)
    && [site.cxsp_plan?.material_date, site.cxsp_plan?.crew_date].every((date) => !date || isoStart >= date)
    && (proposal?.status !== 'CHANGES_REQUESTED' || proposal.start_date !== isoStart || proposal.work_end_date !== previewEnd)
    ? isoStart : null;
  useEffect(() => {
    if (!previewStart || !previewEnd) return;
    onWeatherPreview({ formKey, start_date: previewStart, work_end_date: previewEnd });
    return () => onWeatherPreview(null);
  }, [formKey, onWeatherPreview, previewStart, previewEnd]);
  const statusText = proposal?.status === 'PENDING' ? 'Awaiting PM review'
    : proposal?.status === 'CHANGES_REQUESTED' ? 'Changes requested' : 'Propose work dates';
  const send = async (path: string, payload: object) => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.post(`/scheduling/sites/${site.site_id}/${path}`, payload);
      await reload(true);
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  return (
    <TimelineSection title={statusText} defaultOpen={canPropose || canReview}
      needsAttention={canPropose || (role === 'PROJECT_MANAGER' && proposal?.status === 'PENDING')}>
      {proposal?.start_date ? (
        <Muted>{proposal.work_end_date === proposal.start_date || !proposal.work_end_date
          ? formatDate(proposal.start_date) ?? '—'
          : `${formatDate(proposal.start_date) ?? '—'} to ${formatDate(proposal.work_end_date) ?? '—'}`}</Muted>
      ) : null}
      {proposal?.note ? <Muted>{proposal.note}</Muted> : null}
      {proposal?.review_note ? <Banner kind={proposal.status === 'CHANGES_REQUESTED' ? 'warn' : 'info'}
        title="Project Manager feedback">{proposal.review_note}</Banner> : null}
      {role === 'SCOPER' && !site.work_dates_ready ? (
        <Muted>{site.cxsp_plan?.finalized && !site.cxsp_plan.mos_ready
          ? 'Work dates open once CX SP confirms materials are on site.'
          : 'Once materials and availability are confirmed and the work plan is finalized, choose the start date for PM review.'}</Muted>
      ) : null}
      {canPropose ? <>
        <Row style={{ flexWrap: 'wrap', gap: space(3) }}>
          <CalendarDateInput label="Proposed Start Date" value={startDate} onChange={(value) => {
            setStartDate(value);
            setEndDateOverride(null);
          }} />
          <CalendarDateInput label="Work End Date" value={workEndDate} onChange={setEndDateOverride} />
        </Row>
        {weekendStart ? <Text style={{ color: colors.warn }}>Choose a Monday through Friday start date.</Text> : null}
        <TextInput style={[s.input, { minHeight: 64, textAlignVertical: 'top' }]} multiline
          accessibilityLabel="Note for Project Manager" placeholder="Note for Project Manager (optional)"
          maxLength={500} value={note} onChangeText={setNote} editable={!busy} />
        <Button small icon="send" title="Send dates to Project Manager" disabled={busy || !canSendDate}
          onPress={() => send('start-date', { handoff_version: site.handoff_version, start_date: isoStart,
            work_end_date: isoEnd, note: note.trim() || null })} />
      </> : null}
      {canReview && proposal ? (
        reason === null ? (
          <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
            <Button small icon="check-circle" title="Approve and notify Admin" disabled={busy}
              onPress={() => send('work-date-review', { proposal_id: proposal.id, decision: 'APPROVED' })} />
            <Button small kind="secondary" title="Request date changes" disabled={busy} onPress={() => setReason('')} />
          </Row>
        ) : (
          <>
            <TextInput style={[s.input, { minHeight: 64, textAlignVertical: 'top' }]} multiline
              accessibilityLabel="Reason for date changes" placeholder="Explain what the Scoper should change"
              maxLength={500} value={reason} onChangeText={setReason} editable={!busy} />
            <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
              <Button small kind="secondary" title="Cancel" disabled={busy} onPress={() => setReason(null)} />
              <Button small icon="send" title="Send back to Scoper" disabled={busy || !reason.trim()}
                onPress={() => send('work-date-review', { proposal_id: proposal.id, decision: 'CHANGES_REQUESTED', note: reason.trim() })} />
            </Row>
          </>
        )
      ) : null}
      {error ? <ErrorView error={error} /> : null}
    </TimelineSection>
  );
}

async function pickSchedulingDocument() {
  const result = await DocumentPicker.getDocumentAsync({ copyToCacheDirectory: true });
  if (result.canceled) return null;
  const file = result.assets[0];
  if (!file) return null;
  const form = new FormData();
  form.append('document_name', file.name.slice(0, 160));
  appendDocumentFile(form, 'file', file);
  return form;
}

function SchedulingDocumentList({ documents, certificate, compact, returnedIds, workEnd, onRequestChanges }: {
  documents: SchedulingDocument[]; certificate?: boolean; compact?: boolean; returnedIds?: string[];
  workEnd?: string | null;
  onRequestChanges?: (document: SchedulingDocument) => void;
}) {
  return (
    <View style={{ gap: space(2) }}>
      {documents.map((document, index) => {
        const openDocument = () => Linking.openURL(authedUrl(certificate || compact ? `${document.url}?inline=true` : document.url));
        const details = [
          document.uploaded_at ? `Uploaded ${when(document.uploaded_at)}` : null,
          document.uploaded_by ? `By ${document.uploaded_by}` : null,
          document.expires_on ? `Recorded expiry ${formatDate(document.expires_on)}` : document.non_expiring ? 'Non-expiring' : null,
        ].filter(Boolean).join(' · ');
        const expiryStatus = document.expires_on ? certificateStatus({ expires_on: document.expires_on, non_expiring: false }, workEnd) : null;
        if (certificate) return (
          <View key={document.document_id ?? document.url} style={certificateStyles.documentRow}>
            <Row style={{ flex: 1, minWidth: 150, flexWrap: 'nowrap' }}>
              <Icon name="file-text" size={15} color={colors.accent} />
              <View style={{ flex: 1, minWidth: 0 }}>
                <Text style={requestStyles.itemTitle}>{document.name}</Text>
                {details ? <Muted>{details}</Muted> : null}
              </View>
            </Row>
            <Row style={{ marginLeft: 'auto' }}>
              {expiryStatus === 'Expired' || expiryStatus === 'Expires before work ends' ? <Badge text={expiryStatus} color={colors.warn} /> : null}
              {document.document_id && returnedIds?.includes(document.document_id) ? <Badge text="Returned" color={colors.warn} /> : null}
              <Button small kind="secondary" icon="external-link" title="View document" onPress={openDocument} />
              {document.document_id && onRequestChanges ? (
                <Button small kind="secondary" title="Request changes" onPress={() => onRequestChanges(document)} />
              ) : null}
            </Row>
          </View>
        );
        return (
          <Pressable key={document.document_id ?? `${document.url}-${index}`} accessibilityRole="link"
            accessibilityLabel={compact ? `View document ${document.name}` : undefined} onPress={openDocument}
            style={{ flexDirection: 'row', alignItems: 'center', gap: space(2), padding: compact ? space(1.5) : space(2.5),
              borderRadius: radius.md, borderWidth: 1, borderColor: colors.border }}>
            <Icon name="file-text" size={15} color={colors.accent} />
            <View style={{ flex: 1, minWidth: 0 }}>
              <Text style={{ fontSize: 13.5, fontWeight: '600', color: colors.text }}>{document.name}</Text>
              {!compact && details ? <Muted>{details}</Muted> : null}
            </View>
            <Icon name="external-link" size={14} color={colors.muted} />
          </Pressable>
        );
      })}
    </View>
  );
}

function RequirementRow({ requirement, details, divided = false }: { requirement: ReqItem; details?: string[]; divided?: boolean }) {
  return (
    <View style={[requestStyles.item, divided && requestStyles.itemDivider]}>
      <View style={requestStyles.itemHeading}>
        <Text style={requestStyles.itemTitle}>{requirement.label}</Text>
        {requirement.complete ? <Badge text="Complete" color={colors.ok} />
          : <Badge text="Pending" color={colors.warn} icon="clock" />}
      </View>
      {(details?.length ? details : [requirement.description]).map((detail) => (
        <Muted key={detail} style={requestStyles.itemDescription}>{detail}</Muted>
      ))}
    </View>
  );
}

function ProviderRequirementsCard({ site }: { site: SiteSchedule }) {
  const requirements = site.requirements.filter((requirement) => requirement.responsible_role === 'CX_SP');
  if (!requirements.length) return null;

  const plan = site.cxsp_plan?.finalized ? site.cxsp_plan : null;
  const materialDate = formatDate(plan?.material_date);
  const crewDate = formatDate(plan?.crew_date);
  const equipmentDate = formatDate(plan?.crane_date);
  const crew = site.crew?.finalized ? site.crew.members : [];
  const method = site.crew?.confirmed_access_method ?? plan?.equipment_method;
  const details: Record<string, string[]> = {
    MATERIAL_MOS: materialDate ? [plan?.mos_ready ? `On site since ${materialDate}` : `Pending delivery · Expected MOS ${materialDate}`] : [],
    CREW_CAPACITY: crew.length ? [
      crewDate ? `Crew available from ${crewDate}` : 'Awaiting the crew availability date from CX SP.',
      `Approved roster · ${crew.map((member) => `${member.name} (${member.role})`).join(' · ')}`,
    ] : [],
    ACCESS_PERMITS: [
      ...(method === 'CLIMB' ? ['Climb access confirmed. Equipment booking is optional.'] : []),
      ...(equipmentDate ? [`Equipment available from ${equipmentDate}`] : []),
    ],
  };

  return <TimelineSection title="CX Service Provider Requirements" defaultOpen>
    <View style={requestStyles.list}>
      {requirements.map((requirement, index) => (
        <RequirementRow key={requirement.key} requirement={requirement} details={details[requirement.key]} divided={index > 0} />
      ))}
    </View>
  </TimelineSection>;
}

const equipmentDateLabels: Record<string, string> = {
  CLIMB_GIN_POLE: 'Gin Pole Available',
  MANLIFT: 'Manlift Available',
  STAIR_HOIST: 'Stair Hoist Available',
};

function AvailabilityCard({ site, unreadReminder, reload }: {
  site: SiteSchedule; unreadReminder?: boolean; reload: (silent?: boolean) => Promise<void>;
}) {
  const saved = site.cxsp_plan;
  const handoff = site.crew_handoff;
  const canSend = site.crew?.finalized === true;
  const pendingApprovals = [
    ...(!site.crew?.crew_approved ? ['crew'] : []),
    ...(!handoff?.approved_budget ? ['budget'] : []),
  ];
  const [mosReady, setMosReady] = useState<'YES' | 'NO'>(saved?.mos_ready ? 'YES' : 'NO');
  const [materialDate, setMaterialDate] = useState(formatDate(saved?.material_date) ?? '');
  const [crewDate, setCrewDate] = useState(formatDate(saved?.crew_date) ?? '');
  const [equipmentDate, setEquipmentDate] = useState(formatDate(saved?.crane_date) ?? '');
  const [notes, setNotes] = useState(saved?.notes ?? '');
  const [busy, setBusy] = useState<'draft' | 'final' | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const method = handoff?.offer?.access_method ?? site.crew?.confirmed_access_method ?? site.access_method;
  const needsEquipment = method !== 'CLIMB';
  const today = new Date();
  const currentDate = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(today.getDate()).padStart(2, '0')}`;
  const monthStart = `${currentDate.slice(0, 7)}-01`;
  const finalized = saved?.finalized && saved.roster_version === handoff?.revision;
  const isoMaterialDate = toIsoDate(materialDate);
  const isoCrewDate = toIsoDate(crewDate);
  const isoEquipmentDate = needsEquipment ? toIsoDate(equipmentDate) : saved?.crane_date ?? null;
  const invalidDates = (!isoMaterialDate && !!materialDate.trim()) || (!isoCrewDate && !!crewDate.trim())
    || (needsEquipment && !isoEquipmentDate && !!equipmentDate.trim());
  const futureArrival = mosReady === 'YES' && !!isoMaterialDate && isoMaterialDate > currentDate;
  const changed = !saved || isoMaterialDate !== (saved.material_date ?? null) || isoCrewDate !== (saved.crew_date ?? null)
    || isoEquipmentDate !== (saved.crane_date ?? null) || notes.trim() !== (saved.notes ?? '')
    || (mosReady === 'YES') !== !!saved.mos_ready || saved.equipment_method !== method;
  const readyToSend = canSend && !busy && !invalidDates && !futureArrival && !!isoMaterialDate && !!isoCrewDate
    && (!needsEquipment || !!isoEquipmentDate) && (!finalized || changed);

  const save = async (final: boolean) => {
    setBusy(final ? 'final' : 'draft');
    setError(null);
    try {
      await api.post(`/scheduling/sites/${site.site_id}/plan`, {
        mos_ready: mosReady === 'YES', material_date: isoMaterialDate, crew_date: isoCrewDate,
        crane_date: isoEquipmentDate, notes: notes.trim() || null, finalized: final,
         revision: handoff?.revision,
      });
      await reload(true);
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(null);
    }
  };

  return (
    <TimelineSection title="CX SP Scheduling Plan" defaultOpen
      needsAttention={(canSend && !finalized) || unreadReminder || site.submission_review?.decision === 'CHANGES_REQUESTED'}
      subtitle={finalized && saved.submitted_at ? `Submitted ${when(saved.submitted_at)}` : undefined}
      summary={<Badge text={finalized ? (changed ? 'Changes not sent' : 'Availability sent') : saved ? 'Draft saved' : 'Availability not sent'}
        color={finalized && !changed ? colors.ok : colors.warn} />}>
      {!canSend ? <Muted>{handoff?.roster
        ? `Waiting for PM ${pendingApprovals.join(' and ') || 'crew and budget'} approval. You can save the plan as a draft.`
        : 'Submit the crew roster for PM review. You can save the plan as a draft now.'}</Muted> : null}
      <Row style={schedulingPlanStyles.tiles}>
        <View style={[schedulingPlanStyles.tile, schedulingPlanStyles.inputTile]}>
          <CalendarDateInput label={mosReady === 'YES' ? 'Material on Site Since' : 'Expected MOS Date'}
            value={materialDate} onChange={setMaterialDate} disabled={!!busy} />
          {futureArrival ? <Muted>Enter today or an earlier date for materials already on site.</Muted> : null}
        </View>
        <View style={[schedulingPlanStyles.tile, schedulingPlanStyles.inputTile]}>
          <Text style={schedulingPlanStyles.fieldLabel}>Material Status</Text>
          <View accessibilityRole="radiogroup" accessibilityLabel="Material Status" style={schedulingPlanStyles.statusOptions}>
            {([{ key: 'YES', label: 'On site' }, { key: 'NO', label: 'Pending delivery' }] as const).map(({ key, label }) => {
              const selected = mosReady === key;
              return (
                <Pressable key={key} accessibilityRole="radio" accessibilityState={{ checked: selected, disabled: !!busy }}
                  disabled={!!busy} onPress={() => setMosReady(key)}
                  style={({ pressed }) => [s.chip, selected && s.chipOn, pressed && { opacity: 0.7 }]}>
                  {selected ? <Icon name="check" size={14} color={colors.accent} /> : null}
                  <Text style={[s.chipText, selected && { color: colors.accent }]}>{label}</Text>
                </Pressable>
              );
            })}
          </View>
        </View>
        <View style={[schedulingPlanStyles.tile, schedulingPlanStyles.inputTile]}>
          <CalendarDateInput label="Crew Available" value={crewDate} onChange={setCrewDate}
            disabled={!!busy} minCalendarDate={monthStart} />
        </View>
        {needsEquipment ? <View style={[schedulingPlanStyles.tile, schedulingPlanStyles.inputTile]}>
          <CalendarDateInput label={equipmentDateLabels[method] ?? 'Equipment Available'} value={equipmentDate} onChange={setEquipmentDate}
            disabled={!!busy} minCalendarDate={monthStart} />
        </View> : null}
      </Row>
      <TextInput style={[s.input, { minHeight: 64, textAlignVertical: 'top' }]} multiline value={notes} onChangeText={setNotes}
        accessibilityLabel="Availability notes" placeholder="Availability notes (optional)" editable={!busy} />
      {error ? <ErrorView error={error} /> : null}
      <Row style={{ flexWrap: 'wrap', gap: space(2), justifyContent: 'flex-end' }}>
        {!finalized ? <Button small kind="secondary" title={busy === 'draft' ? 'Saving…' : 'Save availability draft'}
          disabled={!!busy || invalidDates || !changed} onPress={() => save(false)} /> : null}
        <Button small kind="primary" icon="send" title={busy === 'final' ? 'Sending…' : 'Send availability to Scoper'}
          disabled={!readyToSend} style={readyToSend ? schedulingPlanStyles.sendReady : undefined} onPress={() => save(true)} />
      </Row>
    </TimelineSection>
  );
}

const certificateFeedbackLabels: Record<CertificateFeedback['status'], string> = {
  CORRECTION_REQUESTED: 'Waiting for corrected certificate',
  RESUBMITTED: 'Corrected certificate received',
  REPLACEMENT_REQUESTED: 'Waiting for replacement',
  REPLACEMENT_PROPOSED: 'Replacement proposed',
};

function CrewQualificationRow({ member, site, canVerify, canUpload, reload }: {
  member: CrewMember;
  site: SiteSchedule;
  canVerify: boolean;
  canUpload?: boolean;
  reload: () => Promise<void>;
}) {
  const siteId = site.site_id;
  const crewVersion = site.crew?.version;
  const startDate = site.admin_decision?.start_date;
  const workEndDate = site.admin_decision?.work_end_date;
  const documents = crewMemberDocuments(member, site.permits, site.crew_handoff?.roster);
  const verified = member.qualification;
  const [qualifications, setQualifications] = useState(verified?.qualifications ?? '');
  const [validFrom, setValidFrom] = useState(formatDate(verified?.valid_from) ?? '');
  const [validThrough, setValidThrough] = useState(formatDate(verified?.valid_through) ?? '');
  const [nonExpiring, setNonExpiring] = useState(!!verified?.non_expiring);
  const [editing, setEditing] = useState(false);
  const [changeDocument, setChangeDocument] = useState<SchedulingDocument | null>(null);
  const [changeAction, setChangeAction] = useState<CertificateChangeAction>('CORRECT_CERTIFICATE');
  const [changeReason, setChangeReason] = useState('');
  const [busy, setBusy] = useState<'upload' | 'verify' | 'change' | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const path = `/scheduling/sites/${siteId}`;
  const feedback = member.certificate_feedback;
  const reviewDocuments = documents.filter((document) => document.document_id
    && !feedback?.returned_document_ids.includes(document.document_id));
  const hasSavedValidity = reviewDocuments.length > 0
    && reviewDocuments.every((document) => document.non_expiring || document.expires_on);
  const firstExpiry = reviewDocuments.flatMap((document) => !document.non_expiring && document.expires_on
    ? [document.expires_on] : []).sort()[0];
  const isoValidFrom = toIsoDate(validFrom);
  const isoValidThrough = hasSavedValidity ? firstExpiry ?? null : toIsoDate(validThrough);
  const effectiveNonExpiring = hasSavedValidity ? !firstExpiry : nonExpiring;
  const replacement = feedback?.certificate_change.action === 'REPLACE_MEMBER';
  const canReview = canVerify && documents.length > 0 && (!feedback || feedback.status === 'RESUBMITTED');

  const startEditing = () => {
    setQualifications(verified?.qualifications ?? '');
    setValidFrom(formatDate(verified?.valid_from) ?? '');
    setValidThrough(formatDate(verified?.valid_through) ?? '');
    setNonExpiring(!!verified?.non_expiring);
    setError(null);
    setEditing(true);
  };

  const upload = async () => {
    setBusy('upload');
    setError(null);
    try {
      const form = await pickSchedulingDocument();
      if (!form) return;
      if (crewVersion) form.append('crew_version', crewVersion);
      if (startDate) form.append('start_date', startDate);
      form.append('crew_member_id', member.id);
      await api.upload(`${path}/permits`, form);
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(null);
    }
  };

  const verify = async () => {
    setBusy('verify');
    setError(null);
    try {
      await api.post(`${path}/crew-qualifications/${member.id}`, {
        crew_version: crewVersion, start_date: startDate, work_end_date: workEndDate, qualifications: qualifications.trim(),
        document_ids: reviewDocuments.map((document) => document.document_id),
        valid_from: isoValidFrom, valid_through: effectiveNonExpiring ? null : isoValidThrough, non_expiring: effectiveNonExpiring,
      });
      setEditing(false);
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(null);
    }
  };

  const requestChanges = async () => {
    if (busy || !crewVersion || !changeDocument?.document_id || !changeReason.trim()) return;
    setBusy('change');
    setError(null);
    try {
      await api.post(`${path}/crew-qualifications/${member.id}/request-changes`, {
        crew_version: crewVersion, document_id: changeDocument.document_id, action: changeAction, reason: changeReason.trim(),
      });
      setChangeDocument(null);
      setEditing(false);
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(null);
    }
  };

  return (
    <View style={certificateStyles.reviewCard}>
      <Row style={{ justifyContent: 'space-between', gap: space(2), flexWrap: 'wrap' }}>
        <View>
          <Text style={{ color: colors.text, fontSize: 14, fontWeight: '700' }}>{member.name}</Text>
          <Muted>{member.role}</Muted>
        </View>
        <Badge text={verified ? 'Verified' : member.qualification_window_mismatch ? 'Does not cover work dates'
          : feedback ? certificateFeedbackLabels[feedback.status] : 'Pending verification'}
          color={verified ? colors.ok : colors.warn} />
      </Row>
      {documents.length ? <SchedulingDocumentList documents={documents} certificate workEnd={workEndDate} returnedIds={feedback?.returned_document_ids}
        onRequestChanges={canVerify && crewVersion && !busy ? (document) => {
          setError(null);
          setChangeReason('');
          setChangeAction('CORRECT_CERTIFICATE');
          setChangeDocument(document);
        } : undefined} /> : <Muted>No qualification evidence uploaded.</Muted>}
      {feedback ? (replacement ? (
        <CrewConversationThread key={feedback.id} request={feedback} canReply={!canVerify} replacement reload={reload} />
      ) : <Muted>{feedback.message}</Muted>) : null}
      {canUpload ? <Button small kind="secondary" icon="upload" title={busy === 'upload' ? 'Uploading…' : 'Upload certificate'}
        style={{ alignSelf: 'flex-start' }} disabled={!!busy} onPress={upload} /> : null}
      {verified && !editing ? (
        <>
          <Muted>{`${verified.qualifications} · ${verified.non_expiring ? 'No expiry' : `Valid through ${formatDate(verified.valid_through) ?? '—'}`}`}</Muted>
          {canReview ? <Button small kind="secondary" title="Update Verification" style={{ alignSelf: 'flex-start' }}
            disabled={!!busy} onPress={startEditing} /> : null}
        </>
      ) : null}
      {canReview && !verified && !editing ? (
        <Button small icon="check-circle" title="Verify certificate" style={{ alignSelf: 'flex-start' }}
          disabled={!!busy} onPress={startEditing} />
      ) : null}
      {canReview && editing ? (
        <>
          <TextInput style={s.input} value={qualifications} onChangeText={setQualifications} maxLength={400}
            placeholder="Verified certificates or qualifications for this role" accessibilityLabel={`Qualifications for ${member.name}`} />
          {!hasSavedValidity ? <>
            <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
              <CalendarDateInput label="Valid From (if stated)" value={validFrom} onChange={setValidFrom} />
              {!nonExpiring ? <CalendarDateInput label="Valid Through" value={validThrough} onChange={setValidThrough} /> : null}
            </Row>
            <Pressable accessibilityRole="checkbox" accessibilityState={{ checked: nonExpiring }} onPress={() => setNonExpiring((value) => !value)}
              style={{ flexDirection: 'row', alignItems: 'center', gap: space(2), alignSelf: 'flex-start' }}>
              <Icon name={nonExpiring ? 'check-square' : 'square'} size={15} color={colors.accent} />
              <Muted>Qualifications have no expiry date</Muted>
            </Pressable>
          </> : null}
          <Row>
            <Button small icon="check-circle" title={busy === 'verify' ? 'Verifying…' : 'Verify Qualifications'}
              disabled={!!busy || !qualifications.trim() || (!!validFrom.trim() && !isoValidFrom)
                || (!effectiveNonExpiring && !isoValidThrough)} onPress={verify} />
            <Button small kind="secondary" title="Cancel" disabled={!!busy} onPress={() => {
              setError(null);
              setEditing(false);
            }} />
          </Row>
        </>
      ) : null}
      {!changeDocument && error ? <ErrorView error={error} /> : null}
      {changeDocument ? <Dialog open title={`Request changes for ${member.name}`}
        onClose={() => { if (!busy) setChangeDocument(null); }}
        footer={<>
          <Button small kind="secondary" title="Cancel" disabled={!!busy} onPress={() => setChangeDocument(null)} />
          <Button small icon="send" title={busy === 'change' ? 'Sending…' : 'Send to CX SP'}
            disabled={!!busy || !changeReason.trim()} onPress={requestChanges} />
        </>}>
        <View style={{ gap: space(3) }}>
          <Muted>{changeDocument.name}</Muted>
          <Chips value={changeAction} onChange={setChangeAction} options={[
            { key: 'CORRECT_CERTIFICATE', label: 'Correct certificate' },
            { key: 'REPLACE_MEMBER', label: 'Replace crew member' },
          ]} />
          <TextInput style={[s.input, certificateStyles.message]} value={changeReason} onChangeText={setChangeReason}
            multiline maxLength={400} editable={!busy} placeholder="Explain what needs to change" accessibilityLabel="Reason for changes" />
          {error ? <ErrorView error={error} /> : null}
        </View>
      </Dialog> : null}
    </View>
  );
}

function CertificateRequestForm({ siteId, crewVersion, members, requestedIds, receivedIds, reload }: {
  siteId: string; crewVersion?: string | null; members: CrewMember[];
  requestedIds: Set<string>; receivedIds: Set<string>;
  reload: () => Promise<void>;
}) {
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [justRequested, setJustRequested] = useState<Set<string>>(() => new Set());
  const requested = new Set([...requestedIds, ...justRequested]);
  const requestRows = members.filter((member) => !member.qualification && !receivedIds.has(member.id) && !member.certificate_feedback);
  const availableMembers = requestRows.filter((member) => !requested.has(member.id));
  const selectedIds = availableMembers.filter((member) => selected.has(member.id)).map((member) => member.id);
  const allSelected = availableMembers.length > 0 && selectedIds.length === availableMembers.length;
  const requestedMembers = members.filter((member) => requested.has(member.id));
  const requestedCount = requestedMembers.length;
  const awaitingCount = requestedMembers.filter((member) => !receivedIds.has(member.id) && !member.qualification).length;

  const send = async () => {
    if (busy || !selectedIds.length) return;
    setBusy(true);
    setError(null);
    try {
      const result = await api.post<{ requested_member_ids?: string[] }>(`/scheduling/sites/${siteId}/request`, {
        key: 'CREW_QUALIFICATIONS', keys: ['CREW_QUALIFICATIONS'], to_role: 'CX_SP', crew_version: crewVersion,
        crew_member_ids: selectedIds, message: message.trim(),
      });
      setJustRequested((previous) => new Set([...previous, ...(result.requested_member_ids ?? [])]));
      setSelected(new Set());
      setMessage('');
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  return <View style={{ gap: space(3) }}>
    {awaitingCount > 0 ? <Banner kind="info" title="Request sent · Waiting for certificates">
      {`Certificates received for ${requestedCount - awaitingCount} of ${requestedCount} requested crew members.`}
    </Banner> : null}
    {availableMembers.length ? <>
      <Muted>Select the crew members who still need certificates from CX SP.</Muted>
      <Row style={{ justifyContent: 'space-between' }}>
        <Muted>{`${selectedIds.length} of ${availableMembers.length} selected`}</Muted>
        <Button small kind="secondary" disabled={busy} title={allSelected ? 'Clear selection' : 'Select all'}
          onPress={() => setSelected(new Set(allSelected ? [] : availableMembers.map((member) => member.id)))} />
      </Row>
    </> : null}
    {requestRows.length ? <View style={certificateStyles.selection}>
      {requestRows.map((member) => {
        const details = <View style={certificateStyles.member}>
          <Text style={requestStyles.itemTitle}>{member.name}</Text>
          <Muted>{member.role}</Muted>
        </View>;
        if (requested.has(member.id)) {
          return <View key={member.id} style={certificateStyles.choice}>
            <Icon name="clock" size={17} color={colors.muted} />
            {details}
            <Badge text="Awaiting certificates" color={colors.info} />
          </View>;
        }
        const checked = selected.has(member.id);
        return <Pressable key={member.id} accessibilityRole="checkbox" accessibilityLabel={`${member.name}, ${member.role}`}
          accessibilityState={{ checked, disabled: busy }} disabled={busy}
          onPress={() => {
            setSelected((previous) => {
              const next = new Set(previous);
              if (next.has(member.id)) next.delete(member.id);
              else next.add(member.id);
              return next;
            });
          }}
          style={({ pressed }) => [certificateStyles.choice, checked && certificateStyles.checked, pressed && { opacity: 0.8 }]}>
          <Icon name={checked ? 'check-square' : 'square'} size={17} color={checked ? colors.accent : colors.muted} />
          {details}
        </Pressable>;
      })}
    </View> : null}
    {availableMembers.length ? <TextInput style={[s.input, certificateStyles.message]} value={message} onChangeText={setMessage} multiline
      maxLength={500} editable={!busy} accessibilityLabel="Certificate request message" placeholder="Message for CX SP (optional)" /> : null}
    {error ? <ErrorView error={error} /> : null}
    {availableMembers.length ? <Row style={{ justifyContent: 'flex-end' }}>
      <Button small icon="send" title={busy ? 'Sending…' : 'Send certificate request'} disabled={busy || !selectedIds.length} onPress={send} />
    </Row> : null}
  </View>;
}

type CertificateTab = 'message' | 'upload';

function CertificateSendFooter({ siteId, crewVersion, documents, reload }: {
  siteId: string; crewVersion?: string | null; documents: PermitItem[]; reload: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const pending = documents.filter((document) => !document.sent_at).length;
  const sent = documents.length - pending;

  const send = async () => {
    if (!pending || !crewVersion || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.post(`/scheduling/sites/${siteId}/send-certificates`, { crew_version: crewVersion });
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  return <View style={certificateStyles.sendFooter}>
    {error ? <ErrorView error={error} /> : null}
    <Row style={{ justifyContent: 'space-between' }}>
      <Row>
        {pending ? <Muted>{`${pending} certificate${pending === 1 ? '' : 's'} ready to send`}</Muted> : null}
        {sent ? <Badge text={`${sent} sent to Project Manager`} color={colors.ok} /> : null}
      </Row>
      <Button icon="send" title={busy ? 'Sending certificates…' : 'Send certificates to Project Manager'}
        disabled={busy || !pending || !crewVersion} onPress={send} />
    </Row>
  </View>;
}

function SubmittedCrewDocuments({ site, roster, reload }: {
  site: SiteSchedule; roster: Handoff['roster']; reload: () => Promise<void>;
}) {
  const crew = site.crew;
  const verifiedCount = crew?.members.filter((member) => member.qualification).length ?? 0;
  return <View style={certificateStyles.submittedRoster}>
    {crew?.finalized ? <Badge text={`${verifiedCount} of ${crew.members.length} verified`}
      color={verifiedCount === crew.members.length ? colors.ok : colors.warn} /> : null}
    {crew?.finalized
      ? [...crew.members].sort((first, second) => compareCrewRoles(first.role, second.role)).map((member) => (
        <CrewQualificationRow key={member.id} member={member} site={site} canVerify reload={reload} />
      )) : [...(roster?.members ?? [])].sort((first, second) => compareCrewRoles(first.role, second.role)).map((member) => {
        const documents = crewMemberDocuments(member, [], roster);
        return <View key={`${member.role}:${member.name}`} style={certificateStyles.reviewCard}>
          <View>
            <Text style={requestStyles.itemTitle}>{member.name}</Text>
            <Muted>{member.role}</Muted>
          </View>
          {member.qualifications ? <Muted>{member.qualifications}</Muted> : null}
          {documents.length > 0 ? <SchedulingDocumentList documents={documents} certificate /> : null}
        </View>;
      })}
  </View>;
}

function ProviderSubmittedDocuments({ crew, permits }: { crew: CrewSummary; permits?: PermitItem[] }) {
  const sentCertificates = permits?.filter((document) => document.sent_at);
  return <Roster inlineDocuments members={crew.members.map((member) => ({
    ...member, qualifications: member.qualifications ?? '', documents: crewMemberDocuments(member, sentCertificates),
  }))} />;
}

function CrewQualificationsCard({ site, canVerify, openOnLink, reload }: {
  site: SiteSchedule; canVerify: boolean; openOnLink?: boolean; reload: () => Promise<void>;
}) {
  const [tab, setTab] = useState<CertificateTab>('upload');
  const startDate = site.admin_decision?.start_date;
  const endDate = site.admin_decision?.work_end_date;
  const crewVersion = site.crew?.version;
  const members = site.crew?.finalized
    ? [...site.crew.members].sort((first, second) => compareCrewRoles(first.role, second.role)) : [];
  const requested = site.qualification_request;
  const provider = !canVerify;
  if (!members.length) return null;
  const requestedIds = new Set(requested ? requested.crew_member_ids ?? members.map((member) => member.id) : []);
  const latestIds = new Set(requested?.requested_member_ids ?? requestedIds);
  const certificateMembers = provider ? members.filter((member) => requestedIds.has(member.id) || member.certificate_feedback) : members;
  const pendingMembers = certificateMembers.filter((member) => !member.qualification);
  if (provider && !pendingMembers.length) return null;
  const uploadIds = new Set(pendingMembers.filter((member) => member.certificate_feedback?.certificate_change.action !== 'REPLACE_MEMBER')
    .map((member) => member.id));
  const verifiedCount = certificateMembers.length - pendingMembers.length;
  const documentsFor = (member: CrewMember) => crewMemberDocuments(member, site.permits, site.crew_handoff?.roster);
  const receivedIds = new Set(members.filter((member) => documentsFor(member).length > 0).map((member) => member.id));
  const showMembers = provider && tab === 'upload';
  if (canVerify && members.every((member) => member.qualification || receivedIds.has(member.id)
    || member.certificate_feedback)) return null;
  const verificationCount = <Badge text={`${verifiedCount} of ${certificateMembers.length} verified`}
    color={verifiedCount === certificateMembers.length ? colors.ok : colors.warn} />;
  const requestedEvidence = new Set(requested?.received_member_ids ?? []);
  const certificatesNeedAttention = provider
    ? pendingMembers.some((member) => {
      const status = member.certificate_feedback?.status;
      return status ? status === 'CORRECTION_REQUESTED' || status === 'REPLACEMENT_REQUESTED' : !requestedEvidence.has(member.id);
    })
    : pendingMembers.some((member) => !receivedIds.has(member.id) && !requestedIds.has(member.id) && !member.certificate_feedback);
  return (
    <TimelineSection title={provider ? 'Crew Certificates' : 'Certificates'} openOnLink={openOnLink}
      needsAttention={certificatesNeedAttention}
      subtitle={startDate ? `Rigging Class ${site.rigging_class} · Work window ${formatDate(startDate) ?? '—'}${endDate ? ` to ${formatDate(endDate) ?? '—'}` : ''}` : undefined}>
      {provider && requested ? <SegmentedTabs<CertificateTab> value={tab} onChange={setTab} tabs={[
        { key: 'upload', label: 'Upload certificates', icon: 'upload' },
        { key: 'message', label: 'Request message', icon: 'message-square' },
      ]} /> : null}
      {canVerify ? <CertificateRequestForm siteId={site.site_id} crewVersion={crewVersion}
        members={members} requestedIds={requestedIds} receivedIds={receivedIds} reload={reload} /> : null}
      {provider && tab === 'message' && requested ? <View style={certificateStyles.requestMessage}>
        <Text style={requestStyles.itemTitle}>Request from Project Manager</Text>
        {requested.at ? <Muted>{when(requested.at)}</Muted> : null}
        {requested.message ? <Text style={{ color: colors.text }}>{requested.message}</Text> : null}
        <Muted>{certificateMembers.filter((member) => latestIds.has(member.id)).map((member) => member.name).join(' · ')}</Muted>
      </View> : null}
      {showMembers ? <>
        {verificationCount}
        {pendingMembers.map((member) => (
          <CrewQualificationRow key={`${member.id}:${startDate ?? ''}:${endDate ?? ''}:${member.certificate_feedback?.id ?? ''}`}
            member={member} site={site} canVerify={false} canUpload={uploadIds.has(member.id)} reload={reload} />
        ))}
        {uploadIds.size ? <CertificateSendFooter siteId={site.site_id} crewVersion={crewVersion}
          documents={(site.permits ?? []).filter((document) => document.crew_member_id && uploadIds.has(document.crew_member_id))}
          reload={reload} /> : null}
      </> : null}
    </TimelineSection>
  );
}

const certificateStyles = StyleSheet.create({
  submittedRoster: { gap: space(2), padding: space(3) },
  reviewCard: { gap: space(2), padding: space(3), borderWidth: 1, borderColor: colors.border, borderRadius: radius.md },
  documentRow: {
    flexDirection: 'row', flexWrap: 'wrap', alignItems: 'center', gap: space(2), padding: space(2.5),
    borderRadius: radius.md, borderWidth: 1, borderColor: colors.border,
  },
  selection: { gap: space(1.5) },
  choice: {
    flexDirection: 'row', alignItems: 'center', gap: space(3), padding: space(3),
    borderRadius: radius.md, borderWidth: 1, borderColor: colors.border, backgroundColor: colors.surface,
  },
  checked: { backgroundColor: tint.info.bg, borderColor: tint.info.line },
  member: { flex: 1, minWidth: 0, gap: space(0.5) },
  message: { minHeight: 72, paddingVertical: space(2), textAlignVertical: 'top' },
  requestMessage: { gap: space(1.5), padding: space(3), borderRadius: radius.md, backgroundColor: colors.surfaceAlt },
  sendFooter: { gap: space(2), paddingTop: space(3), borderTopWidth: 1, borderTopColor: colors.border },
});

function ApprovedWorkDates({ decision, reviewNote }: { decision: AdminDecision; reviewNote?: string | null }) {
  const [showHistory, setShowHistory] = useState(false);
  const history = decision.weather_hold_history ?? [];
  const endDate = formatDate(decision.work_end_date);
  const notes = [decision.note, reviewNote].filter(Boolean).join('\n');
  return (
    <>
      <Card padded={false} style={approvedDateStyles.card}>
        <View style={approvedDateStyles.layout}>
          <Row style={approvedDateStyles.heading}>
            <IconBadge name="calendar" size={36} />
            <Text accessibilityRole="header" style={s.title}>Approved work dates</Text>
          </Row>
          <View style={approvedDateStyles.dates}>
            <View style={approvedDateStyles.dateTile}>
              <Muted>Start date</Muted>
              <Text style={approvedDateStyles.dateValue}>{formatDate(decision.start_date) ?? '—'}</Text>
            </View>
            {endDate ? <Pressable accessibilityRole="button" accessibilityLabel={`End date ${endDate}. View change history`}
              onPress={() => setShowHistory(true)}
              style={[approvedDateStyles.dateTile, approvedDateStyles.historyTile]}>
              <View>
                <Muted>End date</Muted>
                <Text style={approvedDateStyles.dateValue}>{endDate}</Text>
              </View>
              <Row style={approvedDateStyles.historyLink}>
                <Icon name="clock" size={14} color={tint.info.fg} />
                <Text style={approvedDateStyles.historyText}>History</Text>
              </Row>
            </Pressable> : (
              <View style={approvedDateStyles.dateTile}>
                <Muted>End date</Muted>
                <Text style={approvedDateStyles.dateValue}>—</Text>
              </View>
            )}
          </View>
        </View>
        {notes ? <View style={approvedDateStyles.notes}><Text style={s.body}>{notes}</Text></View> : null}
      </Card>
      <Dialog title="Work End Date History" open={showHistory} onClose={() => setShowHistory(false)}>
        <Muted>{history.length ? `${history.length} approved date ${history.length === 1 ? 'change' : 'changes'}`
          : 'The approved end date has not changed.'}</Muted>
        {history.map((change) => <View key={change.work_date} style={certificateStyles.reviewCard}>
          <Text style={requestStyles.itemTitle}>{`Weather hold · ${formatDate(change.work_date)}`}</Text>
          <Text style={s.body}>{`${formatDate(change.previous_end_date)} → ${formatDate(change.work_end_date)}`}</Text>
          <Text style={s.body}>{change.note}</Text>
          <Muted>{`Approved by ${change.approved_by} · ${when(change.approved_at)}`}</Muted>
        </View>)}
      </Dialog>
    </>
  );
}

const approvedDateStyles = StyleSheet.create({
  card: { marginBottom: 0 },
  layout: { flexDirection: 'row', flexWrap: 'wrap', alignItems: 'center', padding: space(4), gap: space(4) },
  heading: { flexBasis: 228, flexShrink: 1, gap: space(3) },
  dates: { flexDirection: 'row', flexWrap: 'wrap', flexBasis: 360, flexGrow: 1, flexShrink: 1, gap: space(2) },
  dateTile: {
    flexBasis: 116, flexGrow: 1, minWidth: 0, gap: space(0.5), paddingHorizontal: space(3), paddingVertical: space(2),
    borderWidth: 1, borderColor: colors.border, borderRadius: radius.md, backgroundColor: colors.surfaceAlt,
  },
  dateValue: { color: colors.text, fontSize: 18, fontWeight: '700', fontVariant: ['tabular-nums'] },
  historyTile: {
    flexBasis: 166, flexDirection: 'row', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between',
    gap: space(1),
  },
  historyLink: { gap: space(1) },
  historyText: { color: tint.info.fg, fontSize: 13, fontWeight: '600' },
  notes: { paddingHorizontal: space(4), paddingVertical: space(3), borderTopWidth: 1, borderTopColor: colors.border },
});

export default function SchedulingScreen() {
  const { user, can } = useAuth();
  const [workDatePreview, setWorkDatePreview] = useState<WorkDatePreview | null>(null);
  const isSp = user?.role === 'CX_SP';
  const isAdmin = user?.role === 'ADMIN';
  const isPm = user?.role === 'PROJECT_MANAGER';
  const role = isAdmin ? 'ADMIN' : isSp ? 'CX_SP' : isPm ? 'PROJECT_MANAGER' : 'SCOPER';
  const { siteId, conversation, certificates } = useLocalSearchParams<{
    siteId?: string | string[]; conversation?: string; certificates?: string;
  }>();
  const linkedSiteId = typeof siteId === 'string' ? siteId.trim().toUpperCase() || undefined : undefined;
  const allowed = can('ADMIN', 'SCOPER', 'CX_SP', 'PROJECT_MANAGER');
  const sites = useApi<ProviderSiteSummary[]>(allowed ? '/sites?summary=true' : null);
  const schedules = useApi<SiteSchedule[]>(allowed && linkedSiteId ? '/scheduling/sites' : null, {
    pollMs: 15_000,
    keepPolling: (sites) => sites.length > 0,
  });
  const inbox = useApi<TimelineNotice[]>(allowed && linkedSiteId
    ? `/workflow/inbox?unread_only=true&site_id=${encodeURIComponent(linkedSiteId)}` : null, {
    pollMs: 15_000,
    keepPolling: () => true,
  });
  const active = schedules.data?.find((schedule) => schedule.site_id === linkedSiteId);
  const siteNotices = inbox.data ?? [];
  const schedulingNotices = new Set(siteNotices.filter((notice) => notice.ENTITY_TYPE === 'SCHEDULING').map((notice) => notice.ENTITY_ID));
  const activeCrew = active?.crew;
  const sentCrewPermits = active?.permits?.filter((document) => document.sent_at);
  const documentedCrewCount = activeCrew?.finalized
    ? activeCrew.members.filter((member) => crewMemberDocuments(member, sentCrewPermits).length > 0).length : undefined;
  const showSitePicker = !linkedSiteId || (schedules.data != null && !active);
  const siteSummary = sites.data?.find((site) => site.SITE_ID === active?.site_id);
  const handoff = active?.crew_handoff ?? {};
  const unreadAvailability = !!active?.cxsp_plan?.version && !active.work_date_review
    && schedulingNotices.has(`AVAILABILITY:${active.cxsp_plan.version}`);
  const unreadCrewConversation = (active?.information_requests ?? []).some((request) =>
    [...schedulingNotices].some((id) => id?.startsWith(`INFORMATION_REPLY:${request.id}:`)))
    || (active?.conversation_documents ?? []).some((document) => schedulingNotices.has(`CONVERSATION_DOCUMENT:${document.document_id}`));
  const certificatesNeedReview = !!(isPm && active && activeCrew?.finalized && activeCrew.members.some((member) => {
    if (member.qualification) return false;
    const status = member.certificate_feedback?.status;
    if (status) return status === 'RESUBMITTED' || status === 'REPLACEMENT_PROPOSED';
    return crewMemberDocuments(member, active.permits, handoff.roster).length > 0;
  }));
  const preparingRoster = isSp && ['RATE_OFFER', 'RATE_ACCEPTED', 'RATE_CHANGE_DECLINED'].includes(handoff.action ?? '');
  const crewHandoffKey = preparingRoster ? handoff.offer?.id : handoff.revision;
  const timelineConversation = active ? (
    <TimelineConversation key={`${active.site_id}:${role}:${active.cx_sp ?? ''}:${conversation ?? ''}`}
      siteId={active.site_id} role={role} provider={active.cx_sp} initialThread={conversation}
      messages={handoff.messages ?? []} replyTo={handoff.reply_to_message_id}
      unread={siteNotices.some((notice) => notice.ENTITY_TYPE === 'SCHEDULING_CONVERSATION')} reload={schedules.reload} />
  ) : null;
  const openCertificates = certificates === '1';
  const certificateCard = active?.crew?.finalized && (isPm || isSp) ? (
    <CrewQualificationsCard key={`qualifications:${active.site_id}:${active.crew.version ?? ''}:${openCertificates}`}
      site={active} canVerify={isPm} openOnLink={openCertificates} reload={schedules.reload} />
  ) : null;
  const phases = active?.tasks.map((task) => ({
    ...task,
    duration_days: task.duration_days == null ? null : Math.ceil(task.duration_days),
  })) ?? [];
  const workingDays = phases.length > 0 && phases.every((phase) => phase.duration_days != null)
    ? phases.reduce((total, phase) => total + (phase.duration_days ?? 0), 0)
    : null;
  const finalizedWorkDays = active?.crew?.planned_work_days
    ?? (active?.crew?.finalized ? active.crew.work_plan?.days.length ?? null : null);
  const plannedWorkDays = finalizedWorkDays ?? workingDays;
  const approvedDates = active?.admin_decision;
  const dateReview = active?.work_date_review;
  const workDatesKey = `${active?.site_id ?? ''}:${role}:${active?.handoff_version ?? ''}:${dateReview?.id ?? ''}:${dateReview?.status ?? ''}`;
  const scheduledWeatherDates = approvedDates?.start_date ? approvedDates : dateReview?.status === 'APPROVED' ? dateReview : null;
  const proposedWeatherDates = active?.work_dates_ready
    ? dateReview?.status === 'PENDING' ? dateReview : workDatePreview?.formKey === workDatesKey ? workDatePreview : null
    : null;
  const weatherDates = scheduledWeatherDates ?? proposedWeatherDates;
  const confirmedStart = active?.handoff_version && approvedDates?.handoff_version === active.handoff_version
    ? approvedDates?.start_date ?? '' : '';
  const confirmedWindowDays = active?.submission_review?.decision === 'APPROVED'
    ? countWorkdays(parseCalendarDate(confirmedStart), parseCalendarDate(approvedDates?.work_end_date ?? ''))
    : null;
  const confirmedWorkDays = confirmedWindowDays == null ? null
    : confirmedWindowDays - (approvedDates?.weather_hold_history?.length ?? 0);
  const holdDays = Math.ceil(active?.duration_breakdown?.sa_hold_days ?? 0);
  const estimatedWithHold = workingDays == null ? null : workingDays + holdDays;
  const proposedWorkDays = countWorkdays(parseCalendarDate(proposedWeatherDates?.start_date ?? ''),
    parseCalendarDate(proposedWeatherDates?.work_end_date ?? ''));
  const sharedWorkingDays = confirmedWorkDays ?? proposedWorkDays ?? finalizedWorkDays ?? estimatedWithHold;
  const ehsNotice = active?.ehs_alert === ROOFTOP_HOIST_NOTICE ? null : active?.ehs_alert;
  const remainingScheduleChecks = active?.work_readiness_pending?.filter((check) => check !== 'Crew qualifications') ?? [];
  const canViewProviderPlan = isAdmin || (isPm && (!handoff.scope || !!active?.work_date_review));
  const workDates = active && (role === 'SCOPER' || role === 'PROJECT_MANAGER') && !approvedDates?.start_date
    && active.work_date_review?.status !== 'APPROVED'
    && (active.work_date_review || (role === 'SCOPER' && active.cxsp_plan?.finalized)) ? (
    <WorkDatesCard key={workDatesKey} formKey={workDatesKey} onWeatherPreview={setWorkDatePreview}
      site={active} role={role} workingDays={plannedWorkDays} reload={schedules.reload} />
  ) : null;

  if (!allowed) {
    return (
      <View style={[s.screen, { alignItems: 'center', justifyContent: 'center', padding: space(8) }]}>
        <IconBadge name="lock" color={colors.muted} size={56} />
        <Text style={{ fontWeight: '800', fontSize: 18, color: colors.text, marginTop: space(3) }}>Restricted access</Text>
        <Muted>Only Admin, Project Manager, Scoper, and CX Service Provider can access Scheduling.</Muted>
        <View style={{ marginTop: space(4) }}>
          <Button title="Go to Dashboard" onPress={() => router.replace('/(tabs)')} />
        </View>
      </View>
    );
  }

  return (
    <ScrollView
      style={s.screen}
      keyboardShouldPersistTaps="handled"
      contentContainerStyle={[s.content, { maxWidth: 1360, width: '100%', alignSelf: 'center', gap: space(4) }]}
      refreshControl={<RefreshControl refreshing={showSitePicker ? sites.loading : schedules.loading}
        onRefresh={showSitePicker ? sites.reload : schedules.reload} />}
    >
      <PageHeader
        title="Timeline"
        subtitle={
          showSitePicker ? 'Select a site to open its Timeline.'
            : isSp ? 'Review rate offers, arrange the crew and submit availability.'
            : isAdmin ? 'Track scheduling activity and message the team.'
              : isPm ? 'Review the scope, send rate offers and finalize crews and budgets.'
                : 'Review crew requirements and send the scope to the Project Manager.'
        }
        actions={linkedSiteId && !showSitePicker
          ? <Button small kind="secondary" icon="arrow-left" title="All sites" onPress={() => router.replace('/(tabs)/scheduling')} />
          : undefined}
      />

      {showSitePicker ? (
        <>
          {linkedSiteId ? <Banner kind="warn" title="Site unavailable">Select a site from the list.</Banner> : null}
          {sites.error ? <ErrorView error={sites.error} onRetry={sites.reload} /> : null}
          {!sites.data && !sites.error ? <Loading rows={3} /> : null}
          {sites.data?.length === 0 ? (
            <Card><EmptyState icon="map-pin" title={isSp ? 'No assigned sites' : 'No sites available'}
              text={isSp ? 'Sites appear here when they are assigned to your company.' : 'Create or ingest a site to view its construction schedule.'} /></Card>
          ) : null}
          {(sites.data ?? []).map((site) => (
            <ProviderSiteCard key={site.SITE_ID} site={site}
              accessibilityLabel={`Open Timeline for ${site.SITE_ID}${site.SITE_NAME ? ` ${site.SITE_NAME}` : ''}`}
              onPress={() => router.push({ pathname: '/(tabs)/scheduling', params: { siteId: site.SITE_ID } })} />
          ))}
        </>
      ) : null}
      {!showSitePicker && schedules.error ? <ErrorView error={schedules.error} onRetry={schedules.reload} /> : null}
      {!showSitePicker && !schedules.data && !schedules.error ? <Loading rows={5} /> : null}

      {active ? (
        <React.Fragment key={`${active.site_id}:${role}`}>
          <ProviderSiteCard site={siteSummary ?? {
            SITE_ID: active.site_id, SITE_NAME: active.site_name, STRUCTURE_TYPE: active.structure_type, HEIGHT_FT: active.height_ft,
          }} />
          {approvedDates?.start_date ? (
            <ApprovedWorkDates decision={approvedDates}
              reviewNote={active.work_date_review?.status === 'APPROVED' ? active.work_date_review.review_note : null} />
          ) : null}
          <View style={{ flexDirection: 'row', gap: space(3), flexWrap: 'wrap', zIndex: Platform.OS === 'web' ? 2 : undefined }}>
            <Stat label="Maximum Crew on Site" value={active.crew?.peak_headcount == null ? 'Pending' : `${active.crew.peak_headcount} people`}
              icon="users" color={active.crew?.peak_headcount == null ? colors.warn : colors.accent} />
            <WorkingDaysStat days={sharedWorkingDays} hasWorkDates={!!weatherDates} />
            <Stat label="FBA gate" value={active.fba_ready ? 'Ready' : active.workflow_state || 'Pending'} icon="check-circle" color={active.fba_ready ? colors.ok : colors.warn} />
          </View>
          {active.cxsp_plan?.finalized && active.cxsp_plan.mos_ready && active.cxsp_plan.material_date ? (
            <SiteWeather siteId={active.site_id}
              startDate={weatherDates?.start_date}
              endDate={weatherDates?.work_end_date}
              proposed={!!weatherDates && !scheduledWeatherDates}
              canEditWindLimits={isPm}
              weatherHoldDates={approvedDates?.weather_hold_history?.map((change) => change.work_date)} />
          ) : null}
          {(role === 'SCOPER' || isAdmin) && active.crew ? (
            <CrewRequirementsCard crew={active.crew} crewPermits={isAdmin ? active.permits ?? [] : undefined} />
          ) : null}
          {active.fba_ready && approvedDates?.start_date && (isPm || isSp || isAdmin) ? (
            <DailyCrewHours key={`${active.site_id}:${role}`} siteId={active.site_id}
              role={isPm ? 'PROJECT_MANAGER' : isSp ? 'CX_SP' : 'ADMIN'} />
          ) : null}

          {isAdmin ? (
            <SchedulingActivity key={active.site_id} history={handoff.history ?? []} scopeId={handoff.scope_id} />
          ) : null}
          {conversation ? timelineConversation : null}
          {openCertificates ? certificateCard : null}

          {!isSp && !active.fba_ready ? (
            <Banner kind="warn" title="Waiting for Final BOM Approval (FBA)">
              {`Current site state is ${active.workflow_state || 'ASSIGNED'}. Construction can be planned now, and executes once FBA is approved.`}
            </Banner>
          ) : null}
          <CrewHandoffCard key={`${active.site_id}:${role}:${crewHandoffKey ?? ''}`} siteId={active.site_id}
            role={role} handoff={handoff} hasProvider={!!active.cx_sp} crewPlan={active.crew} plannedCraneDays={active.crane_days}
            documentedCrewCount={documentedCrewCount}
            workEnd={active.admin_decision?.work_end_date ?? active.work_date_review?.work_end_date}
            openSubmittedRoster={isPm && openCertificates} certificatesNeedReview={certificatesNeedReview}
            activities={phases.flatMap((phase) => Array.from({ length: phase.duration_days ?? 0 }, () => phase.title))}
            reload={schedules.reload} renderSubmittedRoster={isPm
              ? (roster) => <SubmittedCrewDocuments site={active} roster={roster} reload={schedules.reload} />
              : isSp && activeCrew?.finalized
                ? () => <ProviderSubmittedDocuments crew={activeCrew} permits={active.permits} /> : undefined} />
          {!openCertificates ? certificateCard : null}
          {ehsNotice ? (
            <Banner kind={active.sa_fail ? 'danger' : 'warn'} title="Site safety notice">{ehsNotice}</Banner>
          ) : null}
          {role === 'SCOPER' ? (
            <>
              <TimelineSection title="Construction scope">
                <View style={{ flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: space(2) }}>
                  <Muted>{`CX SP: ${clean(active.cx_sp) || 'Not assigned'} · ${active.new_devices} new / ${active.removed_devices} remove (~${active.estimated_load_lb} lb)`}</Muted>
                  {active.rule_id ? <Badge text={`${active.rule_id}: ${active.rule_description || active.access_method}`} color={colors.info} /> : null}
                </View>
              </TimelineSection>

              <ProviderRequirementsCard site={active} />
            </>
          ) : null}
          {role === 'SCOPER' && (active.cxsp_plan?.finalized || (active.cxsp_replies ?? []).length > 0) ? (
            <ProviderSubmissionCard key={`submission:${active.site_id}`} site={active} canReview={false}
              needsAttention={unreadAvailability} reload={schedules.reload} />
          ) : null}
          {(isAdmin || isPm) && ((canViewProviderPlan && (active.cxsp_plan || active.handoff_version)) || !!active.cxsp_replies?.length) ? (
            <ProviderSubmissionCard key={`submission:${active.site_id}:${active.handoff_version ?? ''}`} site={active}
              canReview={isPm && !handoff.scope} forwardedByScoper={isPm && !!active.work_date_review}
              showCosts={canViewProviderPlan} showBudgetBreakdown={!isPm || !active.crew?.finalized} showCrewDocuments={isAdmin}
              reload={schedules.reload} />
          ) : null}
          {active.admin_decision && active.work_readiness_pending
            && (remainingScheduleChecks.length > 0 || active.work_readiness_pending.length === 0) ? (
            <Banner kind={remainingScheduleChecks.length ? 'warn' : 'ok'}
              title={remainingScheduleChecks.length ? 'Scheduling Checks Pending' : 'Scheduling Checks Complete'}>
              {remainingScheduleChecks.length ? remainingScheduleChecks.join(' · ') : 'The work dates and crew qualifications are confirmed.'}
            </Banner>
          ) : null}

          {isSp ? (
            <>
              {handoff.rates_accepted && !handoff.rate_request && !active.admin_decision?.start_date ? <AvailabilityCard
                key={`availability:${active.site_id}:${handoff.offer?.id}:${active.cxsp_plan?.submitted_at ?? ''}`}
                site={active} unreadReminder={schedulingNotices.has(active.site_id)} reload={schedules.reload} /> : null}
              {active.submission_review?.decision === 'CHANGES_REQUESTED' ? (
                <Banner kind="warn" title="Scheduling changes requested">{active.submission_review.note}</Banner>
              ) : null}

              <CrewConversationCard key={`information:${active.site_id}`} site={active} role="CX_SP" reload={schedules.reload} />
            </>
          ) : isAdmin || isPm ? (
            <CrewConversationCard key={`information:${active.site_id}`} site={active} role={isPm ? 'PROJECT_MANAGER' : 'ADMIN'}
              unread={unreadCrewConversation} reload={schedules.reload} />
          ) : null}
          {!conversation ? timelineConversation : null}
          {workDates}
        </React.Fragment>
      ) : null}

    </ScrollView>
  );
}

const crewRoleStyles = StyleSheet.create({
  tile: {
    minWidth: 116,
    padding: space(2),
    borderRadius: radius.md,
    backgroundColor: colors.surfaceAlt,
    borderWidth: 1,
    borderColor: colors.border,
  },
  activeTile: {
    borderColor: tint.info.line,
    backgroundColor: tint.info.bg,
  },
  panel: {
    gap: space(2),
    alignSelf: 'flex-start',
    maxWidth: '100%',
    padding: space(3),
    borderWidth: 1,
    borderColor: colors.border,
    borderRadius: radius.md,
  },
  documentPanel: { width: 420 },
  memberDocuments: {
    gap: space(1.5),
    padding: space(2),
    borderRadius: radius.sm,
    backgroundColor: colors.surfaceAlt,
  },
  member: {
    flexShrink: 1,
    paddingHorizontal: space(2),
    paddingVertical: space(1),
    borderRadius: radius.sm,
    backgroundColor: colors.surfaceAlt,
    color: colors.text,
    fontSize: 13,
  },
});

const crewReviewStyles = StyleSheet.create({
  row: {
    flexDirection: 'row',
    gap: space(2),
    paddingVertical: space(2),
  },
  role: {
    flex: 1.4,
    maxWidth: 260,
  },
  name: {
    flex: 1,
    minWidth: 0,
  },
  rate: {
    width: 92,
    textAlign: 'right',
  },
});

const schedulingPlanStyles = StyleSheet.create({
  tiles: { flexWrap: 'wrap', alignItems: 'stretch', gap: space(2) },
  tile: { minWidth: 150, padding: space(2.5), borderRadius: radius.md, backgroundColor: colors.surfaceAlt },
  inputTile: { flexBasis: 230, flexGrow: 1, flexShrink: 1, gap: space(1) },
  fieldLabel: { fontSize: 12.5, fontWeight: '600', color: colors.text },
  statusOptions: { flexDirection: 'row', flexWrap: 'wrap', gap: space(1) },
  sendReady: { boxShadow: `0 0 0 3px ${tint.info.line}` },
});

const requestStyles = StyleSheet.create({
  list: {
    borderWidth: 1,
    borderColor: colors.border,
    borderRadius: radius.lg,
    paddingHorizontal: space(3),
  },
  item: {
    gap: space(1),
    paddingVertical: space(3),
  },
  itemDivider: {
    borderTopWidth: 1,
    borderColor: colors.border,
  },
  itemHeading: {
    flexDirection: 'row',
    flexWrap: 'wrap',
    alignItems: 'center',
    gap: space(2),
  },
  itemTitle: {
    flexShrink: 1,
    color: colors.text,
    fontSize: 14,
    fontWeight: '600',
  },
  itemDescription: {
    lineHeight: 19,
  },
});
