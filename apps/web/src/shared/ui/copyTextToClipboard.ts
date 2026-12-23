// Shared clipboard helper (extracted from the shared App for Slice 3).
import { formatUnknownDetails } from './formatUnknownDetails';

export async function copyTextToClipboard(text: string) {
  const clipboardWrite = navigator.clipboard?.writeText;
  if (clipboardWrite) {
    try {
      await clipboardWrite.call(navigator.clipboard, text);
      return { method: 'navigator.clipboard' };
    } catch (error) {
      const fallback = copyTextWithTextarea(text);
      if (fallback.success) return { method: 'execCommand', clipboardError: formatUnknownDetails(error) };
      throw { clipboardError: formatUnknownDetails(error), fallbackError: fallback.error };
    }
  }

  const fallback = copyTextWithTextarea(text);
  if (fallback.success) return { method: 'execCommand', clipboardUnavailable: true };
  throw { clipboardUnavailable: true, fallbackError: fallback.error };
}

export function copyTextWithTextarea(text: string) {
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', 'true');
  textarea.style.position = 'fixed';
  textarea.style.left = '-9999px';
  textarea.style.top = '0';
  document.body.appendChild(textarea);
  textarea.select();

  try {
    const success = document.execCommand('copy');
    return success
      ? { success: true as const }
      : { success: false as const, error: { message: 'document.execCommand returned false' } };
  } catch (error) {
    return { success: false as const, error: formatUnknownDetails(error) };
  } finally {
    textarea.remove();
  }
}
