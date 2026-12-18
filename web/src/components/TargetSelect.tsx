import { useMemo } from "react";
import { Segmented } from "./ui";
import type { AppApi } from "../hooks/useApp";
import type { DeviceLetter } from "../lib/types";

/**
 * Which SMU this tab drives.
 *
 * The choice lives on the server (`settings.targets`), not in this tab's local
 * storage: source/measure and sweep must agree on it, and a reload or a second
 * browser tab has to see the same selection. Only connected cards are offered,
 * so the control cannot select a unit that is not there; with a single unit
 * connected it still renders, so the current target is never invisible.
 */
export type TargetChoice = DeviceLetter | "AB";

export function targetChoice(targets: DeviceLetter[], connected: DeviceLetter[]): TargetChoice {
  const live = targets.filter((letter) => connected.includes(letter));
  if (live.length === 0) return connected[0] ?? "A";
  if (live.length > 1) return "AB";
  return live[0];
}

export function targetLabel(targets: DeviceLetter[], connected: DeviceLetter[]): string {
  const live = targets.filter((letter) => connected.includes(letter));
  if (live.length === 0) return "no unit";
  if (live.length === 1) return `SMU ${live[0]}`;
  return `SMU ${live.join(" + ")}`;
}

export default function TargetSelect({ app, label = "SMU" }: { app: AppApi; label?: string }) {
  const { state, actions } = app;
  const connected = useMemo(
    () =>
      (["A", "B"] as const).filter((letter) => Boolean(state?.devices[letter]?.connected)),
    [state?.devices.A?.connected, state?.devices.B?.connected],
  );
  if (!state) return null;

  const value = targetChoice(state.settings.targets, connected as DeviceLetter[]);
  const options =
    connected.length > 1
      ? ([
          { value: "A", label: "A" },
          { value: "B", label: "B" },
          { value: "AB", label: "A + B" },
        ] as { value: TargetChoice; label: string }[])
      : connected.length === 1
        ? ([{ value: connected[0], label: connected[0] }] as { value: TargetChoice; label: string }[])
        : ([] as { value: TargetChoice; label: string }[]);

  return (
    <div className="wire-select">
      <span className="wire-select-label">{label}</span>
      {options.length ? (
        <Segmented<TargetChoice>
          value={value}
          onChange={(next) => actions.setTargets(next === "AB" ? ["A", "B"] : [next])}
          options={options}
        />
      ) : (
        <span className="field-hint">connect a unit first</span>
      )}
    </div>
  );
}
