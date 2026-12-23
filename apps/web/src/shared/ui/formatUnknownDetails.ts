// Shared unknown-value formatting helper (extracted from the shared App).

export function formatUnknownDetails(value: unknown) {
  if (value instanceof Error) {
    return { name: value.name, message: value.message, stack: value.stack };
  }

  if (value && typeof value === 'object') {
    try {
      JSON.stringify(value);
      return value;
    } catch {
      return { value: String(value) };
    }
  }

  return value === undefined ? undefined : { value: String(value) };
}
