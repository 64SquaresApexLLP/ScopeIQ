import React, { useState } from 'react';
import { Pressable, StyleSheet, Text, View } from 'react-native';
import type { ViewStyle } from 'react-native';
import { colors, radius, space, tint } from '../theme';
import { Card, Icon, Muted, s } from '../ui';

export function TimelineSection({ title, subtitle, summary, defaultOpen = false, openOnLink = false,
  alwaysOpen = false, needsAttention = false, bodyStyle, children }: {
  title: string; subtitle?: string; summary?: React.ReactNode; defaultOpen?: boolean; openOnLink?: boolean; alwaysOpen?: boolean;
  needsAttention?: boolean; bodyStyle?: ViewStyle; children: React.ReactNode;
}) {
  const [panel, setPanel] = useState({ open: defaultOpen || openOnLink, openOnLink });
  const open = panel.open || (openOnLink && !panel.openOnLink);
  if (panel.openOnLink !== openOnLink) setPanel({ open, openOnLink });
  const expanded = alwaysOpen || open;
  const headerStyle = [styles.header, needsAttention && styles.attentionHeader, expanded && styles.openHeader];
  const heading = <>
    <View style={styles.heading}>
      <Text style={[s.title, needsAttention ? styles.attentionTitle : styles.title]}>{title}</Text>
      {subtitle ? <Muted>{subtitle}</Muted> : null}
    </View>
    {summary}
  </>;

  return <Card padded={false} style={styles.card}>
    {alwaysOpen ? <View style={headerStyle}>{heading}</View> : (
      <Pressable accessibilityRole="button" accessibilityState={{ expanded: open }}
        accessibilityHint={needsAttention ? 'Needs your attention' : undefined}
        onPress={() => setPanel({ open: !open, openOnLink })}
        style={({ pressed }) => [...headerStyle, pressed && (needsAttention ? styles.attentionPressed : styles.pressed)]}>
        {heading}
        <Icon name={open ? 'chevron-up' : 'chevron-down'} size={18} color={needsAttention ? tint.warn.fg : colors.accent} />
      </Pressable>
    )}
    <View style={[styles.body, bodyStyle, !expanded && styles.hidden]}>{children}</View>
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
  attentionHeader: { backgroundColor: tint.warn.bg },
  attentionTitle: { color: tint.warn.fg },
  attentionPressed: { backgroundColor: tint.warn.line },
  body: { borderTopWidth: 1, borderTopColor: colors.border, padding: space(4), gap: space(3) },
  hidden: { display: 'none' },
});
