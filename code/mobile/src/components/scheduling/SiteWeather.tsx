import React, { useEffect, useState } from 'react';
import { Pressable, ScrollView, StyleSheet, Text, View } from 'react-native';
import { formatDate, parseCalendarDate } from '../../lib/format';
import { useApi } from '../../lib/useApi';
import { colors, radius, space, tint } from '../theme';
import { Badge, Banner, Button, ErrorView, Loading, Muted, Row, s } from '../ui';
import { TimelineSection } from './TimelineSection';
import { WeatherWindLimits } from './WeatherWindLimits';
import type { WeatherReview } from './WeatherWindLimits';

type WeatherHour = {
  start_time: string;
  end_time?: string | null;
  conditions: string | null;
  temperature: number | null;
  temperature_unit: string | null;
  precipitation_chance: number | null;
  precipitation_period_hours?: number | null;
  wind_speed: string | null;
  wind_direction: string | null;
  gust_mph: number | null;
  grid_forecast?: boolean;
};

type SiteWeatherResult = {
  available: true;
  time_zone: string | null;
  hours: WeatherHour[];
  observation: {
    station: string | null;
    at: string;
    conditions: string | null;
    temperature: number | null;
    wind_mph: number | null;
    gust_mph: number | null;
  } | null;
  alerts: { id: string; event: string; headline: string | null; ends_at: string | null }[] | null;
} | { available: false; reason: 'missing_coordinates' | 'unavailable' };

type SiteWeatherHistory = {
  available: true;
  station: string;
  source: string;
  time_zone: string;
  readings: {
    at: string;
    conditions: string | null;
    temperature: number | null;
    wind_mph: number | null;
    gust_mph: number | null;
    precipitation_inches?: number | null;
    precipitation_trace?: boolean;
  }[];
} | { available: false };

const temperature = (value: number | null, unit: string) => value == null ? null : `${Math.round(value)}°${unit}`;
const gust = (value: number | null) => value == null ? null : `Gusts ${value} mph`;
const dayMs = 86_400_000;

function siteDate(formatter: Intl.DateTimeFormat, value: string) {
  const parts = formatter.formatToParts(new Date(value));
  const part = (type: Intl.DateTimeFormatPartTypes) => parts.find((item) => item.type === type)?.value;
  return `${part('year')}-${part('month')}-${part('day')}`;
}

function isWeekday(date: string) {
  const weekday = parseCalendarDate(date)?.getUTCDay();
  return weekday != null && weekday >= 1 && weekday <= 5;
}

function shiftDate(date: string, days: number) {
  return new Date(parseCalendarDate(date)!.getTime() + days * dayMs).toISOString().slice(0, 10);
}

function adjacentWeekday(date: string, direction: -1 | 1) {
  let day = shiftDate(date, direction);
  while (!isWeekday(day)) day = shiftDate(day, direction);
  return day;
}

function precipitation(hour: WeatherHour) {
  if (hour.precipitation_chance == null) return null;
  const period = hour.precipitation_period_hours ?? 0;
  return `${hour.precipitation_chance}% precipitation${period > 1 ? ` (${period}h period)` : ''}`;
}

function siteTime(value: string, timeZone: string | null, includeDate = false) {
  const date = new Date(value);
  const time = { hour: 'numeric', minute: '2-digit', timeZoneName: 'short' } as const;
  return date.toLocaleString('en-US', {
    ...time, timeZone: timeZone ?? 'UTC', ...(includeDate ? { month: 'short', day: 'numeric' } : {}),
  });
}

type WeatherRow = { at: string; conditions: string | null; details: (string | null)[]; highlighted?: boolean };

function WeatherRows({ rows, label, timeZone }: { rows: WeatherRow[]; label: string; timeZone: string | null }) {
  return <ScrollView style={styles.hourList} nestedScrollEnabled accessibilityLabel={label}>
    {rows.map((row) => {
      const details = row.details.filter(Boolean).join(' · ');
      const time = siteTime(row.at, timeZone);
      return <View key={row.at} style={[styles.hour, row.highlighted && styles.attentionHour]}>
        <Text accessibilityLabel={row.highlighted ? `${time}, flagged for weather review` : undefined}
          style={[s.body, styles.time, row.highlighted && styles.attentionText]}>{time}</Text>
        <View style={styles.conditions}>
          {row.conditions ? <Text style={s.body}>{row.conditions}</Text> : null}
          {details ? <Muted>{details}</Muted> : null}
        </View>
      </View>;
    })}
  </ScrollView>;
}

function RecordedWeather({ siteId, date }: { siteId: string; date: string }) {
  const history = useApi<SiteWeatherHistory>(
    `/scheduling/sites/${encodeURIComponent(siteId)}/weather/history?work_date=${encodeURIComponent(date)}`,
  );
  if (history.error) return <ErrorView error={history.error} onRetry={history.reload} />;
  if (!history.data) return <Loading rows={2} />;
  if (!history.data.available) return <Muted>Recorded nearby weather is unavailable for this workday.</Muted>;
  const { station, source, time_zone: timeZone, readings } = history.data;
  return <>
    <Muted>{`Recorded weather · ${station} · ${source}`}</Muted>
    <WeatherRows label="Recorded weather readings" timeZone={timeZone} rows={readings.map((reading) => ({
      at: reading.at, conditions: reading.conditions, details: [
        temperature(reading.temperature, 'F'), reading.wind_mph == null ? null : `Wind ${reading.wind_mph} mph`,
        gust(reading.gust_mph),
        reading.precipitation_trace ? 'Trace precipitation (previous hour)'
          : reading.precipitation_inches == null ? null : `${reading.precipitation_inches.toFixed(2)} in precipitation (previous hour)`,
      ],
    }))} />
  </>;
}

export function SiteWeather({ siteId, startDate, endDate, proposed = false, weatherHoldDates = [], canEditWindLimits = false }: {
  siteId: string; startDate?: string | null; endDate?: string | null; proposed?: boolean;
  weatherHoldDates?: string[]; canEditWindLimits?: boolean;
}) {
  const weather = useApi<SiteWeatherResult & { review?: WeatherReview }>(`/scheduling/sites/${encodeURIComponent(siteId)}/weather`, {
    pollMs: 300_000, keepPolling: (data) => data.available || data.reason === 'unavailable',
  });
  const rangeKey = `${siteId}:${startDate ?? ''}:${endDate ?? ''}:${proposed}`;
  const [navigation, setNavigation] = useState({ rangeKey, browsingStart: null as string | null, selectedDate: null as string | null });
  if (navigation.rangeKey !== rangeKey) setNavigation({ rangeKey, browsingStart: null, selectedDate: null });
  const { browsingStart, selectedDate } = navigation;
  const [clock, setClock] = useState(Date.now);
  useEffect(() => {
    const timer = setInterval(() => setClock(Date.now()), 60_000);
    return () => clearInterval(timer);
  }, []);
  const data = weather.data?.available ? weather.data : null;
  const review = weather.data?.review;
  const activeAlerts = data?.alerts;
  const dateFormatter = new Intl.DateTimeFormat('en-US', {
    timeZone: data?.time_zone ?? 'UTC', year: 'numeric', month: '2-digit', day: '2-digit',
  });
  const today = data ? siteDate(dateFormatter, new Date(clock).toISOString()) : null;
  const scheduleStart = startDate && parseCalendarDate(startDate) ? startDate : null;
  const scheduleEnd = endDate && parseCalendarDate(endDate) ? endDate : scheduleStart;
  let currentStart = scheduleStart;
  if (!proposed && scheduleStart && scheduleEnd && today && today > scheduleStart) {
    currentStart = today <= scheduleEnd ? today : isWeekday(scheduleEnd) ? scheduleEnd : adjacentWeekday(scheduleEnd, -1);
    if (currentStart < scheduleStart) currentStart = scheduleStart;
  }
  const windowStart = browsingStart && scheduleStart && scheduleEnd && browsingStart >= scheduleStart && browsingStart <= scheduleEnd
    ? browsingStart : currentStart;
  const windowLength = windowStart && scheduleEnd ? Math.min(7, (Date.parse(scheduleEnd) - Date.parse(windowStart)) / dayMs + 1) : 0;
  const windowEnd = windowStart && windowLength > 0 ? shiftDate(windowStart, windowLength - 1) : null;
  const previous = windowStart && scheduleStart && windowStart > scheduleStart
    ? shiftDate(windowStart, -Math.min(7, (Date.parse(windowStart) - Date.parse(scheduleStart)) / dayMs)) : null;
  const nextWorkday = windowEnd && scheduleEnd && windowEnd < scheduleEnd ? adjacentWeekday(windowEnd, 1) : null;
  const next = nextWorkday && scheduleEnd && nextWorkday <= scheduleEnd ? nextWorkday : null;
  const dates = windowStart && windowEnd ? Array.from({ length: windowLength }, (_, offset) => shiftDate(windowStart, offset))
    .filter((day) => isWeekday(day) && ((today && day < today) || !weatherHoldDates.includes(day))) : [];
  const hoursByDate = new Map<string, WeatherHour[]>();
  for (const hour of data?.hours ?? []) {
    const date = data?.time_zone ? siteDate(dateFormatter, hour.start_time) : hour.start_time.slice(0, 10);
    if (!dates.includes(date)) continue;
    const hours = hoursByDate.get(date) ?? [];
    hours.push(hour);
    hoursByDate.set(date, hours);
  }
  const date = selectedDate && dates.includes(selectedDate) ? selectedDate : dates[0];
  const historical = !!(date && today && date < today);
  const dayReview = date ? review?.days[date] : null;
  const reviewTimes = dayReview?.reasons.map((reason) => Date.parse(reason.at)) ?? [];
  const requiresWeatherReview = dayReview?.reasons.some((reason) => reason.severity === 'risk');
  const defaultShift = dayReview?.default_shift;
  const shiftTime = new Intl.DateTimeFormat('en-US', {
    timeZone: data?.time_zone ?? 'UTC', hour: 'numeric', minute: '2-digit',
  });
  const reviewContext = [
    defaultShift ? `Default shift ${shiftTime.format(new Date(defaultShift.start))}–${shiftTime.format(new Date(defaultShift.end))}` : null,
    requiresWeatherReview ? 'Verify on site before work' : null,
  ].filter(Boolean).join(' · ');
  const riskyDays = dates.filter((day) => review?.days[day]?.reasons.length);
  const todayNeedsReview = !!(today && dates.includes(today) && review?.days[today]?.reasons.length);
  const hours = date ? hoursByDate.get(date) ?? [] : [];
  const lastHour = data?.hours[data.hours.length - 1];
  const forecastThrough = lastHour ? siteDate(dateFormatter, lastHour.start_time) : null;
  const observation = data?.observation;
  const observationDetails = observation ? [
    observation.conditions, temperature(observation.temperature, 'F'),
    observation.wind_mph == null ? null : `Wind ${observation.wind_mph} mph`, gust(observation.gust_mph),
  ].filter(Boolean).join(' · ') : null;
  const browseTo = (day: string) => {
    setNavigation({ rangeKey, browsingStart: day, selectedDate: null });
  };

  return (
    <TimelineSection title="Site Weather" needsAttention={!!activeAlerts?.length || riskyDays.length > 0}
      summary={todayNeedsReview ? <Badge color={colors.warn} text="Weather review today" />
        : riskyDays.length ? <Badge color={colors.warn} text={`${riskyDays.length} ${riskyDays.length === 1 ? 'workday' : 'workdays'} to review`} />
        : activeAlerts?.length ? <Badge color={colors.warn}
        text={`${activeAlerts.length} active ${activeAlerts.length === 1 ? 'alert' : 'alerts'}`} /> : undefined}>
      {weather.loading && !weather.data ? <Loading rows={2} /> : null}
      {weather.error ? <ErrorView error={weather.error} onRetry={weather.reload} /> : null}
      {weather.data?.available === false ? <Row style={styles.row}>
        <Muted>{weather.data.reason === 'missing_coordinates' ? 'Weather requires latitude and longitude for this site.'
          : 'National Weather Service data is temporarily unavailable for this site.'}</Muted>
        {weather.data.reason === 'unavailable' ? <Button small kind="secondary" title="Retry" onPress={weather.reload} /> : null}
      </Row> : null}
      {data ? <>
        {activeAlerts?.map((alert) => <Banner key={alert.id} kind="warn" title={alert.event}>
          {[alert.headline, alert.ends_at ? `Ends ${siteTime(alert.ends_at, data.time_zone, true)}` : null]
            .filter(Boolean).join('\n')}
        </Banner>)}
        {data.alerts === null ? <Muted>NWS alert status is unavailable.</Muted>
          : activeAlerts?.length === 0 ? <Muted>No active NWS alerts for this site.</Muted> : null}
        <View style={styles.observation}>
          <Text style={s.title}>Latest nearby observation</Text>
          {observation ? <>
            {observationDetails ? <Text style={s.body}>{observationDetails}</Text> : null}
            <Muted>{[observation.station, siteTime(observation.at, data.time_zone, true)].filter(Boolean).join(' · ')}</Muted>
          </> : <Muted>Nearby station readings are unavailable.</Muted>}
        </View>
      </> : null}
      {canEditWindLimits && review ? <WeatherWindLimits siteId={siteId} review={review}
        reload={() => weather.reload(true)} /> : null}
      {windowStart && windowEnd ? <>
        <Text style={s.title}>{proposed ? 'Weather for proposed workdays' : 'Weather for scheduled workdays'}</Text>
        <Row style={styles.row}>
          <Button small kind="secondary" icon="chevron-left" title="Previous workdays"
            disabled={!previous} onPress={() => previous && browseTo(previous)} />
          <Muted>{`${formatDate(windowStart)} – ${formatDate(windowEnd)}`}</Muted>
          <Button small kind="secondary" iconRight="chevron-right" title="Next workdays"
            disabled={!next} onPress={() => next && browseTo(next)} />
        </Row>
        {date ?
          <ScrollView horizontal showsHorizontalScrollIndicator={false} contentContainerStyle={styles.dateTabs}>
            {dates.map((day) => {
              const reasons = review?.days[day]?.reasons ?? [];
              const label = reasons.some((reason) => reason.severity === 'risk') ? 'Weather Risk'
                : reasons.length ? 'Site Check' : null;
              return <Pressable key={day} accessibilityRole="tab" accessibilityState={{ selected: day === date }}
                onPress={() => setNavigation({ rangeKey, browsingStart, selectedDate: day })}
                style={[s.chip, day === date && s.chipOn, label && styles.attentionTab]}>
                <Text style={[s.chipText, day === date && styles.selectedText, label && styles.attentionText]}>
                  {[formatDate(day) ?? day, label].filter(Boolean).join(' · ')}
                </Text>
              </Pressable>;
            })}
          </ScrollView>
          : <Muted>No working days in this date range.</Muted>}
        {!historical && dayReview?.reasons.length ? <Banner kind="warn"
          title={requiresWeatherReview ? 'Weather Risk · Review Required' : 'On-site Weather Check'}>
          <View style={styles.reasons}>
            {dayReview.reasons.map((reason) => <Text key={`${reason.at}:${reason.message}`} style={s.body}>
              {`${siteTime(reason.at, data?.time_zone ?? null)} · ${reason.message}`}
            </Text>)}
            {reviewContext ? <Muted>{reviewContext}</Muted> : null}
          </View>
        </Banner> : null}
        {!historical && dayReview?.wind_limit_pending ? <Muted>{`${dayReview.wind_limit_pending} wind limits pending verification.`}</Muted> : null}
        {!historical && dayReview?.wind_data_incomplete ? <Muted>Some forecast hours lack a wind measurement required by the approved limit.</Muted> : null}
        {historical && date ? <RecordedWeather key={date} date={date} siteId={siteId} /> : null}
        {data && date && !historical ? (hours.length ? <>
          {hours.some((hour) => hour.grid_forecast) ? <Muted>Includes NWS grid forecast for hours outside the hourly forecast feed.</Muted> : null}
          <WeatherRows key={date} label="Hourly weather forecast" timeZone={data.time_zone} rows={hours.map((hour) => {
            const start = Date.parse(hour.start_time);
            const end = hour.end_time ? Date.parse(hour.end_time) : start + 3_600_000;
            return {
              at: hour.start_time,
              conditions: hour.conditions,
              highlighted: reviewTimes.some((at) => start <= at && at < end),
              details: [
                temperature(hour.temperature, hour.temperature_unit ?? ''), precipitation(hour),
                hour.wind_speed ? `Wind ${[hour.wind_direction, hour.wind_speed].filter(Boolean).join(' ')}` : null,
                gust(hour.gust_mph),
              ],
            };
          })} />
        </> : <Muted>{forecastThrough && date > forecastThrough
          ? 'Hourly forecast is not available yet for this workday.'
          : 'Hourly weather is unavailable for this workday.'}</Muted>) : null}
      </> : null}
    </TimelineSection>
  );
}

const styles = StyleSheet.create({
  row: { flexWrap: 'wrap', gap: space(2) },
  dateTabs: { gap: space(1.5), paddingVertical: space(1) },
  attentionTab: { backgroundColor: tint.warn.bg, borderColor: tint.warn.line },
  selectedText: { color: colors.accent },
  attentionText: { color: tint.warn.fg },
  reasons: { gap: space(1) },
  observation: { gap: space(1), padding: space(3), borderRadius: radius.md, backgroundColor: colors.surfaceAlt },
  hourList: { maxHeight: 320, borderRadius: radius.md, borderWidth: 1, borderColor: colors.border },
  hour: { flexDirection: 'row', gap: space(2), padding: space(2.5), borderBottomWidth: 1, borderBottomColor: colors.border },
  attentionHour: { backgroundColor: tint.warn.bg, borderBottomColor: tint.warn.line },
  time: { minWidth: 100, fontWeight: '600' },
  conditions: { flex: 1, minWidth: 0 },
});
