import { useCallback, useRef, useState } from "react";

/**
 * `useState` that survives a reload and a tab switch.
 *
 * Every form in this app lives inside a tab component that React unmounts when
 * you navigate away, so plain `useState` loses whatever was typed the moment
 * you look at another page. Values are mirrored into localStorage under a
 * namespaced key; a stored value of the wrong type (an old build, a hand-edited
 * entry) is ignored rather than rendered as `NaN`.
 *
 * The third element applies a value that came from the instrument instead of
 * the keyboard: it updates the form and the store but does not mark the tab as
 * user-edited, so a tab nobody has typed in still mirrors the bench.
 */
const PREFIX = "keysight-connect.ui.";

function tabOf(key: string): string {
  return key.split(".")[0];
}

function load<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(PREFIX + key);
    if (raw === null) return fallback;
    const parsed = JSON.parse(raw) as unknown;
    if (Array.isArray(fallback)) {
      return (Array.isArray(parsed) ? (parsed as T) : fallback);
    }
    if (typeof parsed !== typeof fallback) return fallback;
    if (typeof parsed === "number" && !Number.isFinite(parsed)) return fallback;
    return parsed as T;
  } catch {
    return fallback;
  }
}

function store<T>(key: string, value: T, touched: boolean): void {
  try {
    localStorage.setItem(PREFIX + key, JSON.stringify(value));
    if (touched) {
      localStorage.setItem(`${PREFIX}${tabOf(key)}.touched`, "1");
    }
  } catch {
    /* private mode / quota: the form still works, it just forgets */
  }
}

/** True once the user has edited this tab (anything typed there is stored). */
export function hasTabStored(fieldKey: string): boolean {
  try {
    return localStorage.getItem(`${PREFIX}${tabOf(fieldKey)}.touched`) !== null;
  } catch {
    return false;
  }
}

export function useStored<T>(
  key: string,
  initial: T,
): [T, (value: T | ((prev: T) => T)) => void, (value: T) => void] {
  const [value, setValue] = useState<T>(() => load(key, initial));
  const current = useRef(value);
  current.current = value;

  const set = useCallback(
    (next: T | ((prev: T) => T)) => {
      const resolved =
        typeof next === "function" ? (next as (prev: T) => T)(current.current) : next;
      current.current = resolved;
      setValue(resolved);
      store(key, resolved, true);
    },
    [key],
  );

  const applyRemote = useCallback(
    (next: T) => {
      current.current = next;
      setValue(next);
      store(key, next, false);
    },
    [key],
  );

  return [value, set, applyRemote];
}
