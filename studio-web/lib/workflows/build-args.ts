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

/** Turn form values into the flag-formatted argv the generator expects. */
export function buildArgs(
  params: WorkflowParam[],
  values: ParamValues
): string[] {
  const args: string[] = [];
  for (const p of params) {
    const v = values[p.dest];
    if (p.is_flag) {
      if (v === true) args.push(p.flag);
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
