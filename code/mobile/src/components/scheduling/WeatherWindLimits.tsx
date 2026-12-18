import React, { useState } from 'react';
import { Text, TextInput, View } from 'react-native';
import { api, ApiError } from '../../lib/api';
import { space } from '../theme';
import { Button, Dialog, ErrorView, Muted, Row, s } from '../ui';

type WorkActivity = 'climb' | 'crane';
type WindLimit = { sustained_mph: number | null; gust_mph: number | null; source: string };

export type WeatherDayReview = {
  reasons: { severity: 'risk' | 'check'; at: string; message: string }[];
  wind_limit_pending: string | null;
  wind_data_incomplete: boolean;
  default_shift: { start: string; end: string } | null;
};

export type WeatherReview = {
  days: Record<string, WeatherDayReview>;
  activities: WorkActivity[];
  crew_version: string | null;
  limits_revision: string | null;
  limits: Partial<Record<WorkActivity, WindLimit>>;
};

const activityLabel = { climb: 'Tower climb', crane: 'Crane lift' };
function windValue(value: string) {
  const text = value.trim();
  if (!text) return null;
  return /^\d+(?:\.\d+)?$/.test(text) ? Number(text) : NaN;
}

function WindLimitDialog({ siteId, activity, review, onClose, reload }: {
  siteId: string; activity: WorkActivity; review: WeatherReview; onClose: () => void; reload: () => Promise<void>;
}) {
  const existing = review.limits[activity];
  const [sustained, setSustained] = useState(existing?.sustained_mph?.toString() ?? '');
  const [gusts, setGusts] = useState(existing?.gust_mph?.toString() ?? '');
  const [source, setSource] = useState(existing?.source ?? '');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<ApiError | null>(null);
  const sustainedMph = windValue(sustained);
  const gustMph = windValue(gusts);
  const measurements = [sustainedMph, gustMph].filter((value) => value != null);
  const canSave = !!source.trim() && measurements.length > 0
    && measurements.every((value) => Number.isFinite(value) && value > 0);

  async function save(limit: WindLimit | null) {
    setBusy(true);
    setError(null);
    try {
      await api.post(`/scheduling/sites/${encodeURIComponent(siteId)}/weather/wind-limits/${activity}`, {
        crew_version: review.crew_version, revision: review.limits_revision, limit,
      });
      onClose();
      await reload();
    } catch (e) {
      setError(e as ApiError);
    } finally {
      setBusy(false);
    }
  }

  return <Dialog open title={`${activityLabel[activity]} wind limits`} onClose={() => { if (!busy) onClose(); }}
    footer={<>
      {existing ? <Button small kind="secondary" title="Clear limit" disabled={busy} onPress={() => save(null)} /> : null}
      <Button small title="Save verified limits" disabled={busy || !canSave}
        onPress={() => save({ sustained_mph: sustainedMph, gust_mph: gustMph, source: source.trim() })} />
    </>}>
    <Muted>{'Use the strictest verified limits from the applicable equipment manual, lift plan or site safety plan. '
      + 'The forecast flags wind at or above each recorded limit.'}</Muted>
    <Text style={s.body}>Maximum sustained wind (mph)</Text>
    <TextInput accessibilityLabel="Maximum sustained wind in mph" value={sustained} onChangeText={setSustained}
      keyboardType="decimal-pad" editable={!busy} style={s.input} />
    <Text style={s.body}>Maximum gust (mph)</Text>
    <TextInput accessibilityLabel="Maximum wind gust in mph" value={gusts} onChangeText={setGusts}
      keyboardType="decimal-pad" editable={!busy} style={s.input} />
    <Text style={s.body}>Approved limit reference</Text>
    <TextInput accessibilityLabel="Approved limit reference" value={source} onChangeText={setSource}
      maxLength={250} editable={!busy} style={s.input} placeholder="Manual or approved plan reference" />
    {error ? <ErrorView error={error} /> : null}
  </Dialog>;
}

export function WeatherWindLimits({ siteId, review, reload }: { siteId: string; review: WeatherReview; reload: () => Promise<void> }) {
  const [editing, setEditing] = useState<WorkActivity | null>(null);
  if (!review.crew_version || !review.activities.length) return null;
  return <View style={{ gap: space(1) }}>
    <Row style={{ flexWrap: 'wrap', gap: space(2) }}>
      {review.activities.map((activity) => <Button key={activity} small kind="secondary"
        title={`${activityLabel[activity]} wind limits`} onPress={() => setEditing(activity)} />)}
    </Row>
    {editing ? <WindLimitDialog key={`${review.crew_version}:${editing}`} siteId={siteId}
      activity={editing} review={review} reload={reload} onClose={() => setEditing(null)} /> : null}
  </View>;
}
