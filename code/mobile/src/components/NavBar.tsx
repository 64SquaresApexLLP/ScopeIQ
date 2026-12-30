// Application shell: navy sidebar (logo + role-filtered navigation), a top bar with breadcrumb, page title,
// notifications and the signed-in user, and the page content. Below 900 px the sidebar becomes a drawer.
import { Feather } from '@expo/vector-icons';
import { router, usePathname } from 'expo-router';
import React, { useState } from 'react';
import { Modal, Pressable, ScrollView, StyleSheet, Text, View, useWindowDimensions } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { useAuth } from '../lib/auth';
import { clean, roleLabel } from '../lib/format';
import { useApi } from '../lib/useApi';
import { BrandMark, BrandName } from './Brand';
import { colors, controlHeight, font, gutter, radius, shadow, shadowPopover, space } from './theme';
import { Avatar } from './ui';

type IconName = React.ComponentProps<typeof Feather>['name'];
interface NavItem { name: string; href: string; icon: IconName; label: string }
export interface Crumb { label: string; href?: string }

/** The screens this role may open. Same rules as before the redesign; nothing extra is exposed. */
function useNavItems(): NavItem[] {
  const { user } = useAuth();
  const isAe = user?.role === 'AE_ENGINEER';
  const isAdmin = user?.role === 'ADMIN';
  const items: NavItem[] = [];
  if (user?.role === 'PROJECT_MANAGER') {
    items.push({ name: 'scheduling', href: '/(tabs)/scheduling', icon: 'calendar', label: 'Timeline' });
    items.push({ name: 'inbox', href: '/(tabs)/inbox', icon: 'inbox', label: 'Inbox' });
    return items;
  }
  if (user?.role === 'RF_ENGINEER') {
    items.push({ name: 'sites', href: '/(tabs)/sites', icon: 'map-pin', label: 'Sites' });
    items.push({ name: 'site-intake', href: '/(tabs)/site-intake', icon: 'file-plus', label: 'Upload RFDS' });
    items.push({ name: 'inbox', href: '/(tabs)/inbox', icon: 'inbox', label: 'Inbox' });
    return items;
  }
  if (user?.role === 'CX_SP') {
    items.push({ name: 'index', href: '/(tabs)', icon: 'map-pin', label: 'Sites' });
    items.push({ name: 'scheduling', href: '/(tabs)/scheduling', icon: 'calendar', label: 'Timeline' });
    items.push({ name: 'crew-directory', href: '/(tabs)/crew-directory', icon: 'users', label: 'Crew Directory' });
    items.push({ name: 'inbox', href: '/(tabs)/inbox', icon: 'inbox', label: 'Inbox' });
    return items;
  }
  if (!isAe) {
    items.push({ name: 'index', href: '/(tabs)', icon: 'grid', label: 'Dashboard' });
    items.push({ name: 'sites', href: '/(tabs)/sites', icon: 'map-pin', label: 'Sites' });
    items.push({ name: 'queue', href: '/(tabs)/queue', icon: 'check-square', label: user?.role === 'CX_SP' ? 'Handshake' : 'Work Queue' });
  }
  if (isAe) items.push({ name: 'sites', href: '/(tabs)/sites', icon: 'map-pin', label: 'Sites' });
  if (isAdmin || isAe) items.push({ name: 'rfis', href: '/(tabs)/rfis', icon: 'edit-3', label: 'Redlines & RFIs' });
  else items.push({ name: 'rfis', href: '/(tabs)/rfis', icon: 'help-circle', label: 'RFI' });
  if (isAdmin || user?.role === 'SCOPER') items.push({ name: 'scheduling', href: '/(tabs)/scheduling', icon: 'calendar', label: 'Timeline' });
  items.push({ name: 'inbox', href: '/(tabs)/inbox', icon: 'inbox', label: 'Inbox' });
  if (isAdmin || isAe) items.push({ name: 'sharepoint', href: '/(tabs)/sharepoint', icon: 'upload-cloud', label: 'SharePoint' });
  if (isAdmin || isAe || user?.role === 'SCOPER') items.push({ name: 'site-intake', href: '/(tabs)/site-intake', icon: 'file-plus', label: 'Site intake' });
  if (isAdmin) items.push({ name: 'admin', href: '/(tabs)/admin', icon: 'settings', label: 'Admin' });
  return items;
}

function isActive(item: NavItem, pathname: string) {
  if (item.name === 'index') return pathname === '/' || pathname === '/(tabs)' || pathname === '/index' || (item.label === 'Sites' && pathname.startsWith('/site/'));
  if (item.name === 'sites' && pathname.startsWith('/site/')) return true;
  return pathname === `/${item.name}` || pathname.startsWith(`/${item.name}/`);
}

function useCrumbs(override?: Crumb[]): Crumb[] {
  const pathname = usePathname();
  const items = useNavItems();
  if (override) return override;
  if (pathname === '/more') return [{ label: 'Profile' }];
  const hit = items.find((i) => isActive(i, pathname));
  return [{ label: hit?.label ?? 'ScopeIQ' }];
}

let sidebarExpanded = false;

function Logo({ compact, onPress }: { compact?: boolean; onPress?: () => void }) {
  return (
    <Pressable onPress={onPress ?? (() => router.replace('/(tabs)'))} accessibilityRole="button" accessibilityLabel={compact ? 'Expand navigation menu' : 'Collapse navigation menu'}
      style={({ hovered }: any) => ({ flexDirection: 'row', alignItems: 'center', justifyContent: compact ? 'center' : 'flex-start', gap: 10, opacity: hovered ? 0.9 : 1 })}>
      <View style={shell.brandMark}>
        <BrandMark size={36} />
      </View>
      {!compact ? (
        <View>
          <BrandName style={[shell.brandName, { color: '#fff' }]} onDark />
          <Text style={{ color: colors.navyMuted, fontSize: 11, fontWeight: '500', letterSpacing: 0.2 }}>Cell-site scoping</Text>
        </View>
      ) : null}
    </Pressable>
  );
}

function SidebarNav({ compact, onNavigate }: { compact?: boolean; onNavigate?: () => void }) {
  const items = useNavItems();
  const pathname = usePathname();
  return (
    <View style={{ gap: space(1) }}>
      {!compact ? <Text style={shell.navLabel}>Workspace</Text> : null}
      {items.map((item) => {
        const on = isActive(item, pathname);
        return (
          <Pressable key={item.name} onPress={() => { onNavigate?.(); router.replace(item.href as any); }} accessibilityRole="link" accessibilityLabel={item.label} accessibilityState={{ selected: on }}
            style={({ hovered, pressed }: any) => [shell.navItem, compact && shell.compactNavItem,
              on ? shell.activeNavItem : (hovered || pressed) && shell.hoverNavItem]}>
            {on ? <View style={shell.navMarker} /> : null}
            <Feather name={item.icon} size={17} color={on ? colors.accentLight : colors.navyText} />
            {!compact ? <Text style={[shell.navText, on && { color: '#fff', fontWeight: '700' }]}>{item.label}</Text> : null}
          </Pressable>
        );
      })}
    </View>
  );
}

function SidebarFooter({ compact }: { compact?: boolean }) {
  const { user } = useAuth();
  if (!user) return null;
  return (
    <View style={shell.sidebarFooter}>
      <View style={[shell.connection, compact && shell.compactConnection]}>
        <View style={shell.connectionDot} />
        {!compact ? <Text style={shell.connectionText}>Connected to ScopeIQ API</Text> : null}
      </View>
    </View>
  );
}

function Bell() {
  const { user } = useAuth();
  const watchInbox = user?.role === 'AE_ENGINEER' || user?.role === 'SCOPER';
  const inbox = useApi<any[]>(user ? '/workflow/inbox?limit=99' : null,
    watchInbox ? { pollMs: 30_000, keepPolling: () => true } : undefined);
  if (!user) return null;
  const n = inbox.data?.length ?? 0;
  return (
    <Pressable onPress={() => router.replace('/(tabs)/inbox')} accessibilityRole="button" accessibilityLabel={`Notifications, ${n} unread`}
      style={({ hovered, pressed }: any) => [shell.headerControl, (hovered || pressed) && shell.activeHeaderControl]}>
      <Feather name="bell" size={18} color={colors.text} />
      {n > 0 ? (
        <View style={shell.notificationCount}>
          <Text style={{ color: '#fff', fontSize: 9, fontWeight: '700' }}>{n > 99 ? '99+' : n}</Text>
        </View>
      ) : null}
    </Pressable>
  );
}

function UserMenu({ compact }: { compact?: boolean }) {
  const { user, logout } = useAuth();
  const [open, setOpen] = useState(false);
  if (!user) return null;
  const name = user.name || roleLabel(user.role);
  return (
    <View style={{ zIndex: 20 }}>
      <Pressable onPress={() => setOpen((o) => !o)} accessibilityRole="button" accessibilityLabel="Account menu" accessibilityState={{ expanded: open }}
        style={({ hovered, pressed }: any) => [shell.account, (hovered || pressed || open) && shell.activeHeaderControl]}>
        <Avatar name={name} size={30} light />
        {!compact ? (
          <View style={shell.accountText}>
            <Text style={{ color: colors.text, fontSize: 13, fontWeight: '600' }} numberOfLines={1}>{name}</Text>
            <Text style={{ color: colors.muted, fontSize: 11.5 }} numberOfLines={1}>{roleLabel(user.role)}</Text>
          </View>
        ) : null}
        <Feather name="chevron-down" size={14} color={colors.muted} />
      </Pressable>
      {open ? (
        <View style={shell.accountMenu}>
          <View style={{ paddingHorizontal: space(3), paddingVertical: space(2), borderBottomWidth: 1, borderBottomColor: colors.border, marginBottom: 4 }}>
            <Text style={{ fontSize: 13, fontWeight: '600', color: colors.text }}>{name}</Text>
            <Text style={{ fontSize: 12, color: colors.muted }}>{clean(user.organisation) || roleLabel(user.role)}</Text>
          </View>
          {[{ icon: 'user' as IconName, label: 'Profile', go: () => router.replace('/(tabs)/more') }, { icon: 'log-out' as IconName, label: 'Sign out', go: () => void logout() }].map((m) => (
            <Pressable key={m.label} onPress={() => { setOpen(false); m.go(); }} accessibilityRole="button"
              style={({ hovered, pressed }: any) => [shell.accountAction, (hovered || pressed) && shell.activeHeaderControl]}>
              <Feather name={m.icon} size={15} color={colors.muted} />
              <Text style={{ fontSize: 13.5, color: colors.text }}>{m.label}</Text>
            </Pressable>
          ))}
        </View>
      ) : null}
    </View>
  );
}

function TopBar({ onMenu, narrow }: { crumbs?: Crumb[]; onMenu?: () => void; narrow: boolean }) {
  return (
    <View style={[shell.topBar, narrow && shell.compactTopBar]}>
      {onMenu ? (
        <Pressable onPress={onMenu} accessibilityRole="button" accessibilityLabel="Open navigation"
          style={({ hovered, pressed }: any) => [shell.headerControl, (hovered || pressed) && shell.activeHeaderControl]}>
          <Feather name="menu" size={20} color={colors.text} />
        </Pressable>
      ) : null}
      <View id="scopeiq-top-brand" style={shell.topBrand}>
        <BrandName style={shell.brandName} />
      </View>
      <Bell />
      <UserMenu compact={narrow} />
    </View>
  );
}

/** Wraps a page with the sidebar and the top bar. `crumbs` overrides the breadcrumb (for detail pages). */
export function AppShell({ children, crumbs, insetTop = true }: { children: React.ReactNode; crumbs?: Crumb[]; insetTop?: boolean }) {
  const { width } = useWindowDimensions();
  const narrow = width < 900;
  const [drawer, setDrawer] = useState(false);
  const [expanded, setExpanded] = useState(sidebarExpanded);
  const trail = useCrumbs(crumbs);

  const toggleExpanded = () => {
    setExpanded((prev) => {
      const next = !prev;
      sidebarExpanded = next;
      return next;
    });
  };

  const sidebar = (onNavigate?: () => void, forceExpanded = false) => {
    const compact = !forceExpanded && !expanded;
    return (
      <View nativeID="scopeiq-sidebar" style={[shell.sidebar, compact && shell.compactSidebar, narrow && shell.drawerSidebar]}>
        <View style={[shell.sidebarBrand, compact && { paddingHorizontal: 0 }]}>
          <Logo compact={compact} onPress={forceExpanded ? () => { onNavigate?.(); router.replace('/(tabs)'); } : toggleExpanded} />
        </View>
        <ScrollView style={{ flex: 1 }} contentContainerStyle={{ paddingBottom: space(3) }} showsVerticalScrollIndicator={false}><SidebarNav compact={compact} onNavigate={onNavigate} /></ScrollView>
        <SidebarFooter compact={compact} />
      </View>
    );
  };

  return (
    <SafeAreaView edges={insetTop ? ['top', 'right', 'bottom', 'left'] : ['right', 'bottom', 'left']} style={shell.frame}>
      {!narrow ? sidebar() : null}
      <View style={{ flex: 1, minWidth: 0 }}>
        <TopBar crumbs={trail} narrow={narrow} onMenu={narrow ? () => setDrawer(true) : undefined} />
        <View style={{ flex: 1 }}>{children}</View>
      </View>
      {narrow ? (
        <Modal visible={drawer} transparent animationType="none" onRequestClose={() => setDrawer(false)}>
          <SafeAreaView style={shell.drawer}>
            <View style={shell.drawerPanel}>{sidebar(() => setDrawer(false), true)}</View>
            <Pressable style={shell.drawerShade} onPress={() => setDrawer(false)} accessibilityRole="button" accessibilityLabel="Close navigation" />
          </SafeAreaView>
        </Modal>
      ) : null}
    </SafeAreaView>
  );
}

const shell = StyleSheet.create({
  frame: { flex: 1, flexDirection: 'row', backgroundColor: colors.surface },
  topBar: { minHeight: 68, flexDirection: 'row', alignItems: 'center', gap: space(3), paddingHorizontal: gutter,
    paddingVertical: space(2), backgroundColor: colors.surface, borderBottomWidth: 1, borderBottomColor: colors.border, zIndex: 10, ...shadow },
  compactTopBar: { minHeight: 60, gap: space(2), paddingHorizontal: space(3) },
  topBrand: { flex: 1, minWidth: 0 },
  brandName: { fontFamily: font.heading, fontSize: 20, fontWeight: '800', color: colors.primary, letterSpacing: -0.45 },
  brandMark: { width: 36, height: 36, borderRadius: radius.md, backgroundColor: colors.surfaceAlt, alignItems: 'center', justifyContent: 'center' },
  headerControl: { width: controlHeight, height: controlHeight, borderRadius: radius.md, borderWidth: 1, borderColor: colors.border,
    backgroundColor: colors.surface, alignItems: 'center', justifyContent: 'center' },
  activeHeaderControl: { backgroundColor: colors.surfaceAlt },
  notificationCount: { position: 'absolute', top: 3, right: 2, minWidth: 19, minHeight: 17, paddingHorizontal: 4,
    borderRadius: radius.pill, backgroundColor: colors.danger, alignItems: 'center', justifyContent: 'center', borderWidth: 2, borderColor: colors.surface },
  account: { flexDirection: 'row', alignItems: 'center', gap: space(2), paddingHorizontal: space(2), minHeight: controlHeight,
    borderRadius: radius.md, borderWidth: 1, borderColor: colors.border, backgroundColor: colors.surface },
  accountText: { minWidth: 0, maxWidth: 170 },
  accountMenu: { position: 'absolute', right: 0, top: controlHeight + space(2), width: 228, backgroundColor: colors.surface,
    borderRadius: radius.lg, borderWidth: 1, borderColor: colors.border, paddingVertical: space(1), ...shadowPopover },
  accountAction: { flexDirection: 'row', alignItems: 'center', gap: space(3), paddingHorizontal: space(3), minHeight: controlHeight },
  sidebar: { width: 244, backgroundColor: colors.navy, paddingHorizontal: space(3), paddingTop: space(4), paddingBottom: space(3) },
  compactSidebar: { width: 68, paddingHorizontal: space(2) },
  drawerSidebar: { width: '100%', flex: 1 },
  sidebarBrand: { paddingHorizontal: space(2), paddingBottom: space(4), marginBottom: space(4), borderBottomWidth: 1, borderBottomColor: colors.navyBorder },
  navLabel: { color: colors.navyMuted, fontSize: 11, fontWeight: '700', letterSpacing: 0.9, textTransform: 'uppercase',
    paddingHorizontal: space(3), marginBottom: space(2) },
  navItem: { flexDirection: 'row', alignItems: 'center', gap: space(3), minHeight: controlHeight, paddingHorizontal: space(3),
    paddingVertical: space(1), borderRadius: radius.md },
  compactNavItem: { justifyContent: 'center', paddingHorizontal: 0 },
  activeNavItem: { backgroundColor: colors.navy2 },
  hoverNavItem: { backgroundColor: 'rgba(216,228,250,0.09)' },
  navMarker: { position: 'absolute', left: 3, top: 12, bottom: 12, width: 2, borderRadius: radius.pill, backgroundColor: colors.accentLight },
  navText: { flexShrink: 1, color: colors.navyText, fontSize: 13.5, fontWeight: '500' },
  sidebarFooter: { paddingTop: space(3), borderTopWidth: 1, borderTopColor: colors.navyBorder },
  connection: { flexDirection: 'row', alignItems: 'center', minHeight: 40, gap: space(2.5), paddingHorizontal: space(3),
    borderRadius: radius.md, backgroundColor: 'rgba(216,228,250,0.07)', borderWidth: 1, borderColor: colors.navyBorder },
  compactConnection: { justifyContent: 'center', paddingHorizontal: 0 },
  connectionDot: { width: 7, height: 7, borderRadius: radius.pill, backgroundColor: '#60E6BB' },
  connectionText: { flexShrink: 1, color: colors.navyText, fontSize: 11.5 },
  drawer: { flex: 1, flexDirection: 'row' },
  drawerPanel: { width: 280, maxWidth: '86%' },
  drawerShade: { flex: 1, backgroundColor: 'rgba(20,33,58,0.57)' },
});
