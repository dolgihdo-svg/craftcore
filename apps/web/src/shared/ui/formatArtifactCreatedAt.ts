// Shared Artifact timestamp formatting helper (extracted from the shared App).

export function formatArtifactCreatedAt(value: string): string {
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return 'Unknown time';
  return parsed.toLocaleString();
}
