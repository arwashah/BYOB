"use client";

// Optional: the visitor's own Gemini API key. Kept only in this browser
// (localStorage, never synced to Supabase) and sent with AI requests as the
// X-Gemini-Key header. The server uses it for that one request and never stores it.
// Without one, the server's own key is used.

import { useSyncExternalStore } from "react";

const KEY = "byob-gemini-key";
const listeners = new Set<() => void>();

export function getAiKey(): string {
  try {
    return localStorage.getItem(KEY) ?? "";
  } catch {
    return "";
  }
}

export function setAiKey(value: string) {
  try {
    const v = value.trim();
    if (v) localStorage.setItem(KEY, v);
    else localStorage.removeItem(KEY);
  } catch {}
  listeners.forEach((l) => l());
}

export const aiKeyHeaders = (): Record<string, string> => {
  const k = getAiKey();
  return k ? { "X-Gemini-Key": k } : {};
};

const subscribe = (l: () => void) => {
  listeners.add(l);
  return () => listeners.delete(l);
};
export const useAiKey = () => useSyncExternalStore(subscribe, getAiKey, () => "");
