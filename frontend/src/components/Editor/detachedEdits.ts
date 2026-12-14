/**
 * Async edits that outlive their editor.
 *
 * Image upload and the `/` template insert put a placeholder marker into
 * the doc, then swap it for the real text after a round trip. If the user
 * switched notes in between, the editor is destroyed by then: CodeMirror
 * silently drops a dispatch to a destroyed view (no update listener runs,
 * so nothing is saved), and the marker the note was saved with would stay
 * in it for good. Editors that install `detachedEdits(handler)` hand such
 * a late replacement to the host instead, which applies it to the note.
 */

import { type Extension, Facet } from "@codemirror/state";
import { type EditorView, ViewPlugin } from "@codemirror/view";

/** Replace `marker` with `replacement` in the note the editor showed. */
export type DetachedReplace = (marker: string, replacement: string) => void;

const destroyedViews = new WeakSet<EditorView>();

const trackDestroy = ViewPlugin.define((view) => ({
  destroy() {
    destroyedViews.add(view);
  },
}));

const detachedReplace = Facet.define<DetachedReplace, DetachedReplace | null>({
  combine: (handlers) => handlers[0] ?? null,
});

export function detachedEdits(handler: DetachedReplace): Extension {
  return [trackDestroy, detachedReplace.of(handler)];
}

/** Finish an async edit: `applyLive` while the editor is alive, else
 *  hand the replacement to the host's handler (if one is installed). */
export function finishAsyncEdit(
  view: EditorView,
  marker: string,
  replacement: string,
  applyLive: () => void,
): void {
  if (!destroyedViews.has(view)) {
    applyLive();
    return;
  }
  view.state.facet(detachedReplace)?.(marker, replacement);
}
