/**
 * InlineEditInput — single source of truth for "tree row enters edit
 * mode" inputs (rename existing entity, name a new one).
 *
 * Why a shared component:
 *
 * - **IME safety**: Chinese / Japanese / Korean input methods deliver
 *   keystrokes via composition events. A naïve `if (e.key === "Enter")
 *   onSubmit()` handler fires when the user only meant to confirm a
 *   pinyin candidate — committing a half-typed name and dropping focus
 *   onto another row that interprets the next keypress as a tree
 *   shortcut. We guard with `isImeComposing` (lib/imeSafe.ts) so Enter /
 *   Esc inside an active composition is treated as IME confirmation only.
 * - **Focus race vs. arborist remounts**: react-arborist clones row
 *   nodes on every store update. Each clone causes our enclosing
 *   <Row> to remount the input. A useEffect-scheduled focus loses to
 *   the second remount; useLayoutEffect runs synchronously after
 *   commit (before paint), keeping the cursor visible across remounts.
 * - **Event isolation**: Enter / Escape inside the input must not
 *   bubble to the tree container — arborist's keyboard handler treats
 *   Enter as "activate selected node", which would re-open / re-edit
 *   the wrong row. `stopPropagation` on every keydown.
 *
 * Used by file-tree row rename (existing entity) and new-note /
 * new-folder placeholder (pending entity). Any future inline-edit site
 * (note title in editor header, tag rename, etc.) should reuse this.
 */

import { useEffect, useLayoutEffect, useRef } from "react";

import { isImeComposing } from "@/lib/imeSafe";

export interface InlineEditInputProps {
  /** Initial value the input opens with. */
  initial: string;
  /** Placeholder shown when value is empty. */
  placeholder?: string;
  /** User pressed Enter outside an IME composition. */
  onSubmit: (value: string) => void;
  /** User pressed Esc outside an IME composition, or clicked outside. */
  onCancel: () => void;
  /** Optional test/data hook. */
  dataTestId?: string;
  /** Override the default tree-row class string. The tree row UX
   * wants a visible border + ring; the note-title edit wants the
   * input to read as a pure replacement for the h1 it's standing
   * in for (no border, transparent bg, same font + size). When
   * provided this entirely replaces the default class string. */
  className?: string;
  /** Inline styles merged on top of the focus-caret defaults. The
   * caret + ring colors stay (caret invisibility was a real
   * dogfood regression on warm paper) — caller's properties win
   * any other key. */
  style?: React.CSSProperties;
}

export function InlineEditInput({
  initial,
  placeholder,
  onSubmit,
  onCancel,
  dataTestId,
  className,
  style,
}: InlineEditInputProps) {
  const ref = useRef<HTMLInputElement | null>(null);

  // useLayoutEffect: synchronous focus right after the commit phase, so
  // the input is focused before the browser paints. This wins the race
  // against arborist's row reclone (which remounts us, re-running this).
  // Mount-only: the component exists only while editing, and re-selecting
  // on every parent re-render would let the next keystroke replace the
  // draft the user has typed so far.
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.focus();
    el.select();
  }, []);

  // Outside-click commits the current value (Finder / VS Code / Notion
  // convention — blur saves, Esc cancels). Empty value is the one
  // exception: blurring with no input becomes a cancel so we don't
  // commit empty titles / folder names. Listen on capture-phase
  // pointerdown to beat Radix's portal-close chain that fires after
  // pointerup.
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const onOutside = (e: PointerEvent) => {
      if (e.target instanceof Node && !el.contains(e.target)) {
        const value = el.value.trim();
        if (value) onSubmit(value);
        else onCancel();
      }
    };
    document.addEventListener("pointerdown", onOutside, true);
    return () => document.removeEventListener("pointerdown", onOutside, true);
  }, [onSubmit, onCancel]);

  return (
    <input
      ref={ref}
      type="text"
      defaultValue={initial}
      placeholder={placeholder}
      data-rename-input="true"
      data-testid={dataTestId}
      className={
        className ??
        "flex-1 rounded-sm border bg-background px-1 text-foreground outline-none ring-2"
      }
      style={{
        // The dogfood report showed caret invisible on the warm paper
        // canvas. Force a high-contrast caret (the dusk-blue ring color)
        // and a clearly visible 2px ring so the user always sees the
        // input is focused even if the cursor itself blinks. Caller
        // overrides win for everything except caretColor.
        borderColor: "var(--ring)",
        // @ts-expect-error css custom prop
        "--tw-ring-color": "var(--ring)",
        ...(style ?? {}),
        // caretColor stays last so caller's typography overrides
        // can't accidentally invisible-fy the caret.
        caretColor: style?.caretColor ?? "var(--ring)",
      }}
      onKeyDown={(e) => {
        // IME composition: Enter / Escape are candidate-confirm /
        // candidate-dismiss for the input method, NOT submit / cancel
        // for our component. Don't act on them.
        if (isImeComposing(e)) {
          // Even during composition we must stop the event from
          // bubbling — arborist's tree-container Enter handler does
          // `setTimeout(() => tree.edit(focusedNode))` which would put
          // a sibling row into edit mode while the user is still
          // composing pinyin.
          e.stopPropagation();
          e.nativeEvent.stopImmediatePropagation();
          return;
        }
        // For non-IME keys: stop the event from reaching arborist's
        // tree-container handlers under all circumstances. React's
        // stopPropagation alone has missed at least one path
        // (arborist's `setTimeout(tree.edit)` fired anyway during the
        // 2026-05-05 dogfood IME test), so use the native form too.
        const stop = () => {
          e.stopPropagation();
          e.nativeEvent.stopImmediatePropagation();
        };
        if (e.key === "Enter") {
          e.preventDefault();
          stop();
          onSubmit(e.currentTarget.value);
        } else if (e.key === "Escape") {
          e.preventDefault();
          stop();
          onCancel();
        } else {
          // Other keys (ArrowUp/Down/Backspace/letter etc.) — keep
          // them inside the input only.
          stop();
        }
      }}
      onPointerDown={(e) => e.stopPropagation()}
      onClick={(e) => e.stopPropagation()}
    />
  );
}
