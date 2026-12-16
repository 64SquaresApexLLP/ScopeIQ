import React, { useEffect, useState } from 'react';
import { Pressable, StyleSheet, Text, View } from 'react-native';
import type { ViewStyle } from 'react-native';
import { colors, radius, space, tint } from '../theme';
import { Card, Icon, Muted, s } from '../ui';

export function TimelineSection({ title, subtitle, summary, defaultOpen = false, openOnLink = false, bodyStyle, children }: {
  title: string; subtitle?: string; summary?: React.ReactNode; defaultOpen?: boolean; openOnLink?: boolean;
  bodyStyle?: ViewStyle; children: React.ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen || openOnLink);
  useEffect(() => {
    if (openOnLink) setOpen(true);
  }, [openOnLink]);

  return <Card padded={false} style={styles.card}>
    <Pressable accessibilityRole="button" accessibilityState={{ expanded: open }}
      onPress={() => setOpen((previous) => !previous)}
      style={({ pressed }) => [styles.header, open && styles.openHeader, pressed && styles.pressed]}>
      <View style={styles.heading}>
        <Text style={[s.title, styles.title]}>{title}</Text>
        {subtitle ? <Muted>{subtitle}</Muted> : null}
      </View>
      {summary}
      <Icon name={open ? 'chevron-up' : 'chevron-down'} size={18} color={colors.accent} />
    </Pressable>
    <View style={[styles.body, bodyStyle, !open && styles.hidden]}>{children}</View>
  </Card>;
}

const styles = StyleSheet.create({
  card: { marginBottom: 0 },
  header: {
    flexDirection: 'row', alignItems: 'center', gap: space(3), paddingHorizontal: space(4),
    paddingVertical: space(3.5), borderRadius: radius.lg, backgroundColor: tint.info.bg,
  },
  openHeader: { borderBottomLeftRadius: 0, borderBottomRightRadius: 0 },
  heading: { flex: 1, minWidth: 0, gap: space(0.5) },
  title: { color: tint.info.fg },
  pressed: { backgroundColor: tint.info.line },
  body: { borderTopWidth: 1, borderTopColor: colors.border, padding: space(4), gap: space(3) },
  hidden: { display: 'none' },
});
