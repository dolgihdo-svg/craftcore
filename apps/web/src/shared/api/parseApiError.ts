// Shared API error parsing helper (extracted from the shared App for Slice 3).

export async function parseApiError(response: Response, fallback: string): Promise<string> {
  const errorBody = (await response.json().catch(() => null)) as { detail?: string } | null;
  return errorBody?.detail || `${fallback} (${response.status})`;
}
