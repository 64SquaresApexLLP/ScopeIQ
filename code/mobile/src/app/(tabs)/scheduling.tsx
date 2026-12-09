// @refresh reset
// Remount Timeline after development edits so stale form instances are discarded.
// Construction Scheduling screen:
// - Admin / Scoper: review schedules, send requests, and track start dates and approval documents.
// - CX_SP: submit availability, MOS status, and supporting documents.
import * as DocumentPicker from 'expo-document-picker';
import { router, useLocalSearchParams } from 'expo-router';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Linking, Platform, Pressable, RefreshControl, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { ProviderSiteCard } from '../../components/ProviderHome';
import type { ProviderSiteSummary } from '../../components/ProviderHome';
import { createWorkPlanDraft, formatCost, prepareWorkPlan, WorkPlanFields, WorkPlanReview } from '../../components/scheduling/WorkPlan';
import type { WorkPlan } from '../../components/scheduling/WorkPlan';
import { colors, radius, space, tint } from '../../components/theme';
import { Badge, Banner, Button, Card, Chips, Dialog, EmptyState, ErrorView, Icon, IconBadge, Loading, Muted, PageHeader, Row, s, Stat } from '../../components/ui';
import { api, ApiError, authedUrl } from '../../lib/api';
import { useAuth } from '../../lib/auth';
import { clean, roleLabel, when } from '../../lib/format';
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
  start_date?: string | null;
  crew_member_id?: string;
}

interface AdminDecision {
  start_date: string;
  work_end_date?: string | null;
  handoff_version?: string | null;
  note?: string | null;
  decided_by?: string | null;
  decided_at?: string | null;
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
  scheduling_intake?: { requested_at: string } | null;
  handoff_version?: string | null;
  submission_review?: SubmissionReview | null;
  information_requests?: InformationRequest[];
  conversation_documents?: SchedulingDocument[];
  qualification_request?: ReqItem['requested'];
  work_readiness_pending?: string[];
  permits?: PermitItem[];
  admin_decision?: AdminDecision | null;
  cxsp_replies?: CxspReply[];
}

function formatDays(days: number) {
  return `${days.toLocaleString()} ${days === 1 ? 'day' : 'days'}`;
}

function parseCalendarDate(value: string) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return null;
  const date = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value ? date : null;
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

function CrewRoleCounts({ crew, showCountChanges }: { crew: CrewSummary; showCountChanges: boolean }) {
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
      {visibleMembers.length ? (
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
          <View ref={namesPanel} style={crewRoleStyles.panel} accessibilityLiveRegion="polite">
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

function CrewPlanCard({
  siteId,
  suggestedAccessMethod,
  crew,
  canEdit,
  canFinalize,
  plannedActivities,
  confirmedStart,
  handoffVersion,
  reload,
}: {
  siteId: string;
  suggestedAccessMethod: string;
  crew: CrewSummary;
  canEdit: boolean;
  canFinalize: boolean;
  plannedActivities: string[];
  confirmedStart: string;
  handoffVersion?: string | null;
  reload: (silent?: boolean) => Promise<void>;
}) {
  const [spotter, setSpotter] = useState(crew.dedicated_spotter);
  const buildCounts = (roles: CrewSummary['roles']) => {
    const out: Record<string, number> = {};
    for (const r of roles) {
      if (r.count != null) out[r.name] = r.count;
    }
    return out;
  };
  const [roleCounts, setRoleCounts] = useState<Record<string, number>>(() => buildCounts(crew.roles));
  const [countChangeReason, setCountChangeReason] = useState('');
  const [rosterNames, setRosterNames] = useState<Record<string, string[]>>(() => {
    const names: Record<string, string[]> = {};
    for (const member of crew.members ?? []) (names[member.role] ??= []).push(member.name);
    return names;
  });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const [savedMsg, setSavedMsg] = useState<string | null>(null);
  const [draft, setDraft] = useState(() => createWorkPlanDraft(crew.work_plan, plannedActivities));
  const [workPlanEdited, setWorkPlanEdited] = useState(false);

  const effectiveMethod = crew.confirmed_access_method ?? ACCESS_METHODS.find((method) => method === suggestedAccessMethod);
  const usesCrane = effectiveMethod === 'CRANE';
  const countsChanged = crew.roles.some(({ name, count }) => {
    const previous = count ?? 0;
    if (name === 'Spotter') return previous !== (spotter ? Math.max(1, roleCounts[name] ?? 1) : 0);
    return previous !== (roleCounts[name] ?? previous);
  });
  const requiresCountReason = canFinalize && countsChanged;
  const missingCountReason = requiresCountReason && !countChangeReason.trim();
  const editableRoles = crew.roles.filter((r) => r.name !== 'Spotter' || spotter === true);
  const rosterSlots = editableRoles.flatMap(({ name: role, count }) => {
    const length = role === 'Spotter' ? Math.max(1, roleCounts[role] ?? count ?? 1) : (roleCounts[role] ?? count ?? 0);
    return Array.from({ length }, (_, index) => ({ role, index, name: rosterNames[role]?.[index] ?? '' }));
  });
  const members = rosterSlots.map(({ name, role }) => ({ name: name.trim().replace(/\s+/g, ' '), role }))
    .filter(({ name }) => name);
  const previousNames = new Set((crew.members ?? []).map(({ name, role }) => `${role}:${name}`));
  const rosterChanged = members.length !== previousNames.size || members.some(({ role, name }) => !previousNames.has(`${role}:${name}`));
  const plannedCounts: Record<string, number> = {};
  for (const { role } of rosterSlots) plannedCounts[role] = (plannedCounts[role] ?? 0) + 1;
  const quote = prepareWorkPlan(draft, plannedCounts, usesCrane);
  const changed = spotter !== crew.dedicated_spotter || countsChanged || rosterChanged || workPlanEdited;
  const spotterPending = effectiveMethod === 'CRANE' && spotter == null;
  const completeRoster = members.length > 0 && members.length === rosterSlots.length;
  const rosterFinalized = Boolean(crew.finalized && crew.members?.length);
  const pricingSaved = Boolean(crew.work_plan?.costs);
  const canSubmit = Boolean(effectiveMethod && completeRoster && !spotterPending && quote.costs);

  const setRoleCount = (name: string, nextVal: number) => {
    setRoleCounts((prev) => ({ ...prev, [name]: Math.max(name === 'Spotter' ? 1 : 0, Math.min(50, nextVal)) }));
  };

  const save = async (finalizeList: boolean) => {
    if (busy || missingCountReason || quote.invalidRate || (finalizeList && !canSubmit)) return;
    setBusy(true);
    setError(null);
    setSavedMsg(null);
    try {
      const payloadCounts: Record<string, number> = { ...roleCounts };
      if (spotter === true && payloadCounts.Spotter == null) {
        payloadCounts.Spotter = 1;
      }
      const saved = await api.post<{ work_plan?: WorkPlan | null }>(`/scheduling/sites/${siteId}/crew-plan`, {
        access_method: finalizeList ? effectiveMethod : crew.confirmed_access_method,
        dedicated_spotter: spotter,
        scope_run_id: crew.scope_run_id,
        lift_plan_reference: crew.lift_plan_reference ?? null,
        role_counts: payloadCounts,
        crew_count_change_reason: requiresCountReason ? countChangeReason.trim() : undefined,
        members,
        work_plan: quote.plan,
        finalized: finalizeList,
      });
      if (!saved?.work_plan || (finalizeList && !saved.work_plan.costs)) {
        throw new ApiError(502, 'WORK_PLAN_NOT_SAVED', 'The server did not confirm the work plan save. Your entries are still in this form. Try saving again.');
      }
      setCountChangeReason('');
      setWorkPlanEdited(false);
      setSavedMsg(finalizeList ? 'Crew and work plan finalized.' : 'Crew and work plan draft saved.');
      await reload(true);
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card style={{ gap: space(3), zIndex: canEdit ? 1 : undefined }}>
      <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: space(2) }}>
        <View style={{ flex: 1, minWidth: 220 }}>
          <Text style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>Crew requirements</Text>
          <Muted>
            {`${crew.core_headcount} in the core crew${crew.crane_headcount_before_spotter == null ? '' : ` · ${crew.crane_headcount_before_spotter} during crane lifts before any spotter`}${rosterFinalized ? ' · Finalized by CX SP' : '. Counts use provisional staffing templates.'}`}
          </Muted>
        </View>
        {rosterFinalized ? <Badge text="Crew Finalized" color={colors.ok} dot /> : <Badge text="Pending Finalization" color={colors.warn} dot />}
      </View>
      <CrewRoleCounts crew={crew} showCountChanges={!canEdit} />
      {crew.pending_reason && !spotterPending && !crew.finalized ? (
        <Muted>{effectiveMethod ? 'The peak crew count is confirmed when the roster is finalized.' : crew.pending_reason}</Muted>
      ) : null}
      {canEdit && crew.crew_count_change?.reason ? (
        <View style={{ gap: space(1), padding: space(3), borderRadius: radius.md, backgroundColor: colors.surfaceAlt }}>
          <Text style={{ color: colors.text, fontSize: 13, fontWeight: '600' }}>Last crew count change</Text>
          <Muted>{crew.crew_count_change.changes.map(({ role, before, after }) => `${role} ${before} → ${after}`).join(' · ')}</Muted>
          <Text style={{ color: colors.text, fontSize: 13 }}>{crew.crew_count_change.reason}</Text>
        </View>
      ) : null}
      {canEdit ? (
        <View style={{ gap: space(3), paddingTop: space(2), borderTopWidth: 1, borderTopColor: colors.border }}>
          <View style={{ gap: 6 }}>
            <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>Update crew member counts (if changed)</Text>
            <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: space(2) }}>
              {editableRoles.map((r) => {
                const val = roleCounts[r.name] ?? r.count ?? (r.name === 'Spotter' ? 1 : 0);
                return (
                  <View key={r.name} style={{ flexDirection: 'row', alignItems: 'center', gap: 8, paddingHorizontal: space(2.5), paddingVertical: space(1.5), borderRadius: radius.md, borderWidth: 1, borderColor: colors.border, backgroundColor: '#fff' }}>
                    <Text style={{ fontSize: 12, color: colors.text, fontWeight: '600' }}>{r.name}</Text>
                    <Pressable disabled={busy} onPress={() => setRoleCount(r.name, val - 1)}
                      style={{ width: 24, height: 24, borderRadius: 6, backgroundColor: colors.surfaceAlt, alignItems: 'center', justifyContent: 'center', borderWidth: 1, borderColor: colors.border }}>
                      <Text style={{ fontSize: 14, fontWeight: '700', color: colors.text }}>-</Text>
                    </Pressable>
                    <Text style={{ minWidth: 18, textAlign: 'center', fontSize: 13.5, fontWeight: '700', color: colors.text }}>{val}</Text>
                    <Pressable disabled={busy} onPress={() => setRoleCount(r.name, val + 1)}
                      style={{ width: 24, height: 24, borderRadius: 6, backgroundColor: colors.surfaceAlt, alignItems: 'center', justifyContent: 'center', borderWidth: 1, borderColor: colors.border }}>
                      <Text style={{ fontSize: 14, fontWeight: '700', color: colors.text }}>+</Text>
                    </Pressable>
                  </View>
                );
              })}
            </View>
            {requiresCountReason ? (
              <View style={{ gap: space(1) }}>
                <Text style={{ color: colors.text, fontSize: 13, fontWeight: '600' }}>Reason for crew count change (required)</Text>
                <TextInput accessibilityLabel="Reason for crew count change" style={[s.input, { minHeight: 64, textAlignVertical: 'top' }]}
                  multiline placeholder="Explain why the crew count changed" value={countChangeReason} onChangeText={setCountChangeReason}
                  maxLength={500} editable={!busy} />
              </View>
            ) : null}
          </View>
          {usesCrane ? (
            <View style={{ gap: 6 }}>
              <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>Spotter required?</Text>
              <Chips value={spotter == null ? 'PENDING' : spotter ? 'YES' : 'NO'}
                options={[
                  { key: 'PENDING', label: 'Pending' },
                  { key: 'YES', label: 'Required (Yes)' },
                  { key: 'NO', label: 'Not required' },
                ]}
                onChange={(value) => {
                  if (busy) return;
                  const nextSpotter = value === 'PENDING' ? null : value === 'YES';
                  setSpotter(nextSpotter);
                  if (nextSpotter === true && (roleCounts.Spotter == null || roleCounts.Spotter === 0)) {
                    setRoleCount('Spotter', 1);
                  }
                }} />
            </View>
          ) : null}
          <View style={{ gap: space(2) }}>
            <Text style={{ fontSize: 13.5, fontWeight: '700', color: colors.text }}>Assigned Crew</Text>
            <Muted>Add the name of each person assigned to the planned roles.</Muted>
            <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: space(2) }}>
              {rosterSlots.map(({ role, index, name }) => (
                <View key={`${role}:${index}`} style={{ flexBasis: 200, flexGrow: 1, gap: space(1) }}>
                  <Muted>{`${role} ${index + 1}`}</Muted>
                  <TextInput style={s.input} accessibilityLabel={`${role} ${index + 1} name`} placeholder="Crew member name"
                    value={name} maxLength={120} editable={!busy} onChangeText={(value) => setRosterNames((previous) => {
                      const roleNames = [...(previous[role] ?? [])];
                      roleNames[index] = value;
                      return { ...previous, [role]: roleNames };
                    })} />
                </View>
              ))}
            </View>
          </View>
          <WorkPlanFields draft={draft} counts={plannedCounts} usesCrane={usesCrane} busy={busy} quote={quote}
            dateForDay={(day) => workPlanEdited ? '' : estimatedWorkEndDate(parseCalendarDate(confirmedStart), day)}
            onChange={(value) => {
              setDraft(value);
              setWorkPlanEdited(true);
            }} />
          {error ? <ErrorView error={error} /> : null}
          {rosterFinalized && !pricingSaved ? (
            <Banner kind="warn" title="Crew pricing missing">
              Enter the rates and finalize the crew and work plan to submit the costs to Admin.
            </Banner>
          ) : rosterFinalized ? (
            <Banner kind={handoffVersion ? 'ok' : 'info'} title={handoffVersion ? 'Sent to Admin' : 'Crew and work plan finalized'}>
              {handoffVersion
                ? 'Admin can review the crew, costs, work plan, and dates in Timeline.'
                : 'Select Finalize Availability in the Availability Calendar to send the submission to Admin.'}
            </Banner>
          ) : savedMsg ? <Banner kind="ok" title="Work plan saved">{savedMsg}</Banner> : null}
          <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
            <Button small kind="secondary" title={busy ? 'Saving…' : 'Save draft'}
              disabled={busy || !changed || missingCountReason || quote.invalidRate} onPress={() => save(false)} />
            {canFinalize ? (
              <Button small icon="check-circle" title={busy ? 'Saving…' : 'Finalize Crew & Work Plan'}
                disabled={busy || missingCountReason || !canSubmit || (rosterFinalized && pricingSaved && !changed)}
                onPress={() => save(true)} />
            ) : null}
          </Row>
        </View>
      ) : null}
    </Card>
  );
}

function CalendarDateInput({ label, value, onChange }: { label: string; value: string; onChange: (v: string) => void }) {
  return (
    <View style={{ flex: 1, minWidth: 200, gap: 6 }}>
      <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>{label}</Text>
      {Platform.OS === 'web' ? (
        <input
          type="date"
          aria-label={label}
          value={value}
          onChange={(e: any) => onChange(e.target.value)}
          style={{
            height: 40, padding: '0 12px', borderRadius: 8, border: `1px solid ${colors.border}`,
            fontSize: 13.5, color: colors.text, backgroundColor: '#fff', fontFamily: 'inherit',
          }}
        />
      ) : (
        <TextInput
          accessibilityLabel={label}
          style={{ borderWidth: 1, borderColor: colors.border, borderRadius: radius.md, paddingHorizontal: space(3), height: 40, fontSize: 13.5, color: colors.text, backgroundColor: '#fff' }}
          placeholder="YYYY-MM-DD"
          placeholderTextColor="#A9B3C2"
          value={value}
          onChangeText={onChange}
        />
      )}
    </View>
  );
}

function ProviderSubmissionCard({ site, canReview, reload }: { site: SiteSchedule; canReview: boolean; reload: () => Promise<void> }) {
  const version = site.handoff_version;
  const review = site.submission_review;
  const plan = canReview && !version ? null : site.cxsp_plan;
  const members = version ? (site.crew?.members ?? []) : [];
  const workPlan = canReview && version ? site.crew?.work_plan : null;
  const crewCost = workPlan?.costs?.crew_cents;
  const workStart = site.admin_decision?.handoff_version === version
    ? parseCalendarDate(site.admin_decision?.start_date ?? '') : null;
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
        <Badge text={review?.decision === 'APPROVED' ? 'Approved' : review?.decision === 'CHANGES_REQUESTED' ? 'Changes requested'
          : version ? 'Ready for review' : 'Awaiting submission'} color={review?.decision === 'APPROVED' ? colors.ok : colors.warn} />
      </Row>
      {canReview && !version ? <Muted>Availability, assigned crew, and the priced work plan will appear here when CX SP finalizes the submission.</Muted> : null}
      {plan ? (
        <Row style={{ flexWrap: 'wrap', gap: space(2) }}>
          {[
            ['Material / MOS Date', plan.material_date],
            ['Material Status', plan.mos_ready ? 'On site' : 'Pending delivery'],
            ['Crew Available', plan.crew_date],
            ['Equipment Available', plan.crane_date],
          ].map(([label, value]) => (
            <View key={label} style={{ minWidth: 150, padding: space(2.5), borderRadius: radius.md, backgroundColor: colors.surfaceAlt }}>
              <Muted>{label}</Muted>
              <Text style={requestStyles.itemTitle}>{value || '—'}</Text>
            </View>
          ))}
        </Row>
      ) : null}
      {plan?.notes ? <Muted>{`CX SP notes · ${plan.notes}`}</Muted> : null}
      {canReview && version && !workPlan?.costs ? (
        <Banner kind="warn" title="Crew pricing missing">CX SP needs to submit the priced work plan.</Banner>
      ) : null}
      {canReview && members.length ? (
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
              return (
                <View key={member.id} style={[crewReviewStyles.row, requestStyles.itemDivider]}>
                  <Muted style={crewReviewStyles.role}>{member.role}</Muted>
                  <Text style={[requestStyles.itemTitle, crewReviewStyles.name]}>{member.name}</Text>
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
      {workPlan ? <WorkPlanReview plan={workPlan} dateForDay={(day) => estimatedWorkEndDate(workStart, day)} /> : null}
      {review?.note ? <Muted>{`Admin feedback · ${review.note}`}</Muted> : null}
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

function CrewConversationThread({ request, canReply, reload }: {
  request: InformationRequest;
  canReply: boolean;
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
        <Text style={requestStyles.itemTitle}>{canReply ? 'Admin' : `Admin to ${recipient}`}</Text>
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
            onChangeText={setMessage} accessibilityLabel="Reply to Admin" placeholder="Write your reply"
            maxLength={1000} editable={!busy} />
          <Button small icon="send" title={busy ? 'Sending…' : 'Reply to Admin'} disabled={!message.trim() || busy}
            onPress={sendReply} style={{ alignSelf: 'flex-start' }} />
        </>
      ) : null}
      {error ? <ErrorView error={error} /> : null}
    </View>
  );
}

function CrewConversationCard({ site, isAdmin, reload }: { site: SiteSchedule; isAdmin: boolean; reload: (silent?: boolean) => Promise<void> }) {
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const canSend = isAdmin && !!site.handoff_version && site.submission_review?.decision === 'APPROVED';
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
    if (isAdmin || busy) return;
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

  if (isAdmin && !canSend && !requests.length && !documents.length) return null;
  return (
    <Card style={{ gap: space(3) }}>
      <Text accessibilityRole="header" style={requestStyles.sectionTitle}>{isAdmin ? 'Crew Information Requests' : 'Crew Conversation with Admin'}</Text>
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
      {!isAdmin && !requests.length ? <Muted>No crew information requests from Admin yet.</Muted> : null}
      {requests.map((request) => (
        <CrewConversationThread key={request.id} request={request} canReply={!isAdmin} reload={reload} />
      ))}
      {!isAdmin || documents.length ? (
        <View style={{ gap: space(2) }}>
          <Row style={{ justifyContent: 'space-between' }}>
            <Text accessibilityRole="header" style={requestStyles.itemTitle}>Shared Documents</Text>
            {!isAdmin ? <Button small kind="secondary" icon="upload" title={busy ? 'Uploading…' : 'Upload Document'}
              disabled={busy} onPress={upload} /> : null}
          </Row>
          {documents.length ? <SchedulingDocumentList documents={documents} /> : null}
        </View>
      ) : null}
      {error ? <ErrorView error={error} /> : null}
    </Card>
  );
}

function AdminStartDateCard({ site, workingDays, reload }: { site: SiteSchedule; workingDays: number | null; reload: () => Promise<void> }) {
  const saved = site.admin_decision;
  const [startDate, setStartDate] = useState(saved?.start_date ?? '');
  const [endDateOverride, setEndDateOverride] = useState<string | null>(null);
  const [note, setNote] = useState(saved?.note ?? '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);

  const startValue = startDate.trim();
  const selectedStart = parseCalendarDate(startValue);
  const sameStart = startValue === saved?.start_date;
  const weekendStart = selectedStart != null && isWeekend(selectedStart) && !sameStart;
  const estimatedEnd = estimatedWorkEndDate(selectedStart, workingDays);
  const savedEnd = sameStart ? saved?.work_end_date : null;
  const newWorkPlan = site.crew?.work_plan && saved?.handoff_version !== site.handoff_version;
  const workEndDate = endDateOverride ?? (savedEnd && (!newWorkPlan || savedEnd >= estimatedEnd) ? savedEnd : estimatedEnd);
  const approved = site.submission_review?.decision === 'APPROVED';
  const canSaveDate = selectedStart != null && !weekendStart && (site.handoff_version ? approved : sameStart);
  const changed = !sameStart || note.trim() !== (saved?.note ?? '') || workEndDate.trim() !== (saved?.work_end_date ?? '')
    || Boolean(site.handoff_version && site.handoff_version !== saved?.handoff_version);

  const save = async () => {
    if (!canSaveDate || busy || !changed) return;
    setBusy(true);
    setError(null);
    try {
      await api.post(`/scheduling/sites/${site.site_id}/start-date`, {
        start_date: startValue,
        work_end_date: workEndDate.trim() || null,
        note: note.trim() || null,
      });
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card style={{ gap: space(3) }}>
      <View>
        <Text accessibilityRole="header" style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>Work Start Date</Text>
        <Muted>{approved ? 'Confirm the work dates to begin verifying crew qualifications.'
          : 'Approve the current CX SP submission before confirming the work dates.'}</Muted>
      </View>
      <Row style={{ flexWrap: 'wrap', gap: space(3) }}>
        <CalendarDateInput label="Work Start Date" value={startDate} onChange={(value) => {
          setStartDate(value);
          setEndDateOverride(null);
        }} />
        <CalendarDateInput label="Work End Date" value={workEndDate} onChange={setEndDateOverride} />
      </Row>
      {weekendStart ? <Text style={{ color: colors.warn }}>Choose a Monday through Friday start date.</Text> : null}
      <TextInput style={[s.input, { minHeight: 64, textAlignVertical: 'top' }]} multiline
        accessibilityLabel="Optional note for CX SP and Scoper" placeholder="Optional note for CX SP and Scoper"
        placeholderTextColor={colors.faint} value={note} onChangeText={setNote} />
      {error ? <ErrorView error={error} /> : null}
      <Button icon="calendar" title={busy ? 'Saving…' : 'Save Work Start Date'} style={{ alignSelf: 'flex-end' }}
        disabled={busy || !changed || !canSaveDate} onPress={save} />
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
  if (Platform.OS === 'web' && file.file) form.append('file', file.file, file.name);
  else form.append('file', { uri: file.uri, name: file.name, type: file.mimeType ?? 'application/octet-stream' } as unknown as Blob);
  return form;
}

function SchedulingDocumentList({ documents }: { documents: SchedulingDocument[] }) {
  return (
    <View style={{ gap: space(2) }}>
      {documents.map((document, index) => {
        const details = [
          document.uploaded_at ? `Uploaded ${when(document.uploaded_at)}` : null,
          document.uploaded_by ? `By ${document.uploaded_by}` : null,
        ].filter(Boolean).join(' · ');
        return (
          <Pressable key={document.document_id ?? `${document.url}-${index}`} accessibilityRole="link"
            onPress={() => Linking.openURL(authedUrl(document.url))}
            style={{ flexDirection: 'row', alignItems: 'center', gap: space(2), padding: space(2.5),
              borderRadius: radius.md, borderWidth: 1, borderColor: colors.border }}>
            <Icon name="file-text" size={15} color={colors.accent} />
            <View style={{ flex: 1, minWidth: 0 }}>
              <Text style={{ fontSize: 13.5, fontWeight: '600', color: colors.text }}>{document.name}</Text>
              {details ? <Muted>{details}</Muted> : null}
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
  const [materialDate, setMaterialDate] = useState(saved?.material_date ?? '');
  const [crewDate, setCrewDate] = useState(saved?.crew_date ?? '');
  const [equipmentDate, setEquipmentDate] = useState(saved?.crane_date ?? '');
  const [notes, setNotes] = useState(saved?.notes ?? '');
  const [busy, setBusy] = useState<'draft' | 'final' | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const method = site.crew?.confirmed_access_method ?? site.access_method;
  const needsEquipment = method !== 'CLIMB';
  const finalized = saved?.finalized && saved.equipment_method === method;
  const changed = !saved || materialDate !== (saved.material_date ?? '') || crewDate !== (saved.crew_date ?? '')
    || (needsEquipment && equipmentDate !== (saved.crane_date ?? '')) || notes.trim() !== (saved.notes ?? '')
    || (mosReady === 'YES') !== !!saved.mos_ready || saved.equipment_method !== method;

  const save = async (final: boolean) => {
    setBusy(final ? 'final' : 'draft');
    setError(null);
    try {
      await api.post(`/scheduling/sites/${site.site_id}/plan`, {
        mos_ready: mosReady === 'YES', material_date: materialDate || null, crew_date: crewDate || null,
        crane_date: needsEquipment ? equipmentDate || null : null, notes: notes.trim() || null, finalized: final,
        scope_run_id: site.crew?.scope_run_id,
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
      <View>
        <Text accessibilityRole="header" style={{ fontSize: 16, fontWeight: '700', color: colors.text }}>Availability Calendar</Text>
        <Muted>{`Rigging Class ${site.rigging_class} · ${method.replaceAll('_', ' ')}`}</Muted>
      </View>
      <Badge text={finalized ? 'Availability finalized' : 'Availability pending finalization'} color={finalized ? colors.ok : colors.warn}
        style={{ alignSelf: 'flex-start' }} />
      {saved?.finalized && !finalized ? <Muted>The access method changed. Review equipment availability and finalize the dates again.</Muted> : null}
      <View style={{ gap: space(1) }}>
        <Muted>Material On Site (MOS)</Muted>
        <View accessibilityRole="radiogroup" accessibilityLabel="Material On Site (MOS)"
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
        <CalendarDateInput label="Material Available / MOS Date" value={materialDate} onChange={setMaterialDate} />
        <CalendarDateInput label="Crew Available Date" value={crewDate} onChange={setCrewDate} />
        {needsEquipment ? <CalendarDateInput label="Equipment Available Date" value={equipmentDate} onChange={setEquipmentDate} /> : null}
      </Row>
      <TextInput style={[s.input, { minHeight: 64, textAlignVertical: 'top' }]} multiline value={notes} onChangeText={setNotes}
        accessibilityLabel="Availability notes" placeholder="Availability notes (optional)" />
      {error ? <ErrorView error={error} /> : null}
      <Row style={{ flexWrap: 'wrap', gap: space(2), justifyContent: 'flex-end' }}>
        <Button small kind="secondary" title={busy === 'draft' ? 'Saving…' : 'Save Draft'} disabled={!!busy || !changed} onPress={() => save(false)} />
        <Button small icon="check-circle" title={busy === 'final' ? 'Finalizing…' : 'Finalize Availability'}
          disabled={!!busy || !materialDate || !crewDate || (needsEquipment && !equipmentDate) || (!!finalized && !changed)}
          onPress={() => save(true)} />
      </Row>
      {finalized ? (
        <Muted>{site.handoff_version && site.crew?.work_plan?.costs
          ? 'Sent to Admin for review.' : 'Finalize Crew & Work Plan to send the submission to Admin.'}</Muted>
      ) : null}
    </Card>
  );
}

function CrewQualificationRow({ member, documents, siteId, startDate, workEndDate, isAdmin, canUpload, reload }: {
  member: CrewMember;
  documents: PermitItem[];
  siteId: string;
  startDate: string;
  workEndDate?: string | null;
  isAdmin: boolean;
  canUpload: boolean;
  reload: () => Promise<void>;
}) {
  const verified = member.qualification;
  const [qualifications, setQualifications] = useState(verified?.qualifications ?? '');
  const [validFrom, setValidFrom] = useState(verified?.valid_from ?? '');
  const [validThrough, setValidThrough] = useState(verified?.valid_through ?? '');
  const [nonExpiring, setNonExpiring] = useState(!!verified?.non_expiring);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState<'upload' | 'verify' | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const path = `/scheduling/sites/${siteId}`;

  const upload = async () => {
    setBusy('upload');
    setError(null);
    try {
      const form = await pickSchedulingDocument();
      if (!form) return;
      form.append('start_date', startDate);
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
        start_date: startDate, work_end_date: workEndDate, qualifications: qualifications.trim(),
        valid_from: validFrom.trim() || null, valid_through: nonExpiring ? null : validThrough.trim(), non_expiring: nonExpiring,
      });
      setEditing(false);
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(null);
    }
  };

  return (
    <View style={{ gap: space(2), padding: space(3), borderWidth: 1, borderColor: colors.border, borderRadius: radius.md }}>
      <Row style={{ justifyContent: 'space-between', gap: space(2), flexWrap: 'wrap' }}>
        <View>
          <Text style={{ color: colors.text, fontSize: 14, fontWeight: '700' }}>{member.name}</Text>
          <Muted>{member.role}</Muted>
        </View>
        <Badge text={verified ? 'Verified' : 'Pending verification'} color={verified ? colors.ok : colors.warn} />
      </Row>
      {documents.length ? <SchedulingDocumentList documents={documents} /> : <Muted>No qualification evidence uploaded.</Muted>}
      {canUpload ? <Button small kind="secondary" icon="upload" title={busy === 'upload' ? 'Uploading…' : 'Upload Qualification Evidence'}
        style={{ alignSelf: 'flex-start' }} disabled={!!busy} onPress={upload} /> : null}
      {verified && !editing ? (
        <>
          <Muted>{`${verified.qualifications} · ${verified.non_expiring ? 'No expiry' : `Valid through ${verified.valid_through}`}`}</Muted>
          {isAdmin ? <Button small kind="secondary" title="Update Verification" style={{ alignSelf: 'flex-start' }}
            disabled={!!busy} onPress={() => setEditing(true)} /> : null}
        </>
      ) : null}
      {isAdmin && (!verified || editing) && documents.length > 0 ? (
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
          <Button small icon="check-circle" title={busy === 'verify' ? 'Verifying…' : 'Verify Qualifications'} style={{ alignSelf: 'flex-start' }}
            disabled={!!busy || !workEndDate || !qualifications.trim() || (!nonExpiring && !validThrough.trim())} onPress={verify} />
        </>
      ) : null}
      {error ? <ErrorView error={error} /> : null}
    </View>
  );
}

function CrewQualificationsCard({ site, isAdmin, reload }: { site: SiteSchedule; isAdmin: boolean; reload: () => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const startDate = site.admin_decision?.start_date;
  const endDate = site.admin_decision?.work_end_date;
  const members = site.crew?.finalized ? site.crew.members : [];
  const requested = site.qualification_request;
  const verifiedCount = members.filter((member) => member.qualification).length;

  const request = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.post(`/scheduling/sites/${site.site_id}/request`, {
        key: 'CREW_QUALIFICATIONS', keys: ['CREW_QUALIFICATIONS'], to_role: 'CX_SP', start_date: startDate,
      });
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  if (!isAdmin && !requested) return null;
  return (
    <Card style={{ gap: space(3) }}>
      <View style={{ gap: space(1) }}>
        <Text accessibilityRole="header" style={{ color: colors.text, fontSize: 15, fontWeight: '700' }}>Crew Qualification Verification</Text>
        <Muted>{startDate
          ? 'Review evidence for each assigned role across the full work window. Verify any replacement crew member before work begins.'
          : 'Save the work start date to begin collecting crew qualification evidence.'}</Muted>
        {startDate ? <Muted>{`Rigging Class ${site.rigging_class} · Work window ${startDate}${endDate ? ` to ${endDate}` : ''}`}</Muted> : null}
      </View>
      {startDate && members.length ? (
        <>
          <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
            <Badge text={`${verifiedCount} of ${members.length} verified`} color={verifiedCount === members.length ? colors.ok : colors.warn} />
            {requested ? <Muted>{`Requested ${when(requested.at)}`}</Muted> : null}
            {isAdmin && !requested && verifiedCount < members.length ? (
              <Button small kind="secondary" icon="send" title={busy ? 'Sending…' : 'Request Documents from CX SP'} disabled={busy} onPress={request} />
            ) : null}
          </Row>
          {isAdmin && !endDate ? <Muted>Save the work end date to verify that qualifications cover the full work window.</Muted> : null}
          {members.map((member) => (
            <CrewQualificationRow key={`${member.id}:${startDate}:${endDate ?? ''}`} member={member} siteId={site.site_id}
              startDate={startDate} workEndDate={endDate} isAdmin={isAdmin} canUpload={isAdmin || !!requested} reload={reload}
              documents={(site.permits ?? []).filter((document) => document.crew_member_id === member.id && document.start_date === startDate)} />
          ))}
        </>
      ) : startDate ? <Muted>A finalized crew roster is required.</Muted> : null}
      {error ? <ErrorView error={error} /> : null}
    </Card>
  );
}

function ProviderRequest({ siteId, item, latestReply, reload }: {
  siteId: string;
  item: ReqItem;
  latestReply?: CxspReply;
  reload: () => Promise<void>;
}) {
  const [draft, setDraft] = useState('');
  const [sending, setSending] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);

  const reply = async () => {
    if (!draft.trim() || sending) return;
    setSending(true);
    setError(null);
    setSaved(false);
    try {
      await api.post(`/scheduling/sites/${siteId}/reply`, { key: item.key, label: item.label, message: draft.trim() });
      setDraft('');
      setSaved(true);
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setSending(false);
    }
  };

  return (
    <View style={{ padding: space(3), borderRadius: radius.md, borderWidth: 1, borderColor: colors.border, backgroundColor: colors.surfaceAlt, gap: space(2) }}>
      <Row style={{ justifyContent: 'space-between', flexWrap: 'wrap', gap: space(2) }}>
        <Text style={{ fontSize: 13.5, fontWeight: '700', color: colors.text }}>{item.label}</Text>
        {item.requested ? <Badge text={`Requested ${when(item.requested.at)}`} color={colors.warn} dot /> : null}
      </Row>
      <Muted>{item.requested?.message || item.description}</Muted>
      {latestReply ? <Muted>{`Your reply (${when(latestReply.replied_at)}): ${latestReply.message}`}</Muted> : null}
      {saved ? <Text style={{ fontSize: 12, color: colors.ok }}>Reply sent to Admin.</Text> : null}
      {error ? <ErrorView error={error} /> : null}
      <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
        <TextInput style={[s.input, { flex: 1, minWidth: 200, backgroundColor: colors.surface }]} value={draft}
          accessibilityLabel={`Reply about ${item.label}`} placeholder="Reply to Admin" onChangeText={setDraft} />
        <Button small icon="send" title={sending ? 'Sending…' : 'Reply to Admin'} disabled={sending || !draft.trim()} onPress={reply} />
      </Row>
    </View>
  );
}

export default function SchedulingScreen() {
  const { user, can } = useAuth();
  const isSp = user?.role === 'CX_SP';
  const isAdmin = user?.role === 'ADMIN';
  const { siteId } = useLocalSearchParams<{ siteId?: string | string[] }>();
  const linkedSiteId = typeof siteId === 'string' ? siteId.trim().toUpperCase() || undefined : undefined;
  const allowed = can('ADMIN', 'SCOPER', 'CX_SP');
  const sites = useApi<ProviderSiteSummary[]>(allowed ? '/sites?summary=true' : null);
  const schedules = useApi<SiteSchedule[]>(allowed && linkedSiteId ? '/scheduling/sites' : null, {
    pollMs: 15_000,
    keepPolling: (sites) => sites.length > 0,
  });
  const active = schedules.data?.find((schedule) => schedule.site_id === linkedSiteId);
  const showSitePicker = !linkedSiteId || (schedules.data != null && !active);
  const siteSummary = sites.data?.find((site) => site.SITE_ID === active?.site_id);
  const intakeSiteId = isSp && !active?.scheduling_intake ? active?.site_id : undefined;
  const reloadSchedules = schedules.reload;

  useEffect(() => {
    if (!intakeSiteId) return;
    let current = true;
    void api.post(`/scheduling/sites/${intakeSiteId}/ready`, {}).then(() => {
      if (current) void reloadSchedules(true);
    }).catch(() => undefined);
    return () => { current = false; };
  }, [intakeSiteId, reloadSchedules]);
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
  const workingDaysLabel = confirmedWorkDays != null ? 'Confirmed working days'
    : finalizedWorkDays != null ? 'Finalized work plan' : 'Total with structural hold';
  const ehsNotice = active?.ehs_alert === ROOFTOP_HOIST_NOTICE ? null : active?.ehs_alert;
  const providerRequirements = active?.requirements.filter((requirement) => requirement.responsible_role === 'CX_SP') ?? [];

  if (!allowed) {
    return (
      <View style={[s.screen, { alignItems: 'center', justifyContent: 'center', padding: space(8) }]}>
        <IconBadge name="lock" color={colors.muted} size={56} />
        <Text style={{ fontWeight: '800', fontSize: 18, color: colors.text, marginTop: space(3) }}>Restricted access</Text>
        <Muted>Only Admin, Scoper, and CX Service Provider can access Scheduling.</Muted>
        <View style={{ marginTop: space(4) }}>
          <Button title="Go to Dashboard" onPress={() => router.replace('/(tabs)')} />
        </View>
      </View>
    );
  }

  return (
    <ScrollView
      style={s.screen}
      contentContainerStyle={[s.content, { maxWidth: 1360, width: '100%', alignSelf: 'center', gap: space(4) }]}
      refreshControl={<RefreshControl refreshing={showSitePicker ? sites.loading : schedules.loading}
        onRefresh={showSitePicker ? sites.reload : schedules.reload} />}
    >
      <PageHeader
        title="Timeline"
        subtitle={
          showSitePicker ? 'Select a site to open its Timeline.'
            : isSp ? 'Plan the crew, confirm material and equipment availability, and upload supporting documents.'
            : isAdmin ? 'Review CX SP submissions, confirm work dates, and request outstanding information.'
              : 'Crew requirements, access and rigging, site readiness, and scheduling requests.'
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

          <View style={{ flexDirection: 'row', gap: space(3), flexWrap: 'wrap', zIndex: Platform.OS === 'web' ? 2 : undefined }}>
            <Stat label="Maximum Crew on Site" value={active.crew?.peak_headcount == null ? 'Pending' : `${active.crew.peak_headcount} people`}
              icon="users" color={active.crew?.peak_headcount == null ? colors.warn : colors.accent} />
            <WorkingDaysStat days={sharedWorkingDays} />
            <Stat label={active.crew?.confirmed_access_method ? 'Verified access' : 'Suggested access'}
              value={active.crew?.confirmed_access_method ?? active.access_method} icon="tool" color={colors.info} />
            <Stat label="Rigging class" value={`Class ${active.rigging_class}`} icon="shield" color={colors.info} />
            <Stat label="FBA gate" value={active.fba_ready ? 'Ready' : active.workflow_state || 'Pending'} icon="check-circle" color={active.fba_ready ? colors.ok : colors.warn} />
          </View>

          {!isSp && !active.fba_ready ? (
            <Banner kind="warn" title="Waiting for Final BOM Approval (FBA)">
              {`Current site state is ${active.workflow_state || 'ASSIGNED'}. Construction can be planned now, and executes once FBA is approved.`}
            </Banner>
          ) : null}
          {!isAdmin && active.crew ? <CrewPlanCard key={`${active.site_id}:${active.crew.scope_run_id ?? ''}:${isSp ? 'editor' : active.crew.version ?? ''}:${active.access_method}`}
            siteId={active.site_id} suggestedAccessMethod={active.access_method} crew={active.crew} canEdit={isSp} canFinalize={isSp}
            plannedActivities={phases.flatMap((phase) => Array.from({ length: phase.duration_days ?? 0 }, () => phase.title))}
            confirmedStart={confirmedStart} handoffVersion={active.handoff_version} reload={schedules.reload} /> : null}

          {ehsNotice ? (
            <Banner kind={active.sa_fail ? 'danger' : 'warn'} title="Site safety notice">{ehsNotice}</Banner>
          ) : null}
          {active.admin_decision ? (
            <Banner kind="info" title={`Work Start Date: ${active.admin_decision.start_date}`}>
              {active.admin_decision.note}
            </Banner>
          ) : null}
          {active.admin_decision && active.work_readiness_pending ? (
            <Banner kind={active.work_readiness_pending.length ? 'warn' : 'ok'}
              title={active.work_readiness_pending.length ? 'Scheduling Checks Pending' : 'Scheduling Checks Complete'}>
              {active.work_readiness_pending.length ? active.work_readiness_pending.join(' · ') : 'The work dates and crew qualifications are confirmed.'}
            </Banner>
          ) : null}

          {isSp ? (
            <>
              {active.submission_review?.decision === 'CHANGES_REQUESTED' ? (
                <Banner kind="warn" title="Admin requested changes">{active.submission_review.note}</Banner>
              ) : null}
              {/* Admin Inquiries & Quick Reply to Admin */}
              <Card style={{ gap: space(3) }}>
                <View>
                  <Text style={{ fontSize: 16, fontWeight: '700', color: colors.text }}>Inquiries & Quick Reply to Admin</Text>
                  <Muted>Review requests from Admin / Scoper and send quick replies directly to Admin.</Muted>
                </View>
                {active.requirements.filter((item) => item.responsible_role === 'CX_SP').map((item) => (
                  <ProviderRequest key={`${active.site_id}:${item.key}`} siteId={active.site_id} item={item} reload={schedules.reload}
                    latestReply={(active.cxsp_replies ?? []).find((reply) => reply.key === item.key)} />
                ))}
              </Card>

              <AvailabilityCard key={`availability:${active.site_id}:${active.cxsp_plan?.submitted_at ?? ''}`} site={active} reload={schedules.reload} />
              <CrewQualificationsCard key={`${active.site_id}:qualifications`} site={active} isAdmin={false} reload={schedules.reload} />
              <CrewConversationCard key={`information:${active.site_id}`} site={active} isAdmin={false} reload={schedules.reload} />
            </>
          ) : isAdmin ? (
            <>
              <ProviderSubmissionCard key={`submission:${active.site_id}:${active.handoff_version ?? ''}`} site={active} canReview reload={schedules.reload} />
              {(active.submission_review?.decision === 'APPROVED' || active.admin_decision) ? (
                <AdminStartDateCard key={`start-date:${active.site_id}:${active.admin_decision?.decided_at ?? ''}`} site={active}
                  workingDays={plannedWorkDays} reload={schedules.reload} />
              ) : null}
              <CrewConversationCard key={`information:${active.site_id}`} site={active} isAdmin reload={schedules.reload} />
              {active.admin_decision?.start_date ? (
                <CrewQualificationsCard key={`${active.site_id}:qualifications`} site={active} isAdmin reload={schedules.reload} />
              ) : null}
            </>
          ) : (
            <>
              {(active.cxsp_plan || (active.cxsp_replies ?? []).length > 0) ? (
                <ProviderSubmissionCard key={`submission:${active.site_id}`} site={active} canReview={false} reload={schedules.reload} />
              ) : null}

              {/* Construction scope */}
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

              {/* Work phases */}
              <Card padded={false}>
                <View style={{ padding: space(4), borderBottomWidth: 1, borderBottomColor: colors.border }}>
                  <Text style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>Construction Schedule Phases</Text>
                  <Muted>{active.duration_pending_reason ?? 'Each phase is rounded up to a full working day.'}</Muted>
                </View>
                {phases.map((t) => (
                  <View key={t.phase} style={{ flexDirection: 'row', alignItems: 'center', gap: space(3), padding: space(3.5), borderBottomWidth: 1, borderBottomColor: colors.border }}>
                    <View style={{ width: 28, height: 28, borderRadius: 14, backgroundColor: tint.info.bg, alignItems: 'center', justifyContent: 'center' }}>
                      <Text style={{ fontSize: 12, fontWeight: '700', color: colors.accent }}>{t.phase}</Text>
                    </View>
                    <View style={{ flex: 1, minWidth: 0 }}>
                      <Text style={{ fontSize: 13.5, fontWeight: '600', color: colors.text }}>{t.title}</Text>
                      <Muted>{t.detail}</Muted>
                    </View>
                    <Text style={{ fontSize: 13.5, fontWeight: '600', color: colors.text, textAlign: 'right' }}>
                      {t.duration_days == null ? '—' : formatDays(t.duration_days)}
                    </Text>
                  </View>
                ))}
                <View style={{ padding: space(4), gap: space(1.5) }}>
                  <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: space(2) }}>
                    <Text style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>Total estimated working days</Text>
                    <Text style={{ fontSize: 15, fontWeight: '700', color: colors.accent }}>
                      {workingDays == null ? 'Pending' : formatDays(workingDays)}
                    </Text>
                  </View>
                  {holdDays > 0 ? <Muted>{`Structural hold allowance · ${formatDays(holdDays)}`}</Muted> : null}
                  {sharedWorkingDays != null && (finalizedWorkDays != null || confirmedWorkDays != null || holdDays > 0) ? (
                    <View style={{
                      alignSelf: 'flex-start', paddingVertical: space(1.5), paddingHorizontal: space(2.5),
                      backgroundColor: tint.info.bg, borderColor: tint.info.line, borderWidth: 1, borderRadius: radius.md,
                    }}>
                      <Text style={{ fontSize: 15, fontWeight: '700', color: tint.info.fg }}>
                        {`${workingDaysLabel} · ${formatDays(sharedWorkingDays)}`}
                      </Text>
                    </View>
                  ) : null}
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
          )}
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
