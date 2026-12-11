// Landing / sign-in: a brand panel on the left and the role choice on the right. Roles marked password_required
// (SCOPER, AE_ENGINEER, CX_SP, ADMIN) open the username + password form inside the chosen role's card; any other role
// still signs in with its demo account. The token carries the role.
import { MaterialCommunityIcons } from '@expo/vector-icons';
import { router } from 'expo-router';
import React, { useState } from 'react';
import { ActivityIndicator, Pressable, ScrollView, Text, TextInput, useWindowDimensions, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { colors, font, radius, shadow, shadowLift, space, tint } from '../components/theme';
import { Button, ErrorView, Icon, IconName, Skeleton, s } from '../components/ui';
import { ApiError } from '../lib/api';
import { useAuth } from '../lib/auth';
import { roleLabel } from '../lib/format';
import { useApi } from '../lib/useApi';

interface DemoUser { user_id: string; name: string; role: string; organisation: string; persona: string; password_required?: boolean }
type McIcon = React.ComponentProps<typeof MaterialCommunityIcons>['name'];

const SKY = colors.accentLight;
const web = (style: object) => style as any;   // web-only style keys (transitions, cursor)

const ROLES: { role: string; icon: McIcon; blurb: string }[] = [
  { role: 'SCOPER', icon: 'hard-hat', blurb: 'Upload documents, run the pipeline and review findings.' },
  { role: 'AE_ENGINEER', icon: 'math-compass', blurb: 'Review drawings, respond to RFIs and complete redlines in the work queue.' },
  { role: 'RF_ENGINEER', icon: 'radio-tower', blurb: 'RF Engineer.' },
  { role: 'PROJECT_MANAGER', icon: 'clipboard-check-outline', blurb: 'Review scope, offer crew rates and finalize the work plan and budget.' },
  { role: 'CX_SP', icon: 'handshake-outline', blurb: 'Review drawings and BOM, agree or request changes in the handshake.' },
  { role: 'ADMIN', icon: 'shield-account-outline', blurb: 'Create sites and manage the platform.' },
];

const FEATURES: { icon: IconName; title: string; text: string }[] = [
  { icon: 'file-text', title: 'Document Intelligence', text: 'Reads RFDS, drawings, structural reports and drone surveys.' },
  { icon: 'check-square', title: 'Engineering Validation', text: 'Rules catch conflicts before a crew climbs the tower.' },
  { icon: 'shield', title: 'Evidence and Review', text: 'Every result is traceable and approved by a person.' },
];

/** Very faint engineering grid, a few soft blue tones and a restrained tower-with-signal motif behind the brand copy. */
function BrandBackdrop({ compact }: { compact: boolean }) {
  const step = 44;
  const line = 'rgba(148,184,255,0.06)';
  const tower = compact ? 170 : 300;
  return (
    <View pointerEvents="none" style={{ position: 'absolute', top: 0, left: 0, right: 0, bottom: 0, overflow: 'hidden' }}>
      {Array.from({ length: 48 }, (_, i) => (
        <View key={`v${i}`} style={{ position: 'absolute', top: 0, bottom: 0, left: i * step, width: 1, backgroundColor: line }} />
      ))}
      {Array.from({ length: 36 }, (_, i) => (
        <View key={`h${i}`} style={{ position: 'absolute', left: 0, right: 0, top: i * step, height: 1, backgroundColor: line }} />
      ))}
      {/* soft blue tonal accents */}
      <View style={[{ position: 'absolute', width: 560, height: 560, borderRadius: 280, top: -300, left: -220, backgroundColor: 'rgba(37,99,235,0.16)' }, web({ filter: 'blur(90px)' })]} />
      <View style={[{ position: 'absolute', width: 460, height: 460, borderRadius: 230, bottom: -240, right: -140, backgroundColor: 'rgba(37,99,235,0.14)' }, web({ filter: 'blur(90px)' })]} />
      {/* tower with signal rings, bottom right */}
      <View style={{ position: 'absolute', right: compact ? -20 : 24, bottom: compact ? -24 : -8, alignItems: 'center' }}>
        {[1, 2, 3].map((k) => {
          const d = tower * 0.42 * k;
          return (
            <View key={k} style={{ position: 'absolute', top: tower * 0.12 - d / 2, left: tower / 2 - d / 2, width: d, height: d, borderRadius: d / 2,
              borderWidth: 1, borderColor: `rgba(147,197,253,${0.11 - k * 0.025})` }} />
          );
        })}
        <MaterialCommunityIcons name="transmission-tower" size={tower} color="rgba(255,255,255,0.05)" />
      </View>
    </View>
  );
}

function RoleCard({ icon, title, blurb, selected, busy, onPress, children }: {
  icon: McIcon; title: string; blurb: string; selected: boolean; busy: boolean; onPress: () => void; children?: React.ReactNode;
}) {
  const [hovered, setHovered] = useState(false);
  const active = selected || hovered;
  return (
    <View style={[{ backgroundColor: selected ? colors.surfaceAlt : colors.card, borderRadius: radius.lg, borderWidth: 1, marginBottom: space(2.5),
      borderColor: selected ? colors.accent : hovered ? colors.borderStrong : colors.border, overflow: 'hidden' },
      web({ transitionProperty: 'border-color, box-shadow, background-color', transitionDuration: '160ms' }),
      active ? shadowLift : shadow]}>
      <Pressable onPress={onPress} onHoverIn={() => setHovered(true)} onHoverOut={() => setHovered(false)} disabled={busy}
        accessibilityRole="button" accessibilityLabel={`${title}. ${blurb}`} accessibilityState={{ selected, expanded: selected, busy }}
        style={({ pressed }) => [{ flexDirection: 'row', alignItems: 'center', gap: space(3), paddingVertical: space(3.5), paddingHorizontal: space(3.5),
          opacity: pressed ? 0.88 : 1 }, web({ cursor: busy ? 'default' : 'pointer' })]}>
        <View style={[{ width: 44, height: 44, borderRadius: radius.md, alignItems: 'center', justifyContent: 'center',
          backgroundColor: selected ? colors.accent : colors.soft, borderWidth: 1, borderColor: selected ? colors.accent : tint.info.line },
          web({ transitionProperty: 'background-color', transitionDuration: '160ms' })]}>
          <MaterialCommunityIcons name={icon} size={22} color={selected ? '#fff' : colors.accent} />
        </View>
        <View style={{ flex: 1, minWidth: 0 }}>
          <Text style={s.title}>{title}</Text>
          <Text style={{ color: colors.muted, fontSize: 13, lineHeight: 19, marginTop: 2 }}>{blurb}</Text>
        </View>
        {busy ? <ActivityIndicator size="small" color={colors.accent} /> : (
          <View style={[{ width: 28, height: 28, borderRadius: radius.pill, alignItems: 'center', justifyContent: 'center', backgroundColor: active ? colors.soft : 'transparent' },
            web({ transitionProperty: 'background-color', transitionDuration: '160ms' })]}>
            <Icon name={selected ? 'chevron-down' : 'arrow-right'} size={16} color={active ? colors.accent : colors.faint} />
          </View>
        )}
      </Pressable>
      {children}
    </View>
  );
}

export default function Login() {
  const { login } = useAuth();
  const { width } = useWindowDimensions();
  const split = width >= 768;              // two columns on desktop and tablet, stacked on phones
  const roomy = width >= 1200;
  const users = useApi<DemoUser[]>('/auth/users');
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<ApiError | null>(null);
  const [chosen, setChosen] = useState<DemoUser | null>(null);   // role waiting for its username + password
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');

  const pick = async (u: DemoUser) => {
    setError(null);
    if (u.password_required) {
      if (chosen?.role === u.role) { setChosen(null); return; }   // tapping the open role again closes its form
      setChosen(u);
      setUsername('');
      setPassword('');
      return;
    }
    setChosen(null);
    setBusy(u.user_id);
    try {
      await login({ userId: u.user_id });
      router.replace(u.role === 'AE_ENGINEER' ? '/(tabs)/rfis' : '/(tabs)');
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(null);
    }
  };

  const signIn = async () => {
    if (!chosen || !username.trim() || !password) return;
    setBusy(chosen.user_id);
    setError(null);
    try {
      await login({ username, password, role: chosen.role });
      router.replace(chosen.role === 'AE_ENGINEER' ? '/(tabs)/rfis' : '/(tabs)');
    } catch (e) {
      setError(e as ApiError);
      setPassword('');
    } finally {
      setBusy(null);
    }
  };

  const pad = roomy ? 64 : split ? 36 : 20;

  const features = (
    <View style={{ gap: split ? space(5) : space(4), maxWidth: 520 }}>
      {FEATURES.map((f) => (
        <View key={f.title} style={{ flexDirection: 'row', alignItems: 'flex-start', gap: space(3.5) }}>
          <View style={{ width: 38, height: 38, borderRadius: radius.md, alignItems: 'center', justifyContent: 'center',
            backgroundColor: colors.navy2, borderWidth: 1, borderColor: colors.navyBorder }}>
            <Icon name={f.icon} size={17} color={SKY} />
          </View>
          <View style={{ flex: 1, minWidth: 0 }}>
            <Text style={{ fontFamily: font.heading, color: '#fff', fontSize: 15, fontWeight: '700' }}>{f.title}</Text>
            <Text style={{ color: colors.navyText, fontSize: 13.5, lineHeight: 20, marginTop: space(0.5) }}>{f.text}</Text>
          </View>
        </View>
      ))}
    </View>
  );

  const brand = (
    <View style={{ flex: split ? 11 : undefined, backgroundColor: colors.navy, overflow: 'hidden' }}>
      <BrandBackdrop compact={!split} />
      <View style={{ flex: 1, padding: pad, paddingTop: split ? pad : space(6), paddingBottom: split ? pad : space(6), justifyContent: 'space-between', gap: split ? space(10) : space(4) }}>
        {/* brand */}
        <View style={{ flexDirection: 'row', alignItems: 'center', gap: space(3) }}>
          <View style={{ width: 42, height: 42, borderRadius: radius.md, backgroundColor: colors.accent, alignItems: 'center', justifyContent: 'center' }}>
            <MaterialCommunityIcons name="radio-tower" size={22} color="#fff" />
          </View>
          <View style={{ flexShrink: 1 }}>
            <Text style={{ fontFamily: font.heading, color: '#fff', fontSize: 21, fontWeight: '800', letterSpacing: -0.4 }}>ScopeIQ</Text>
            <Text style={{ color: colors.navyText, fontSize: 10.5, fontWeight: '600', letterSpacing: 0.85, marginTop: 1 }}>
              CELL-SITE SCOPING AND ENGINEERING OPERATIONS
            </Text>
          </View>
        </View>

        {/* headline + description */}
        <View style={{ maxWidth: 560 }}>
          <Text accessibilityRole="header" style={{ fontFamily: font.heading, color: '#fff', fontSize: roomy ? 46 : split ? 34 : 25, fontWeight: '800',
            letterSpacing: roomy ? -1.45 : -0.6, lineHeight: roomy ? 54 : split ? 42 : 31 }}>
            Cell-site scoping and engineering operations.
          </Text>
          <Text style={{ color: SKY, fontSize: split ? 18 : 15, fontWeight: '600', marginTop: space(split ? 4 : 2.5), letterSpacing: -0.2 }}>
            Telecom site scoping, automated.
          </Text>
          <Text style={{ color: colors.navyText, fontSize: split ? 15 : 13.5, lineHeight: split ? 24 : 20, marginTop: space(2), maxWidth: 470 }}>
            From documents to a reviewed bill of materials, with every finding backed by evidence.
          </Text>
        </View>

        {split ? features : null}
      </View>
    </View>
  );

  const roleUsers = ROLES.map((r) => ({ def: r, user: (users.data ?? []).find((u) => u.role === r.role) }))
    .filter((x): x is { def: (typeof ROLES)[number]; user: DemoUser } => !!x.user);

  const form = (
    <View style={{ borderTopWidth: 1, borderTopColor: colors.border, paddingHorizontal: space(4), paddingTop: space(4), paddingBottom: space(4.5), gap: space(3.5) }}>
      <Text style={{ color: colors.muted, fontSize: 12.5 }}>Use the username and password your administrator gave you.</Text>
      <View>
        <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text, marginBottom: 6 }}>Username</Text>
        <TextInput style={s.input} value={username} onChangeText={setUsername} autoCapitalize="none" autoCorrect={false}
          autoComplete="username" onSubmitEditing={signIn} autoFocus accessibilityLabel="Username" />
      </View>
      <View>
        <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text, marginBottom: 6 }}>Password</Text>
        <TextInput style={s.input} value={password} onChangeText={setPassword} secureTextEntry autoCapitalize="none"
          autoCorrect={false} autoComplete="password" onSubmitEditing={signIn} accessibilityLabel="Password" />
      </View>
      {error ? <ErrorView error={error} /> : null}
      <Button title={busy ? 'Signing in...' : `Sign in as ${chosen ? roleLabel(chosen.role) : ''}`} icon="log-in"
        disabled={!username.trim() || !password || !!busy} onPress={signIn} />
    </View>
  );

  const panel = (
    <View style={{ width: '100%', maxWidth: 540, alignSelf: 'center', paddingHorizontal: split ? (roomy ? 48 : 28) : 16, paddingVertical: split ? 48 : 24 }}>
      <Text accessibilityRole="header" style={[s.pageTitle, !split && s.compactPageTitle]}>Welcome to ScopeIQ</Text>
      <Text style={[s.pageSubtitle, { marginBottom: space(5) }]}>Choose your role to continue.</Text>
      {error && !chosen ? <View style={{ marginBottom: space(3) }}><ErrorView error={error} /></View> : null}
      {users.error ? <ErrorView error={users.error} onRetry={users.reload} /> : null}
      {users.loading && !users.data ? ROLES.map((r) => <Skeleton key={r.role} height={74} r={14} style={{ marginBottom: space(3) }} />) : null}
      {roleUsers.map(({ def, user }) => {
        const selected = chosen?.role === user.role;
        return (
          <RoleCard key={user.user_id} icon={def.icon} title={roleLabel(user.role)} blurb={def.blurb} selected={selected}
            busy={busy === user.user_id && !selected} onPress={() => pick(user)}>
            {selected ? form : null}
          </RoleCard>
        );
      })}
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: space(2), marginTop: space(4), paddingTop: space(3),
        borderTopWidth: 1, borderTopColor: colors.border }}>
        <Icon name="lock" size={14} color={colors.muted} />
        <Text style={{ flex: 1, color: colors.muted, fontSize: 12, lineHeight: 18 }}>Access is limited to the sites and actions of your role.</Text>
      </View>
    </View>
  );

  return split ? (
    <SafeAreaView style={{ flex: 1, flexDirection: 'row', backgroundColor: colors.surface }}>
      {brand}
      <ScrollView style={{ flex: 9, backgroundColor: colors.bg }} contentContainerStyle={{ flexGrow: 1, justifyContent: 'center' }} keyboardShouldPersistTaps="handled">{panel}</ScrollView>
    </SafeAreaView>
  ) : (
    <SafeAreaView style={{ flex: 1, backgroundColor: colors.surface }}>
      <ScrollView style={s.screen} keyboardShouldPersistTaps="handled">
        {brand}
        {panel}
        <View style={{ backgroundColor: colors.navy, paddingHorizontal: pad, paddingVertical: space(6) }}>{features}</View>
      </ScrollView>
    </SafeAreaView>
  );
}
