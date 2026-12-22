import { useSyncExternalStore } from "react";

/** State that outlives its component: it is still there when the person comes
 *  back to the page, until the app itself is reloaded. `use()` works like
 *  useState; `get` and `set` also from outside, or after the component is gone. */
export function createKeptState<T>(initial: T) {
  let value = initial;
  const listeners = new Set<() => void>();
  const subscribe = (listener: () => void) => {
    listeners.add(listener);
    return () => {
      listeners.delete(listener);
    };
  };
  const get = () => value;
  const set = (next: (now: T) => T) => {
    value = next(value);
    listeners.forEach((listener) => listener());
  };
  return { get, set, use: () => useSyncExternalStore(subscribe, get) };
}
