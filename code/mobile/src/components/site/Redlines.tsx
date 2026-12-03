import { useLocalSearchParams } from 'expo-router';
import React from 'react';
import { View } from 'react-native';
import { Row as R } from '../../lib/types';
import { useApi } from '../../lib/useApi';
import { space } from '../theme';
import { PdfPreview, RedlinesRfisWorkspace } from '../redlines/Workspace';

export { PdfPreview, ProofStrip } from '../redlines/Workspace';

export function Redlines({ siteId, onGoCurrentPipeline }: { siteId: string; onGoCurrentPipeline?: () => void }) {
  const { runId } = useLocalSearchParams<{ runId?: string }>();
  const red = useApi<R[]>(`/redlines?site_id=${siteId}${runId ? `&run_id=${encodeURIComponent(runId)}` : ''}`);
  const pdf = red.data?.find((x) => x.PDF_URL)?.PDF_URL;
  return (
    <View style={{ gap: space(4) }}>
      <RedlinesRfisWorkspace siteId={siteId} onGoCurrentPipeline={onGoCurrentPipeline} />
      {pdf ? <PdfPreview path={pdf} startOpen={false} /> : null}
    </View>
  );
}
