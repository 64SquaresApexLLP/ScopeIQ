import React from 'react';
import { Image, Text, type StyleProp, type TextStyle } from 'react-native';
import { colors } from './theme';

const towerMark = require('../../assets/scopeiq-mark.png');

export function BrandMark({ size }: { size: number }) {
  return <Image source={towerMark} style={{ width: size, height: size }} resizeMode="contain" accessible={false} />;
}

export function BrandName({ style, onDark }: { style?: StyleProp<TextStyle>; onDark?: boolean }) {
  return (
    <Text style={style} numberOfLines={1}>
      Scope<Text style={{ color: onDark ? colors.accentLight : colors.accent }}>IQ</Text>
    </Text>
  );
}
