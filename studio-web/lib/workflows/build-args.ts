import type { WorkflowParam } from "@/lib/api/client";

export type ParamValues = Record<string, string | boolean>;

/**
 * One option and its value as argv tokens.
 *
 * argparse reads any token that starts with `-` as the next option, not as a
 * value, so `["--container-args", "--unsquash"]` fails with "expected one
 * argument" (#700). The run form pre-fills every field with the generator's
 * own default and sends it back, so a workflow whose default value starts with
 * a dash could not run with its own defaults. Joined into one token
 * (`--flag=value`, or `-xvalue` for a short option) argparse always takes it
 * as the value. Every other value keeps the two-token form people see in a
 * terminal.
 */
function optionTokens(flag: string, value: string): string[] {
  if (!value.startsWith("-")) return [flag, value];
  return flag.startsWith("--") ? [`${flag}=${value}`] : [`${flag}${value}`];
}

/*
 * Flags (#741).
 *
 * A flag's form value is the value its dest will have, which is what the
 * generator sees, and not "is this flag on the command line". The two differ
 * for a store_false flag (`--no-cache`: passing it makes `cache` false) and
 * for flags that share a dest (`--quick-mode` / `--no-quick-mode` both set
 * `quick_mode`). Reading the value as "pass this flag" sent `--no-quick-mode`
 * on every default run, and both flags of a pair, where argparse applies the
 * last.
 */

/** What passing the flag sets its dest to. */
export function flagSets(p: WorkflowParam): boolean {
  return p.sets ?? true;
}

/** The value the dest has when no flag is passed. */
export function flagDefault(p: WorkflowParam): boolean {
  return p.default === true || p.default === "true" || p.default === "True";
}

/** The dest's value as the form holds it now. */
export function flagValue(p: WorkflowParam, values: ParamValues): boolean {
  const v = values[p.dest];
  return typeof v === "boolean" ? v : flagDefault(p);
}

/** Whether the form changed this flag's dest from its default. */
export function flagChanged(p: WorkflowParam, values: ParamValues): boolean {
  return flagValue(p, values) !== flagDefault(p);
}

/** A flag's checkbox is ticked when the flag will be passed. */
export function flagChecked(p: WorkflowParam, values: ParamValues): boolean {
  return flagSets(p) ? flagValue(p, values) : !flagValue(p, values);
}

/** The dest value for a tick or untick of this flag's checkbox. */
export function flagValueFromChecked(p: WorkflowParam, checked: boolean): boolean {
  return flagSets(p) ? checked : !checked;
}

/**
 * The parameters to draw: one control per flag dest. A store_false flag whose
 * dest also has a store_true flag is the same setting, so only the store_true
 * one is shown (its label names the thing being turned on).
 */
export function visibleParams(params: WorkflowParam[]): WorkflowParam[] {
  return params.filter(
    (p) =>
      !(
        p.is_flag &&
        !flagSets(p) &&
        params.some((q) => q !== p && q.is_flag && q.dest === p.dest && flagSets(q))
      )
  );
}

/** Turn form values into the flag-formatted argv the generator expects. */
export function buildArgs(
  params: WorkflowParam[],
  values: ParamValues
): string[] {
  const args: string[] = [];
  const flagDests = new Set<string>();
  for (const p of params) {
    const v = values[p.dest];
    if (p.is_flag) {
      // One decision per dest: nothing at its default, otherwise only the
      // flag that sets the chosen value.
      if (flagDests.has(p.dest)) continue;
      flagDests.add(p.dest);
      if (!flagChanged(p, values)) continue;
      const want = flagValue(p, values);
      const setter = params.find(
        (q) => q.is_flag && q.dest === p.dest && flagSets(q) === want
      );
      if (setter) args.push(setter.flag);
    } else {
      const s = (v ?? "").toString().trim();
      if (s === "") continue;
      if (p.multiple) {
        // argparse wants one token per value. Commas are accepted as well as
        // spaces because "1,7,30" is what people type into a single field.
        // A list value starting with a dash has no one-token spelling, and
        // argparse rejects it on the command line too, so it is left alone.
        args.push(p.flag, ...s.split(/[\s,]+/).filter(Boolean));
      } else {
        args.push(...optionTokens(p.flag, s));
      }
    }
  }
  return args;
}
