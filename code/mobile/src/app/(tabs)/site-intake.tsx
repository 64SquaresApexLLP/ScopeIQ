import { Redirect } from 'expo-router';
import React from 'react';
import { SiteDocumentIntake } from '../../components/site/Intake';
import { useAuth } from '../../lib/auth';

export default function SiteIntake() {
  const { user } = useAuth();
  if (user?.role === 'RF_ENGINEER') return <SiteDocumentIntake key={user.user_id} role="RF_ENGINEER" />;
  if (user?.role === 'ADMIN' || user?.role === 'AE_ENGINEER') return <Redirect href="/(tabs)/sharepoint" />;
  return <Redirect href="/(tabs)" />;
}
