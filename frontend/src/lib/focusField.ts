/**
 * Focus a dialog's first field without stealing focus from another one.
 *
 * Dialogs focus their first field on a short timer (to run after the
 * dialog library's own auto-focus). On a busy main thread that timer can
 * fire after the user already clicked into another field, and what they
 * type then lands in the first field instead.
 */
export function focusUnlessEditingElsewhere(el: HTMLElement | null): void {
  if (!el) return;
  const active = document.activeElement;
  if (active instanceof HTMLElement && active !== el && isTextEntry(active)) return;
  el.focus();
}

const NON_TEXT_INPUT_TYPES = new Set([
  "button",
  "checkbox",
  "color",
  "file",
  "image",
  "radio",
  "range",
  "reset",
  "submit",
]);

function isTextEntry(el: HTMLElement): boolean {
  if (el.isContentEditable) return true;
  if (el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement) return true;
  return el instanceof HTMLInputElement && !NON_TEXT_INPUT_TYPES.has(el.type);
}
