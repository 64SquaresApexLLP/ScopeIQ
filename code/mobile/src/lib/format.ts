export const money = (v: number | null | undefined) =>
  v == null ? '-' : `$${Number(v).toLocaleString('en-US', { maximumFractionDigits: 0 })}`;
export const num = (v: number | null | undefined, d = 1) => (v == null ? '-' : Number(v).toLocaleString('en-US', { maximumFractionDigits: d }));
const isoDatePattern = /^\d{4}-\d{2}-\d{2}$/;
const pad = (n: number) => String(n).padStart(2, '0');

export function parseCalendarDate(iso: string) {
  if (!isoDatePattern.test(iso) || iso.startsWith('0000')) return null;
  const date = new Date(`${iso}T00:00:00Z`);
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === iso ? date : null;
}

export function toIsoDate(value: string) {
  const parts = /^(\d{2})-(\d{2})-(\d{4})$/.exec(value.trim());
  if (!parts) return null;
  const [, day, month, year] = parts;
  const iso = `${year}-${month}-${day}`;
  return parseCalendarDate(iso) ? iso : null;
}

export function formatDate(iso?: string | null) {
  if (!iso) return null;
  if (isoDatePattern.test(iso)) {
    if (!parseCalendarDate(iso)) return null;
    const [year, month, day] = iso.split('-');
    return `${day}-${month}-${year}`;
  }
  const date = new Date(iso);
  if (!Number.isFinite(date.getTime())) return null;
  return `${pad(date.getDate())}-${pad(date.getMonth() + 1)}-${String(date.getFullYear()).padStart(4, '0')}`;
}

export function formatDateTime(iso?: string | null, timeOptions?: Intl.DateTimeFormatOptions) {
  const day = formatDate(iso);
  if (!day || !iso || isoDatePattern.test(iso)) return day;
  const date = new Date(iso);
  return timeOptions
    ? `${day}, ${date.toLocaleTimeString('en-US', timeOptions)}`
    : `${day} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

export function formatDatesInText(value: string) {
  return value.replace(/(^|[\s"':,(])(\d{4}-\d{2}-\d{2})(?=T\d{2}:|[\s"',):]|\.(?:\s|$)|$)/g,
    (_, prefix, iso) => prefix + (formatDate(iso) ?? iso));
}

export const when = (iso?: string | null) =>
  formatDateTime(iso) ?? (iso ? formatDatesInText(iso.replace('T', ' ').slice(0, 16)) : '-');
export const label = (s?: string | null) => (s ? s.replace(/_/g, ' ').toLowerCase().replace(/^\w/, (c) => c.toUpperCase()) : '-');
/** A name or address as people read it: the demo-data tag is not part of it. Display only; the stored value is what records match on. */
export const clean = (s?: string | null) => (s ? s.replace(/\s*\(synthetic\)/gi, '').trim() : '');
export const SECTOR: Record<string, string> = { A: 'Alpha', B: 'Beta', C: 'Gamma', D: 'Delta', SITE: 'Site' };
export const show = (v: unknown): string => {
  if (v == null || v === '') return '-';
  if (Array.isArray(v)) return v.map((x) => show(x)).join('\n');
  if (typeof v === 'object') {
    const o = v as Record<string, unknown>;
    if ('v' in o && Object.keys(o).length === 1) return show(o.v);
    return Object.entries(o).filter(([, x]) => x != null && x !== '').map(([k, x]) =>
      `${k}: ${formatDatesInText(typeof x === 'object' ? JSON.stringify(x) : String(x))}`).join(', ');
  }
  return formatDatesInText(String(v));
};

// Roles are shown by role only (no personal names): SCOPER -> "Scoper", ADMIN -> "Admin", AE_ENGINEER -> "A&E Engineer".
export const roleLabel = (role?: string | null) =>
  role === 'ADMIN' || role === 'ERICSSON'
    ? 'Admin'
    : role === 'SCOPER'
      ? 'Scoper'
      : role === 'AE_ENGINEER'
        ? 'A&E Engineer'
        : role === 'CX_SP'
          ? 'Service Provider (CX SP)'
          : role === 'RF_ENGINEER'
            ? 'RF Engineer'
            : role === 'PROJECT_MANAGER' ? 'Project Manager' : label(role);
