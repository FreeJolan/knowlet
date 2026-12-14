/**
 * Phase 1 B markdown editor — CodeMirror 6 wrapped via @uiw/react-codemirror.
 *
 * Design choice: this component is *uncontrolled* in steady state. The
 * `initialValue` prop seeds the doc on mount, then the editor owns the
 * source of truth — `onChange` pushes the latest text up, but the parent
 * never reaches back in to set `value`. That avoids the classic React
 * controlled-CodeMirror race where every keystroke triggers a re-render,
 * which dispatches a sync transaction, which can clobber the user's
 * very-next keystroke if the transaction round-trips through React state.
 *
 * To switch to a different note, the parent remounts this component with
 * a new `key={noteId}` — that reseeds via `initialValue` cleanly.
 *
 * Cmd+B / Cmd+I / Cmd+K are wired with high precedence so the browser's
 * native contenteditable "bold" / "italic" / "open URL bar" handlers
 * don't preempt them.
 */

import { autocompletion } from "@codemirror/autocomplete";
import { markdown, markdownLanguage } from "@codemirror/lang-markdown";
import { languages } from "@codemirror/language-data";
import { EditorSelection, type Extension, Prec } from "@codemirror/state";
import { EditorView, keymap } from "@codemirror/view";
import CodeMirror from "@uiw/react-codemirror";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import type { TemplateSummary } from "@/api/client";
import type { TreeFolder } from "@/api/types";

import { type DetachedReplace, detachedEdits } from "./detachedEdits";
import { imageUploadExtension } from "./imageUpload";
import { richTextPasteExtension } from "./richTextPaste";
import { templateSlashSource } from "./templateSlash";
import {
  wikilinkReopenOnDelete,
  wikilinkSources,
} from "./wikilinkAutocomplete";

function wrapSelection(view: EditorView, marker: string): boolean {
  const { state } = view;
  const changes = state.changeByRange((range) => {
    const m = marker.length;
    if (range.empty) {
      return {
        changes: { from: range.from, insert: marker + marker },
        range: EditorSelection.cursor(range.from + m),
      };
    }
    return {
      changes: [
        { from: range.from, insert: marker },
        { from: range.to, insert: marker },
      ],
      range: EditorSelection.range(range.from + m, range.to + m),
    };
  });
  view.dispatch(changes, { scrollIntoView: true });
  view.focus();
  return true;
}

function insertLink(view: EditorView): boolean {
  const { state } = view;
  const changes = state.changeByRange((range) => {
    const selected = state.sliceDoc(range.from, range.to);
    const insert = `[${selected}]()`;
    const cursorAt = range.from + insert.length - 1;
    return {
      changes: { from: range.from, to: range.to, insert },
      range: EditorSelection.cursor(cursorAt),
    };
  });
  view.dispatch(changes, { scrollIntoView: true });
  view.focus();
  return true;
}

const markdownKeymap = Prec.high(
  keymap.of([
    { key: "Mod-b", preventDefault: true, run: (v) => wrapSelection(v, "**") },
    { key: "Mod-i", preventDefault: true, run: (v) => wrapSelection(v, "*") },
    { key: "Mod-k", preventDefault: true, run: insertLink },
  ]),
);

const paperTheme = EditorView.theme({
  "&": {
    height: "100%",
    fontSize: "16px",
    background: "transparent",
    color: "var(--ink)",
  },
  ".cm-scroller": {
    // Match the kn-md preview stack — see globals.css. Sans-serif keeps
    // CJK + Latin glyphs on the same baseline, with PingFang SC / Geist
    // both supporting a true 700 bold.
    fontFamily: "var(--kn-font-body)",
    lineHeight: "1.7",
    padding: "8px 0",
    overflow: "auto",
  },
  ".cm-content": {
    caretColor: "var(--ring)",
    padding: "0",
  },
  ".cm-cursor, .cm-dropCursor": {
    borderLeftColor: "var(--ring)",
    borderLeftWidth: "2px",
  },
  "&.cm-focused .cm-selectionBackground, ::selection": {
    background: "var(--accent-soft) !important",
  },
  ".cm-selectionBackground": {
    background: "var(--accent-tint) !important",
  },
  ".cm-activeLine": {
    background: "transparent",
  },
  ".cm-gutters": {
    display: "none",
  },
  "&.cm-focused": {
    outline: "none",
  },
});

// Module constant: @uiw/react-codemirror reconfigures the whole editor
// whenever this object's identity changes (and each reconfigure mounts a
// fresh theme style module that is never removed).
const BASIC_SETUP = {
  lineNumbers: false,
  foldGutter: false,
  highlightActiveLine: false,
  highlightActiveLineGutter: false,
};

type Props = {
  /**
   * Seeds the editor doc on mount. Updates to this prop AFTER mount are
   * IGNORED (enforced here) — remount via `key=` to reseed, or dispatch
   * into the view from `onViewMount` for an in-place replacement.
   */
  initialValue: string;
  onChange: (next: string) => void;
  onBlur?: () => void;
  readOnly?: boolean;
  /**
   * Returns the latest tree snapshot, or undefined if the cache is
   * empty. Used by the `[[` wiki-link autocomplete to suggest titles
   * without an extra round-trip per keystroke.
   */
  getTree?: () => TreeFolder | undefined;
  /**
   * Async (cache-aware) fetch of a target note's body. Used by the
   * `[[Title#partial` heading completion path. Returning null disables
   * heading completion for that target without breaking the popup.
   */
  getNoteBody?: (noteId: string) => Promise<string | null>;
  /**
   * Cached templates list for the `/` slash command. When present
   * (alongside `fetchTemplateBody` + `substituteTemplate` + the i18n
   * labels), typing `/` at line start opens an inline template picker
   * that inserts the template body at the cursor.
   */
  getTemplates?: () => TemplateSummary[];
  fetchTemplateBody?: (id: string) => Promise<string | null>;
  substituteTemplate?: (body: string) => string;
  templateSlashLabels?: { insert: string; empty: string };
  /**
   * Notified once when CodeMirror has mounted, with the live view.
   * Used by NoteView to attach split-mode scroll-sync listeners on
   * `view.scrollDOM` and to drive editor-side scroll programmatically.
   * Receives `null` on unmount so the parent can drop its ref.
   */
  onViewMount?: (view: EditorView | null) => void;
  /**
   * An image upload or template insert finished after this editor was
   * unmounted: replace `marker` with `replacement` in the note it showed.
   * Called with the props of the editor's last render.
   */
  onDetachedReplace?: DetachedReplace;
};

export function MarkdownEditor({
  initialValue,
  onChange,
  onBlur,
  readOnly,
  getTree,
  getNoteBody,
  getTemplates,
  fetchTemplateBody,
  substituteTemplate,
  templateSlashLabels,
  onViewMount,
  onDetachedReplace,
}: Props) {
  // @uiw/react-codemirror replaces the whole document whenever its
  // `value` prop differs from the doc, so the seed is frozen at mount.
  const [seed] = useState(initialValue);

  // The extensions are built once per mount (rebuilding reconfigures the
  // live editor); their callbacks read the latest props through this
  // ref so e.g. `{{title}}` substitution sees a title renamed in place.
  // After unmount it keeps the last props, which is what a late async
  // edit (`onDetachedReplace`) needs: the note this editor showed.
  const latest = useRef({
    onChange,
    onViewMount,
    onDetachedReplace,
    getTree,
    getNoteBody,
    getTemplates,
    fetchTemplateBody,
    substituteTemplate,
    templateSlashLabels,
  });
  useLayoutEffect(() => {
    latest.current = {
      onChange,
      onViewMount,
      onDetachedReplace,
      getTree,
      getNoteBody,
      getTemplates,
      fetchTemplateBody,
      substituteTemplate,
      templateSlashLabels,
    };
  });
  // Stable identity for the same reason as BASIC_SETUP: `onChange` is a
  // reconfigure trigger in @uiw/react-codemirror, and the parent's
  // handler changes on most of its renders.
  const handleChange = useCallback(
    (next: string) => latest.current.onChange(next),
    [],
  );

  // The wrapper doesn't report unmount; do it here so the parent never
  // keeps (and attaches listeners to) a destroyed view.
  useEffect(() => () => latest.current.onViewMount?.(null), []);

  const extensions = useMemo<Extension[]>(() => {
    // Collect all our domain completion sources into a single
    // `autocompletion()` extension. CM6 doesn't merge multiple
    // separate autocompletion configs cleanly — a single one keeps
    // the keymap + popup behaviour consistent across `[[` and `/`.
    const sources = [];
    if (getTree && getNoteBody) {
      sources.push(
        ...wikilinkSources({
          getTree: () => latest.current.getTree?.(),
          getNoteBody: (id) =>
            latest.current.getNoteBody?.(id) ?? Promise.resolve(null),
        }),
      );
    }
    if (
      getTemplates &&
      fetchTemplateBody &&
      substituteTemplate &&
      templateSlashLabels
    ) {
      sources.push(
        templateSlashSource({
          getTemplates: () => latest.current.getTemplates?.() ?? [],
          fetchTemplateBody: (id) =>
            latest.current.fetchTemplateBody?.(id) ?? Promise.resolve(null),
          substitute: (body) =>
            latest.current.substituteTemplate?.(body) ?? body,
          labels: {
            get insert() {
              return latest.current.templateSlashLabels?.insert ?? "";
            },
            get empty() {
              return latest.current.templateSlashLabels?.empty ?? "";
            },
          },
        }),
      );
    }
    return [
      markdownKeymap,
      markdown({ base: markdownLanguage, codeLanguages: languages }),
      imageUploadExtension(),
      detachedEdits((marker, replacement) =>
        latest.current.onDetachedReplace?.(marker, replacement),
      ),
      richTextPasteExtension(),
      ...(sources.length > 0
        ? [
            autocompletion({
              override: sources,
              activateOnTyping: true,
              closeOnBlur: true,
              icons: false,
            }),
            wikilinkReopenOnDelete(),
          ]
        : []),
      paperTheme,
      EditorView.lineWrapping,
    ];
    // Only which features are enabled is fixed at mount; the callbacks
    // themselves go through `latest`.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <CodeMirror
      // Constant for the lifetime of this mount, so react-codemirror's
      // value-sync effect never pushes text back into the editor.
      value={seed}
      onChange={handleChange}
      onBlur={onBlur}
      extensions={extensions}
      basicSetup={BASIC_SETUP}
      readOnly={readOnly ?? false}
      theme="none"
      style={{ height: "100%" }}
      // @uiw/react-codemirror fires this once after the EditorView is
      // first constructed; the unmount effect above reports null.
      onCreateEditor={(view) => {
        onViewMount?.(view);
      }}
    />
  );
}
