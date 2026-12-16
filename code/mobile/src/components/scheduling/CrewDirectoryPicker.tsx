import React, { useState } from 'react';
import { Text, TextInput, View } from 'react-native';
import { formatDate } from '../../lib/format';
import { useApi } from '../../lib/useApi';
import { colors, space } from '../theme';
import { Badge, Button, Card, Dialog, ErrorView, Loading, Muted, Row, s } from '../ui';

export const crewDirectoryPath = '/crew-directory';

export type DirectoryCertificate = {
  id: string;
  name: string;
  url: string;
  expires_on?: string | null;
  non_expiring: boolean;
};

export type DirectoryMember = {
  id: string;
  name: string;
  roles: string[];
  active: boolean;
  certificates: DirectoryCertificate[];
};

export type DirectoryData = { roles: string[]; members: DirectoryMember[] };

function localDate(date: Date) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
}

export function certificateStatus(certificate: Pick<DirectoryCertificate, 'expires_on' | 'non_expiring'>, workEnd?: string | null) {
  if (certificate.non_expiring) return 'No expiry';
  const expiry = certificate.expires_on;
  if (!expiry) return 'Expiry unknown';
  const today = new Date();
  if (expiry < localDate(today)) return 'Expired';
  if (workEnd && expiry < workEnd) return 'Expires before work ends';
  const soon = new Date(today);
  soon.setDate(soon.getDate() + 30);
  if (expiry <= localDate(soon)) return 'Expiring soon';
  return 'Available for review';
}

export function certificateExpiryLabel(certificate: { expires_on?: string | null; non_expiring?: boolean }) {
  if (certificate.non_expiring) return 'No expiry';
  const date = formatDate(certificate.expires_on);
  return date ? `Expires ${date}` : 'Expiry unknown';
}

export function CrewDirectoryPicker({ role, workEnd, taken, memberId, close, choose }: {
  role: string; workEnd?: string | null; taken: string[]; memberId?: string;
  close: () => void; choose: (member: DirectoryMember | null) => void;
}) {
  const directory = useApi<DirectoryData>(crewDirectoryPath);
  const [search, setSearch] = useState('');
  const query = search.trim().toLowerCase();
  const eligible = directory.data?.members.filter((member) => member.active && member.roles.includes(role) && !taken.includes(member.id)) ?? [];
  const matching = eligible.filter((member) => `${member.name} ${member.id}`.toLowerCase().includes(query));

  return <Dialog open title={`Select ${role}`} onClose={close}
    footer={memberId ? <Button kind="secondary" title="Clear selection" onPress={() => choose(null)} /> : undefined}>
    <TextInput style={s.input} value={search} onChangeText={setSearch} placeholder="Search name or Crew ID" accessibilityLabel="Search crew directory" />
    {workEnd ? <Muted>{`Checking expiry through ${formatDate(workEnd)}`}</Muted> : null}
    {directory.loading ? <Loading /> : null}
    {directory.error ? <ErrorView error={directory.error} /> : null}
    {directory.data && !matching.length ? <Muted>No matching active members. Add members from Crew Directory.</Muted> : null}
    {matching.map((member) => <Card key={member.id} style={{ gap: space(2), marginBottom: 0 }}>
      <Row style={{ justifyContent: 'space-between' }}>
        <View><Text style={s.title}>{member.name}</Text><Muted>{member.id}</Muted></View>
        <Button small kind={memberId === member.id ? 'primary' : 'secondary'} title={memberId === member.id ? 'Selected' : 'Select'}
          onPress={() => choose(member)} />
      </Row>
      {member.certificates.length ? member.certificates.map((certificate) => {
        const status = certificateStatus(certificate, workEnd);
        return <Row key={certificate.id} style={{ gap: space(2), flexWrap: 'wrap' }}>
          <Muted>{`${certificate.name} · ${certificateExpiryLabel(certificate)}`}</Muted>
          {status === 'Expired' || status === 'Expires before work ends' ? <Badge text={status} color={colors.warn} /> : null}
        </Row>;
      }) : <Badge text="Certificate missing" color={colors.warn} />}
    </Card>)}
  </Dialog>;
}
