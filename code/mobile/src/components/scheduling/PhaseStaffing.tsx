import React, { useState } from 'react';
import { Pressable, Text, TextInput, View } from 'react-native';
import { colors, space } from '../theme';
import { Button, Card, Muted, Row, s } from '../ui';
import { nonCraneRoles } from './WorkPlan';
import type { WorkDay, WorkPhase } from './WorkPlan';

export function isPhaseComplete(phase: WorkPhase) {
  return !!phase.activity.trim()
    && /^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/.test(phase.start_time)
    && /^(?:(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00)$/.test(phase.end_time)
    && phase.start_time < phase.end_time && phase.crew_indices.length > 0;
}

export function PhaseStaffing({ days, members, busy, onChange }: {
  days: WorkDay[];
  members: { name: string; role: string }[];
  busy: boolean;
  onChange: (dayIndex: number, phases: WorkPhase[]) => void;
}) {
  const [open, setOpen] = useState(false);
  const [selectedDay, setSelectedDay] = useState(0);
  const dayIndex = Math.min(selectedDay, days.length - 1);
  const day = days[dayIndex];
  if (!day) return null;

  const phases = day.phases ?? [];
  const update = (index: number, changes: Partial<WorkPhase>) => {
    onChange(dayIndex, phases.map((phase, i) => i === index ? { ...phase, ...changes } : phase));
  };

  return <View style={{ gap: space(3) }}>
    <Row>
      <Button small kind="secondary" title={open ? 'Hide phase staffing' : 'Edit phase staffing'}
        onPress={() => setOpen(!open)} />
    </Row>
    {open ? <View style={{ gap: space(3) }}>
      <Muted>For each workday you detail, enter every phase and its crew. Use 24-hour times and share a crew member across phases only when the work plan allows it.</Muted>
      <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
        <Button small kind="ghost" title="Previous day" disabled={dayIndex === 0}
          onPress={() => setSelectedDay(dayIndex - 1)} />
        <Text style={{ color: colors.text }}>{`Day ${dayIndex + 1} of ${days.length}`}</Text>
        <Button small kind="ghost" title="Next day" disabled={dayIndex === days.length - 1}
          onPress={() => setSelectedDay(dayIndex + 1)} />
      </Row>
      <Muted>{day.activity}</Muted>
      {phases.map((phase, index) => (
        <Card key={`${dayIndex}-${index}`} style={{ gap: space(2) }}>
          <TextInput accessibilityLabel={`Phase ${index + 1} activity`} placeholder="Phase activity"
            style={s.input} maxLength={300} editable={!busy} value={phase.activity}
            onChangeText={(activity) => update(index, { activity })} />
          <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
            <TextInput accessibilityLabel={`Phase ${index + 1} start time`} placeholder="Start HH:MM"
              style={[s.input, { width: 136 }]} maxLength={5} editable={!busy} value={phase.start_time}
              onChangeText={(start_time) => update(index, { start_time })} />
            <TextInput accessibilityLabel={`Phase ${index + 1} end time`} placeholder="End HH:MM"
              style={[s.input, { width: 136 }]} maxLength={5} editable={!busy} value={phase.end_time}
              onChangeText={(end_time) => update(index, { end_time })} />
          </Row>
          <Row style={{ gap: space(2), flexWrap: 'wrap' }}>
            {members.map((member, memberIndex) => {
              const checked = phase.crew_indices.includes(memberIndex);
              const unavailable = !nonCraneRoles.has(member.role) && !day.crane && !checked;
              return <Pressable key={memberIndex} accessibilityRole="checkbox" disabled={busy || unavailable}
                accessibilityState={{ checked, disabled: busy || unavailable }}
                accessibilityLabel={`Phase ${index + 1} crew member ${member.name}, ${member.role}`}
                style={[s.chip, checked && s.chipOn, unavailable && { opacity: 0.5 }]}
                onPress={() => update(index, {
                  crew_indices: checked ? phase.crew_indices.filter((i) => i !== memberIndex)
                    : [...phase.crew_indices, memberIndex],
                })}>
                <Text style={s.chipText}>{member.name}</Text>
              </Pressable>;
            })}
          </Row>
          <Row>
            <Button small kind="ghost" title={`Remove phase ${index + 1}`} disabled={busy}
              onPress={() => onChange(dayIndex, phases.filter((_, i) => i !== index))} />
          </Row>
        </Card>
      ))}
      <Row>
        <Button small kind="secondary" icon="plus" title="Add phase" disabled={busy || phases.length >= 50}
          onPress={() => onChange(dayIndex, [...phases, {
            activity: '', start_time: '08:00', end_time: '16:00', crew_indices: [],
          }])} />
      </Row>
    </View> : null}
  </View>;
}
