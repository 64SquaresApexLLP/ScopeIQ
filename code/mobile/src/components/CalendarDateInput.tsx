import React, { useState } from 'react';
import { Platform, StyleSheet, Text, TextInput, View } from 'react-native';
import { formatDate, toIsoDate } from '../lib/format';
import { colors, radius, tint } from './theme';
import { Icon, s } from './ui';

export function CalendarDateInput({ label, value, onChange, disabled = false, minCalendarDate }: {
  label: string; value: string; onChange: (v: string) => void; disabled?: boolean; minCalendarDate?: string;
}) {
  const [touched, setTouched] = useState(false);
  const [pickerFocused, setPickerFocused] = useState(false);
  const iso = toIsoDate(value);
  const calendarValue = iso && (!minCalendarDate || iso >= minCalendarDate) ? iso : '';
  const invalid = !disabled && touched && !!value.trim() && !iso;
  const web = Platform.OS === 'web';
  return (
    <View style={{ flex: 1, minWidth: 200, gap: 6 }}>
      <Text style={{ fontSize: 12.5, fontWeight: '600', color: colors.text }}>{label}</Text>
      <View style={{ position: 'relative' }}>
        <TextInput
          accessibilityLabel={label}
          accessibilityHint="Enter a date in DD-MM-YYYY format"
          style={[s.input, web && { paddingRight: 48 }, invalid && { borderColor: colors.danger }]}
          placeholder="DD-MM-YYYY"
          placeholderTextColor={colors.faint}
          value={value}
          onChangeText={onChange}
          onBlur={() => setTouched(true)}
          editable={!disabled}
          autoCorrect={false}
          maxLength={10}
        />
        {web ? (
          <View style={[styles.picker, !disabled && pickerFocused && styles.pickerFocused]}>
            <Icon name="calendar" size={17} color={disabled ? colors.faint : colors.accent} />
            <input type="date" aria-label={`Pick ${label}`} value={calendarValue} min={minCalendarDate} disabled={disabled}
              onFocus={() => setPickerFocused(true)} onBlur={() => setPickerFocused(false)}
              onChange={(event) => {
                const selected = event.currentTarget.value;
                if (!selected || !minCalendarDate || selected >= minCalendarDate) onChange(formatDate(selected) ?? '');
              }}
              onClick={(event) => {
                try { event.currentTarget.showPicker?.(); } catch { /* Keep the browser's default picker behavior. */ }
              }}
              style={{ position: 'absolute', inset: 0, width: '100%', minWidth: 0, margin: 0, opacity: 0, cursor: disabled ? 'default' : 'pointer' }} />
          </View>
        ) : null}
      </View>
      {invalid ? <Text accessibilityLiveRegion="polite" style={{ color: colors.danger, fontSize: 12 }}>
        Enter a valid date in DD-MM-YYYY format.
      </Text> : null}
    </View>
  );
}

const styles = StyleSheet.create({
  picker: {
    position: 'absolute', top: 3, right: 3, bottom: 3, width: 38,
    borderRadius: radius.sm, alignItems: 'center', justifyContent: 'center',
  },
  pickerFocused: { backgroundColor: tint.info.bg },
});
