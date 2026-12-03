export const money = (v: number | null | undefined) =>
  v == null ? '-' : `$${Number(v).toLocaleString('en-US', { maximumFractionDigits: 0 })}`;
export const num = (v: number | null | undefined, d = 1) => (v == null ? '-' : Number(v).toLocaleString('en-US', { maximumFractionDigits: d }));
export const when = (iso?: string | null) => {
  if (!iso) return '-';
  const d = new Date(/^\d{4}-\d{2}-\d{2}$/.test(iso) ? `${iso}T00:00:00` : iso);
  if (isNaN(d.getTime())) return iso.replace('T', ' ').slice(0, 16);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
};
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
    return Object.entries(o).filter(([, x]) => x != null && x !== '').map(([k, x]) => `${k}: ${typeof x === 'object' ? JSON.stringify(x) : x}`).join(', ');
  }
  return String(v);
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
            : label(role);
