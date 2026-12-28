import { router, useLocalSearchParams } from 'expo-router';
import React, { useCallback, useEffect, useRef, useState } from 'react';
import { RefreshControl, ScrollView, Text, View } from 'react-native';
import { AppShell } from '../../components/NavBar';
import { BomView } from '../../components/site/BomView';
import { Discrepancies } from '../../components/site/Discrepancies';
import { Handshake } from '../../components/site/Handshake';
import type { HandshakeStage } from '../../components/site/Handshake';
import { Overview } from '../../components/site/Overview';
import { Pipeline } from '../../components/site/Pipeline';
import { pipelineWarningParams } from '../../components/site/pipeline/model';
import { ProviderBom, ProviderDrawings, ProviderReview, ProviderScope } from '../../components/site/Provider';
import { Redlines } from '../../components/site/Redlines';
import { colors, gutter, space } from '../../components/theme';
import { Badge, ErrorView, Icon, IconName, Loading, s, Tabs } from '../../components/ui';
import { useAuth } from '../../lib/auth';
import { clean } from '../../lib/format';
import { SiteDetail } from '../../lib/types';
import { mutateApi, useApi } from '../../lib/useApi';

type Tab = 'overview' | 'pipeline' | 'discrepancies' | 'redlines' | 'bom' | 'handshake' | 'drawings' | 'scope';
type TabDef = { key: Tab; label: string; icon: IconName };

const ALL_TABS: TabDef[] = [
  { key: 'overview', label: 'Overview', icon: 'info' },
  { key: 'pipeline', label: 'Pipeline', icon: 'git-commit' },
  { key: 'drawings', label: 'Drawings', icon: 'file-text' },
  { key: 'scope', label: 'Scope of work', icon: 'layers' },
  { key: 'discrepancies', label: 'Discrepancies', icon: 'alert-triangle' },
  { key: 'redlines', label: 'Redlines & RFIs', icon: 'edit-3' },
  { key: 'bom', label: 'Bill of materials', icon: 'list' },
  { key: 'handshake', label: 'Handshake & Scope', icon: 'check-circle' },
];
// A service provider is given the site, the final drawings, and from the handshake the scope of work and the BOM; none of the scoping work.
const SP_TABS: Tab[] = ['overview', 'drawings', 'scope', 'bom'];

function SiteHeader({ id, d, handshakeState }: { id: string; d: SiteDetail | null; handshakeState?: string }) {
  const site = d?.site ?? {};
  const locked = handshakeState === 'FBA_APPROVED';
  const state = locked ? 'Locked' : handshakeState ?? site.WORKFLOW_STATE;
  const where = [site.SITE_NAME, [site.CITY, site.STATE].filter(Boolean).join(', ')].filter(Boolean).join('  ·  ');
  const facts: { icon: IconName; text?: string }[] = [
    { icon: 'layers', text: site.STRUCTURE_TYPE },
    { icon: 'arrow-up', text: site.HEIGHT_FT ? `${site.HEIGHT_FT} ft` : undefined },
    { icon: 'briefcase', text: clean(site.CX_SP) },
    { icon: 'file-text', text: d && d.documents.length ? `${d.documents.length} document${d.documents.length === 1 ? '' : 's'}` : undefined },
  ].filter((f) => f.text);
  return (
    <View style={{ backgroundColor: colors.surface, paddingHorizontal: gutter, paddingTop: space(5) }}>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: space(3), flexWrap: 'wrap' }}>
        <Text accessibilityRole="header" style={[s.pageTitle, s.compactPageTitle]}>{id}</Text>
        {state ? <Badge text={state} color={locked ? colors.ok : colors.info} dot /> : null}
        {site.STREAM ? <Badge text={site.STREAM} color={colors.neutral} /> : null}
      </View>
      <Text style={[s.muted, { marginTop: 4 }]}>{where || 'No location details'}</Text>
      {facts.length ? (
        <View style={{ flexDirection: 'row', gap: space(5), marginTop: space(3), flexWrap: 'wrap' }}>
          {facts.map((f) => (
            <View key={f.icon} style={{ flexDirection: 'row', alignItems: 'center', gap: 6 }}>
              <Icon name={f.icon} size={13} color={colors.faint} />
              <Text style={{ fontSize: 12.5, color: colors.muted }}>{f.text}</Text>
            </View>
          ))}
        </View>
      ) : null}
    </View>
  );
}

export default function Site() {
  const { user } = useAuth();
  const isAe = user?.role === 'AE_ENGINEER';
  const isSp = user?.role === 'CX_SP';
  const isRf = user?.role === 'RF_ENGINEER';
  const RF_TABS: Tab[] = ['overview', 'redlines', 'bom', 'handshake'];
  const tabs: TabDef[] = isAe
    ? ALL_TABS.filter((t) => t.key === 'redlines')
    : isSp
      ? SP_TABS.map((k) => ALL_TABS.find((t) => t.key === k)!)
      : isRf
        ? RF_TABS.map((k) => ALL_TABS.find((t) => t.key === k)!)
        : ALL_TABS.filter((t) => t.key !== 'drawings' && t.key !== 'scope');
  const { id, tab: initial } = useLocalSearchParams<{ id: string; tab?: Tab }>();
  const defaultTab: Tab = isAe
    ? 'redlines'
    : isSp
      ? 'overview'
      : initial && ALL_TABS.some((t) => t.key === initial) && (!isRf || RF_TABS.includes(initial)) ? (initial as Tab) : 'overview';
  const [tab, setTab] = useState<Tab>(defaultTab);
  useEffect(() => {
    if (initial && ALL_TABS.some((t) => t.key === initial) && !isAe && (!isSp || SP_TABS.includes(initial)) && (!isRf || RF_TABS.includes(initial))) {
      setTab(initial as Tab);
    }
  }, [initial, isAe, isSp, isRf]);
  const activeTab: Tab = isAe ? 'redlines' : tab;
  const [key, setKey] = useState(0);
  const [handshakeStage, setHandshakeStage] = useState<HandshakeStage | null>(null);
  const handshakeState = activeTab === 'handshake' && handshakeStage?.siteId === id ? handshakeStage.state : undefined;
  const d = useApi<SiteDetail>(`/sites/${id}`);
  const scroll = useRef<ScrollView>(null);
  const content = useRef<View>(null);
  const scrollToWarning = useCallback((warning: View) => {
    if (!content.current) return;
    warning.measureLayout(content.current, (_, y) => {
      scroll.current?.scrollTo({ y, animated: true });
    });
  }, []);
  const openWarnings = (runId: string) => {
    router.setParams(pipelineWarningParams(runId));
    setTab('pipeline');
  };

  return (
    <AppShell crumbs={isAe ? [{ label: 'Sites', href: '/(tabs)/sites' }, { label: id }, { label: 'Redlines & RFIs' }]
      : [{ label: 'Sites', href: '/(tabs)/sites' }, { label: id }, { label: activeTab === 'pipeline' ? 'Pipeline run' : tabs.find((t) => t.key === activeTab)?.label ?? '' }]}>
      <View style={[s.screen, { flex: 1 }]}>
        <View style={{ backgroundColor: colors.surface, borderBottomWidth: 1, borderBottomColor: colors.border }}>
          <SiteHeader id={id} d={d.data} handshakeState={handshakeState} />
          {tabs.length > 1 ? <Tabs tabs={tabs} value={activeTab} onChange={setTab} style={{ paddingHorizontal: gutter, marginTop: space(4), marginBottom: space(4) }} /> : <View style={{ height: space(4) }} />}
        </View>
        <ScrollView ref={scroll}
          contentContainerStyle={[s.content, { maxWidth: activeTab === 'pipeline' ? 1640 : activeTab === 'bom' || activeTab === 'handshake' ? 1440 : 1240, width: '100%', alignSelf: 'center' }]}
          refreshControl={<RefreshControl refreshing={d.loading} onRefresh={() => { void d.reload(); setKey((k) => k + 1); }} />}
        >
          {d.error ? (
            <ErrorView error={d.error} onRetry={d.reload} />
          ) : !d.data ? (
            <Loading />
          ) : (
            <View key={`${activeTab}-${key}`} ref={content} collapsable={false}>
              {!isAe && activeTab === 'overview' && <Overview d={d.data} reload={d.reload} onOpenWarnings={openWarnings} />}
              {!isAe && !isSp && !isRf && activeTab === 'pipeline' && <Pipeline siteId={id} siteName={d.data.site?.SITE_NAME} onFinished={d.reload} scrollToWarning={scrollToWarning} onOpenTab={(t, rid) => { router.setParams({ runId: rid ?? undefined }); setTab(t); }} />}
              {!isAe && !isSp && activeTab === 'handshake' && <Handshake siteId={id} onStageChange={setHandshakeStage} />}
              {!isAe && !isSp && !isRf && activeTab === 'discrepancies' && <Discrepancies siteId={id} onGoCurrentDiscrepancies={() => { router.setParams({ runId: undefined }); mutateApi(); }} />}
              {!isSp && activeTab === 'redlines' && <Redlines siteId={id} onGoCurrentPipeline={() => { router.setParams({ runId: undefined }); mutateApi(); setTab('pipeline'); }} />}
              {!isAe && !isSp && activeTab === 'bom' && <BomView siteId={id} />}
              {isSp && activeTab === 'drawings' && <ProviderDrawings siteId={id} />}
              {isSp && activeTab === 'scope' && <ProviderScope siteId={id} />}
              {isSp && activeTab === 'bom' && <ProviderBom siteId={id} />}
              {isSp && <ProviderReview siteId={id} />}
            </View>
          )}
        </ScrollView>
      </View>
    </AppShell>
  );
}
