// Inbox: notifications for the signed-in role. Opening one marks it read and goes to the item it is about.
import { router } from 'expo-router';
import React, { useState } from 'react';
import { RefreshControl, ScrollView, Text, TextInput, View } from 'react-native';
import { colors, space } from '../../components/theme';
import { Badge, Button, Card, Chips, Dialog, EmptyState, ErrorView, IconName, ListItem, Loading, Muted, PageHeader, s } from '../../components/ui';
import { api, ApiError } from '../../lib/api';
import { useAuth } from '../../lib/auth';
import { formatDatesInText, label, when } from '../../lib/format';
import { Row as R } from '../../lib/types';
import { mutateApi, useApi } from '../../lib/useApi';

const isCertificateNotice = (n: R) => n.ENTITY_TYPE === 'SCHEDULING'
  && /^(VERIFY_CREW|QUALIFICATIONS|CERTIFICATES_SENT|CERTIFICATE_CHANGES|CERTIFICATE_REPLY):/.test(n.ENTITY_ID ?? '');

function kindOf(n: R): { text: string; color: string; icon: IconName } {
  if (n.ENTITY_TYPE === 'RFDS_SITE_CREATED') return { text: 'New site from RFDS', color: colors.info, icon: 'file-plus' };
  if (n.ENTITY_TYPE === 'SITE_READY_FOR_SCOPING') return { text: 'Ready for scoping', color: colors.ok, icon: 'check-circle' };
  if (n.ENTITY_TYPE === 'PIPELINE_RUN') {
    const failed = n.MESSAGE?.includes('FAILED');
    return { text: failed ? 'Pipeline failed' : 'Pipeline finished', color: failed ? colors.danger : n.MESSAGE?.includes('WITH_WARNINGS') ? colors.warn : colors.ok, icon: failed ? 'alert-octagon' : 'check-circle' };
  }
  if (n.ENTITY_TYPE === 'RFI') return { text: 'RFI', color: colors.info, icon: 'help-circle' };
  if (n.ENTITY_TYPE === 'REDLINE') return { text: 'Redline', color: colors.warn, icon: 'edit-3' };
  if (n.ENTITY_TYPE === 'DISCREPANCY') return { text: 'Finding', color: colors.danger, icon: 'alert-triangle' };
  if (n.ENTITY_TYPE === 'BOM_REVISION') return { text: 'BOM revision', color: colors.ok, icon: 'list' };
  if (n.ENTITY_TYPE === 'SCHEDULING_INFORMATION') return { text: 'Information request', color: colors.info, icon: 'message-square' };
  if (n.ENTITY_TYPE === 'SCHEDULING_CONVERSATION') return { text: 'Timeline message', color: colors.info, icon: 'message-square' };
  if (n.ENTITY_TYPE === 'SCHEDULING' && n.ENTITY_ID?.startsWith('HANDOFF:')) {
    return { text: 'Crew and budget finalized', color: colors.info, icon: 'calendar' };
  }
  if (isCertificateNotice(n)) {
    const event = n.ENTITY_ID.split(':')[0];
    const title = {
      CERTIFICATES_SENT: 'Crew certificates received',
      CERTIFICATE_CHANGES: 'Certificate changes requested',
      CERTIFICATE_REPLY: 'Replacement proposal received',
    } as Record<string, string>;
    return { text: title[event] ?? 'Crew qualifications', color: colors.info, icon: 'check-square' };
  }
  return { text: label(n.ENTITY_TYPE ?? 'Notice'), color: colors.neutral, icon: 'bell' };
}

function InformationRequestDialog({ requestId, onClose }: { requestId: string; onClose: () => void }) {
  const path = `/scheduling/information-requests/${requestId}`;
  const request = useApi<{ site_id: string; message: string; requested_at: string; reply?: { message: string; replied_at: string } | null }>(path);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const submit = async () => {
    if (!request.data || !message.trim() || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.post(`${path}/reply`, { message: message.trim() });
      setMessage('');
      mutateApi('/scheduling/sites');
      await request.reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open onClose={onClose} title="Scheduling Information Request" footer={
      <>
        <Button small kind="secondary" title="Close" onPress={onClose} />
        {request.data ? <Button small icon="send" title={busy ? 'Sending…' : 'Send Reply'} disabled={busy || !message.trim()} onPress={submit} /> : null}
      </>
    }>
      {request.error ? <ErrorView error={request.error} onRetry={request.reload} /> : null}
      {request.loading && !request.data ? <Loading rows={2} /> : null}
      {request.data ? (
        <View style={{ gap: space(2) }}>
          <Muted>{`${request.data.site_id} · ${when(request.data.requested_at)}`}</Muted>
          <Text style={{ color: colors.text }}>{request.data.message}</Text>
          {request.data.reply ? <Muted>{`Your reply · ${request.data.reply.message}`}</Muted> : null}
          <TextInput style={[s.input, { minHeight: 72, textAlignVertical: 'top' }]} multiline value={message}
            onChangeText={setMessage} maxLength={1000} editable={!busy} accessibilityLabel="Requested information"
            placeholder="Enter the requested information" />
          {error ? <ErrorView error={error} /> : null}
        </View>
      ) : null}
    </Dialog>
  );
}

export default function Inbox() {
  const { user } = useAuth();
  const [unread, setUnread] = useState<'unread' | 'all'>('unread');
  const [informationRequestId, setInformationRequestId] = useState<string | null>(null);
  const limited = user?.role === 'CX_SP' || user?.role === 'AE_ENGINEER';      // these roles see their site page only, never the scoping screens
  const watchInbox = user?.role === 'ADMIN' || user?.role === 'AE_ENGINEER' || user?.role === 'SCOPER';
  const inbox = useApi<R[]>(`/workflow/inbox?unread_only=${unread === 'unread'}`, watchInbox
    ? { pollMs: 15_000, keepPolling: () => true }
    : undefined);
  const open = async (n: R) => {
    if (!n.READ_AT) {
      await api.post(`/workflow/inbox/${n.NOTIFICATION_ID}/read`).catch(() => undefined);
      mutateApi('/workflow/inbox');
    }
    if (n.ENTITY_TYPE === 'RFDS_SITE_CREATED' && n.SITE_ID) {
      router.push({ pathname: '/upload/[siteId]', params: { siteId: n.SITE_ID } });
      return;
    }
    if (n.ENTITY_TYPE === 'SITE_READY_FOR_SCOPING' && n.SITE_ID) {
      router.push({ pathname: '/site/[id]', params: { id: n.SITE_ID, tab: 'overview' } });
      return;
    }
    const rfiOrRedline = n.ENTITY_TYPE === 'RFI' || n.ENTITY_TYPE === 'REDLINE';
    const section = n.ENTITY_TYPE === 'RFI' ? 'RFIS' : 'REDLINES';
    if (n.ENTITY_TYPE === 'SCHEDULING_INFORMATION' && n.ENTITY_ID) {
      setInformationRequestId(n.ENTITY_ID);
      void inbox.reload();
      return;
    }
    if (n.ENTITY_TYPE === 'SCHEDULING' || n.ENTITY_TYPE === 'SCHEDULING_CONVERSATION') {
      const conversation = n.ENTITY_TYPE === 'SCHEDULING_CONVERSATION' ? n.ENTITY_ID?.split(':')[0] : undefined;
      router.push({
        pathname: '/(tabs)/scheduling',
        params: { siteId: n.SITE_ID, conversation, ...(isCertificateNotice(n) ? { certificates: '1' } : {}) },
      });
      void inbox.reload();
      return;
    }
    if (limited) {
      if (n.ENTITY_TYPE === 'RFI' && user?.role === 'CX_SP') {
        router.push({ pathname: '/rfis', params: { section: 'RFIS', ...(n.ENTITY_ID ? { itemId: n.ENTITY_ID } : {}) } });
      }
      else if (n.SITE_ID) {
        router.push({
          pathname: '/site/[id]',
          params: {
            id: n.SITE_ID,
            ...(user?.role === 'AE_ENGINEER'
              ? { tab: 'redlines', ...(rfiOrRedline && n.ENTITY_ID ? { section, itemId: n.ENTITY_ID } : {}) }
              : n.ENTITY_TYPE === 'BOM_REVISION'
                ? { tab: 'bom' }
                : n.ENTITY_TYPE === 'SITE_SCOPING'
                  ? { tab: 'scope' }
                  : {}),
          },
        });
      }
    }
    else if (n.ENTITY_TYPE === 'DISCREPANCY') router.push({ pathname: '/discrepancy/[id]', params: { id: n.ENTITY_ID } });
    else if ((n.ENTITY_TYPE === 'BOM_REVISION' || n.ENTITY_TYPE === 'SITE_SCOPING') && n.SITE_ID) {
      router.push({ pathname: '/site/[id]', params: { id: n.SITE_ID, tab: 'handshake' } });
    }
    else if (n.ENTITY_TYPE === 'BOM_REVISION') router.push({ pathname: '/bom/[revId]', params: { revId: n.ENTITY_ID } });
    else if (n.ENTITY_TYPE === 'PIPELINE_RUN' && n.SITE_ID) {
      router.push({ pathname: '/site/[id]', params: { id: n.SITE_ID, tab: 'pipeline', ...(n.ENTITY_ID ? { runId: n.ENTITY_ID } : {}) } });
    }
    else if (n.SITE_ID && rfiOrRedline) {
      router.push({ pathname: '/site/[id]', params: { id: n.SITE_ID, tab: 'redlines', section, ...(n.ENTITY_ID ? { itemId: n.ENTITY_ID } : {}) } });
    }
    else if (n.ENTITY_TYPE === 'RFI') {
      router.push({ pathname: '/rfis', params: { section: 'RFIS', ...(n.ENTITY_ID ? { itemId: n.ENTITY_ID } : {}) } });
    }
    else if (n.SITE_ID) router.push({ pathname: '/site/[id]', params: { id: n.SITE_ID } });
    void inbox.reload();
  };
  const markAll = async () => {
    await Promise.all((inbox.data ?? []).filter((n) => !n.READ_AT).map((n) => api.post(`/workflow/inbox/${n.NOTIFICATION_ID}/read`)));
    mutateApi('/workflow/inbox');
    void inbox.reload();
  };
  const list = inbox.data ?? [];
  return (
    <ScrollView style={s.screen} contentContainerStyle={[s.content, { maxWidth: 1100, width: '100%', alignSelf: 'center' }]} refreshControl={<RefreshControl refreshing={inbox.loading} onRefresh={inbox.reload} />}>
      <PageHeader title="Inbox" subtitle="Site handoffs, pipeline results, findings, redlines and RFIs for your role."
        actions={unread === 'unread' && list.length ? <Button small kind="secondary" icon="check" title="Mark all as read" onPress={markAll} /> : undefined} />
      <View style={{ marginBottom: space(3) }}>
        <Chips value={unread} onChange={setUnread} options={[{ key: 'unread', label: 'Unread', count: unread === 'unread' ? list.length : undefined }, { key: 'all', label: 'All' }]} />
      </View>
      {inbox.error ? <ErrorView error={inbox.error} onRetry={inbox.reload} /> : null}
      {inbox.loading && !inbox.data ? <Loading rows={5} /> : (
        <Card padded={false} style={{ overflow: 'hidden' }}>
          {!list.length ? <EmptyState icon="inbox" title={unread === 'unread' ? 'You are all caught up' : 'No notifications'} text="New notifications for your role appear here." /> : list.map((n, i) => {
            const k = kindOf(n);
            const isReady = n.ENTITY_TYPE === 'SITE_READY_FOR_SCOPING';
            const action = isReady ? 'Review documents' : n.ENTITY_TYPE === 'RFDS_SITE_CREATED' ? 'Upload drawings and reports' : null;
            return (
              <ListItem key={n.NOTIFICATION_ID} icon={k.icon} iconColor={k.color} dim={!!n.READ_AT} last={i === list.length - 1} onPress={() => open(n)}
                title={<View style={{ flexDirection: 'row', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
                  <Badge text={k.text} color={k.color} />
                  {n.SITE_ID ? <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.accent }}>{n.SITE_ID}</Text> : null}
                  {!n.READ_AT ? <View style={{ width: 7, height: 7, borderRadius: 4, backgroundColor: colors.accent }} /> : null}
                </View>}
                subtitle={isReady ? <Text style={s.body}>{n.MESSAGE}</Text> : n.MESSAGE ? formatDatesInText(n.MESSAGE) : undefined}
                meta={action ? <Muted>{action} · {when(n.CREATED_AT)}</Muted> : when(n.CREATED_AT)} />
            );
          })}
        </Card>
      )}
      {informationRequestId ? <InformationRequestDialog key={informationRequestId} requestId={informationRequestId}
        onClose={() => setInformationRequestId(null)} /> : null}
    </ScrollView>
  );
}
