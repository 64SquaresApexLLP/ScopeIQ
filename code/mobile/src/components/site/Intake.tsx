import * as DocumentPicker from 'expo-document-picker';
import React, { useState } from 'react';
import { RefreshControl, ScrollView, StyleSheet, Text, TextInput, View } from 'react-native';
import { colors, radius, space } from '../theme';
import { Badge, Button, Chips, ErrorView, Icon, IconButton, Loading, PageHeader, s } from '../ui';
import { api } from '../../lib/api';
import { appendDocumentFile } from '../../lib/documentUpload';
import { mutateApi, useApi } from '../../lib/useApi';

type Kind = 'RFDS' | 'CD' | 'MA_SA' | 'DRONE';
type IntakeRole = 'RF_ENGINEER' | 'AE_ENGINEER' | 'ADMIN';
type Status = 'NEEDS_REVIEW' | 'WAITING_FOR_SITE' | 'RETRY' | 'FILED' | 'DISCARDED';
type Intake = {
  id: string;
  owner_id: string;
  kind: Kind;
  status: Status;
  review: 'CONFIRM_SITE' | 'SITE_FIELDS' | 'REUPLOAD' | null;
  message: string;
  files: string[];
  filed_files: { name: string; folder: string; already_stored: boolean }[];
  document_ids: string[];
  filename_ids: string[];
  site_id: string | null;
  site_fields: Record<string, string | number | null>;
  field_errors: Record<string, string>;
  updated_at: string;
};

const TYPES: Record<Kind, { label: string; hint?: string }> = {
  RFDS: { label: 'RFDS' },
  CD: { label: 'Construction drawing', hint: 'Choose a PDF or DXF. ScopeIQ looks for the site ID in the drawing.' },
  MA_SA: { label: 'SA / MA report', hint: 'Choose a structural analysis or mount analysis PDF. A combined report also works.' },
  DRONE: { label: 'Drone survey', hint: 'Add the files for one survey, including the metadata JSON with its site ID.' },
};
const ROLE_TYPES: Record<IntakeRole, Kind[]> = {
  RF_ENGINEER: ['RFDS'], AE_ENGINEER: ['CD', 'MA_SA'], ADMIN: ['RFDS', 'CD', 'MA_SA', 'DRONE'],
};
const FIELDS: Record<string, string> = {
  site_name: 'Site name', city: 'City', state: 'State or province', structure_type: 'Structure type',
  height_ft: 'Structure height (ft)', latitude: 'Latitude', longitude: 'Longitude',
};
const STRUCTURES = ['Monopole', 'Self-support tower', 'Guyed tower', 'Rooftop'];
const STATUS: Record<Status, string> = {
  NEEDS_REVIEW: 'Needs review', WAITING_FOR_SITE: 'Waiting for site', RETRY: 'Retry needed', FILED: 'Filed', DISCARDED: 'Removed',
};
const PATH = '/site-intake';

function IntakeRow({ item, showOwner, refresh }: { item: Intake; showOwner: boolean; refresh: () => Promise<void> }) {
  const [siteId, setSiteId] = useState(item.site_id ?? item.document_ids[0] ?? item.filename_ids[0] ?? '');
  const [fields, setFields] = useState<Record<string, string>>(() => Object.fromEntries(
    Object.entries(item.site_fields).map(([key, value]) => [key, String(value ?? '')]),
  ));
  const [busy, setBusy] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  const path = `${PATH}/${item.id}`;
  const isReview = item.review === 'CONFIRM_SITE' || item.review === 'SITE_FIELDS';
  const isPending = item.status === 'WAITING_FOR_SITE' || item.status === 'RETRY';

  async function act(discard = false) {
    setBusy(true);
    setError(null);
    try {
      if (discard) await api.del(path);
      else await api.post<Intake>(`${path}/resolve`, isReview ? {
        site_id: siteId.trim().toUpperCase(),
        ...(item.review === 'SITE_FIELDS' ? { site_fields: fields } : {}),
      } : {});
      await refresh();
      mutateApi('/sites');
      if (!discard) mutateApi('/sharepoint/sites');
    } catch (e) {
      setError(e instanceof Error ? e : new Error(String(e)));
    } finally {
      setBusy(false);
    }
  }

  return (
    <View style={[s.card, styles.stack]}>
      <View style={s.row}>
        <Text style={s.title}>{TYPES[item.kind].label}{item.site_id ? ` · ${item.site_id}` : ''}</Text>
        <Badge text={STATUS[item.status]} color={item.status === 'FILED' ? colors.ok : colors.warn} />
      </View>
      <Text style={s.body}>{item.message}</Text>
      <Text style={s.muted}>{item.files.join(', ')}</Text>
      {showOwner ? <Text style={s.muted}>Submitted by {item.owner_id}</Text> : null}
      {item.filed_files.some((file, index) => file.name !== item.files[index]) ? (
        <Text style={s.muted}>Filed as {item.filed_files.map(file => file.name).join(', ')}</Text>
      ) : null}
      {item.status === 'NEEDS_REVIEW' && item.document_ids.length ? <Text style={s.muted}>Site ID in content · {item.document_ids.join(', ')}</Text> : null}
      {item.status === 'NEEDS_REVIEW' && item.filename_ids.length ? <Text style={s.muted}>Site ID in filenames · {item.filename_ids.join(', ')}</Text> : null}
      {item.review === 'CONFIRM_SITE' ? (
        <View style={styles.field}>
          <Text style={s.muted}>Confirm the ScopeIQ site ID</Text>
          <TextInput accessibilityLabel="ScopeIQ site ID" style={styles.input} autoCapitalize="characters"
            autoCorrect={false} placeholder="TXDA1024" value={siteId} onChangeText={setSiteId} editable={!busy} />
        </View>
      ) : null}
      {item.review === 'SITE_FIELDS' ? (
        <View style={styles.fieldGrid}>
          {Object.entries(FIELDS).map(([key, label]) => (
            <View key={key} style={[styles.field, key === 'structure_type' && styles.fullField]}>
              <Text style={s.muted}>{label}</Text>
              {key === 'structure_type' ? (
                <Chips options={STRUCTURES.map(value => ({ key: value, label: value }))} value={fields[key] ?? ''}
                  onChange={value => { if (!busy) setFields(current => ({ ...current, [key]: value })); }} />
              ) : (
                <TextInput accessibilityLabel={label} style={styles.input} value={fields[key] ?? ''} editable={!busy}
                  onChangeText={value => setFields(current => ({ ...current, [key]: value }))} />
              )}
              {item.field_errors[key] ? <Text style={styles.error}>{item.field_errors[key]}</Text> : null}
            </View>
          ))}
        </View>
      ) : null}
      {error ? <ErrorView error={error} /> : null}
      <View style={s.row}>
        {isReview || isPending ? (
          <Button disabled={busy || removing || (isReview && !/^[A-Z]{4}\d{4}$/i.test(siteId.trim()))}
            title={busy ? 'Working…' : item.review === 'SITE_FIELDS' ? 'Save site and file RFDS' : isReview ? 'Confirm site' : 'Retry filing'}
            onPress={() => void act()} small />
        ) : null}
        {item.status !== 'FILED' && item.status !== 'DISCARDED' ? (
          <Button kind="secondary" small disabled={busy} title={removing ? 'Confirm removal' : 'Remove from queue'}
            onPress={() => { if (removing) void act(true); else setRemoving(true); }} />
        ) : null}
        {removing ? <Button kind="ghost" small disabled={busy} title="Cancel" onPress={() => setRemoving(false)} /> : null}
      </View>
      {removing ? <Text style={s.muted}>Removes the staged upload. Files already filed can be managed from the site.</Text> : null}
    </View>
  );
}

export function SiteDocumentIntake({ role }: { role: IntakeRole }) {
  const kinds = ROLE_TYPES[role];
  const [kind, setKind] = useState<Kind>(kinds[0]);
  const [files, setFiles] = useState<DocumentPicker.DocumentPickerAsset[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  const [notice, setNotice] = useState('');
  const uploads = useApi<Intake[]>(PATH, { pollMs: 10000, keepPolling: items => items.some(item => item.status === 'WAITING_FOR_SITE') });
  const isRfds = kind === 'RFDS';
  const isDrone = kind === 'DRONE';
  const file = files[0];
  const hint = TYPES[kind].hint;
  const pickTitle = isRfds ? (file ? 'Change file' : 'Choose RFDS file') : isDrone ? 'Add survey files' : 'Choose file';

  async function pick() {
    setError(null);
    try {
      const result = await DocumentPicker.getDocumentAsync({ copyToCacheDirectory: true, multiple: isDrone });
      if (!result.canceled) {
        setFiles(current => {
          if (!isDrone) return result.assets;
          const byName = new Map(current.map(asset => [asset.name.toLowerCase(), asset]));
          for (const asset of result.assets) byName.set(asset.name.toLowerCase(), asset);
          return [...byName.values()];
        });
        setNotice('');
      }
    } catch (e) {
      setError(e instanceof Error ? e : new Error(String(e)));
    }
  }

  async function submit() {
    if (!file || busy) return;
    setBusy(true);
    setNotice('');
    setError(null);
    try {
      const form = new FormData();
      form.append('kind', kind);
      for (const asset of files) appendDocumentFile(form, 'files', asset);
      const result = await api.upload<Intake>(PATH, form);
      setFiles([]);
      setNotice(result.message);
      await uploads.reload(true);
      mutateApi('/sites');
      if (result.status === 'FILED') mutateApi('/sharepoint/sites');
    } catch (e) {
      setError(e instanceof Error ? e : new Error(String(e)));
    } finally {
      setBusy(false);
    }
  }

  const content = (
    <>
      <View style={[s.card, styles.stack]}>
        {kinds.length > 1 ? <Chips options={kinds.map(key => ({ key, label: TYPES[key].label }))} value={kind}
          onChange={value => { if (!busy) { setKind(value); setFiles([]); setError(null); setNotice(''); } }} /> : null}
        {hint ? <Text style={s.body}>{hint}</Text> : null}
        {isRfds && file ? (
          <View style={styles.selectedFile}>
            <Icon name="file-text" color={colors.accent} />
            <Text accessibilityLiveRegion="polite" style={[s.body, styles.fileName]}>{file.name}</Text>
            {!busy ? <IconButton icon="x" label="Clear selected RFDS" onPress={() => { setFiles([]); setError(null); }} /> : null}
          </View>
        ) : file ? <Text style={s.muted}>{files.map(asset => asset.name).join(', ')}</Text> : null}
        <View style={s.row}>
          <Button kind={isRfds && !file ? 'primary' : 'secondary'} icon="folder" title={pickTitle}
            disabled={busy} onPress={() => void pick()} />
          {!isRfds && file ? <Button kind="ghost" title={isDrone ? 'Clear files' : 'Clear file'} disabled={busy} onPress={() => setFiles([])} /> : null}
          {!isRfds || file ? (
            <Button icon="upload-cloud" title={busy ? 'Uploading and checking…' : isRfds ? 'Upload RFDS' : 'Submit upload'}
              disabled={busy || !file} onPress={() => void submit()} />
          ) : null}
        </View>
        {notice ? <Text accessibilityLiveRegion="polite" style={s.body}>{notice}</Text> : null}
        {error ? <ErrorView error={error} /> : null}
      </View>
      <Text style={[s.sectionTitle, styles.queueHeading]}>{role === 'ADMIN' ? 'Recent site uploads' : 'Your site uploads'}</Text>
      {uploads.loading && !uploads.data ? <Loading /> : null}
      {uploads.error ? <ErrorView error={uploads.error} onRetry={() => void uploads.reload()} /> : null}
      {uploads.data && !uploads.data.length ? <Text style={s.muted}>No site uploads yet.</Text> : null}
      {uploads.data?.map(item => <IntakeRow key={`${item.id}:${item.updated_at}`} item={item} showOwner={role === 'ADMIN'} refresh={() => uploads.reload(true)} />)}
    </>
  );
  if (role !== 'RF_ENGINEER') return content;
  return (
    <ScrollView style={s.screen} contentContainerStyle={[s.content, styles.content]}
      refreshControl={<RefreshControl refreshing={uploads.loading && !!uploads.data} onRefresh={() => void uploads.reload()} />}>
      <PageHeader title="Upload RFDS"
        actions={<Button kind="secondary" icon="rotate-cw" title="Refresh" onPress={() => void uploads.reload()} />} />
      {content}
    </ScrollView>
  );
}

const styles = StyleSheet.create({
  content: { maxWidth: 1000, width: '100%', alignSelf: 'center' },
  stack: { gap: space(3) },
  selectedFile: { flexDirection: 'row', alignItems: 'center', gap: space(2), padding: space(3), borderWidth: 1,
    borderColor: colors.border, borderRadius: radius.md, backgroundColor: colors.surfaceAlt },
  fileName: { flex: 1, fontWeight: '600' },
  fieldGrid: { flexDirection: 'row', flexWrap: 'wrap', gap: space(3) },
  field: { flexGrow: 1, flexBasis: 205, gap: space(1) },
  fullField: { flexBasis: '100%' },
  input: { minHeight: 40, borderWidth: 1, borderColor: colors.border, borderRadius: radius.md, paddingHorizontal: space(3), color: colors.text },
  error: { color: colors.danger },
  queueHeading: { marginTop: space(3), marginBottom: space(3) },
});
