/**
 * Hook driving note-anchored discussions.
 *
 * Each note owns its own lightweight session bucket. Streams keep
 * writing into the bucket they started from even if the user switches
 * notes, so "look at another note" does not implicitly abort or
 * cross-wire an answer.
 */

import { useCallback, useEffect, useRef, useState } from "react";

import i18n from "@/i18n";

import { CHAT_PERSIST_THROTTLE_MS, writeChatMessages } from "./chatPersistence";
import { summarizeToolPayload } from "./ToolTrace";

export type ChatRole = "user" | "assistant" | "tool";
export interface ChatToolTrace {
  id: string;
  name: string;
  status: "calling" | "done" | "error";
  arguments: Record<string, unknown>;
  resultSummary?: string;
}
export interface ChatMessage {
  role: ChatRole;
  content: string;
  tool?: ChatToolTrace;
}
export type ChatStatus = "idle" | "streaming" | "error";
export interface NoteEditProposal {
  id: string;
  noteId: string;
  title?: string;
  oldBody: string;
  newBody: string;
  changed: boolean;
  reason?: string;
  summary?: string;
}
export interface NoteEditApplied {
  id: string;
  noteId: string;
  title?: string;
  changed: boolean;
  summary?: string;
}
export interface PendingNoteEdit {
  oldBody: string;
  newBody: string;
}

export interface ChatSSEEvent {
  type: string;
  id?: string;
  name?: string;
  arguments?: Record<string, unknown>;
  payload?: unknown;
  text?: string;
  final_text?: string;
  message?: unknown;
}

interface NoteChatSession {
  messages: ChatMessage[];
  status: ChatStatus;
  error: string | null;
  abort: AbortController | null;
  proposal: NoteEditProposal | null;
  applied: NoteEditApplied | null;
  listeners: Set<() => void>;
}

export function formatErrorDetail(value: unknown): string {
  if (typeof value === "string") return value;
  if (Array.isArray(value)) {
    return value.map(formatErrorDetail).join("; ");
  }
  if (value && typeof value === "object") {
    const obj = value as Record<string, unknown>;
    if (typeof obj.msg === "string") return obj.msg;
    if (typeof obj.message === "string") return obj.message;
    if (typeof obj.error === "string") return obj.error;
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value ?? "stream error");
}

export function chatHistoryForRequest(messages: ChatMessage[]): ChatMessage[] {
  const history: ChatMessage[] = [];
  for (const m of messages) {
    if (m.role !== "user" && m.role !== "assistant") continue;
    if (m.content.trim() === "") continue;
    const prev = history[history.length - 1];
    // A turn with a tool round can leave several assistant messages
    // (text before the call, the answer after it); they are one reply.
    if (m.role === "assistant" && prev?.role === "assistant") {
      history[history.length - 1] = {
        ...prev,
        content: `${prev.content}\n\n${m.content}`,
      };
    } else {
      history.push(m);
    }
  }
  return history;
}

const sessions = new Map<string, NoteChatSession>();

function storageKey(noteId: string) {
  return `knowlet.discuss.${noteId}`;
}

function loadMessages(noteId: string): ChatMessage[] {
  try {
    const raw = window.localStorage.getItem(storageKey(noteId));
    return raw ? (JSON.parse(raw) as ChatMessage[]) : [];
  } catch {
    return [];
  }
}

function saveMessages(noteId: string, messages: ChatMessage[]) {
  writeChatMessages(storageKey(noteId), messages);
}

const persistTimers = new Map<string, number>();

/** Throttled while the session streams (see chatPersistence.ts); written
 *  immediately once it settles. */
function persistSession(noteId: string, session: NoteChatSession) {
  if (session.status === "streaming") {
    if (persistTimers.has(noteId)) return;
    persistTimers.set(
      noteId,
      window.setTimeout(() => {
        persistTimers.delete(noteId);
        const current = sessions.get(noteId);
        if (current) saveMessages(noteId, current.messages);
      }, CHAT_PERSIST_THROTTLE_MS),
    );
    return;
  }
  const timer = persistTimers.get(noteId);
  if (timer !== undefined) {
    window.clearTimeout(timer);
    persistTimers.delete(noteId);
  }
  saveMessages(noteId, session.messages);
}

function getSession(noteId: string): NoteChatSession {
  const existing = sessions.get(noteId);
  if (existing) return existing;
  const created: NoteChatSession = {
    messages: loadMessages(noteId),
    status: "idle",
    error: null,
    abort: null,
    proposal: null,
    applied: null,
    listeners: new Set(),
  };
  sessions.set(noteId, created);
  return created;
}

function notify(noteId: string) {
  const session = sessions.get(noteId);
  if (!session) return;
  for (const listener of session.listeners) listener();
}

function updateSession(
  noteId: string,
  fn: (session: NoteChatSession) => void,
) {
  const session = getSession(noteId);
  fn(session);
  persistSession(noteId, session);
  notify(noteId);
}

function dropEmptyAssistant(messages: ChatMessage[]): ChatMessage[] {
  const last = messages[messages.length - 1];
  if (last && last.role === "assistant" && last.content === "")
    return messages.slice(0, -1);
  return messages;
}

/** Append a streamed text chunk to the reply in progress. Text that
 *  arrives after a tool message is the model's next round (typically the
 *  answer written from the tool results), so it opens a new assistant
 *  message rather than being dropped. */
export function appendReplyChunk(
  messages: ChatMessage[],
  chunk: string,
): ChatMessage[] {
  const last = messages[messages.length - 1];
  if (last?.role === "assistant") {
    return [
      ...messages.slice(0, -1),
      { ...last, content: last.content + chunk },
    ];
  }
  return [...messages, { role: "assistant", content: chunk }];
}

export function upsertToolCall(
  messages: ChatMessage[],
  ev: ChatSSEEvent,
): ChatMessage[] {
  const name = ev.name || "tool";
  const id = ev.id || `${name}-${Date.now()}`;
  const toolMessage: ChatMessage = {
    role: "tool",
    content: name,
    tool: {
      id,
      name,
      status: "calling",
      arguments: ev.arguments ?? {},
    },
  };
  const pending = messages[messages.length - 1];
  const insertAt =
    pending?.role === "assistant" && pending.content === ""
      ? messages.length - 1
      : messages.length;
  return [
    ...messages.slice(0, insertAt),
    toolMessage,
    ...messages.slice(insertAt),
  ];
}

export function applyToolResult(
  messages: ChatMessage[],
  ev: ChatSSEEvent,
): ChatMessage[] {
  const id = ev.id || "";
  const name = ev.name || "tool";
  const resultSummary = summarizeToolPayload(name, ev.payload);
  let updated = false;
  const next = messages.map((message) => {
    if (
      message.role !== "tool" ||
      !message.tool ||
      updated ||
      (id && message.tool.id !== id)
    ) {
      return message;
    }
    updated = true;
    const failed =
      !!ev.payload &&
      typeof ev.payload === "object" &&
      typeof (ev.payload as Record<string, unknown>).error === "string";
    return {
      ...message,
      tool: {
        ...message.tool,
        status: failed ? ("error" as const) : ("done" as const),
        resultSummary,
      },
    };
  });
  if (updated) return next;
  const inserted = upsertToolCall(messages, {
    type: "tool_call",
    id,
    name,
    arguments: {},
  });
  let fixed = false;
  return inserted.map((message) => {
    if (fixed || message.role !== "tool" || message.tool?.id !== id) {
      return message;
    }
    fixed = true;
    return {
      ...message,
      tool: message.tool
        ? {
            ...message.tool,
            status: "done" as const,
            resultSummary,
          }
        : message.tool,
    };
  });
}

function proposalFromToolResult(ev: ChatSSEEvent): NoteEditProposal | null {
  if (ev.name !== "propose_current_note_edit") return null;
  const payload = ev.payload;
  if (!payload || typeof payload !== "object") return null;
  const obj = payload as Record<string, unknown>;
  const noteId = typeof obj.note_id === "string" ? obj.note_id : "";
  if (
    !noteId ||
    typeof obj.old_body !== "string" ||
    typeof obj.new_body !== "string"
  ) {
    return null;
  }
  const proposal: NoteEditProposal = {
    id: ev.id || `proposal-${Date.now()}`,
    noteId,
    oldBody: obj.old_body,
    newBody: obj.new_body,
    changed: obj.changed === true,
  };
  if (typeof obj.title === "string") proposal.title = obj.title;
  if (typeof obj.reason === "string") proposal.reason = obj.reason;
  if (typeof obj.summary === "string") proposal.summary = obj.summary;
  return proposal;
}

function appliedFromToolResult(ev: ChatSSEEvent): NoteEditApplied | null {
  if (ev.name !== "apply_current_note_edit") return null;
  const payload = ev.payload;
  if (!payload || typeof payload !== "object") return null;
  const obj = payload as Record<string, unknown>;
  if (obj.kind !== "note_edit_applied") return null;
  const noteId = typeof obj.note_id === "string" ? obj.note_id : "";
  if (!noteId) return null;
  const applied: NoteEditApplied = {
    id: ev.id || `applied-${Date.now()}`,
    noteId,
    changed: obj.changed === true,
  };
  if (typeof obj.title === "string") applied.title = obj.title;
  if (typeof obj.summary === "string") applied.summary = obj.summary;
  return applied;
}

export function useNoteChat(noteId: string | null) {
  const [, forceRender] = useState(0);
  const activeNoteRef = useRef<string | null>(noteId);

  useEffect(() => {
    activeNoteRef.current = noteId;
    if (!noteId) {
      forceRender((n) => n + 1);
      return;
    }
    const session = getSession(noteId);
    const listener = () => forceRender((n) => n + 1);
    session.listeners.add(listener);
    forceRender((n) => n + 1);
    return () => {
      session.listeners.delete(listener);
    };
  }, [noteId]);

  const activeSession = noteId ? getSession(noteId) : null;
  const messages = activeSession?.messages ?? [];
  const status = activeSession?.status ?? "idle";
  const error = activeSession?.error ?? null;
  const proposal = activeSession?.proposal ?? null;
  const applied = activeSession?.applied ?? null;

  const appendUserMessage = useCallback(
    (content: string, targetNoteId?: string) => {
      const id = targetNoteId ?? activeNoteRef.current;
      const text = content.trim();
      if (!id || !text) return;
      updateSession(id, (session) => {
        session.error = null;
        session.messages = [...session.messages, { role: "user", content: text }];
      });
    },
    [],
  );

  const appendAssistantMessage = useCallback(
    (content: string, targetNoteId?: string) => {
      const id = targetNoteId ?? activeNoteRef.current;
      if (!id) return;
      updateSession(id, (session) => {
        session.messages = [
          ...session.messages,
          { role: "assistant", content },
        ];
      });
    },
    [],
  );

  const send = useCallback(async (
    text: string,
    options?: { pendingEdit?: PendingNoteEdit | null },
  ) => {
    const id = activeNoteRef.current;
    const trimmed = text.trim();
    if (!trimmed || !id) return;
    const session = getSession(id);
    if (session.status === "streaming") return;
    const history = chatHistoryForRequest(session.messages);
    const ctrl = new AbortController();
    updateSession(id, (s) => {
      s.error = null;
      s.status = "streaming";
      s.abort = ctrl;
      s.messages = [
        ...s.messages,
        { role: "user", content: trimmed },
        { role: "assistant", content: "" },
      ];
    });
    const pending_edit = options?.pendingEdit
      ? {
          old_body: options.pendingEdit.oldBody,
          new_body: options.pendingEdit.newBody,
        }
      : undefined;
    try {
      const r = await fetch(`/api/chat/note/${encodeURIComponent(id)}/stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: trimmed, history, pending_edit }),
        signal: ctrl.signal,
      });
      if (!r.ok || !r.body) {
        let detail = r.statusText;
        try {
          const d = (await r.json()) as { detail?: unknown };
          if (d?.detail) detail = formatErrorDetail(d.detail);
        } catch {
          // body was not JSON
        }
        updateSession(id, (s) => {
          s.error = detail || i18n.t("discuss.requestFailed");
          s.status = "error";
          s.abort = null;
          s.messages = dropEmptyAssistant(s.messages);
        });
        return;
      }
      const reader = r.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      let streamError: string | null = null;
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let idx: number;
        while ((idx = buf.indexOf("\n\n")) !== -1) {
          const block = buf.slice(0, idx).trim();
          buf = buf.slice(idx + 2);
          if (!block.startsWith("data:")) continue;
          let ev: ChatSSEEvent;
          try {
            ev = JSON.parse(block.slice(5).trim()) as ChatSSEEvent;
          } catch {
            continue;
          }
          if (ev.type === "reply_chunk" && ev.text) {
            const chunk = ev.text;
            updateSession(id, (s) => {
              s.messages = appendReplyChunk(s.messages, chunk);
            });
          } else if (ev.type === "tool_call") {
            updateSession(id, (s) => {
              s.messages = upsertToolCall(s.messages, ev);
            });
          } else if (ev.type === "tool_result") {
            const proposalResult = proposalFromToolResult(ev);
            const appliedResult = appliedFromToolResult(ev);
            updateSession(id, (s) => {
              s.messages = applyToolResult(s.messages, ev);
              if (proposalResult) s.proposal = proposalResult;
              if (appliedResult) s.applied = appliedResult;
            });
          } else if (ev.type === "error") {
            streamError = formatErrorDetail(
              ev.message || i18n.t("discuss.streamError"),
            );
          }
        }
      }
      updateSession(id, (s) => {
        s.abort = null;
        if (streamError) {
          s.error = streamError;
          s.status = "error";
          s.messages = dropEmptyAssistant(s.messages);
        } else {
          s.status = "idle";
        }
      });
    } catch (e) {
      if ((e as Error).name === "AbortError") {
        updateSession(id, (s) => {
          s.abort = null;
          s.status = "idle";
        });
        return;
      }
      updateSession(id, (s) => {
        s.error = (e as Error).message || i18n.t("discuss.networkError");
        s.status = "error";
        s.abort = null;
        s.messages = dropEmptyAssistant(s.messages);
      });
    }
  }, []);

  const stop = useCallback(() => {
    const id = activeNoteRef.current;
    if (!id) return;
    updateSession(id, (session) => {
      session.abort?.abort();
      session.abort = null;
      session.status = "idle";
    });
  }, []);

  const reset = useCallback((targetNoteId?: string) => {
    const id = targetNoteId ?? activeNoteRef.current;
    if (!id) return;
    updateSession(id, (session) => {
      session.abort?.abort();
      session.abort = null;
      session.status = "idle";
      session.error = null;
      session.messages = [];
      session.proposal = null;
      session.applied = null;
    });
  }, []);

  const clearProposal = useCallback((targetNoteId?: string) => {
    const id = targetNoteId ?? activeNoteRef.current;
    if (!id) return;
    updateSession(id, (session) => {
      session.proposal = null;
    });
  }, []);

  const clearApplied = useCallback((targetNoteId?: string) => {
    const id = targetNoteId ?? activeNoteRef.current;
    if (!id) return;
    updateSession(id, (session) => {
      session.applied = null;
    });
  }, []);

  return {
    messages,
    status,
    error,
    proposal,
    applied,
    send,
    stop,
    reset,
    clearProposal,
    clearApplied,
    appendUserMessage,
    appendAssistantMessage,
  };
}
