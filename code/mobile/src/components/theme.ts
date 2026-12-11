// Shared surfaces, typography and spacing for the ScopeIQ workspace.
import { Platform } from 'react-native';

export const colors = {
  // brand
  primary: '#172847',
  navy: '#14213A',
  navy2: '#263A61',
  navyText: '#CAD5E8',
  navyMuted: '#AABAD1',
  navyBorder: 'rgba(216,228,250,0.15)',
  accent: '#2B55D4',
  accentHover: '#2043B5',
  accentLight: '#A9C3FF',
  accent2: '#0F766E',      // teal (success family), used sparingly as a second accent
  soft: '#EDF2FF',
  // surfaces
  bg: '#F3F5FA',
  card: '#FFFFFF',
  surface: '#FFFFFF',
  surfaceAlt: '#F6F8FC',
  // text
  text: '#182641',
  muted: '#53627A',
  faint: '#6A7890',
  // lines
  border: '#DEE5F0',
  borderStrong: '#C1CDDF',
  // status
  ok: '#0F766E',
  warn: '#D97706',
  danger: '#DC2626',
  info: '#2B55D4',
  red: '#B91C1C',
  neutral: '#53627A',
};

/** Soft status tints (background, text) for badges and banners. */
export const tint = {
  ok: { bg: '#E6F4F2', fg: '#0F766E', line: '#B7DFD9' },
  warn: { bg: '#FEF3E2', fg: '#B45309', line: '#F8D9A8' },
  danger: { bg: '#FDECEC', fg: '#B91C1C', line: '#F6C4C4' },
  info: { bg: '#EDF2FF', fg: '#2346BD', line: '#C9D7FC' },
  neutral: { bg: '#EEF1F7', fg: '#4E5D75', line: '#DEE5F0' },
};

export const font = {
  family: Platform.OS === 'web' ? 'Inter, "Segoe UI", system-ui, -apple-system, sans-serif' : undefined,
  heading: Platform.OS === 'web' ? 'Manrope, Inter, "Segoe UI", system-ui, -apple-system, sans-serif' : undefined,
  mono: Platform.OS === 'web' ? '"JetBrains Mono", ui-monospace, Consolas, monospace' : 'monospace',
};

export const radius = { sm: 7, md: 10, lg: 14, xl: 18, pill: 999 };

export const shadow = { boxShadow: '0 2px 4px rgba(20,33,58,0.035), 0 1px 2px rgba(20,33,58,0.03)' } as const;
export const shadowLift = { boxShadow: '0 2px 4px rgba(20,33,58,0.05), 0 8px 24px rgba(20,33,58,0.08)' } as const;
export const shadowPopover = { boxShadow: '0 4px 10px rgba(20,33,58,0.08), 0 18px 44px rgba(20,33,58,0.15)' } as const;

// Gradients are retired from the design. Kept as a function so existing callers still work: it returns a flat colour.
export const gradient = (from: string, _to?: string, _deg?: number) => ({ backgroundColor: from } as any);
export const brandGradient = { backgroundColor: colors.navy } as any;

export const space = (n: number) => n * 4;
export const gutter = Platform.select({ web: 'clamp(16px, 2.5vw, 36px)' as unknown as number, default: space(4) });
export const controlHeight = 44;

const STATUS: Record<string, string> = {
  OPEN: colors.danger, CONFIRMED: colors.warn, REDLINED: colors.info, RFI_RAISED: colors.info, BOM_ADJUSTED: colors.info,
  RESOLVED: colors.ok, CLOSED: colors.neutral, DISMISSED: colors.neutral, DRAFT: colors.warn, IN_REVIEW: colors.info, APPROVED: colors.ok,
  RECEIVED: colors.neutral, SP_REVIEW: colors.info, SP_AGREED: colors.ok, FBA: colors.ok, ANSWERED: colors.ok, SENT: colors.info,
  HIGH: colors.danger, MEDIUM: colors.warn, LOW: colors.info, CRITICAL: colors.red, ACK: colors.ok,
  SUCCEEDED: colors.ok, FAILED: colors.danger, SUCCEEDED_WITH_WARNINGS: colors.warn, RUNNING: colors.info,
  DONE: colors.ok, PENDING: colors.neutral, SKIPPED: colors.neutral,
  NEW: colors.ok, REMOVED: colors.danger, EXISTING: colors.neutral, RELOCATED: colors.warn, REUSED: colors.info,
  Install: colors.ok, Remove: colors.danger, DUPLICATE: colors.warn, INCORPORATED: colors.ok,
};
export const statusColor = (s?: string | null) => (s && STATUS[s]) || colors.accent;

/** Background/text pair for a status colour (falls back to a generic tint of the colour). */
export function tintFor(color: string) {
  const hit = Object.values(tint).find((t) => t.fg.toLowerCase() === color.toLowerCase());
  if (hit) return hit;
  if (color === colors.ok) return tint.ok;
  if (color === colors.warn) return tint.warn;
  if (color === colors.danger || color === colors.red) return tint.danger;
  if (color === colors.info || color === colors.accent) return tint.info;
  if (color === colors.neutral || color === colors.muted) return tint.neutral;
  return { bg: color + '14', fg: color, line: color + '33' };
}
