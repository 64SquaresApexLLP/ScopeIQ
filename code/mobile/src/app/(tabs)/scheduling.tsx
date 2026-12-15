// @refresh reset
// Remount Timeline after development edits so stale form instances are discarded.
// Construction Scheduling screen:
// Scoper submits scope, Project Manager finalizes scheduling, and CX SP supplies the crew and dates.
import * as DocumentPicker from 'expo-document-picker';
import { router, useLocalSearchParams } from 'expo-router';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Linking, Platform, Pressable, RefreshControl, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { ProviderSiteCard } from '../../components/ProviderHome';
import type { ProviderSiteSummary } from '../../components/ProviderHome';
import { compareCrewRoles, formatCost, WorkPlanCostSummary } from '../../components/scheduling/WorkPlan';
import { CrewHandoffCard, SchedulingActivity, TimelineConversation } from '../../components/scheduling/CrewHandoff';
import { DailyCrewHours } from '../../components/scheduling/DailyCrewHours';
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
}

interface WorkDateReview {
  id: string;
  status: 'PENDING' | 'CHANGES_REQUESTED' | 'APPROVED';
  start_date: string;
  work_end_date: string;
  note?: string | null;
  review_note?: string | null;
}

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

function WorkingDaysStat({ days }: { days: number | null }) {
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
  const note = 'The schedule may be extended depending on weather conditions.';

  return (
    <>
      <Pressable ref={trigger} accessibilityRole="button" accessibilityLabel={`Working days, ${value}`}
        accessibilityState={{ expanded: open }}
        style={{ position: 'relative', flexDirection: 'row', flexBasis: 150, flexGrow: 1, zIndex: isWeb && open ? 1 : undefined }}
        onHoverIn={() => setHovered(true)} onHoverOut={() => setHovered(false)}
        onFocus={() => setFocused(true)} onBlur={() => setFocused(false)} onPress={() => setPinned(true)}>
        <Stat label="Working days" value={value} icon="calendar" color={days == null ? colors.warn : colors.accent} />
        {isWeb && open ? (
          <View style={{ position: 'absolute', top: '100%', left: 0, right: 0, borderRadius: radius.md,
            backgroundColor: colors.card, borderWidth: 1, borderColor: colors.border, padding: space(2.5) }}
            accessibilityLiveRegion="polite">
            <Muted>{note}</Muted>
          </View>
        ) : null}
      </Pressable>
      {!isWeb && open ? <Dialog open onClose={close} title="Working days" width={380}><Muted>{note}</Muted></Dialog> : null}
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
  return <Card style={{ gap: space(3) }}>
    <Text style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>Crew requirements</Text>
    <CrewRoleCounts crew={crew} showCountChanges crewPermits={crewPermits} />
    {crew.pending_reason && !crew.finalized ? <Muted>{crew.pending_reason}</Muted> : null}
  </Card>;
}

function CalendarDateInput({ label, value, onChange }: { label: string; value: string; onChange: (v: string) => void }) {
  const [touched, setTouched] = useState(false);
  const [pickerFocused, setPickerFocused] = useState(false);
  const iso = toIsoDate(value);
  const invalid = touched && !!value.trim() && !iso;
  const web = Platform.OS === 'web';
  return (
    <View style={{ flex: 1, minWidth: 200, gap: 6 }}>
      <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>{label}</Text>
      <View style={{ position: 'relative' }}>
        <TextInput
          accessibilityLabel={label}
          accessibilityHint="Enter a date in DD-MM-YYYY format"
          style={[s.input, web && { paddingRight: 48 }, invalid && { borderColor: colors.danger }]}
          placeholder="DD-MM-YYYY"
          placeholderTextColor={colors.faint}
          value={value}
          onChangeText={onChange}
          onBlur={() => setTouched(true)}
          autoCorrect={false}
          maxLength={10}
        />
        {web ? (
          <View style={[calendarDateStyles.picker, pickerFocused && calendarDateStyles.pickerFocused]}>
            <Icon name="calendar" size={17} color={colors.accent} />
            <input type="date" aria-label={`Pick ${label}`} value={iso ?? ''}
              onFocus={() => setPickerFocused(true)} onBlur={() => setPickerFocused(false)}
              onChange={(event) => onChange(formatDate(event.currentTarget.value) ?? '')}
              onClick={(event) => {
                try { event.currentTarget.showPicker?.(); } catch { /* Keep the browser's default picker behavior. */ }
              }}
              style={{ position: 'absolute', inset: 0, width: '100%', minWidth: 0, margin: 0, opacity: 0, cursor: 'pointer' }} />
          </View>
        ) : null}
      </View>
      {invalid ? <Text accessibilityLiveRegion="polite" style={{ color: colors.danger, fontSize: 12 }}>
        Enter a valid date in DD-MM-YYYY format.
      </Text> : null}
    </View>
  );
}

const calendarDateStyles = StyleSheet.create({
  picker: {
    position: 'absolute', top: 3, right: 3, bottom: 3, width: 38,
    borderRadius: radius.sm, alignItems: 'center', justifyContent: 'center',
  },
  pickerFocused: { backgroundColor: tint.info.bg },
});

function ProviderSubmissionCard({ site, canReview, showCosts = false, showBudgetBreakdown = true, showCrewDocuments = false, reload }: {
  site: SiteSchedule; canReview: boolean; showCosts?: boolean; showBudgetBreakdown?: boolean; showCrewDocuments?: boolean;
  reload: () => Promise<void>;
}) {
  const version = site.handoff_version;
  const review = site.submission_review;
  const plan = canReview && !version ? null : site.cxsp_plan;
  const members = version ? (site.crew?.members ?? []) : [];
  const workPlan = showCosts && version ? site.crew?.work_plan : null;
  const crewCost = workPlan?.costs?.crew_cents;
  const availabilityReceived = !!plan?.finalized && !!plan.mos_ready;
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

  return (
    <Card style={{ gap: space(3) }}>
      <Row style={{ flexWrap: 'wrap', justifyContent: 'space-between', gap: space(2) }}>
        <View>
          <Text accessibilityRole="header" style={requestStyles.sectionTitle}>{canReview ? 'CX SP Submission Review' : 'CX SP Scheduling Plan'}</Text>
          {plan?.submitted_at ? <Muted>{`Submitted ${when(plan.submitted_at)}`}</Muted> : null}
        </View>
        <Badge text={!showCosts && availabilityReceived ? 'Availability received'
          : review?.decision === 'APPROVED' ? 'Approved' : review?.decision === 'CHANGES_REQUESTED' ? 'Changes requested'
            : version ? 'Ready for review' : availabilityReceived ? 'Availability received' : 'Awaiting submission'}
          color={review?.decision === 'APPROVED' || availabilityReceived ? colors.ok : colors.warn} />
      </Row>
      {canReview && !version ? <Muted>Availability, assigned crew, and the priced work plan will appear here when CX SP finalizes the submission.</Muted> : null}
      {plan ? (
        <Row style={{ flexWrap: 'wrap', gap: space(2) }}>
          {[
            [plan.mos_ready ? 'Material on Site Since' : 'Material / MOS Date', formatDate(plan.material_date)],
            ['Material Status', plan.mos_ready ? 'On site' : 'Pending delivery'],
            ['Crew Available', formatDate(plan.crew_date)],
            ['Equipment Available', formatDate(plan.crane_date)],
          ].map(([label, value]) => (
            <View key={label} style={{ minWidth: 150, padding: space(2.5), borderRadius: radius.md, backgroundColor: colors.surfaceAlt }}>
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
            {crewCost != null ? (
              <View style={[crewReviewStyles.row, crewReviewStyles.total, requestStyles.itemDivider]}>
                <Text style={requestStyles.itemTitle}>Total crew cost</Text>
                <Text style={requestStyles.itemTitle}>{formatCost(crewCost)}</Text>
              </View>
            ) : null}
          </View>
        </View>
      ) : null}
      {showBudgetBreakdown && workPlan ? <WorkPlanCostSummary plan={workPlan} finalized={site.crew?.finalized === true} /> : null}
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
    </Card>
  );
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

function CrewConversationCard({ site, role, reload }: {
  site: SiteSchedule; role: 'ADMIN' | 'PROJECT_MANAGER' | 'CX_SP'; reload: (silent?: boolean) => Promise<void>;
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
    <Card style={{ gap: space(3) }}>
      <Text accessibilityRole="header" style={requestStyles.sectionTitle}>{isProvider ? 'Crew Conversation with Project Manager' : 'Crew Information Requests'}</Text>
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
    </Card>
  );
}

function WorkDatesCard({ site, role, workingDays, reload }: {
  site: SiteSchedule; role: 'SCOPER' | 'PROJECT_MANAGER'; workingDays: number | null;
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
  const workEndDate = endDateOverride ?? formatDate(estimatedWorkEndDate(selectedStart, workingDays)) ?? '';
  const isoEnd = toIsoDate(workEndDate);
  const canSendDate = !!selectedStart && !weekendStart && !!site.handoff_version && (!workEndDate.trim() || !!isoEnd);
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
    <Card style={{ gap: space(3) }}>
      <Text accessibilityRole="header" style={requestStyles.sectionTitle}>{statusText}</Text>
      {proposal?.start_date ? (
        <Muted>{proposal.work_end_date === proposal.start_date || !proposal.work_end_date
          ? formatDate(proposal.start_date) ?? '—'
          : `${formatDate(proposal.start_date) ?? '—'} to ${formatDate(proposal.work_end_date) ?? '—'}`}</Muted>
      ) : null}
      {proposal?.note ? <Muted>{proposal.note}</Muted> : null}
      {proposal?.review_note ? <Banner kind={proposal.status === 'CHANGES_REQUESTED' ? 'warn' : 'info'}
        title="Project Manager feedback">{proposal.review_note}</Banner> : null}
      {role === 'SCOPER' && !site.work_dates_ready ? (
        <Muted>Once materials and availability are confirmed and the work plan is finalized, choose the start date for PM review.</Muted>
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
    </Card>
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

function SchedulingDocumentList({ documents, certificate, compact, returnedIds, onRequestChanges }: {
  documents: SchedulingDocument[]; certificate?: boolean; compact?: boolean; returnedIds?: string[];
  onRequestChanges?: (document: SchedulingDocument) => void;
}) {
  return (
    <View style={{ gap: space(2) }}>
      {documents.map((document, index) => {
        const openDocument = () => Linking.openURL(authedUrl(certificate || compact ? `${document.url}?inline=true` : document.url));
        const details = [
          document.uploaded_at ? `Uploaded ${when(document.uploaded_at)}` : null,
          document.uploaded_by ? `By ${document.uploaded_by}` : null,
        ].filter(Boolean).join(' · ');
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

function RequirementRow({ requirement, divided = false }: { requirement: ReqItem; divided?: boolean }) {
  return (
    <View style={[requestStyles.item, divided && requestStyles.itemDivider]}>
      <View style={requestStyles.itemHeading}>
        <Text style={requestStyles.itemTitle}>{requirement.label}</Text>
        {requirement.complete ? <Badge text="Complete" color={colors.ok} />
          : <Badge text="Pending" color={colors.warn} icon="clock" />}
      </View>
      <Muted style={requestStyles.itemDescription}>{requirement.description}</Muted>
    </View>
  );
}

function AvailabilityCard({ site, reload }: { site: SiteSchedule; reload: (silent?: boolean) => Promise<void> }) {
  const saved = site.cxsp_plan;
  const [mosReady, setMosReady] = useState<'YES' | 'NO'>(saved?.mos_ready ? 'YES' : 'NO');
  const [materialDate, setMaterialDate] = useState(formatDate(saved?.material_date) ?? '');
  const [crewDate, setCrewDate] = useState(formatDate(saved?.crew_date) ?? '');
  const [equipmentDate, setEquipmentDate] = useState(formatDate(saved?.crane_date) ?? '');
  const [notes, setNotes] = useState(saved?.notes ?? '');
  const [busy, setBusy] = useState<'draft' | 'final' | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const method = site.crew_handoff?.offer?.access_method ?? site.crew?.confirmed_access_method ?? site.access_method;
  const needsEquipment = method !== 'CLIMB';
  const finalized = saved?.finalized && saved.mos_ready && saved.roster_version === site.crew_handoff?.revision;
  const isoMaterialDate = toIsoDate(materialDate);
  const isoCrewDate = toIsoDate(crewDate);
  const isoEquipmentDate = needsEquipment ? toIsoDate(equipmentDate) : null;
  const invalidDates = (!isoMaterialDate && !!materialDate.trim()) || (!isoCrewDate && !!crewDate.trim())
    || (needsEquipment && !isoEquipmentDate && !!equipmentDate.trim());
  const changed = !saved || isoMaterialDate !== (saved.material_date ?? null) || isoCrewDate !== (saved.crew_date ?? null)
    || (needsEquipment && isoEquipmentDate !== (saved.crane_date ?? null)) || notes.trim() !== (saved.notes ?? '')
    || (mosReady === 'YES') !== !!saved.mos_ready || saved.equipment_method !== method;

  const save = async (final: boolean) => {
    setBusy(final ? 'final' : 'draft');
    setError(null);
    try {
      await api.post(`/scheduling/sites/${site.site_id}/plan`, {
        mos_ready: mosReady === 'YES', material_date: isoMaterialDate, crew_date: isoCrewDate,
        crane_date: isoEquipmentDate, notes: notes.trim() || null, finalized: final,
        revision: site.crew_handoff?.revision,
      });
      await reload(true);
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(null);
    }
  };

  return (
    <Card style={{ gap: space(3) }}>
      <Text accessibilityRole="header" style={{ fontSize: 16, fontWeight: '700', color: colors.text }}>Propose work dates</Text>
      {!finalized ? <Badge text="Availability not sent" color={colors.warn} style={{ alignSelf: 'flex-start' }} /> : null}
      <View style={{ gap: space(1) }}>
        <Text style={[requestStyles.itemTitle, { color: tint.info.fg }]}>Required materials</Text>
        <View accessibilityRole="radiogroup" accessibilityLabel="Required materials"
          style={{ flexDirection: 'row', flexWrap: 'wrap', gap: space(1.5), paddingVertical: space(1) }}>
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
      <Row style={{ flexWrap: 'wrap', gap: space(3) }}>
        <CalendarDateInput label="Actual Material Arrival Date" value={materialDate} onChange={setMaterialDate} />
        <CalendarDateInput label="Crew Available Date" value={crewDate} onChange={setCrewDate} />
        {needsEquipment ? <CalendarDateInput label="Equipment Available Date" value={equipmentDate} onChange={setEquipmentDate} /> : null}
      </Row>
      <TextInput style={[s.input, { minHeight: 64, textAlignVertical: 'top' }]} multiline value={notes} onChangeText={setNotes}
        accessibilityLabel="Availability notes" placeholder="Availability notes (optional)" />
      {error ? <ErrorView error={error} /> : null}
      <Row style={{ flexWrap: 'wrap', gap: space(2), justifyContent: 'flex-end' }}>
        {!finalized ? <Button small kind="secondary" title={busy === 'draft' ? 'Saving…' : 'Save Draft'}
          disabled={!!busy || invalidDates || !changed} onPress={() => save(false)} /> : null}
        <Button small icon="send" title={busy === 'final' ? 'Sending…' : 'Send availability to Scoper'}
          disabled={!!busy || mosReady !== 'YES' || !isoMaterialDate || !isoCrewDate || (needsEquipment && !isoEquipmentDate) || (!!finalized && !changed)}
          onPress={() => save(true)} />
      </Row>
    </Card>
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
  const isoValidFrom = toIsoDate(validFrom);
  const isoValidThrough = toIsoDate(validThrough);
  const feedback = member.certificate_feedback;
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
        document_ids: documents.flatMap((document) => document.document_id
          && !feedback?.returned_document_ids.includes(document.document_id) ? [document.document_id] : []),
        valid_from: isoValidFrom, valid_through: nonExpiring ? null : isoValidThrough, non_expiring: nonExpiring,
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
      {documents.length ? <SchedulingDocumentList documents={documents} certificate returnedIds={feedback?.returned_document_ids}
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
          <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
            <CalendarDateInput label="Valid From (if stated)" value={validFrom} onChange={setValidFrom} />
            {!nonExpiring ? <CalendarDateInput label="Valid Through" value={validThrough} onChange={setValidThrough} /> : null}
          </Row>
          <Pressable accessibilityRole="checkbox" accessibilityState={{ checked: nonExpiring }} onPress={() => setNonExpiring((value) => !value)}
            style={{ flexDirection: 'row', alignItems: 'center', gap: space(2), alignSelf: 'flex-start' }}>
            <Icon name={nonExpiring ? 'check-square' : 'square'} size={15} color={colors.accent} />
            <Muted>Qualifications have no expiry date</Muted>
          </Pressable>
          <Row>
            <Button small icon="check-circle" title={busy === 'verify' ? 'Verifying…' : 'Verify Qualifications'}
              disabled={!!busy || !qualifications.trim() || (!!validFrom.trim() && !isoValidFrom)
                || (!nonExpiring && !isoValidThrough)} onPress={verify} />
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

function CrewQualificationsCard({ site, canVerify, reload }: {
  site: SiteSchedule; canVerify: boolean; reload: () => Promise<void>;
}) {
  const [tab, setTab] = useState<CertificateTab>('upload');
  const startDate = site.admin_decision?.start_date;
  const endDate = site.admin_decision?.work_end_date;
  const crewVersion = site.crew?.version;
  const members = site.crew?.finalized
    ? [...site.crew.members].sort((first, second) => compareCrewRoles(first.role, second.role)) : [];
  const requested = site.qualification_request;
  const provider = !canVerify;
  if (!members.length || (provider && !requested && !members.some((member) => member.certificate_feedback))) return null;
  const requestedIds = new Set(requested ? requested.crew_member_ids ?? members.map((member) => member.id) : []);
  const latestIds = new Set(requested?.requested_member_ids ?? requestedIds);
  const visibleMembers = provider ? members.filter((member) => requestedIds.has(member.id) || member.certificate_feedback) : members;
  const uploadIds = new Set(visibleMembers.filter((member) => member.certificate_feedback?.certificate_change.action !== 'REPLACE_MEMBER')
    .map((member) => member.id));
  const verifiedCount = visibleMembers.filter((member) => member.qualification).length;
  const documentsFor = (member: CrewMember) => crewMemberDocuments(member, site.permits, site.crew_handoff?.roster);
  const receivedIds = new Set(members.filter((member) => documentsFor(member).length > 0).map((member) => member.id));
  const showMembers = provider && tab === 'upload' && visibleMembers.length > 0;
  if (canVerify && members.every((member) => member.qualification || receivedIds.has(member.id)
    || member.certificate_feedback)) return null;
  const verificationCount = <Badge text={`${verifiedCount} of ${visibleMembers.length} verified`}
    color={verifiedCount === visibleMembers.length ? colors.ok : colors.warn} />;
  return (
    <Card style={{ gap: space(3) }}>
      <View style={{ gap: space(1) }}>
        <Text accessibilityRole="header" style={{ color: colors.text, fontSize: 15, fontWeight: '700' }}>
          {provider ? 'Crew Certificates' : 'Certificates'}
        </Text>
        {startDate ? <Muted>{`Rigging Class ${site.rigging_class} · Work window ${formatDate(startDate) ?? '—'}${endDate ? ` to ${formatDate(endDate) ?? '—'}` : ''}`}</Muted> : null}
      </View>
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
        <Muted>{visibleMembers.filter((member) => latestIds.has(member.id)).map((member) => member.name).join(' · ')}</Muted>
      </View> : null}
      {showMembers ? <>
        {verificationCount}
        {visibleMembers.map((member) => (
          <CrewQualificationRow key={`${member.id}:${startDate ?? ''}:${endDate ?? ''}:${member.certificate_feedback?.id ?? ''}`}
            member={member} site={site} canVerify={false} canUpload={uploadIds.has(member.id)} reload={reload} />
        ))}
        {uploadIds.size ? <CertificateSendFooter siteId={site.site_id} crewVersion={crewVersion}
          documents={(site.permits ?? []).filter((document) => document.crew_member_id && uploadIds.has(document.crew_member_id))}
          reload={reload} /> : null}
      </> : null}
    </Card>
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

export default function SchedulingScreen() {
  const { user, can } = useAuth();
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
  const active = schedules.data?.find((schedule) => schedule.site_id === linkedSiteId);
  const showSitePicker = !linkedSiteId || (schedules.data != null && !active);
  const siteSummary = sites.data?.find((site) => site.SITE_ID === active?.site_id);
  const handoff = active?.crew_handoff ?? {};
  const timelineConversation = active ? (
    <TimelineConversation key={`${active.site_id}:${role}:${active.cx_sp ?? ''}:${conversation ?? ''}`}
      siteId={active.site_id} role={role} provider={active.cx_sp} initialThread={conversation}
      messages={handoff.messages ?? []} replyTo={handoff.reply_to_message_id} reload={schedules.reload} />
  ) : null;
  const openCertificates = certificates === '1';
  const certificateCard = active?.crew?.finalized && (isPm || isSp) ? (
    <CrewQualificationsCard key={`qualifications:${active.site_id}:${active.crew.version ?? ''}:${openCertificates}`}
      site={active} canVerify={isPm} reload={schedules.reload} />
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
  const confirmedStart = active?.handoff_version && active.admin_decision?.handoff_version === active.handoff_version
    ? active.admin_decision?.start_date ?? '' : '';
  const confirmedWorkDays = active?.submission_review?.decision === 'APPROVED'
    ? countWorkdays(parseCalendarDate(confirmedStart), parseCalendarDate(active.admin_decision?.work_end_date ?? ''))
    : null;
  const holdDays = Math.ceil(active?.duration_breakdown?.sa_hold_days ?? 0);
  const estimatedWithHold = workingDays == null ? null : workingDays + holdDays;
  const sharedWorkingDays = confirmedWorkDays ?? finalizedWorkDays ?? estimatedWithHold;
  const ehsNotice = active?.ehs_alert === ROOFTOP_HOIST_NOTICE ? null : active?.ehs_alert;
  const providerRequirements = active?.requirements.filter((requirement) => requirement.responsible_role === 'CX_SP') ?? [];
  const remainingScheduleChecks = active?.work_readiness_pending?.filter((check) => check !== 'Crew qualifications') ?? [];
  const approvedDates = active?.admin_decision;
  const approvedEnd = formatDate(approvedDates?.work_end_date);
  const workDates = active && (role === 'SCOPER' || role === 'PROJECT_MANAGER') && !approvedDates?.start_date
    && active.work_date_review?.status !== 'APPROVED'
    && (active.work_date_review || (role === 'SCOPER' && active.cxsp_plan?.finalized)) ? (
    <WorkDatesCard key={`work-dates:${active.site_id}:${active.handoff_version ?? ''}:${active.work_date_review?.id ?? ''}:${active.work_date_review?.status ?? ''}`}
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
        <>
          <ProviderSiteCard site={siteSummary ?? {
            SITE_ID: active.site_id, SITE_NAME: active.site_name, STRUCTURE_TYPE: active.structure_type, HEIGHT_FT: active.height_ft,
          }} />
          {approvedDates?.start_date ? (
            <Banner kind="info" title={`Approved Work Start Date: ${formatDate(approvedDates.start_date) ?? '—'}`}>
              {[approvedDates.note, active.work_date_review?.status === 'APPROVED' ? active.work_date_review.review_note : null,
                approvedEnd && approvedDates.work_end_date !== approvedDates.start_date ? `Work end date: ${approvedEnd}` : null]
                .filter(Boolean).join('\n')}
            </Banner>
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

          <View style={{ flexDirection: 'row', gap: space(3), flexWrap: 'wrap', zIndex: Platform.OS === 'web' ? 2 : undefined }}>
            <Stat label="Maximum Crew on Site" value={active.crew?.peak_headcount == null ? 'Pending' : `${active.crew.peak_headcount} people`}
              icon="users" color={active.crew?.peak_headcount == null ? colors.warn : colors.accent} />
            <WorkingDaysStat days={sharedWorkingDays} />
            <Stat label="FBA gate" value={active.fba_ready ? 'Ready' : active.workflow_state || 'Pending'} icon="check-circle" color={active.fba_ready ? colors.ok : colors.warn} />
          </View>

          {!isSp && !active.fba_ready ? (
            <Banner kind="warn" title="Waiting for Final BOM Approval (FBA)">
              {`Current site state is ${active.workflow_state || 'ASSIGNED'}. Construction can be planned now, and executes once FBA is approved.`}
            </Banner>
          ) : null}
          {(role === 'SCOPER' || isAdmin) && active.crew ? (
            <CrewRequirementsCard crew={active.crew} crewPermits={isAdmin ? active.permits ?? [] : undefined} />
          ) : null}
          <CrewHandoffCard key={`${active.site_id}:${role}:${handoff.revision ?? ''}`} siteId={active.site_id}
            role={role} handoff={handoff} hasProvider={!!active.cx_sp} crewPlan={active.crew} plannedCraneDays={active.crane_days}
            activities={phases.flatMap((phase) => Array.from({ length: phase.duration_days ?? 0 }, () => phase.title))}
            reload={schedules.reload} renderSubmittedRoster={isPm
              ? (roster) => <SubmittedCrewDocuments site={active} roster={roster} reload={schedules.reload} /> : undefined} />
          {!openCertificates ? certificateCard : null}
          {ehsNotice ? (
            <Banner kind={active.sa_fail ? 'danger' : 'warn'} title="Site safety notice">{ehsNotice}</Banner>
          ) : null}
          {role === 'SCOPER' ? (
            <>
              <Card style={{ gap: space(3) }}>
                <View style={{ flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: space(2) }}>
                  <View>
                    <Text style={{ fontSize: 16, fontWeight: '700', color: colors.text }}>Construction scope</Text>
                    <Muted>
                      {`CX SP: ${clean(active.cx_sp) || 'Not assigned'} · ${active.new_devices} new / ${active.removed_devices} remove (~${active.estimated_load_lb} lb)`}
                    </Muted>
                  </View>
                  {active.rule_id ? <Badge text={`${active.rule_id}: ${active.rule_description || active.access_method}`} color={colors.info} /> : null}
                </View>
              </Card>

              {providerRequirements.length ? (
                <Card style={requestStyles.section}>
                  <View style={requestStyles.sectionHeading}>
                    <Text accessibilityRole="header" style={requestStyles.sectionTitle}>CX Service Provider Requirements</Text>
                    <Muted>Status updates as the provider submits availability and crew information.</Muted>
                  </View>
                  <View style={requestStyles.list}>
                    {providerRequirements.map((requirement, index) => (
                      <RequirementRow key={requirement.key} requirement={requirement} divided={index > 0} />
                    ))}
                  </View>
                </Card>
              ) : null}
            </>
          ) : null}
          {role === 'SCOPER' && (active.cxsp_plan?.finalized || (active.cxsp_replies ?? []).length > 0) ? (
            <ProviderSubmissionCard key={`submission:${active.site_id}`} site={active} canReview={false} reload={schedules.reload} />
          ) : null}
          {(isAdmin || isPm) && (active.cxsp_plan || active.handoff_version || (active.cxsp_replies ?? []).length > 0) ? (
            <ProviderSubmissionCard key={`submission:${active.site_id}:${active.handoff_version ?? ''}`} site={active}
              canReview={isPm && !handoff.scope} showCosts showBudgetBreakdown={!isPm || !active.crew?.finalized} showCrewDocuments={isAdmin}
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
              {handoff.roster && active.crew?.finalized && !active.admin_decision?.start_date ? <AvailabilityCard
                key={`availability:${active.site_id}:${handoff.revision}:${active.cxsp_plan?.submitted_at ?? ''}`}
                site={active} reload={schedules.reload} /> : null}
              {active.submission_review?.decision === 'CHANGES_REQUESTED' ? (
                <Banner kind="warn" title="Scheduling changes requested">{active.submission_review.note}</Banner>
              ) : null}

              <CrewConversationCard key={`information:${active.site_id}`} site={active} role="CX_SP" reload={schedules.reload} />
            </>
          ) : isAdmin || isPm ? (
            <CrewConversationCard key={`information:${active.site_id}`} site={active} role={isPm ? 'PROJECT_MANAGER' : 'ADMIN'} reload={schedules.reload} />
          ) : null}
          {!conversation ? timelineConversation : null}
          {workDates}
        </>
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
  total: {
    justifyContent: 'space-between',
  },
});

const requestStyles = StyleSheet.create({
  section: {
    gap: space(4),
  },
  sectionHeading: {
    gap: space(1),
  },
  sectionTitle: {
    color: colors.text,
    fontSize: 16,
    fontWeight: '700',
  },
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
