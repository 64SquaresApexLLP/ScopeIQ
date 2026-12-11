// Discrepancy workbench: what was expected vs found, which document governs, the evidence, then
// confirm / dismiss / redline / RFI / adjust BOM with a reason code. History and comments are audited.
import { router, Stack, useLocalSearchParams } from 'expo-router';
import React, { useState } from 'react';
import { Image, RefreshControl, ScrollView, Text, TextInput, View, useWindowDimensions } from 'react-native';
import { AppShell } from '../../components/NavBar';
import { ActionPill, CompareStrip, eventLabel, FAMILY, fixOf, Panel, RuleCode, sevOf, WhereChip } from '../../components/site/FindingView';
import { colors, font, radius, space } from '../../components/theme';
import { Badge, Banner, Button, Card, ErrorView, Icon, KV, Loading, Muted, Row, s, Section, Title } from '../../components/ui';
import { WorkflowActions } from '../../components/WorkflowActions';
import { api, ApiError } from '../../lib/api';
import { useAuth } from '../../lib/auth';
import { show, when } from '../../lib/format';
import { Row as R, WorkflowAction } from '../../lib/types';
import { useApi } from '../../lib/useApi';

export default function Discrepancy() {
  const { id } = useLocalSearchParams<{ id: string }>();
  const { width } = useWindowDimensions();
  const wide = width >= 960;
  const d = useApi<R & { ACTIONS: WorkflowAction[]; HISTORY: R[]; COMMENTS: R[]; REDLINES: R[]; EVIDENCE_URLS: string[] }>(`/discrepancies/${id}`);
  const { can } = useAuth();
  const [text, setText] = useState('');
  const [err, setErr] = useState<ApiError | null>(null);
  const [openingRfi, setOpeningRfi] = useState(false);
  const [rfiMessage, setRfiMessage] = useState('');

  const post = async (path: string, body: unknown) => {
    setErr(null);
    try {
      await api.post(path, body);
      await d.reload();
    } catch (e) {
      setErr(e as ApiError);
    }
  };

  if (d.error) {
    return (
      <AppShell insetTop={false} crumbs={[{ label: 'Sites', href: '/(tabs)/sites' }, { label: 'Discrepancy' }]}>
        <View style={[s.screen, { flex: 1 }]}>
          <View style={[s.content, { maxWidth: 1240, width: '100%', alignSelf: 'center' }]}>
            <ErrorView error={d.error} onRetry={d.reload} />
          </View>
        </View>
      </AppShell>
    );
  }
  if (!d.data) {
    return (
      <AppShell insetTop={false} crumbs={[{ label: 'Sites', href: '/(tabs)/sites' }, { label: 'Discrepancy' }]}>
        <View style={[s.screen, { flex: 1 }]}>
          <Loading />
        </View>
      </AppShell>
    );
  }

  const x = d.data;
  const sev = sevOf(x);
  const found = Array.isArray(x.FOUND?.v) && x.FOUND.v.length > 0 && typeof x.FOUND.v[0] === 'object' && x.FOUND.v[0] !== null && 'field' in x.FOUND.v[0] ? (x.FOUND.v as R[]) : null;
  const isRedlineRemoved = x.AE_STATUS === 'REDLINE_REMOVED' || x.STATUS === 'CLOSED' || (x.STATUS === 'RESOLVED' && !x.REDLINE_PENDING_REMOVAL);
  const isAeRevised = !isRedlineRemoved && (x.AE_STATUS === 'IMPROVED_REV_RECEIVED' || x.REASON_CODE === 'RC-AE-REVISED' || x.REDLINE_PENDING_REMOVAL);
  const isSentToAe = !isRedlineRemoved && !isAeRevised && (x.AE_STATUS === 'SENT_TO_AE' || x.STATUS === 'REDLINED');
  const revLabel = x.AE_REVISION_LABEL || 'REV 2';

  const openLinkedRfi = async () => {
    setOpeningRfi(true);
    setErr(null);
    setRfiMessage('');
    try {
      const rfis = await api.get<R[]>(`/rfis?site_id=${encodeURIComponent(x.SITE_ID)}`);
      const linked = rfis.filter((rfi) => Array.isArray(rfi.DISC_IDS) && rfi.DISC_IDS.includes(x.DISC_ID));
      const rfi = linked.find((row) => row.STATUS === 'DRAFT') ?? linked[0];
      if (!rfi) {
        setRfiMessage('No RFI is linked to this discrepancy.');
        return;
      }
      router.push({ pathname: '/site/[id]', params: { id: x.SITE_ID, tab: 'redlines', section: 'RFIS', itemId: rfi.RFI_ID } });
    } catch (e) {
      setErr(e as ApiError);
    } finally {
      setOpeningRfi(false);
    }
  };

  const crumbs = [
    { label: 'Sites', href: '/(tabs)/sites' },
    { label: x.SITE_ID, href: `/site/${x.SITE_ID}?tab=discrepancies` },
    { label: 'Discrepancies', href: `/site/${x.SITE_ID}?tab=discrepancies` },
    { label: x.RULE_ID || id },
  ];

  return (
    <AppShell insetTop={false} crumbs={crumbs}>
      <Stack.Screen options={{ title: `${x.SITE_ID} ${x.RULE_ID}` }} />
      <View style={[s.screen, { flex: 1 }]}>
        {/* Header band matching site/[id].tsx */}
        <View style={{ backgroundColor: '#fff', borderBottomWidth: 1, borderBottomColor: colors.border, paddingHorizontal: space(6), paddingVertical: space(5) }}>
          <View style={{ maxWidth: 1240, width: '100%', alignSelf: 'center', gap: space(2.5) }}>
            <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: space(2) }}>
              <View style={{ flexDirection: 'row', alignItems: 'center', flexWrap: 'wrap', gap: space(2) }}>
                {isRedlineRemoved ? (
                  <Badge text="RESOLVED" color={colors.ok} dot />
                ) : (
                  <Badge text={`${sev.label} severity`} color={sev.color} dot />
                )}
                {isRedlineRemoved ? (
                  <Badge text={`${revLabel} UPDATED`} color={colors.ok} />
                ) : isAeRevised ? (
                  <Badge text={`${revLabel} RECEIVED`} color={colors.ok} />
                ) : isSentToAe ? (
                  <Badge text="SENT TO A&E" color={colors.info} />
                ) : (
                  <Badge text={x.STATUS} />
                )}
                <RuleCode code={x.RULE_ID} />
                <Text style={{ fontSize: 12.5, color: colors.muted }}>{FAMILY[x.FAMILY] ?? x.FAMILY}</Text>
              </View>
              <Button small kind="secondary" icon="arrow-left" title="Back to site" onPress={() => router.push({ pathname: '/site/[id]', params: { id: x.SITE_ID, tab: 'discrepancies' } })} />
            </View>
            <Text style={{ fontSize: 22, fontWeight: '600', color: colors.text, letterSpacing: -0.3, lineHeight: 28 }}>{x.TITLE}</Text>
            <View style={{ flexDirection: 'row', alignItems: 'center', flexWrap: 'wrap', gap: space(4) }}>
              <WhereChip x={x} />
              <Text style={{ fontSize: 12, color: colors.faint, fontFamily: font.mono }}>{x.DISC_ID}</Text>
              {x.RUN_ID ? (
                <Text style={{ fontSize: 12, color: colors.muted, fontFamily: font.mono }}>
                  {`${x.RUN_ID}${x.RUN_BY ? ` · by ${x.RUN_BY}${x.RUN_BY_NAME ? ` (${x.RUN_BY_NAME})` : ''}` : ''}${x.RUN_STARTED_AT ? ` · ${when(x.RUN_STARTED_AT)}` : ''}`}
                </Text>
              ) : null}
            </View>
          </View>
        </View>

        <ScrollView
          contentContainerStyle={[s.content, { maxWidth: 1240, width: '100%', alignSelf: 'center' }]}
          refreshControl={<RefreshControl refreshing={d.loading} onRefresh={d.reload} />}
        >
          {isRedlineRemoved ? (
            <Banner kind="ok" icon="check-circle" title={`Resolved in ${revLabel} · Redline updated & removed`}>
              {`A&E updated the CD drawing (${revLabel}) matching measured values. The redline markup has been verified and removed.`}
            </Banner>
          ) : null}

          {isAeRevised ? (
            <Banner
              kind="ok"
              icon="check-circle"
              title={`Improved version (${revLabel}) received from A&E`}
              action={can('SCOPER', 'REVIEWER', 'ADMIN') ? (
                <Button small title="Remove redline & Close" onPress={() => post(`/discrepancies/${id}/remove-redline`, {})} />
              ) : undefined}
            >
              {`A&E updated the CD drawing (${revLabel}) matching measured values. This discrepancy will remain visible in the Discrepancies list until you verify and remove the redline.`}
            </Banner>
          ) : null}

          {isSentToAe && !isAeRevised ? (
            <Banner
              kind="info"
              icon="send"
              title="Sent to A&E · In review for revised CD"
              action={can('AE_ENGINEER', 'ADMIN') ? (
                <Button small title="Send improved REV 2" onPress={() => post(`/discrepancies/${id}/submit-ae-revision`, { revision: 'REV 2', comment: 'Improved CD revision incorporating drone measurements' })} />
              ) : undefined}
            >
              Waiting for the A&E engineer to submit the revised drawing.
            </Banner>
          ) : null}

          <View style={{ flexDirection: wide ? 'row' : 'column', gap: space(4), alignItems: 'flex-start' }}>
            {/* Main column */}
            <View style={{ flex: 2, minWidth: 0, width: '100%' }}>
              <Panel icon="search" title="What we found">
                <CompareStrip x={x} large />
                {x.DESCRIPTION ? <Text style={{ fontSize: 13.5, lineHeight: 21, color: colors.text, marginTop: space(3) }}>{x.DESCRIPTION}</Text> : null}
                {found ? (
                  <View style={{ marginTop: space(3) }}>
                    <Muted style={{ marginBottom: space(1) }}>Values to review</Muted>
                    {found.map((f, i) => <KV key={i} k={String(f.field ?? i)} v={`${show(f.value)}  (${Math.round(Number(f.confidence ?? 0) * 100)}%${f.page ? `, ${f.page}` : ''})`} />)}
                  </View>
                ) : null}
              </Panel>

              <Panel icon="check-circle" title="What to do next">
                <View style={{ flexDirection: 'row', alignItems: 'center', flexWrap: 'wrap', gap: space(2) }}>
                  <ActionPill x={x} />
                  {fixOf(x) ? <Text style={{ fontSize: 13, color: colors.muted }}>{`Fix in ${fixOf(x)}`}</Text> : null}
                </View>
                <View style={{ marginTop: space(2) }}>
                  {x.BOM_IMPACT && !/^none/i.test(x.BOM_IMPACT) ? <KV k="BOM impact" v={x.BOM_IMPACT} /> : null}
                  {x.GOVERNING ? <KV k="Governing source" v={x.GOVERNING} /> : null}
                  {x.REASON_CODE ? <KV k="Reason code" v={x.REASON_CODE} /> : null}
                  {x.ASSIGNED_TO ? <KV k="Assigned to" v={x.ASSIGNED_TO} /> : null}
                </View>
              </Panel>

              <Panel icon="layers" title="Sources compared">
                <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: space(2) }}>
                  {(x.SOURCES ?? []).map((src: string) => (
                    <View key={src} style={{ flexDirection: 'row', alignItems: 'center', gap: 6, backgroundColor: colors.surfaceAlt, borderRadius: radius.md, paddingHorizontal: 10, paddingVertical: 6, borderWidth: 1, borderColor: colors.border }}>
                      <Icon name="file-text" size={13} color={colors.muted} />
                      <Text style={{ fontSize: 12, fontWeight: '600', color: colors.text }}>{src}</Text>
                    </View>
                  ))}
                </View>
                {x.CONFIDENCE != null ? <Muted style={{ marginTop: space(2) }}>{`Confidence ${Math.round(x.CONFIDENCE * 100)}%`}</Muted> : null}
              </Panel>

              {x.EVIDENCE_URLS?.length ? (
                <Section title="Evidence">
                  <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: space(2.5) }}>
                    {x.EVIDENCE_URLS.map((u) => (
                      <Image key={u} source={{ uri: api.fileUrl(u) }} style={{ width: '48%', aspectRatio: 16 / 9, borderRadius: radius.lg, borderWidth: 1, borderColor: colors.border }} />
                    ))}
                  </View>
                </Section>
              ) : null}

              {x.REDLINES?.length ? (
                <Section title="Redlines">
                  {x.REDLINES.map((r) => (
                    <Card key={r.REDLINE_ID} onPress={() => router.push({ pathname: '/site/[id]', params: { id: x.SITE_ID, tab: 'redlines' } })}>
                      <Row style={{ justifyContent: 'space-between' }}><Title>{`${r.DOC_TYPE} sheet ${r.SHEET}`}</Title><Badge text={r.STATUS} /></Row>
                      <Muted style={{ marginTop: 4 }}>{r.MARKUP}</Muted>
                    </Card>
                  ))}
                </Section>
              ) : null}
            </View>

            {/* Side column: actions, comments, history */}
            <View style={{ flex: 1, minWidth: wide ? 320 : undefined, width: '100%' }}>
              <Section title="Actions">
                <Card>
                  <WorkflowActions actions={x.ACTIONS} endpoint={`/discrepancies/${id}/transition`} entity="DISCREPANCY"
                    onDone={(action) => {
                      void d.reload();
                      if (action === 'RAISE_RFI') void openLinkedRfi();
                    }} />
                  {x.STATUS === 'RFI_RAISED' && can('SCOPER', 'REVIEWER', 'ADMIN') ? (
                    <View style={{ marginTop: space(2) }}>
                      <Button small kind="secondary" iconRight="arrow-right" title={openingRfi ? 'Opening RFI…' : 'Open linked RFI'}
                        disabled={openingRfi} onPress={openLinkedRfi} />
                    </View>
                  ) : null}
                  {!isSentToAe && !isAeRevised && x.STATUS !== 'CLOSED' && can('SCOPER', 'REVIEWER', 'ADMIN') ? (
                    <View style={{ marginTop: space(2) }}>
                      <Button small title="Send to A&E for drawing revision" onPress={() => post(`/discrepancies/${id}/send-to-ae`, {})} />
                    </View>
                  ) : null}
                  {rfiMessage ? <Muted style={{ marginTop: space(2) }}>{rfiMessage}</Muted> : null}
                  {err ? <View style={{ marginTop: space(2) }}><ErrorView error={err} /></View> : null}
                </Card>
              </Section>

              <Section title="Comments">
                {x.COMMENTS.map((c) => (
                  <Card key={c.COMMENT_ID}>
                    <Muted style={{ fontSize: 11.5 }}>{`${c.USER_ID} · ${when(c.CREATED_AT)}`}</Muted>
                    <Text style={{ fontSize: 13, color: colors.text, marginTop: 4, lineHeight: 19 }}>{c.COMMENT_TEXT}</Text>
                  </Card>
                ))}
                <Card>
                  <TextInput style={[s.input, { minHeight: 68, textAlignVertical: 'top' }]} multiline placeholder="Add a comment..." placeholderTextColor={colors.faint} value={text} onChangeText={setText} />
                  <View style={{ marginTop: space(2), alignItems: 'flex-start' }}>
                    <Button small title="Add comment" disabled={!text.trim()} onPress={async () => { await post(`/discrepancies/${id}/comments`, { text }); setText(''); }} />
                  </View>
                </Card>
              </Section>

              <Section title="History">
                <Card>
                  {x.HISTORY && x.HISTORY.length ? (
                    x.HISTORY.map((h, i) => (
                      <KV
                        key={h.EVENT_ID || i}
                        k={when(h.EVENT_TS)}
                        v={`${eventLabel(h, revLabel)}${h.COMMENT ? ` · "${h.COMMENT}"` : ''}`}
                      />
                    ))
                  ) : (
                    <Muted>No actions yet</Muted>
                  )}
                </Card>
              </Section>
            </View>
          </View>
        </ScrollView>
      </View>
    </AppShell>
  );
}
