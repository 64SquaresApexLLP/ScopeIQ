import type { DocumentPickerAsset } from 'expo-document-picker';
import { Platform } from 'react-native';

export function appendDocumentFile(form: FormData, field: string, file: DocumentPickerAsset) {
  if (Platform.OS === 'web' && file.file) {
    form.append(field, file.file, file.name);
  } else {
    form.append(field, { uri: file.uri, name: file.name, type: file.mimeType ?? 'application/octet-stream' } as unknown as Blob);
  }
}
