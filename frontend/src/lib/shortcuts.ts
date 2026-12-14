/**
 * Modifier check for app-wide keyboard shortcuts.
 *
 * On macOS ⌘ is the app modifier and Ctrl+letter belongs to the text
 * system: Cocoa's Emacs-style bindings, which CodeMirror implements too
 * (Ctrl+N / Ctrl+P = line down / up, Ctrl+A / Ctrl+E = line start / end).
 * Accepting Ctrl there turns plain cursor movement into "New Document" or
 * "open palette". Elsewhere Ctrl is the modifier; ⌘ / Super stays accepted
 * as before.
 */

const IS_MAC =
  typeof navigator !== "undefined" &&
  /Mac|iPhone|iPad|iPod/.test(navigator.platform);

export function hasShortcutModifier(e: KeyboardEvent): boolean {
  return IS_MAC ? e.metaKey : e.metaKey || e.ctrlKey;
}
