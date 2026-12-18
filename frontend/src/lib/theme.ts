import { useSyncExternalStore } from "react";
import { readLocal, writeLocal } from "./hooks";

/** docs/THEME.md: Rosé Pine (dark) by default, Rosé Pine Dawn (light) behind the toggle. */
export type ThemePref = "dark" | "light" | "system";

const KEY = "ra-theme"; // also read by the inline script in index.html
const BG = { dark: "#191724", light: "#faf4ed" };

let current: ThemePref = readStored();
const listeners = new Set<() => void>();

function readStored(): ThemePref {
  const v = readLocal(KEY);
  return v === "light" || v === "system" ? v : "dark";
}

function systemLight(): boolean {
  return window.matchMedia?.("(prefers-color-scheme: light)").matches ?? false;
}

function apply(pref: ThemePref): void {
  document.documentElement.dataset.theme = pref;
  const light = pref === "light" || (pref === "system" && systemLight());
  const meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]');
  if (meta) meta.content = light ? BG.light : BG.dark;
}

export function setThemePref(pref: ThemePref): void {
  current = pref;
  writeLocal(KEY, pref === "dark" ? null : pref);
  apply(pref);
  listeners.forEach((l) => l());
}

/** dark → light → system → dark. */
export function cycleTheme(): void {
  setThemePref(current === "dark" ? "light" : current === "light" ? "system" : "dark");
}

export function useThemePref(): ThemePref {
  return useSyncExternalStore(
    (cb) => {
      listeners.add(cb);
      return () => listeners.delete(cb);
    },
    () => current,
  );
}

apply(current);
window.matchMedia?.("(prefers-color-scheme: light)").addEventListener?.("change", () => {
  if (current === "system") apply(current);
});
