import * as DocumentPicker from 'expo-document-picker';
import React, { useState } from 'react';
import { Linking, ScrollView, Text, TextInput, View } from 'react-native';
import { CalendarDateInput } from '../../components/CalendarDateInput';
import { certificateStatus, crewDirectoryPath } from '../../components/scheduling/CrewDirectoryPicker';
import type { DirectoryData, DirectoryMember } from '../../components/scheduling/CrewDirectoryPicker';
import { colors, space } from '../../components/theme';
import { Badge, Button, Card, Chips, Dialog, EmptyState, ErrorView, Loading, Muted, PageHeader, Row, s } from '../../components/ui';
import { api, ApiError, authedUrl } from '../../lib/api';
import { useAuth } from '../../lib/auth';
import { appendDocumentFile } from '../../lib/documentUpload';
import { formatDate, toIsoDate } from '../../lib/format';
import { useApi } from '../../lib/useApi';

type CertificateFilter = 'all' | 'missing' | 'soon' | 'expired';
type ExpiryDraft = { date: string; nonExpiring: boolean };

function MemberEditor({ member, roles, close, refresh, saved }: {
  member?: DirectoryMember; roles: string[]; close: () => void; refresh: () => Promise<void>;
  saved: (certificateMember?: DirectoryMember) => void;
}) {
  const [name, setName] = useState(member?.name ?? '');
  const [selected, setSelected] = useState(member?.roles ?? []);
  const [active, setActive] = useState(member?.active ?? true);
  const [expiryDrafts, setExpiryDrafts] = useState<Record<string, ExpiryDraft>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const validExpiryDates = Object.values(expiryDrafts).every(({ date, nonExpiring }) => nonExpiring || !date.trim() || !!toIsoDate(date));
  const canSave = !busy && !!name.trim() && selected.length > 0 && validExpiryDates;
  const saveLabel = member ? 'Save changes' : 'Save crew member';
  const save = async (addCertificate = false) => {
    if (!canSave) return;
    setBusy(true);
    setError(null);
    try {
      const payload = { name: name.trim(), roles: selected, active };
      if (member) {
        if (payload.name !== member.name || active !== member.active || selected.length !== member.roles.length
          || selected.some((role) => !member.roles.includes(role))) {
          await api.patch(`${crewDirectoryPath}/members/${member.id}`, payload);
        }
        for (const certificate of member.certificates) {
          const draft = expiryDrafts[certificate.id];
          if (!draft) continue;
          const expiresOn = draft.nonExpiring ? null : toIsoDate(draft.date);
          if (expiresOn === (certificate.expires_on ?? null) && draft.nonExpiring === certificate.non_expiring) continue;
          await api.patch(`${certificate.url}/expiry`, { expires_on: expiresOn, non_expiring: draft.nonExpiring });
        }
        saved();
      } else {
        const created = await api.post<DirectoryMember>(crewDirectoryPath, payload);
        saved(addCertificate ? created : undefined);
      }
    } catch (err) {
      setError(err as ApiError);
      if (member) await refresh();
    }
    finally { setBusy(false); }
  };

  return <Dialog open title={member ? 'Edit crew member' : 'Add crew member'} onClose={() => { if (!busy) close(); }}
    footer={<>
      <Button title={busy ? 'Saving…' : saveLabel} kind={member ? 'primary' : 'secondary'} disabled={!canSave} onPress={() => save()} />
      {!member ? <Button title="Save and add certificate" disabled={!canSave} onPress={() => save(true)} /> : null}
    </>}>
    <TextInput style={s.input} value={name} onChangeText={setName} placeholder="Crew member name" accessibilityLabel="Crew member name" maxLength={120} editable={!busy} />
    <Text style={s.title}>Work roles</Text>
    <Row style={{ flexWrap: 'wrap', gap: space(2) }}>
      {roles.map((role) => <Button key={role} small kind={selected.includes(role) ? 'primary' : 'secondary'} title={role}
        disabled={busy} onPress={() => setSelected((previous) => previous.includes(role) ? previous.filter((item) => item !== role) : [...previous, role])} />)}
    </Row>
    {member ? <Chips options={[{key: 'active', label: 'Active'}, {key: 'inactive', label: 'Inactive'}]}
      value={active ? 'active' : 'inactive'} onChange={(value) => { if (!busy) setActive(value === 'active'); }} /> : null}
    {member?.certificates.length ? <>
      <Text style={s.title}>Certificate expiry</Text>
      {member.certificates.map((certificate) => {
        const draft = expiryDrafts[certificate.id] ?? {
          date: formatDate(certificate.expires_on) ?? '', nonExpiring: certificate.non_expiring,
        };
        const changeExpiry = (next: ExpiryDraft) => setExpiryDrafts((previous) => ({ ...previous, [certificate.id]: next }));
        return <Row key={certificate.id} style={{ alignItems: 'flex-end' }}>
          <CalendarDateInput label={`Expiry date for ${certificate.name}`} value={draft.date}
            onChange={(date) => changeExpiry({ ...draft, date })} disabled={busy || draft.nonExpiring} />
          <Button small kind={draft.nonExpiring ? 'primary' : 'secondary'} title="No expiry" disabled={busy}
            onPress={() => changeExpiry({ ...draft, nonExpiring: !draft.nonExpiring })} />
        </Row>;
      })}
      <Muted>Leave a date blank if expiry is unknown.</Muted>
    </> : null}
    {error ? <ErrorView error={error} /> : null}
  </Dialog>;
}

function CertificateEditor({ member, close, saved }: {
  member: DirectoryMember; close: () => void; saved: () => void;
}) {
  const [file, setFile] = useState<DocumentPicker.DocumentPickerAsset>();
  const [name, setName] = useState('');
  const [expiry, setExpiry] = useState('');
  const [nonExpiring, setNonExpiring] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Error | null>(null);
  const expires = nonExpiring ? null : toIsoDate(expiry);
  const canSave = !busy && !!file && !!name.trim() && (nonExpiring || !expiry.trim() || !!expires);
  const pick = async () => {
    setError(null);
    try {
      const result = await DocumentPicker.getDocumentAsync({ copyToCacheDirectory: true });
      if (!result.canceled) {
        setFile(result.assets[0]);
        setName(result.assets[0].name.slice(0, 160));
      }
    } catch (err) { setError(err as Error); }
  };
  const save = async () => {
    if (!canSave || !file) return;
    setBusy(true);
    setError(null);
    try {
      const form = new FormData();
      appendDocumentFile(form, 'file', file);
      form.append('name', name.trim());
      if (expires) form.append('expires_on', expires);
      form.append('non_expiring', String(nonExpiring));
      await api.upload(`${crewDirectoryPath}/members/${member.id}/certificates`, form);
      saved();
    } catch (err) { setError(err as Error); }
    finally { setBusy(false); }
  };

  return <Dialog open title={`Add certificate for ${member.name}`} onClose={() => { if (!busy) close(); }}
    footer={<Button title={busy ? 'Saving…' : 'Save certificate'} disabled={!canSave} onPress={save} />}>
    <Button small kind="secondary" icon="upload" title={file?.name ?? 'Choose file'} disabled={busy} onPress={pick} />
    <TextInput style={s.input} value={name} onChangeText={setName} maxLength={160} placeholder="Certificate name" accessibilityLabel="Certificate name" editable={!busy} />
    <CalendarDateInput label="Certificate expiry date" value={expiry} onChange={setExpiry} disabled={busy || nonExpiring} />
    <Row><Button small kind={nonExpiring ? 'primary' : 'secondary'} title="No expiry" disabled={busy} onPress={() => setNonExpiring(!nonExpiring)} />
      {!nonExpiring && !expiry.trim() ? <Muted>Leave blank if expiry is unknown.</Muted> : null}</Row>
    {error ? <ErrorView error={error} /> : null}
  </Dialog>;
}

export default function CrewDirectoryScreen() {
  const { user } = useAuth();
  const allowed = user?.role === 'CX_SP';
  const directory = useApi<DirectoryData>(allowed ? crewDirectoryPath : null);
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState<CertificateFilter>('all');
  const [editing, setEditing] = useState<string | null>(null);
  const [certificateMember, setCertificateMember] = useState<DirectoryMember>();
  if (!allowed) return <EmptyState title="Crew Directory is available to CX SP." />;

  const members = (directory.data?.members ?? []).filter((member) => {
    if (!`${member.name} ${member.id} ${member.roles.join(' ')}`.toLowerCase().includes(query.trim().toLowerCase())) return false;
    if (filter === 'missing') return !member.certificates.length;
    if (filter === 'soon') return member.certificates.some((item) => certificateStatus(item) === 'Expiring soon');
    if (filter === 'expired') return member.certificates.some((item) => certificateStatus(item) === 'Expired');
    return true;
  });
  const editedMember = directory.data?.members.find((member) => member.id === editing);

  return <ScrollView style={s.screen} contentContainerStyle={s.content} keyboardShouldPersistTaps="handled">
    <PageHeader title="Crew Directory" actions={<Button icon="plus" title="Add crew member" disabled={!directory.data} onPress={() => setEditing('new')} />} />
    {directory.loading ? <Loading /> : null}
    {directory.error ? <ErrorView error={directory.error} /> : null}
    {directory.data ? <>
      <View style={{ gap: space(3), marginBottom: space(4) }}>
        <TextInput style={s.input} value={query} onChangeText={setQuery} placeholder="Search name, Crew ID or work role" accessibilityLabel="Search crew members" />
        <Chips<CertificateFilter> options={[{key: 'all', label: 'All'}, {key: 'missing', label: 'Missing certificate'},
          {key: 'soon', label: 'Expiring soon'}, {key: 'expired', label: 'Expired'}]} value={filter} onChange={setFilter} />
      </View>
      {!members.length ? <EmptyState title={directory.data.members.length ? 'No matching crew members' : 'Add your first crew member'} /> : null}
      {members.map((member) => <Card key={member.id} style={{ gap: space(3) }}>
        <Row style={{ justifyContent: 'space-between', flexWrap: 'wrap' }}>
          <View><Text style={s.title}>{member.name}</Text><Muted>{`${member.id} · ${member.roles.join(', ')}`}</Muted></View>
          <Badge text={member.active ? 'Active' : 'Inactive'} color={member.active ? colors.ok : colors.muted} />
        </Row>
        {member.certificates.map((item) => <Row key={item.id} style={{ flexWrap: 'wrap', gap: space(2) }}>
          <Button small kind="secondary" icon="file-text" title={item.name} onPress={() => Linking.openURL(authedUrl(`${item.url}?inline=true`))} />
          <Badge text={certificateStatus(item)} /><Muted>{formatDate(item.expires_on)}</Muted>
        </Row>)}
        <Row style={{ flexWrap: 'wrap', gap: space(2) }}>
          <Button small kind="secondary" icon="edit-2" title="Edit" onPress={() => setEditing(member.id)} />
          <Button small kind="secondary" icon="plus" title="Add certificate" onPress={() => setCertificateMember(member)} />
        </Row>
      </Card>)}
    </> : null}
    {(editing === 'new' || editedMember) && directory.data ? <MemberEditor member={editedMember} roles={directory.data.roles}
      refresh={() => directory.reload(true)}
      close={() => setEditing(null)} saved={(nextCertificateMember) => {
        setEditing(null);
        setCertificateMember(nextCertificateMember);
        void directory.reload(true);
      }} /> : null}
    {certificateMember ? <CertificateEditor member={certificateMember}
      close={() => setCertificateMember(undefined)} saved={() => { setCertificateMember(undefined); void directory.reload(true); }} /> : null}
  </ScrollView>;
}
