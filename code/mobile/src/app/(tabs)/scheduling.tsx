// Construction Scheduling screen:
// - Admin / Scoper: view site readiness, crew, access/rigging plan, task phases, CX SP submitted dates/permits, and send requests.
// - CX_SP: Scheduling Plan view to set calendar dates (material, crew, crane), MOS status, and upload street/hoist permits.
import * as DocumentPicker from 'expo-document-picker';
import { router } from 'expo-router';
import React, { useEffect, useMemo, useState } from 'react';
import { Linking, Platform, Pressable, RefreshControl, ScrollView, Text, TextInput, View } from 'react-native';
import { colors, radius, space, tint } from '../../components/theme';
import { Badge, Banner, Button, Card, Chips, Dialog, EmptyState, ErrorView, Icon, IconBadge, Loading, Muted, PageHeader, Row, s, Select, Stat } from '../../components/ui';
import { api, ApiError, authedUrl } from '../../lib/api';
import { useAuth } from '../../lib/auth';
import { clean, when } from '../../lib/format';
import { useApi } from '../../lib/useApi';

interface ReqItem {
  key: string;
  label: string;
  responsible_role: string;
  responsible_label: string;
  description: string;
  requested?: { by?: string; at?: string; to_role?: string; message?: string } | null;
}

interface CxspPlan {
  mos_ready?: boolean;
  material_date?: string | null;
  crew_date?: string | null;
  crane_date?: string | null;
  notes?: string | null;
  submitted_by?: string | null;
  submitted_at?: string | null;
}

interface PermitItem {
  name: string;
  url: string;
  size?: number;
  uploaded_by?: string | null;
  uploaded_at?: string | null;
}

interface AdminDecision {
  start_date: string;
  ehs_cleared?: boolean;
  ntp_mop_approved?: boolean;
  note?: string | null;
  permits_requested?: boolean;
  decided_by?: string | null;
  decided_at?: string | null;
}

const ACCESS_OPTIONS = [
  { key: 'CRANE', label: 'Crane' },
  { key: 'CLIMB', label: 'Climb without powered lifting' },
  { key: 'CLIMB_GIN_POLE', label: 'Climb with gin pole' },
  { key: 'MANLIFT', label: 'Manlift' },
  { key: 'STAIR_HOIST', label: 'Stair hoist' },
] as const;
type AccessMethod = typeof ACCESS_OPTIONS[number]['key'];
type ConfirmationChoice = 'PENDING' | 'YES' | 'NO';
const CONFIRMATION_OPTIONS: { key: ConfirmationChoice; label: string }[] = [
  { key: 'PENDING', label: 'Pending' }, { key: 'YES', label: 'Yes' }, { key: 'NO', label: 'No' },
];

interface CrewSummary {
  scope_run_id: string | null;
  confirmed_access_method: AccessMethod | null;
  dedicated_spotter: boolean | null;
  lift_plan_reference?: string | null;
  core_headcount: number;
  crane_headcount_before_spotter: number | null;
  peak_headcount: number | null;
  pending_reason: string | null;
  roles: { name: string; count: number | null }[];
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
  permits?: PermitItem[];
  admin_decision?: AdminDecision | null;
}

function formatDays(days: number) {
  return `${days.toLocaleString()} ${days === 1 ? 'day' : 'days'}`;
}

function CrewPlanCard({ siteId, crew, canEdit, reload }: { siteId: string; crew: CrewSummary; canEdit: boolean; reload: () => Promise<void> }) {
  const [method, setMethod] = useState<AccessMethod | null>(crew.confirmed_access_method);
  const [spotter, setSpotter] = useState(crew.dedicated_spotter);
  const [liftPlanReference, setLiftPlanReference] = useState(crew.lift_plan_reference ?? '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  useEffect(() => {
    setMethod(crew.confirmed_access_method);
    setSpotter(crew.dedicated_spotter);
    setLiftPlanReference(crew.lift_plan_reference ?? '');
  }, [crew.confirmed_access_method, crew.dedicated_spotter, crew.lift_plan_reference, crew.scope_run_id]);

  const changed = method !== crew.confirmed_access_method || spotter !== crew.dedicated_spotter
    || liftPlanReference.trim() !== (crew.lift_plan_reference ?? '');
  const spotterPending = crew.confirmed_access_method === 'CRANE' && crew.dedicated_spotter == null;
  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.post(`/scheduling/sites/${siteId}/crew-plan`, {
        access_method: method, dedicated_spotter: spotter, scope_run_id: crew.scope_run_id,
        lift_plan_reference: liftPlanReference.trim() || null,
      });
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card style={{ gap: space(3), zIndex: canEdit ? 1 : undefined }}>
      <View>
        <Text style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>Crew requirements</Text>
        <Muted>
          {`${crew.core_headcount} in the core crew${crew.crane_headcount_before_spotter == null ? '' : ` · ${crew.crane_headcount_before_spotter} during crane lifts before any spotter`}. Counts use provisional staffing templates.`}
        </Muted>
      </View>
      <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
        {crew.roles.filter(({ count }) => count != null).map(({ name, count }) => (
          <View key={name} style={{ minWidth: 116, padding: space(2), borderRadius: radius.md, backgroundColor: colors.surfaceAlt, borderWidth: 1, borderColor: colors.border }}>
            <Text style={{ fontSize: 12, color: colors.muted }}>{name}</Text>
            <Text style={{ fontSize: 14, fontWeight: '700', color: colors.text, marginTop: 2 }}>{count}</Text>
          </View>
        ))}
      </Row>
      {crew.pending_reason && !spotterPending ? <Muted>{crew.pending_reason}</Muted> : null}
      {!canEdit && crew.lift_plan_reference ? (
        <Muted>{`Lift plan reference — ${crew.lift_plan_reference}`}</Muted>
      ) : null}
      {canEdit ? (
        <View style={{ gap: space(3) }}>
          <View style={{ gap: 6, alignSelf: 'flex-start', zIndex: 2 }}>
            <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>Verified access method</Text>
            <Select<AccessMethod | 'PENDING'> value={method ?? 'PENDING'} width={260}
              options={[{ key: 'PENDING', label: 'Awaiting confirmation' }, ...ACCESS_OPTIONS]}
              onChange={(value) => {
                const next = value === 'PENDING' ? null : value;
                if (next !== method) {
                  setSpotter(null);
                  setLiftPlanReference('');
                }
                setMethod(next);
              }} />
          </View>
          {method === 'CRANE' ? (
            <View style={{ gap: space(3) }}>
              <View style={{ gap: 6 }}>
                <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>Lift plan reference</Text>
                <TextInput accessibilityLabel="Lift plan reference" style={[s.input, { maxWidth: 350 }]} value={liftPlanReference}
                  onChangeText={setLiftPlanReference} placeholder="Document number or revision" maxLength={160} />
              </View>
              <View style={{ gap: 6 }}>
                <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>Dedicated spotter in the lift plan</Text>
                <Chips value={spotter == null ? 'PENDING' : spotter ? 'YES' : 'NO'} options={CONFIRMATION_OPTIONS}
                  onChange={(value) => setSpotter(value === 'PENDING' ? null : value === 'YES')} />
              </View>
            </View>
          ) : null}
          {error ? <ErrorView error={error} /> : null}
          <View style={{ alignSelf: 'flex-start' }}>
            <Button small title={busy ? 'Saving…' : 'Save crew plan'} disabled={busy || !changed} onPress={save} />
          </View>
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
          value={value}
          onChange={(e: any) => onChange(e.target.value)}
          style={{
            height: 40, padding: '0 12px', borderRadius: 8, border: `1px solid ${colors.border}`,
            fontSize: 13.5, color: colors.text, backgroundColor: '#fff', fontFamily: 'inherit',
          }}
        />
      ) : (
        <TextInput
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

export default function SchedulingScreen() {
  const { user, can } = useAuth();
  const isSp = user?.role === 'CX_SP';
  const isAdmin = user?.role === 'ADMIN';
  const allowed = can('ADMIN', 'SCOPER', 'CX_SP');
  const schedules = useApi<SiteSchedule[]>(allowed ? '/scheduling/sites' : null);
  const [selectedSite, setSelectedSite] = useState<string | null>(null);
  const [reqModal, setReqModal] = useState<{ siteId: string; role: string; roleLabel: string; items: ReqItem[] } | null>(null);
  const [pickedKeys, setPickedKeys] = useState<string[]>([]);
  const [note, setNote] = useState('');
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<ApiError | null>(null);

  // CX_SP Scheduling Plan form state
  const [mosReady, setMosReady] = useState<'YES' | 'NO'>('NO');
  const [materialDate, setMaterialDate] = useState('');
  const [crewDate, setCrewDate] = useState('');
  const [craneDate, setCraneDate] = useState('');
  const [planNotes, setPlanNotes] = useState('');
  const [planBusy, setPlanBusy] = useState(false);
  const [planErr, setPlanErr] = useState<ApiError | null>(null);
  const [planSaved, setPlanSaved] = useState(false);
  const [permitBusy, setPermitBusy] = useState(false);

  // Admin decision state
  const [startDate, setStartDate] = useState('');
  const [ehsCleared, setEhsCleared] = useState(false);
  const [ntpApproved, setNtpApproved] = useState(false);
  const [adminNote, setAdminNote] = useState('');
  const [adminBusy, setAdminBusy] = useState(false);
  const [adminErr, setAdminErr] = useState<ApiError | null>(null);
  const [adminSaved, setAdminSaved] = useState(false);

  const list = schedules.data ?? [];
  const active = list.find((x) => x.site_id === selectedSite) ?? list[0] ?? null;
  const phases = active?.tasks.map((task) => ({
    ...task,
    duration_days: task.duration_days == null ? null : Math.ceil(task.duration_days),
  })) ?? [];
  const workingDays = phases.length > 0 && phases.every((phase) => phase.duration_days != null)
    ? phases.reduce((total, phase) => total + (phase.duration_days ?? 0), 0)
    : null;
  const weatherDays = Math.ceil(active?.duration_breakdown?.weather_days ?? 0);
  const holdDays = Math.ceil(active?.duration_breakdown?.sa_hold_days ?? 0);
  const ehsClearance = active?.requirements.find((req) => req.key === 'EHS_CLEARANCE');
  const ehsNotice = active?.ehs_alert ? (
    <Text style={{ fontSize: 13, color: active.sa_fail ? colors.danger : colors.warn, marginTop: 3 }}>{active.ehs_alert}</Text>
  ) : null;

  useEffect(() => {
    if (!active) return;
    const p = active.cxsp_plan;
    setMosReady(p?.mos_ready ? 'YES' : 'NO');
    setMaterialDate(p?.material_date ?? '');
    setCrewDate(p?.crew_date ?? '');
    setCraneDate(p?.crane_date ?? '');
    setPlanNotes(p?.notes ?? '');
    setPlanSaved(false);
    setPlanErr(null);

    const ad = active.admin_decision;
    setStartDate(ad?.start_date ?? '');
    setEhsCleared(!!ad?.ehs_cleared);
    setNtpApproved(!!ad?.ntp_mop_approved);
    setAdminNote(ad?.note ?? '');
    setAdminSaved(false);
    setAdminErr(null);
  }, [active?.site_id, active?.cxsp_plan?.submitted_at, active?.admin_decision?.decided_at]);

  const personaGroups = useMemo(() => {
    if (!active) return [];
    const byRole = new Map<string, { role: string; roleLabel: string; items: ReqItem[] }>();
    for (const req of active.requirements) {
      const g = byRole.get(req.responsible_role) ?? { role: req.responsible_role, roleLabel: req.responsible_label, items: [] };
      g.items.push(req);
      byRole.set(req.responsible_role, g);
    }
    return [...byRole.values()];
  }, [active]);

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

  const openGroupModal = (g: { role: string; roleLabel: string; items: ReqItem[] }) => {
    if (!active) return;
    setErr(null);
    setNote('');
    setPickedKeys(g.items.map((x) => x.key));
    setReqModal({ siteId: active.site_id, role: g.role, roleLabel: g.roleLabel, items: g.items });
  };

  const sendRequest = async () => {
    if (!reqModal || !pickedKeys.length) return;
    setBusy(true);
    setErr(null);
    try {
      const chosen = reqModal.items.filter((x) => pickedKeys.includes(x.key));
      await api.post(`/scheduling/sites/${reqModal.siteId}/request`, {
        key: `GROUP_${reqModal.role}`,
        keys: pickedKeys,
        label: chosen.map((x) => x.label).join('; '),
        to_role: reqModal.role,
        message: note.trim(),
      });
      setReqModal(null);
      setNote('');
      void schedules.reload();
    } catch (e) {
      setErr(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  const savePlan = async () => {
    if (!active) return;
    setPlanBusy(true);
    setPlanErr(null);
    setPlanSaved(false);
    try {
      await api.post(`/scheduling/sites/${active.site_id}/plan`, {
        mos_ready: mosReady === 'YES',
        material_date: materialDate || null,
        crew_date: crewDate || null,
        crane_date: craneDate || null,
        notes: planNotes.trim() || null,
      });
      setPlanSaved(true);
      void schedules.reload();
    } catch (e) {
      setPlanErr(e as ApiError);
    } finally {
      setPlanBusy(false);
    }
  };

  const uploadPermit = async () => {
    if (!active) return;
    const res = await DocumentPicker.getDocumentAsync({ multiple: true, copyToCacheDirectory: true });
    if (res.canceled || !res.assets?.length) return;
    setPermitBusy(true);
    setPlanErr(null);
    try {
      for (const f of res.assets) {
        const form = new FormData();
        if (Platform.OS === 'web' && (f as any).file) form.append('file', (f as any).file, f.name);
        else form.append('file', { uri: f.uri, name: f.name, type: f.mimeType ?? 'application/octet-stream' } as unknown as Blob);
        await api.upload(`/scheduling/sites/${active.site_id}/permits`, form);
      }
      void schedules.reload();
    } catch (e) {
      setPlanErr(e as ApiError);
    } finally {
      setPermitBusy(false);
    }
  };

  const saveAdminDecision = async () => {
    if (!active) return;
    setAdminBusy(true);
    setAdminErr(null);
    setAdminSaved(false);
    try {
      await api.post(`/scheduling/sites/${active.site_id}/start-date`, {
        start_date: startDate,
        ehs_cleared: ehsCleared,
        ntp_mop_approved: ntpApproved,
        note: adminNote.trim() || null,
      });
      setAdminSaved(true);
      void schedules.reload();
    } catch (e) {
      setAdminErr(e as ApiError);
    } finally {
      setAdminBusy(false);
    }
  };

  return (
    <ScrollView
      style={s.screen}
      contentContainerStyle={[s.content, { maxWidth: 1360, width: '100%', alignSelf: 'center', gap: space(4) }]}
      refreshControl={<RefreshControl refreshing={schedules.loading} onRefresh={schedules.reload} />}
    >
      <PageHeader
        title="Timeline"
        subtitle={
          isSp
            ? 'Plan the crew, confirm material and equipment availability, and upload street or hoist permits.'
            : 'Crew requirements, access and rigging, site readiness, and scheduling requests.'
        }
      />

      {schedules.error ? <ErrorView error={schedules.error} onRetry={schedules.reload} /> : null}
      {schedules.loading && !schedules.data ? <Loading rows={5} /> : null}
      {!schedules.loading && !list.length ? (
        <Card><EmptyState icon="calendar" title="No sites available" text="Create or ingest a site to view its construction schedule plan." /></Card>
      ) : null}

      {active ? (
        <>
          {list.length > 1 ? (
            <Chips
              value={active.site_id}
              onChange={setSelectedSite}
              options={list.map((x) => ({ key: x.site_id, label: x.site_name ? `${x.site_id} · ${x.site_name}` : x.site_id }))}
            />
          ) : null}

          <View style={{ flexDirection: 'row', gap: space(3), flexWrap: 'wrap' }}>
            <Stat label="Planned peak crew" value={active.crew?.peak_headcount == null ? 'Pending' : `${active.crew.peak_headcount} people`}
              icon="users" color={active.crew?.peak_headcount == null ? colors.warn : colors.accent} />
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
          {active.crew ? <CrewPlanCard key={active.site_id} siteId={active.site_id} crew={active.crew} canEdit={isAdmin || isSp} reload={schedules.reload} /> : null}

          {active.admin_decision ? (
            <Banner kind="ok" title={`Work Start Date Decided: ${active.admin_decision.start_date}`}>
              {`EH&S Clearance: ${active.admin_decision.ehs_cleared ? 'Approved' : 'Pending'} · NTP/MOP & Tower Access: ${active.admin_decision.ntp_mop_approved ? 'Approved' : 'Pending'}${isSp ? ' — Please upload Street / Hoist Permits below for this date.' : ''}${active.admin_decision.note ? ` · "${active.admin_decision.note}"` : ''}`}
            </Banner>
          ) : null}

          {isSp ? (
            <>
              {/* CX SP Calendar & Availability Form */}
              <Card style={{ gap: space(3) }}>
                <View>
                  <Text style={{ fontSize: 16, fontWeight: '700', color: colors.text }}>
                    {`${active.site_id}${active.site_name ? ` · ${active.site_name}` : ''} — Availability Calendar`}
                  </Text>
                  <Muted>{`${active.structure_type} · ${active.height_ft || 0} ft · Rigging Class ${active.rigging_class}`}</Muted>
                </View>
                {ehsNotice && ehsClearance ? (
                  <View>
                    <Text style={{ fontSize: 13, fontWeight: '600', color: colors.text }}>{ehsClearance.label}</Text>
                    <Muted>{ehsClearance.description}</Muted>
                    {ehsNotice}
                  </View>
                ) : null}

                <View style={{ gap: 6 }}>
                  <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>Material On Site (MOS)?</Text>
                  <Chips
                    value={mosReady}
                    onChange={setMosReady}
                    options={[
                      { key: 'YES', label: 'Yes — Material On Site (MOS)' },
                      { key: 'NO', label: 'No — Pending Delivery' },
                    ]}
                  />
                </View>

                <View style={{ flexDirection: 'row', gap: space(3), flexWrap: 'wrap' }}>
                  <CalendarDateInput label="Material Available / MOS Date" value={materialDate} onChange={setMaterialDate} />
                  <CalendarDateInput label="Crew Available Date" value={crewDate} onChange={setCrewDate} />
                  <CalendarDateInput label="Crane / Equipment Available Date" value={craneDate} onChange={setCraneDate} />
                </View>

                <View style={{ gap: 6 }}>
                  <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>Notes (optional)</Text>
                  <TextInput
                    style={{ borderWidth: 1, borderColor: colors.border, borderRadius: radius.md, padding: space(3), minHeight: 70, fontSize: 13.5, color: colors.text, backgroundColor: '#fff', textAlignVertical: 'top' }}
                    multiline
                    placeholder="Crew details, blackout dates, or delivery notes..."
                    placeholderTextColor="#A9B3C2"
                    value={planNotes}
                    onChangeText={setPlanNotes}
                  />
                </View>

                {planErr ? <ErrorView error={planErr} /> : null}
                {planSaved ? <Banner kind="ok" title="Scheduling plan saved">Dates and MOS status sent to Scoper & Admin.</Banner> : null}

                <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: space(2) }}>
                  {active.cxsp_plan?.submitted_at ? (
                    <Muted>{`Last updated ${when(active.cxsp_plan.submitted_at)} by ${active.cxsp_plan.submitted_by || 'cxsp'}`}</Muted>
                  ) : <View />}
                  <Button icon="send" title={planBusy ? 'Saving…' : 'Save & Send Scheduling Plan'} disabled={planBusy} onPress={savePlan} />
                </View>
              </Card>

              {/* Street / Hoist Permits Upload */}
              <Card style={{ gap: space(3) }}>
                <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: space(2) }}>
                  <View style={{ flex: 1, minWidth: 220 }}>
                    <Text style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>Street / Hoist Permits</Text>
                    <Muted>Upload approved street closure, crane lift, or hoist permits for this site.</Muted>
                  </View>
                  <Button small icon="upload" title={permitBusy ? 'Uploading…' : 'Upload Permit'} disabled={permitBusy} onPress={uploadPermit} />
                </View>
                {!(active.permits ?? []).length ? (
                  <Muted>No permits uploaded yet.</Muted>
                ) : (
                  <View style={{ gap: space(2) }}>
                    {(active.permits ?? []).map((pm, idx) => (
                      <Pressable key={`${pm.name}-${idx}`} onPress={() => Linking.openURL(authedUrl(pm.url))}
                        style={({ hovered }: any) => ({ flexDirection: 'row', alignItems: 'center', gap: 10, padding: space(2.5), borderRadius: radius.md, borderWidth: 1, borderColor: colors.border, backgroundColor: hovered ? colors.surfaceAlt : '#fff' })}>
                        <Icon name="file-text" size={15} color={colors.accent} />
                        <Text style={{ flex: 1, fontSize: 13.5, fontWeight: '600', color: colors.text }} numberOfLines={1}>{pm.name}</Text>
                        <Muted>{pm.uploaded_at ? when(pm.uploaded_at) : ''}</Muted>
                        <Icon name="external-link" size={14} color={colors.muted} />
                      </Pressable>
                    ))}
                  </View>
                )}
              </Card>
            </>
          ) : (
            <>
              {/* Admin / Scoper: CX SP Submitted Plan & Permits (when available) */}
              {(active.cxsp_plan || (active.permits ?? []).length > 0) ? (
                <Card style={{ gap: space(3) }}>
                  <View style={{ flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: space(2) }}>
                    <View>
                      <Text style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>CX SP Scheduling Plan & Permits</Text>
                      {active.cxsp_plan?.submitted_at ? (
                        <Muted>{`Submitted ${when(active.cxsp_plan.submitted_at)} by ${active.cxsp_plan.submitted_by || 'cxsp'}`}</Muted>
                      ) : null}
                    </View>
                    {active.cxsp_plan ? (
                      <Badge text={active.cxsp_plan.mos_ready ? 'MOS: Yes' : 'MOS: No'} color={active.cxsp_plan.mos_ready ? colors.ok : colors.warn} dot />
                    ) : null}
                  </View>
                  {active.cxsp_plan ? (
                    <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: space(3) }}>
                      {[
                        ['Material / MOS Date', active.cxsp_plan.material_date || '-'],
                        ['Crew Available', active.cxsp_plan.crew_date || '-'],
                        ['Crane Available', active.cxsp_plan.crane_date || '-'],
                      ].map(([k, v]) => (
                        <View key={k} style={{ minWidth: 150, padding: space(2.5), borderRadius: radius.md, backgroundColor: colors.surfaceAlt, borderWidth: 1, borderColor: colors.border }}>
                          <Text style={{ fontSize: 11.5, color: colors.muted }}>{k}</Text>
                          <Text style={{ fontSize: 14, fontWeight: '700', color: colors.text, marginTop: 2 }}>{v}</Text>
                        </View>
                      ))}
                    </View>
                  ) : null}
                  {active.cxsp_plan?.notes ? <Text style={{ fontSize: 13, color: colors.text }}>{`Notes: ${active.cxsp_plan.notes}`}</Text> : null}
                  {(active.permits ?? []).length ? (
                    <View style={{ gap: space(1.5) }}>
                      <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>Uploaded Permits</Text>
                      {(active.permits ?? []).map((pm, idx) => (
                        <Pressable key={`${pm.name}-${idx}`} onPress={() => Linking.openURL(authedUrl(pm.url))}
                          style={({ hovered }: any) => ({ flexDirection: 'row', alignItems: 'center', gap: 10, padding: space(2.5), borderRadius: radius.md, borderWidth: 1, borderColor: colors.border, backgroundColor: hovered ? colors.surfaceAlt : '#fff' })}>
                          <Icon name="file-text" size={15} color={colors.accent} />
                          <Text style={{ flex: 1, fontSize: 13.5, fontWeight: '600', color: colors.text }} numberOfLines={1}>{pm.name}</Text>
                          <Icon name="external-link" size={14} color={colors.muted} />
                        </Pressable>
                      ))}
                    </View>
                  ) : null}
                </Card>
              ) : null}

              {/* Admin: decide work start date, confirm EH&S & NTP/MOP, and request Street / Hoist Permits from CX SP */}
              {isAdmin ? (
                <Card style={{ gap: space(3) }}>
                  <View>
                    <Text style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>Admin Schedule Decision & Street / Hoist Permits</Text>
                    <Muted>Decide the work start date, confirm EH&S Clearance & NTP/MOP approval, and send a Street / Hoist Permits request to CX SP.</Muted>
                  </View>
                  <View style={{ flexDirection: 'row', gap: space(3), flexWrap: 'wrap', alignItems: 'flex-end' }}>
                    <CalendarDateInput label="Decided Work Start Date" value={startDate} onChange={setStartDate} />
                  </View>
                  <View style={{ flexDirection: 'row', gap: space(2), flexWrap: 'wrap' }}>
                    <Pressable onPress={() => setEhsCleared((v) => !v)}
                      style={{ flexDirection: 'row', alignItems: 'center', gap: 8, paddingHorizontal: space(3), paddingVertical: space(2), borderRadius: radius.md, borderWidth: 1, borderColor: ehsCleared ? colors.ok : colors.border, backgroundColor: ehsCleared ? '#ECFDF5' : '#fff' }}>
                      <Icon name={ehsCleared ? 'check-square' : 'square'} size={15} color={ehsCleared ? colors.ok : colors.muted} />
                      <Text style={{ fontSize: 13, fontWeight: '600', color: colors.text }}>EH&S Clearance obtained</Text>
                    </Pressable>
                    <Pressable onPress={() => setNtpApproved((v) => !v)}
                      style={{ flexDirection: 'row', alignItems: 'center', gap: 8, paddingHorizontal: space(3), paddingVertical: space(2), borderRadius: radius.md, borderWidth: 1, borderColor: ntpApproved ? colors.ok : colors.border, backgroundColor: ntpApproved ? '#ECFDF5' : '#fff' }}>
                      <Icon name={ntpApproved ? 'check-square' : 'square'} size={15} color={ntpApproved ? colors.ok : colors.muted} />
                      <Text style={{ fontSize: 13, fontWeight: '600', color: colors.text }}>NTP, MOP & Tower Access approved</Text>
                    </Pressable>
                  </View>
                  <TextInput
                    style={{ borderWidth: 1, borderColor: colors.border, borderRadius: radius.md, padding: space(3), minHeight: 64, fontSize: 13.5, color: colors.text, backgroundColor: '#fff', textAlignVertical: 'top' }}
                    multiline
                    placeholder="Optional note for CX SP (e.g. permit instructions for the decided start date)..."
                    placeholderTextColor="#A9B3C2"
                    value={adminNote}
                    onChangeText={setAdminNote}
                  />
                  {adminErr ? <ErrorView error={adminErr} /> : null}
                  {adminSaved ? <Banner kind="ok" title="Sent to CX SP">Work start date saved and Street / Hoist Permits request sent to CX SP.</Banner> : null}
                  <View style={{ flexDirection: 'row', justifyContent: 'flex-end' }}>
                    <Button icon="send" title={adminBusy ? 'Sending…' : 'Set Start Date & Request Street / Hoist Permits'} disabled={adminBusy || !startDate} onPress={saveAdminDecision} />
                  </View>
                </Card>
              ) : null}

              {/* Site summary */}
              <Card style={{ gap: space(3) }}>
                <View style={{ flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: space(2) }}>
                  <View>
                    <Text style={{ fontSize: 16, fontWeight: '700', color: colors.text }}>
                      {`${active.site_id}${active.site_name ? ` · ${active.site_name}` : ''}`}
                    </Text>
                    <Muted>
                      {`${active.structure_type} · ${active.height_ft || 0} ft · CX SP: ${clean(active.cx_sp) || 'Not assigned'} · ${active.new_devices} new / ${active.removed_devices} remove (~${active.estimated_load_lb} lb)`}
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
                  {weatherDays > 0 ? <Muted>{`Weather allowance · ${formatDays(weatherDays)}`}</Muted> : null}
                  {holdDays > 0 ? <Muted>{`Structural hold allowance · ${formatDays(holdDays)}`}</Muted> : null}
                  {workingDays != null && (weatherDays > 0 || holdDays > 0) ? (
                    <View style={{
                      alignSelf: 'flex-start', paddingVertical: space(1.5), paddingHorizontal: space(2.5),
                      backgroundColor: tint.info.bg, borderColor: tint.info.line, borderWidth: 1, borderRadius: radius.md,
                    }}>
                      <Text style={{ fontSize: 15, fontWeight: '700', color: tint.info.fg }}>
                        {`Total with allowances · ${formatDays(workingDays + weatherDays + holdDays)}`}
                      </Text>
                    </View>
                  ) : null}
                </View>
              </Card>

              {/* Required scheduling inputs grouped by responsible persona */}
              <Card padded={false}>
                <View style={{ padding: space(4), borderBottomWidth: 1, borderBottomColor: colors.border }}>
                  <Text style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>Required Information & Responsible Personas</Text>
                  <Muted>Send one consolidated request per responsible persona to collect missing schedule dates, permits, or crew confirmations.</Muted>
                </View>
                {personaGroups.map((g, gi) => {
                  const anySent = g.items.some((x) => !!x.requested);
                  const latestSent = g.items.map((x) => x.requested).find(Boolean);
                  return (
                    <View key={g.role} style={{ padding: space(4), borderBottomWidth: gi === personaGroups.length - 1 ? 0 : 1, borderBottomColor: colors.border, gap: space(2.5) }}>
                      <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: space(2) }}>
                        <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
                          <Badge text={g.roleLabel} color={colors.info} />
                          <Muted>{`${g.items.length} item${g.items.length === 1 ? '' : 's'}`}</Muted>
                          {latestSent ? (
                            <Text style={{ fontSize: 11.5, color: colors.ok }}>
                              {`Sent ${when(latestSent.at)} by ${latestSent.by || 'system'}`}
                            </Text>
                          ) : null}
                        </Row>
                        <Button
                          small
                          kind={anySent ? 'secondary' : 'primary'}
                          icon="send"
                          title={anySent ? `Send again to ${g.roleLabel.split(' ')[0]}` : `Send to ${g.roleLabel.split(' ')[0]}`}
                          onPress={() => openGroupModal(g)}
                        />
                      </View>
                      <View style={{ gap: space(1.5), paddingLeft: space(1) }}>
                        {g.items.map((req) => (
                          <View key={req.key} style={{ flexDirection: 'row', alignItems: 'flex-start', gap: 8 }}>
                            <Icon name={req.requested ? 'check-circle' : 'circle'} size={13} color={req.requested ? colors.ok : colors.faint} />
                            <View style={{ flex: 1 }}>
                              <Text style={{ fontSize: 13, fontWeight: '600', color: colors.text }}>{req.label}</Text>
                              <Muted>{req.description}</Muted>
                              {req.key === 'EHS_CLEARANCE' ? ehsNotice : null}
                            </View>
                          </View>
                        ))}
                      </View>
                    </View>
                  );
                })}
              </Card>
            </>
          )}
        </>
      ) : null}

      <Dialog
        open={!!reqModal}
        onClose={() => setReqModal(null)}
        title={reqModal ? `Send to ${reqModal.roleLabel}` : 'Send request'}
        width={520}
        footer={
          <>
            <Button kind="secondary" small title="Cancel" onPress={() => setReqModal(null)} />
            <Button small icon="send" title={busy ? 'Sending…' : `Send (${pickedKeys.length})`} disabled={busy || !pickedKeys.length} onPress={sendRequest} />
          </>
        }
      >
        {reqModal ? (
          <View style={{ gap: space(3) }}>
            <Text style={{ fontSize: 13.5, fontWeight: '600', color: colors.text }}>
              {`${reqModal.siteId} · Select items to include`}
            </Text>
            <View style={{ gap: 6 }}>
              {reqModal.items.map((it) => {
                const on = pickedKeys.includes(it.key);
                return (
                  <Pressable key={it.key} onPress={() => setPickedKeys((prev) => on ? prev.filter((k) => k !== it.key) : [...prev, it.key])}
                    style={{ flexDirection: 'row', alignItems: 'center', gap: 8, padding: space(2), borderRadius: radius.md, borderWidth: 1, borderColor: on ? colors.accent : colors.border, backgroundColor: on ? colors.soft : '#fff' }}>
                    <Icon name={on ? 'check-square' : 'square'} size={15} color={on ? colors.accent : colors.muted} />
                    <Text style={{ flex: 1, fontSize: 12.5, fontWeight: '600', color: colors.text }}>{it.label}</Text>
                  </Pressable>
                );
              })}
            </View>
            <TextInput
              style={{ borderWidth: 1, borderColor: colors.border, borderRadius: radius.md, padding: space(3), minHeight: 80, fontSize: 13.5, color: colors.text, backgroundColor: '#fff', textAlignVertical: 'top' }}
              multiline
              placeholder="Write message or target dates for this persona..."
              placeholderTextColor="#A9B3C2"
              value={note}
              onChangeText={setNote}
            />
            {err ? <ErrorView error={err} /> : null}
          </View>
        ) : null}
      </Dialog>
    </ScrollView>
  );
}
