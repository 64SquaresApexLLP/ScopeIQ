// A service provider's home: the sites assigned to its company, and where each stands. Nothing of the scoping work.
import { router } from 'expo-router';
import React from 'react';
import { Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';
import { useAuth } from '../lib/auth';
import { clean } from '../lib/format';
import { useApi } from '../lib/useApi';
import { colors, radius, shadow, space } from './theme';
import { Badge, Card, EmptyState, ErrorView, Icon, Loading, PageHeader, s } from './ui';

const PHASE: Record<string, { text: string; color: string }> = {
  PENDING: { text: 'Scope and BOM being prepared', color: colors.neutral },
  REVIEW: { text: 'Waiting for your review', color: colors.warn },
  AGREED: { text: 'Agreed, final approval to come', color: colors.info },
  APPROVED: { text: 'Approved', color: colors.ok },
};

export interface ProviderSiteSummary {
  SITE_ID: string;
  SITE_NAME?: string | null;
  ADDRESS?: string | null;
  CITY?: string | null;
  STATE?: string | null;
  STRUCTURE_TYPE?: string | null;
  HEIGHT_FT?: number | null;
  DRAWINGS_READY?: boolean;
  PHASE?: string;
}

export function ProviderSiteCard({ site, onPress, accessibilityLabel }: {
  site: ProviderSiteSummary;
  onPress?: () => void;
  accessibilityLabel?: string;
}) {
  const address = [clean(site.ADDRESS), [site.CITY, site.STATE].filter(Boolean).join(', ')].filter(Boolean).join(' · ');
  const structure = [site.STRUCTURE_TYPE, site.HEIGHT_FT ? `${site.HEIGHT_FT} ft` : null].filter(Boolean).join(' · ');
  const phase = site.PHASE ? PHASE[site.PHASE] : null;
  const details = (
    <>
      <View style={siteStyles.icon}>
        <Icon name="map-pin" size={18} color={colors.accent} />
      </View>
      <View style={{ flexGrow: 1, flexShrink: 1, flexBasis: 150, minWidth: 0 }}>
        <View style={{ flexDirection: 'row', alignItems: 'baseline', gap: space(2), flexWrap: 'wrap' }}>
          <Text style={{ fontSize: 15, fontWeight: '700', color: colors.text }}>{site.SITE_ID}</Text>
          {site.SITE_NAME ? <Text style={{ fontSize: 13.5, color: colors.muted }}>{site.SITE_NAME}</Text> : null}
        </View>
        <Text style={{ fontSize: 13, color: colors.muted, marginTop: 2 }}>
          {address || 'Location not available'}
        </Text>
        {structure ? <Text style={{ fontSize: 12.5, color: colors.faint, marginTop: 1 }}>{structure}</Text> : null}
      </View>
      {site.DRAWINGS_READY != null || site.PHASE ? (
        <View style={{ gap: 6, alignItems: 'flex-end' }}>
          {site.DRAWINGS_READY != null ? <Badge text={site.DRAWINGS_READY ? 'Drawings ready' : 'Drawings pending'}
            color={site.DRAWINGS_READY ? colors.ok : colors.neutral} dot /> : null}
          {site.PHASE ? <Badge text={phase?.text ?? 'Being prepared'} color={phase?.color ?? colors.neutral} dot /> : null}
        </View>
      ) : null}
      {onPress ? <Icon name="chevron-right" size={18} color={colors.faint} /> : null}
    </>
  );
  return onPress ? (
    <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={accessibilityLabel}
      style={({ hovered, pressed }: { hovered?: boolean; pressed: boolean }) =>
        [siteStyles.card, (hovered || pressed) && siteStyles.highlighted]}>{details}</Pressable>
  ) : <View style={siteStyles.card}>{details}</View>;
}

export function ProviderHome() {
  const { user } = useAuth();
  const sites = useApi<ProviderSiteSummary[]>('/sites');
  const open = (id: string) => router.push({ pathname: '/site/[id]', params: { id } });
  return (
    <ScrollView style={s.screen} contentContainerStyle={[s.content, { maxWidth: 1100, width: '100%', alignSelf: 'center' }]}>
      <PageHeader title="Your sites" subtitle={clean(user?.organisation) ? `Sites assigned to ${clean(user?.organisation)}` : 'Sites assigned to you'} />
      {sites.error ? <ErrorView error={sites.error} onRetry={sites.reload} /> : !sites.data ? <Loading /> : sites.data.length === 0 ? (
        <Card><EmptyState icon="map-pin" title="No sites yet" text="Sites appear here once they are assigned to your company." /></Card>
      ) : (
        <View style={{ gap: space(3) }}>
          {sites.data.map((site) => (
            <ProviderSiteCard key={site.SITE_ID} site={site} onPress={() => open(site.SITE_ID)} />
          ))}
        </View>
      )}
    </ScrollView>
  );
}

const siteStyles = StyleSheet.create({
  card: {
    backgroundColor: colors.card, borderRadius: radius.xl, borderWidth: 1, borderColor: colors.border,
    padding: space(4), flexDirection: 'row', alignItems: 'center', flexWrap: 'wrap', gap: space(3), ...shadow,
  },
  highlighted: { borderColor: colors.borderStrong },
  icon: { width: 40, height: 40, borderRadius: 10, backgroundColor: colors.soft, alignItems: 'center', justifyContent: 'center' },
});
