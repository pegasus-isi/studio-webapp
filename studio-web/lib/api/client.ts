/**
 * API client for studio-api backend.
 *
 * All requests go through /api/ which nginx (prod) or Next.js rewrites (dev)
 * proxies to the FastAPI backend on port 8080.
 */

import { apiUrl } from "@/lib/urls";
import type { ProjectDeleteProgress } from "@/lib/workflows/project-delete";

async function request<T>(
  path: string,
  options?: RequestInit
): Promise<T> {
  const res = await fetch(apiUrl(path), {
    headers: { "Content-Type": "application/json", ...options?.headers },
    ...options,
  });
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    // FastAPI errors are {"detail": "..."} — surface the detail so callers can
    // show the real message (e.g. an npm EACCES install failure) rather than a
    // raw "500: {...}" blob.
    let message = body;
    try {
      const parsed = JSON.parse(body);
      if (parsed && typeof parsed.detail === "string") message = parsed.detail;
    } catch {
      /* body wasn't JSON — keep the raw text */
    }
    throw new Error(message || `Request failed (${res.status})`);
  }
  return res.json();
}

// --- Health ---

export async function getHealth() {
  // channel is a pre-release qualifier ("alpha"); older backends omit it.
  return request<{ status: string; version: string; channel?: string }>(
    "/health"
  );
}

export async function getDetailedHealth() {
  return request<{
    status: string;
    version: string;
    db_ok: boolean;
    pegasus_version: string | null;
    condor_version: string | null;
  }>("/health/detailed");
}

// --- Settings ---

export async function getSettings() {
  return request<{
    llm: LLMConfig | null;
    installed_tools: string[];
  }>("/settings");
}

// --- Container registry (image Build action) ---

export interface RegistrySettings {
  registry: string;
  username: string;
  has_password: boolean;
}

export async function getRegistrySettings() {
  return request<RegistrySettings>("/settings/registry");
}

export async function updateRegistrySettings(data: {
  registry: string;
  username: string;
  password?: string; // omit to keep the stored password; "" clears it
}) {
  return request<RegistrySettings>("/settings/registry", {
    method: "PUT",
    body: JSON.stringify(data),
  });
}

// --- Workflow discovery (extra scan roots / exclude fragments, #306) ---

export interface WorkflowScanSettings {
  /** User-added directories scanned for runs, merged with the env default. */
  roots: string[];
  /** User-added exclude fragments, merged with the builtin list. */
  excludes: string[];
  /** Roots that don't exist right now (unmounted volume, typo) — scanned
      anyway once they appear, but worth surfacing. */
  missing_roots: string[];
  defaults: {
    scan_root: string;
    workflows_dir: string;
    builtin_excludes: string[];
  };
}

export async function getWorkflowScanSettings() {
  return request<WorkflowScanSettings>("/settings/workflow-scan");
}

export async function updateWorkflowScanSettings(data: {
  roots: string[];
  excludes: string[];
}) {
  return request<WorkflowScanSettings>("/settings/workflow-scan", {
    method: "PUT",
    body: JSON.stringify(data),
  });
}

// --- Planning location ---

export type PlanMode = "auto" | "remote" | "local";

export interface PlanningSettings {
  /** The stored preference. */
  mode: PlanMode;
  choices: PlanMode[];
  /** What the next run will actually do — with `auto` this is a detection
      result, so it is shown rather than left to be guessed at. */
  effective: "remote" | "local";
  /** Where `effective` came from: setting | env | detected | no-condor |
      fallback. */
  source: string;
  /** null when undetermined — must not be rendered as "co-located". */
  submit_host_is_remote: boolean | null;
  env_default: string;
}

export async function getPlanningSettings() {
  return request<PlanningSettings>("/settings/planning");
}

export async function updatePlanningSettings(mode: PlanMode) {
  return request<PlanningSettings>("/settings/planning", {
    method: "PUT",
    body: JSON.stringify({ mode }),
  });
}

// --- Workflow secrets (credentials a generator reads from its environment) ---

export interface WorkflowSecretsSettings {
  /** Names and timestamps only — values are write-only server-side. */
  secrets: { name: string; updated_at: string }[];
  /** False when no master key is configured, so values sit in plaintext. */
  encrypted_at_rest: boolean;
}

export async function getWorkflowSecrets() {
  return request<WorkflowSecretsSettings>("/settings/workflow-secrets");
}

export async function setWorkflowSecret(name: string, value: string) {
  return request<WorkflowSecretsSettings>("/settings/workflow-secrets", {
    method: "PUT",
    body: JSON.stringify({ name, value }),
  });
}

export async function deleteWorkflowSecret(name: string) {
  return request<WorkflowSecretsSettings>(
    `/settings/workflow-secrets/${encodeURIComponent(name)}`,
    { method: "DELETE" }
  );
}

// --- LLM ---

export interface LLMConfig {
  provider: string;
  model: string | null;
  // Keys are write-only server-side: GETs only report whether one is saved.
  has_api_key: boolean;
  base_url: string | null;
  extra_config: Record<string, unknown>;
  updated_at: string | null;
}

export interface LLMConfigRequest {
  provider: string;
  model?: string | null;
  api_key?: string | null;
  base_url?: string | null;
}

export interface ProviderInfo {
  id: string;
  name: string;
  base_url: string | null;
  default_model: string;
  api_key_env: string | null;
}

export async function getLLMConfig() {
  return request<LLMConfig>("/llm/config");
}

export async function updateLLMConfig(config: LLMConfigRequest) {
  return request<LLMConfig>("/llm/config", {
    method: "PUT",
    body: JSON.stringify(config),
  });
}

export async function getProviders() {
  return request<{ providers: ProviderInfo[] }>("/llm/providers");
}

export async function validateProvider(data: {
  provider: string;
  api_key: string;
  base_url?: string | null;
}) {
  return request<{ valid: boolean; models: string[]; error: string | null }>(
    "/llm/validate",
    { method: "POST", body: JSON.stringify(data) }
  );
}

// --- Provider Configs (multi-provider) ---

export interface ProviderConfig {
  provider_id: string;
  name: string;
  // Write-only key, as in LLMConfig.
  has_api_key: boolean;
  base_url: string;
  default_model: string;
  is_active: boolean;
  updated_at: string | null;
}

export interface ProviderConfigRequest {
  provider_id: string;
  name: string;
  api_key?: string;
  base_url?: string;
  default_model?: string;
  is_active?: boolean;
}

export async function getProviderConfigs() {
  return request<{ configs: ProviderConfig[] }>("/llm/provider-configs");
}

// Models a saved provider offers, resolved server-side with its STORED key
// (the browser never sees saved keys).
export async function getSavedProviderModels(providerId: string) {
  return request<{ valid: boolean; models: string[]; error: string | null }>(
    `/llm/provider-configs/${providerId}/models`
  );
}

export async function upsertProviderConfig(config: ProviderConfigRequest) {
  return request<ProviderConfig>("/llm/provider-configs", {
    method: "PUT",
    body: JSON.stringify(config),
  });
}

export async function activateProvider(providerId: string) {
  return request<ProviderConfig>(
    `/llm/provider-configs/${providerId}/activate`,
    { method: "POST" }
  );
}

export async function deleteProviderConfig(providerId: string) {
  return request<{ status: string }>(`/llm/provider-configs/${providerId}`, {
    method: "DELETE",
  });
}

// --- Tools ---

export interface ToolInfo {
  id: string;
  name: string;
  vendor: string;
  description: string;
  type: "terminal" | "web";
  supports_mcp: boolean;
  supports_web: boolean;
  required_env: string[];
  paid?: boolean;
  icon: string | null;
  homepage: string | null;
}

export interface ToolDetail {
  info: ToolInfo;
  installed: boolean;
  status: string | null;
  process_pid: number | null;
  web_port: number | null;
}

export async function getTools() {
  return request<{ tools: ToolDetail[] }>("/tools");
}

export async function getTool(id: string) {
  return request<ToolDetail>(`/tools/${id}`);
}

export async function installTool(id: string) {
  return request<{ tool_id: string; status: string }>(`/tools/${id}/install`, {
    method: "POST",
  });
}

export async function uninstallTool(id: string) {
  return request<{ tool_id: string; status: string }>(
    `/tools/${id}/uninstall`,
    { method: "POST" }
  );
}

export async function startTool(id: string) {
  return request<{ status: string; pid?: number; port?: number }>(
    `/tools/${id}/start`,
    { method: "POST" }
  );
}

export async function stopTool(id: string) {
  return request<{ status: string }>(`/tools/${id}/stop`, { method: "POST" });
}

export async function getToolStatus(id: string) {
  return request<{ tool_id: string; running: boolean }>(`/tools/${id}/status`);
}

// --- Workflows ---

export interface WorkflowRun {
  run_id: string;
  // Submit-dir name for display ("run0001"). Prefixed with the submit base
  // ("submit/run0002") when the project holds runs from more than one base,
  // so two runs with the same number cannot read alike.
  run_name: string;
  submit_base?: string;
  planned_at?: number;
  name: string;
  run_dir: string;
  status: string;
  total_jobs: number;
  completed_jobs: number;
  failed_jobs: number;
  running_jobs?: number;
  queued_jobs?: number;
  /** Steps left without a result when the run ended; 0 while it is going. */
  unfinished_jobs?: number;
  exec_site: string | null;
  created_at: string;
  updated_at: string;
  /** "studio" (the Run button), "agent", or null: no record on the run. */
  submitted_by?: string | null;
  /** The agent's tool id ("opencode", "claude-code", ...) when submitted_by is "agent". */
  agent?: string | null;
}

export async function getWorkflows() {
  return request<{ workflows: WorkflowRun[] }>("/workflows");
}

export async function getWorkflow(id: string) {
  return request<Record<string, unknown>>(`/workflows/${id}`);
}

export async function getWorkflowJobs(id: string) {
  return request<{ run_id: string; jobs: Record<string, unknown>[] }>(
    `/workflows/${id}/jobs`
  );
}

export async function analyzeWorkflow(id: string) {
  return request<{ run_id: string; analysis: string }>(
    `/workflows/${id}/analyze`,
    { method: "POST" }
  );
}

/** Take a run out of the Condor queue, leaving its directory (and logs) intact. */
export async function cancelWorkflow(id: string) {
  return request<{ run_id: string; status: string; output?: string }>(
    `/workflows/${id}/cancel`,
    { method: "POST" }
  );
}

export async function deleteWorkflow(id: string) {
  return request<Record<string, unknown>>(`/workflows/${id}`, {
    method: "DELETE",
  });
}

export async function submitWorkflow(
  workflowDir: string,
  site = "condorpool",
  outputSite = "local"
) {
  const qs = new URLSearchParams({
    workflow_dir: workflowDir,
    site,
    output_site: outputSite,
  });
  return request<{ status: string; run_dir?: string; output?: string }>(
    `/workflows/submit?${qs}`,
    { method: "POST" }
  );
}

// --- Workflow Projects ---

export interface WorkflowProjectRun {
  run_id: string;
  // Submit-dir name for display ("run0001"). Prefixed with the submit base
  // ("submit/run0002") when the project holds runs from more than one base,
  // so two runs with the same number cannot read alike.
  run_name: string;
  submit_base?: string;
  planned_at?: number;
  name: string;
  run_dir: string;
  status: string;
  /** Path relative to $HOME (JupyterLab's root); "" when outside it. */
  jupyter_path: string;
  /** See WorkflowRun.submitted_by. */
  submitted_by?: string | null;
  agent?: string | null;
}

export interface WorkflowProject {
  project_id: string;
  name: string;
  project_dir: string;
  status: string;
  /** Path relative to $HOME (JupyterLab's root); "" when outside it. */
  jupyter_path: string;
  has_generator: boolean;
  has_workflow_yml: boolean;
  has_container_def: boolean;
  runs: WorkflowProjectRun[];
  /** Run directories a delete would remove, including any not in `runs`. */
  runs_on_disk?: number;
}

export async function getWorkflowProjects() {
  return request<{ projects: WorkflowProject[] }>("/workflows/projects");
}

// Parameter schema discovered per workflow (different generators expose
// different arguments).
/**
 * Widget hint from argparse introspection (#241, Phase 3).
 *
 * A hint, not a contract: every value is still a string on the command line.
 * Anything unrecognised must render as a plain text input.
 */
export type ParamType =
  | "text"
  | "integer"
  | "number"
  | "boolean"
  | "choice"
  | "file"
  | "directory"
  | "date";

export interface WorkflowParam {
  dest: string;
  flag: string;
  flags?: string[];
  help: string;
  default: string | boolean | null;
  required: boolean;
  is_flag: boolean;
  /** For a flag: what passing it sets its dest to (`false` for store_false).
   *  Absent from older backends, which only described store_true well. */
  sets?: boolean | null;
  choices: string[] | null;
  // Phase 3 hints. Optional so a backend that predates them (or an
  // introspection fallback that returns a bare schema) still renders.
  type?: ParamType;
  /** Human label, preferring the author's help text over the flag name. */
  label?: string;
  /** Plumbing rather than science — belongs under "More options". */
  advanced?: boolean;
  /** List-valued (`nargs="+"` etc.): split the text into one token per value
      after a single flag. */
  multiple?: boolean;
}

export interface ProjectParams {
  project_id: string;
  generator: {
    params: WorkflowParam[];
    mutex_required: string[][];
    /** Environment variables the generator's source reads — the credentials it
        wants, detected by scanning rather than declared, so a hint and not a
        contract. Absent on a backend that predates the scan. */
    env_vars?: string[];
  };
  plan: { params: WorkflowParam[] };
  /** Sites this project can plan against, from its sites.yml, a hosted site
      catalog and the deployment's defaults; "local" first. Absent on a
      backend that predates it — fall back to the fixed local/condorpool pair. */
  sites?: {
    default: string;
    sites: ExecutionSite[];
  };
}

export interface ExecutionSite {
  name: string;
  /** "condor", "slurm", "batch" (another scheduler), or null if unknown. */
  style: string | null;
  /** Where the site came from: "project" (its sites.yml), "hosted",
      "deployment" or "default". */
  source: string;
  /** The cluster's own name when a hosted catalog defines the site
      ("Unity (UMass)", "Studio's own pool"); null otherwise, and absent on a
      backend that predates it. */
  label?: string | null;
  /** Kept out of the main "Choose where to run the workflow" choice (still selectable under
      "more places"): a generator-written condorpool once a cluster has been
      chosen (#518). Absent on a backend that predates it. */
  advanced?: boolean;
  /** False when the cluster's catalog wants allocation details that are
      not set; `missing` then names them as the Resources form does (#516).
      Absent on a backend that predates it. */
  configured?: boolean;
  missing?: string[];
}

export async function renameWorkflowProject(projectId: string, name: string) {
  return request<{
    status: string;
    project_id: string;
    project_dir: string;
    catalogs_updated: string[];
    records_updated: number;
  }>(`/workflows/projects/${encodeURIComponent(projectId)}/rename`, {
    method: "POST",
    body: JSON.stringify({ name }),
  });
}

export async function deleteWorkflowProject(projectId: string) {
  return request<{ project_id: string; status: string }>(
    `/workflows/projects/${encodeURIComponent(projectId)}`,
    { method: "DELETE" }
  );
}

/** Progress of a running (or just finished) project delete; 404 when none. */
export async function getProjectDeleteProgress(projectId: string) {
  return request<ProjectDeleteProgress>(
    `/workflows/projects/${encodeURIComponent(projectId)}/delete`
  );
}

export async function getProjectParams(projectId: string) {
  return request<ProjectParams>(
    `/workflows/projects/${encodeURIComponent(projectId)}/params`
  );
}

export async function generateWorkflow(
  projectId: string,
  args: string[] = [],
  /** Where it will be planned; set as a gromacs-template generator's -e (#466). */
  site?: string
) {
  return request<{ status: string; output: string }>(
    `/workflows/projects/${encodeURIComponent(projectId)}/generate`,
    { method: "POST", body: JSON.stringify({ args, site: site || undefined }) }
  );
}

export interface PlanOptions {
  site?: string;
  output_site?: string;
  // Run action only: the planned run dir (from a prior Plan) to submit.
  run_dir?: string;
}

export async function planWorkflow(projectId: string, opts: PlanOptions = {}) {
  return request<{ status: string; output: string; run_dir?: string }>(
    `/workflows/projects/${encodeURIComponent(projectId)}/plan`,
    { method: "POST", body: JSON.stringify(opts) }
  );
}

export async function submitWorkflowProject(
  projectId: string,
  opts: PlanOptions = {}
) {
  return request<{ project_id: string; status: string; run_dir?: string; output?: string }>(
    `/workflows/projects/${encodeURIComponent(projectId)}/submit`,
    { method: "POST", body: JSON.stringify(opts) }
  );
}

// --- Unified Run flow (#241, Phase 1) ---
//
// One Run action replacing the Generate / Build / Plan / Run button row. The
// flow runs server-side and outlives the request that starts it, so the three
// calls here are start, reattach, and (via EventSource) follow.

export type RunFlowStageStatus =
  | "pending"
  | "running"
  | "done"
  | "skipped"
  | "failed";

export interface RunFlowStage {
  key: string;
  /** Already in the user's terms — render as-is, don't re-map. */
  label: string;
  status: RunFlowStageStatus;
  detail: string;
}

export interface RunFlowFailure {
  stage: string;
  /** What went wrong, in plain language. */
  cause: string;
  /** What to do about it. Never empty. */
  action: string;
  /** Raw log — collapsed by default, never discarded. */
  technical: string;
}

export interface RunFlowSnapshot {
  flow_id?: string;
  project_id: string;
  state: "running" | "succeeded" | "failed" | null;
  stages?: RunFlowStage[];
  failure?: RunFlowFailure | null;
  run_dir?: string;
  /** The run's id in the workflows list (braindump `wf_uuid`), for linking. */
  run_id?: string;
  /**
   * When the run was sent, as wall-clock epoch seconds; null until then.
   * Format it in the browser's timezone. `succeeded` means only that the run
   * started, so this is shown as a time, not as a live status (#694).
   */
  submitted_at?: number | null;
  active: boolean;
}

export interface RunFlowOptions {
  args?: string[];
  site?: string;
  output_site?: string;
  force_build?: boolean;
  /** Which machines this workflow's steps may use, recorded in its
   *  pegasus.properties (services/run_placement.py). */
  placement?: Placement;
  /** Re-run from this step, reusing earlier outputs for the steps before it
   *  (studio-api services/rerun.py, #680). Omitted runs every step. */
  rerun_from?: string;
}

export type Placement = "annex" | "elsewhere";

/** A step of a workflow, by job name; `count` jobs share it. */
export interface WorkflowStep {
  name: string;
  count: number;
}

/** What a re-run from a step would run and reuse — an estimate made before
 *  Generate; the Run flow reports what Pegasus actually planned. */
export interface RerunPreview {
  from_step: string;
  run: WorkflowStep[];
  reused: WorkflowStep[];
  /** Inputs of re-run steps no earlier run kept, and the step that makes them. */
  missing: { file: string; step: string }[];
  /** Run directory names the reused files came from. */
  sources: string[];
  files: number;
}

export async function getWorkflowSteps(projectId: string) {
  return request<{ steps: WorkflowStep[]; unavailable: string | null; reusable: boolean }>(
    `/workflows/projects/${encodeURIComponent(projectId)}/steps`
  );
}

export async function getRerunPreview(projectId: string, fromStep: string) {
  return request<RerunPreview>(
    `/workflows/projects/${encodeURIComponent(projectId)}/rerun-preview?from_step=${encodeURIComponent(fromStep)}`
  );
}

/** Keeping a project's intermediate files so a re-run can start mid-workflow
 *  (studio-api services/intermediates.py, #683). Hosted Studio only. */
export interface IntermediatesState {
  available: boolean;
  enabled: boolean;
  /** Runs whose scratch holds kept files (oldest first), their total size,
   *  and when they go if the project has no further run. */
  kept: { runs: string[]; bytes: number; expires_at: string } | null;
}

export async function getIntermediates(projectId: string) {
  return request<IntermediatesState>(
    `/workflows/projects/${encodeURIComponent(projectId)}/intermediates`
  );
}

export async function setIntermediates(projectId: string, keep: boolean) {
  return request<IntermediatesState>(
    `/workflows/projects/${encodeURIComponent(projectId)}/intermediates`,
    { method: "PUT", body: JSON.stringify({ keep }) }
  );
}

export interface PlacementState {
  /** null when the workflow sets its own requirements (`foreign`). */
  placement: Placement | null;
  /** "workflow": its pegasus.properties decides; "default": everywhere else. */
  source: "workflow" | "default";
  foreign: string | null;
}

export async function getPlacement(projectId: string, site: string) {
  return request<PlacementState>(
    `/workflows/projects/${encodeURIComponent(projectId)}/placement?site=${encodeURIComponent(site)}`
  );
}

export async function setPlacement(projectId: string, site: string, placement: Placement) {
  return request<PlacementState>(
    `/workflows/projects/${encodeURIComponent(projectId)}/placement`,
    { method: "PUT", body: JSON.stringify({ site, placement }) }
  );
}

/** The steps a workflow itself says need a GPU (#576). */
export async function getGpuSteps(projectId: string) {
  return request<{ project_id: string; steps: string[] }>(
    `/workflows/projects/${encodeURIComponent(projectId)}/gpu-steps`
  );
}

export async function startRunFlow(
  projectId: string,
  opts: RunFlowOptions = {}
) {
  return request<RunFlowSnapshot>(
    `/workflows/projects/${encodeURIComponent(projectId)}/run-flow`,
    { method: "POST", body: JSON.stringify(opts) }
  );
}

export async function getRunFlow(projectId: string) {
  return request<RunFlowSnapshot>(
    `/workflows/projects/${encodeURIComponent(projectId)}/run-flow`
  );
}

/**
 * The Active Context block for a workflow or run, as text.
 *
 * The OpenCode engine's loop is not ours, so the panel fetches the block and
 * sends it as a synthetic prompt part (#367), resolved per turn and rendered
 * as a collapsed context chip rather than prose.
 */
export async function getChatScopeBlock(type: string, id: string) {
  return request<{ block: string | null }>(
    `/chat/scope-block?type=${encodeURIComponent(type)}&id=${encodeURIComponent(id)}`
  );
}

// --- UI preferences (per-user rollout flag) ---

export interface UIPreferences {
  /**
   * The simplified interface: one Run action, and a sidebar that leads with
   * what a scientist does rather than what the infrastructure offers. On by
   * default; turning it off restores the four Pegasus verbs and the full nav.
   */
  simple_run: boolean;
  /** Run form's Advanced disclosure (the individual verbs). */
  advanced_open: boolean;
  welcome_dismissed: boolean;
  /** Sidebar's Advanced group (Resources, Terminal). */
  nav_advanced_open: boolean;
  /** Skip the landing page at `/` and open Home directly (#370). */
  skip_welcome: boolean;
  /** Open the guided tour on every login (once per browser session). */
  tour_on_login: boolean;
  /** Where extra computing power comes from, on the hosted Resources page
   *  (#532): Studio's own pool, or an annex from a cluster the user has. */
  resource_source: "pool" | "annex";
}

export async function getUIPreferences() {
  return request<UIPreferences>("/settings/ui");
}

export async function updateUIPreferences(prefs: UIPreferences) {
  return request<UIPreferences>("/settings/ui", {
    method: "PUT",
    body: JSON.stringify(prefs),
  });
}

// --- Run outputs (#241, Phase 4) ---

export interface OutputFile {
  /** Path relative to the run's output directory. */
  path: string;
  name: string;
  size: number;
  modified: string;
  kind: "image" | "table" | "text" | "pdf" | "html" | "binary";
  /** Decided server-side, so the size threshold can't drift between the two. */
  previewable: boolean;
  /** Too big to show whole: the preview shows its start (#460). */
  partial?: boolean;
}

export interface RunOutputs {
  run_id: string;
  output_dir: string | null;
  /**
   * How the output directory was located. "catalog" = the workflow declared
   * it, so an empty listing means "nothing produced yet". "convention" = we
   * guessed from a directory name. "none" = we couldn't tell where this
   * workflow puts results, which is NOT the same as there being none.
   */
  found_via: "catalog" | "convention" | "none";
  exists: boolean;
  total: number;
  files: OutputFile[];
  /** The walk hit its ceiling — more files exist than are listed. */
  truncated: boolean;
  offset: number;
  limit: number;
}

export async function getRunOutputs(
  runId: string,
  opts: { offset?: number; limit?: number } = {}
) {
  const query = new URLSearchParams();
  if (opts.offset) query.set("offset", String(opts.offset));
  if (opts.limit) query.set("limit", String(opts.limit));
  const suffix = query.toString() ? `?${query}` : "";
  return request<RunOutputs>(
    `/workflows/${encodeURIComponent(runId)}/outputs${suffix}`
  );
}

/** URL for previewing or downloading one output file. */
export function runOutputFileUrl(
  runId: string,
  path: string,
  download = false
): string {
  const query = new URLSearchParams({ path });
  if (download) query.set("download", "1");
  return apiUrl(
    `workflows/${encodeURIComponent(runId)}/outputs/file?${query}`
  );
}

// --- A job's files (the graph's job panel) ---

/** Where a job's file can be opened: a staged-out result, the run's scratch
 *  directory (gone once cleanup runs), or a local input in the project. */
export type FileLocation = "result" | "scratch" | "project";

export interface JobFile {
  lfn: string;
  name: string;
  link: "input" | "output";
  stage_out: boolean;
  kind: OutputFile["kind"];
  /** Null when the file exists nowhere Studio can read (not produced yet,
   *  cleaned up, or a remote input). It is still listed. */
  location: FileLocation | null;
  path: string | null;
  size: number | null;
  previewable: boolean;
  partial?: boolean;
}

export interface JobFiles {
  job_id: string;
  /** False for Pegasus's own jobs (stage-in, cleanup…), which use no files of
   *  the workflow's own. */
  job_found: boolean;
  files: JobFile[];
}

export async function getRunJobFiles(runId: string, jobId: string) {
  return request<JobFiles>(
    `/workflows/${encodeURIComponent(runId)}/jobs/${encodeURIComponent(jobId)}/files`
  );
}

export async function getProjectJobFiles(projectId: string, jobId: string) {
  return request<JobFiles>(
    `/workflows/projects/${encodeURIComponent(projectId)}/jobs/${encodeURIComponent(jobId)}/files`
  );
}

function lfnQuery(lfns: string[]): string {
  const q = new URLSearchParams();
  for (const l of lfns) q.append("lfn", l);
  return q.toString();
}

export async function getRunFilesInfo(runId: string, lfns: string[]) {
  return request<JobFiles>(
    `/workflows/${encodeURIComponent(runId)}/files/info?${lfnQuery(lfns)}`
  );
}

export async function getProjectFilesInfo(projectId: string, lfns: string[]) {
  return request<JobFiles>(
    `/workflows/projects/${encodeURIComponent(projectId)}/files/info?${lfnQuery(lfns)}`
  );
}

export function runFileContentUrl(
  runId: string,
  location: FileLocation,
  path: string,
  download = false
): string {
  const query = new URLSearchParams({ location, path });
  if (download) query.set("download", "1");
  return apiUrl(`workflows/${encodeURIComponent(runId)}/files/content?${query}`);
}

export function projectFileContentUrl(
  projectId: string,
  path: string,
  download = false
): string {
  const query = new URLSearchParams({ path });
  if (download) query.set("download", "1");
  return apiUrl(
    `workflows/projects/${encodeURIComponent(projectId)}/files/content?${query}`
  );
}

// --- Runtime failure diagnosis (#241, Phase 5) ---

export interface DiagnosisCard {
  kind: "job" | "held";
  /** The step that failed, named as the workflow names it. "" for holds. */
  step: string;
  /** What went wrong, in plain language. */
  cause: string;
  /** What to do about it. Never empty — a cause without an action isn't help. */
  action: string;
  exitcode: number | string | null;
  /** Raw stderr or hold reason. Kept, never led with. */
  technical: string;
}

export async function getRunDiagnosis(runId: string) {
  return request<{ run_id: string; cards: DiagnosisCard[]; total: number }>(
    `/workflows/${encodeURIComponent(runId)}/diagnosis`
  );
}

export interface RunEstimate {
  remaining_seconds: number;
  method: string;
  confidence: "low" | "medium" | "high";
  coverage: number;
  remaining_jobs: number;
  parallelism: number;
}

/** A running step well past its usual time (#586). */
export interface SlowStep {
  job_id: string;
  transformation: string;
  running_seconds: number;
  usual_seconds: number;
  basis: "this run" | "earlier runs";
  samples: number;
  host: string | null;
  /** False: holds a slot, but monitord never saw it start. */
  started: boolean;
}

export async function getSlowSteps(runId: string) {
  return request<{ run_id: string; steps: SlowStep[] }>(
    `/workflows/${encodeURIComponent(runId)}/slow-steps`
  );
}

export async function getWorkflowEstimate(id: string) {
  return request<{ run_id: string; estimate: RunEstimate | null }>(
    `/workflows/${encodeURIComponent(id)}/estimate`
  );
}

// --- Dashboard ---

export interface DashboardData {
  ai: {
    skills: SkillMeta[];
    agents: AgentInfo[];
  };
  projects: { total: number; by_status: Record<string, number> };
  runs: {
    total: number;
    by_status: Record<string, number>;
    recent: {
      run_id: string;
      run_name: string;
      name: string;
      status: string;
      total_jobs: number;
      completed_jobs: number;
      failed_jobs: number;
      timestamp: string | null;
    }[];
  };
  resources: ProvisioningStatus;
  versions: { pegasus: string | null; condor: string | null };
  notifications: { unread: number };
}

export async function getDashboard() {
  return request<DashboardData>("/dashboard");
}

// --- Provisioning ---

export interface PoolBucket {
  label?: string;
  total_cpus: number;
  idle_cpus: number;
  total_gpus: number;
  idle_gpus: number;
  total_memory_mb: number;
  idle_memory_mb: number;
  machines: number;
  slots: number;
}

export interface PoolSummary extends PoolBucket {
  available: boolean;
  error?: string;
  pools: Record<string, PoolBucket>;
}

export interface WorkflowDemand {
  name: string | null;
  idle_jobs: number;
  running_jobs: number;
  held_jobs: number;
  idle_cpus_requested: number;
  idle_gpus_requested: number;
  idle_memory_mb_requested: number;
  oldest_idle_seconds: number | null;
  held_reason: string | null;
}

export interface QueueDemand {
  available: boolean;
  error?: string;
  total_jobs: number;
  idle_jobs: number;
  running_jobs: number;
  held_jobs: number;
  idle_cpus_requested: number;
  idle_gpus_requested: number;
  idle_memory_mb_requested: number;
  oldest_idle_seconds: number | null;
  held_reasons: string[];
  by_workflow: Record<string, WorkflowDemand>;
}

export interface PressureFinding {
  kind: string;
  severity: string;
  title: string;
  detail: string;
  delta: Record<string, number>;
}

/** Which kind of install this is (#532): the hosted deployment, where extra
 *  compute is an annex the user leases, or the Open OnDemand app, where the
 *  cluster is the install. The Resources page shows different cards. */
export type Deployment = "hosted" | "ood";

/** The user's HTCondor annex, as `htcondor annex status <user>` reads it
 *  (services/annex.py). Only on the hosted deployment. */
/** The setup tarball `htcondor annex create` left under ~/.studio/annex (#534). */
export interface AnnexBundle {
  filename: string;
  /** Where it sits in the pod (under ~/.studio/annex); informational. */
  path: string;
  size: number;
  created_at: number;
  /** Whether this file's own request (the one running in its directory) is
   *  still open on the access point (#574). */
  request_open?: boolean;
}

export interface AnnexStatus {
  available: boolean;
  error?: string;
  /** The annex the access point sends this user's jobs to: their username. */
  name: string;
  bundle?: AnnexBundle | null;
  established?: boolean;
  nodes?: number;
  total_cpus?: number;
  busy_cpus?: number;
  /** GPUs the annex's nodes advertise, and how many are claimed (#570). */
  total_gpus?: number;
  busy_gpus?: number;
  /** held: request jobs on hold (#558); removed or completed ones are left out. */
  requests?: { total: number; pending: number; active: number; retired: number; held?: number; untracked?: number };
  /** Nodes from setup files whose request is gone (#584): capacity, but unreliable. */
  untracked_nodes?: number;
  /** The first held request's HoldReason, verbatim. */
  hold_reason?: string | null;
  jobs?: { total: number; running: number; idle: number; held: number };
  /** Whether the access point refuses to create an annex with nothing
   *  queued for it (HTCondor's default; HPC_ANNEX_REQUIRE_JOB). */
  requires_jobs?: boolean;
  oldest_started_at?: number | null;
  oldest_retires_at?: number | null;
  /** One entry per node, from its partitionable slot (#713). */
  node_list?: AnnexNode[];
  checked_at?: number;
}

/** One node of the user's annex: a cluster node or a joined VM. */
export interface AnnexNode {
  /** The machine name the node advertises (a VM's hostname). */
  name: string;
  os: string | null;
  arch: string | null;
  /** The IPv4 it connects from (the public one for a VM behind NAT). */
  address: string | null;
  cpus: number;
  busy_cpus: number;
  gpus: number;
  busy_gpus: number;
  memory_mb: number;
  busy_memory_mb: number;
  disk_mb: number;
  /** Disk no running step has claimed. */
  free_disk_mb: number;
  apptainer: boolean;
  /** Steps running on it now. */
  steps: number;
  started_at: number | null;
  retires_at: number | null;
  /** From a setup file whose request was closed (#584). */
  untracked: boolean;
}

export interface ProvisioningStatus {
  available: boolean;
  pool: Partial<PoolSummary> & { available: boolean; error?: string };
  demand: Partial<QueueDemand> & { available: boolean; error?: string };
  pressure: PressureFinding[];
  deployment?: Deployment;
  annex?: AnnexStatus;
  // OSPool (OSG) — user-scoped: capacity available to burst into + this user's
  // own claimed slots. Other users' tasks are excluded. Own longer cache.
  ospool?: {
    available: boolean;
    error?: string;
    cm?: string | null;
    owner?: string;
    avail_cpus?: number;
    avail_gpus?: number;
    avail_memory_mb?: number;
    avail_slots?: number;
    mine?: {
      cpus: number;
      gpus: number;
      memory_mb: number;
      slots: number;
      machines: number;
    };
  };
  checked_at?: number;
}

export async function getProvisioningStatus() {
  return request<ProvisioningStatus>("/provisioning/status");
}

/** Run `htcondor annex create <user>` here; the tarball is kept for download. */
export async function createAnnexBundle() {
  return request<{ ok: boolean; bundle: AnnexBundle; output: string }>(
    "/provisioning/annex/bundle",
    { method: "POST" }
  );
}

/** Where the browser fetches the current bundle (an attachment). */
export function annexBundleUrl() {
  return apiUrl("provisioning/annex/bundle");
}

/** The same bundle with `vm-join.sh` added, for a VM the user created (#704). */
export function annexVmBundleUrl() {
  return apiUrl("provisioning/annex/vm-bundle");
}

/** Run `htcondor annex shutdown <user>`: release the nodes now. */
/** Remove the annex's leftover request jobs (retired or held), when no node is up (#558). */
export async function closeAnnexRequests() {
  return request<{ ok: boolean; output: string }>("/provisioning/annex/close", {
    method: "POST",
  });
}

export async function shutdownAnnex() {
  return request<{ ok: boolean; output: string }>("/provisioning/annex/shutdown", {
    method: "POST",
  });
}

// --- Marketplace (PegasusHub + Pegasus-ISI workflows from GitHub) ---

export interface MarketplaceWorkflow {
  id: string;
  name: string;
  description: string;
  /** First entry of `topics`, kept for compatibility. Prefer `topics`. */
  topic: string;
  /** Normalized subject tags — the registry's free-text `topic`, split and
   *  case/hyphen folded server-side (#314). */
  topics?: string[];
  repo_url: string;
  image: string;
  license: string;
  pegasus_version: string;
  source: string; // "PegasusHub" | "Pegasus-ISI"
}

export async function getMarketplace() {
  return request<{ workflows: MarketplaceWorkflow[]; count: number }>(
    "/marketplace"
  );
}

export async function addMarketplaceWorkflow(id: string) {
  return request<{
    status: string;
    project_id: string;
    project_dir: string;
    repo_url: string;
  }>(`/marketplace/${encodeURIComponent(id)}/add`, { method: "POST" });
}

// --- Knowledge ---

export interface SkillMeta {
  name: string;
  description: string;
  slash_command: string | null;
}

export interface AgentInfo {
  id: string;
  name: string;
  description: string;
}

export interface MarketplaceStatus {
  path: string;
  exists: boolean;
  is_git: boolean;
  sha: string | null;
  short_sha: string | null;
  subject: string | null;
  committed_at: string | null;
  dirty: boolean;
  ahead: number;
  skills: number;
  updated?: boolean;
  reason?: string | null;
}

/** Which marketplace checkout this session reads, and at which commit. */
export async function getMarketplaceStatus() {
  return request<MarketplaceStatus>("/knowledge/marketplace");
}

/** Fast-forward the checkout. Declines (rather than discards) local changes. */
export async function updateMarketplace() {
  return request<MarketplaceStatus>("/knowledge/marketplace/update", {
    method: "POST",
  });
}

export async function getSkills() {
  return request<{ skills: SkillMeta[] }>("/knowledge/skills");
}

export async function getAgents() {
  return request<{ agents: AgentInfo[] }>("/knowledge/agents");
}

// --- Files ---

// --- Data upload (#241, Phase 2) ---

export interface UploadLimit {
  max_bytes: number;
  free_bytes: number;
  /** Absolute path of the default upload directory, for display. */
  data_dir: string;
}

export interface UploadedFile {
  path: string;
  name: string;
  size: number;
  /** Workspace-relative — what to show, and what to paste into a run field. */
  relative_path: string;
}

export async function getUploadLimit() {
  return request<UploadLimit>("/files/upload-limit");
}

/**
 * Upload one file, reporting progress.
 *
 * XMLHttpRequest rather than fetch: fetch cannot report *upload* progress, and
 * a data file large enough to matter is exactly the case where a progress bar
 * is the difference between waiting and assuming it hung.
 */
export function uploadFile(
  file: File,
  opts: {
    dest?: string;
    onProgress?: (fraction: number) => void;
    signal?: AbortSignal;
  } = {}
): Promise<UploadedFile> {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    form.append("file", file);
    if (opts.dest) form.append("dest", opts.dest);

    const xhr = new XMLHttpRequest();
    xhr.open("POST", apiUrl("files/upload"));

    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) opts.onProgress?.(e.loaded / e.total);
    };

    xhr.onload = () => {
      let parsed: unknown;
      try {
        parsed = JSON.parse(xhr.responseText);
      } catch {
        parsed = null;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(parsed as UploadedFile);
        return;
      }
      // Surface the backend's message (size limit, disk full, bad name) —
      // those are written for the user and are the whole point of the errors.
      const detail =
        parsed && typeof (parsed as { detail?: unknown }).detail === "string"
          ? (parsed as { detail: string }).detail
          : `Upload failed (${xhr.status})`;
      reject(new Error(detail));
    };

    xhr.onerror = () =>
      reject(new Error("Upload failed — check your connection and try again."));
    xhr.onabort = () => reject(new Error("Upload cancelled"));
    opts.signal?.addEventListener("abort", () => xhr.abort());

    xhr.send(form);
  });
}

export interface FileEntry {
  name: string;
  type: string;
  size: number | null;
  modified: string | null;
}

export async function listFiles(path = "") {
  const q = path ? `?path=${encodeURIComponent(path)}` : "";
  return request<{ path: string; entries: FileEntry[] }>(`/files${q}`);
}

export async function deleteFile(path: string) {
  return request<{ status: string }>(
    `/files?path=${encodeURIComponent(path)}`,
    { method: "DELETE" }
  );
}

export async function readFile(path: string) {
  return request<{ path: string; content: string; size: number }>(
    `/files/read?path=${encodeURIComponent(path)}`
  );
}

export async function writeFile(path: string, content: string) {
  return request<{ path: string; size: number; status: string }>(
    "/files/write",
    { method: "POST", body: JSON.stringify({ path, content }) }
  );
}

// --- Chat ---

/**
 * Rate an OpenCode assistant reply: 1 = helpful, -1 = not helpful, 0 = clear.
 *
 * Identified by OpenCode's session and message ids. Never sends message text.
 */
export async function setMessageFeedback(body: {
  session_id: string;
  message_id: string;
  conversation_id?: string;
  model?: string;
  agent?: string;
  rating: 1 | -1 | 0;
}) {
  return request<{ ok: boolean }>("/feedback/message", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

// --- Command approval (SEC-4) ---
//
// One setting, read by the generated OpenCode permission rules: with it on,
// the engine asks before running a shell command or writing outside
// ~/workflows and ~/data.

export async function getCommandApproval() {
  return request<{ require_approval: boolean }>("/chat/command-approval");
}

export async function updateCommandApproval(requireApproval: boolean) {
  return request<{ require_approval: boolean }>("/chat/command-approval", {
    method: "PUT",
    body: JSON.stringify({ require_approval: requireApproval }),
  });
}

// --- Telemetry consent (#367 step 6) ---

export type TelemetryConsent = {
  content_capture: boolean;
  /** False when this deployment has no collector, so nothing is exported
   *  either way — the FABRIC VM and plain `docker run` are like this. */
  collector_configured: boolean;
  /** Read-only: whether the user has chosen either way. "Off" is also the
   *  default, so this is what tells "declined" from "never asked". */
  decided: boolean;
};

export async function getTelemetryConsent() {
  return request<TelemetryConsent>("/settings/telemetry");
}

export async function updateTelemetryConsent(contentCapture: boolean) {
  return request<TelemetryConsent>("/settings/telemetry", {
    method: "PUT",
    body: JSON.stringify({ content_capture: contentCapture }),
  });
}

// --- Where workflows run: hosted site catalog + allocation (#468) ---

export interface SiteCatalogOption {
  name: string;
  label: string;
  /** Allocation variables this catalog references (RESOURCE_*). */
  needs: string[];
}

export interface ComputeSite {
  /** Hosted catalog file in ~/.pegasusrc, or null for Studio's own pool. */
  catalog: string | null;
  /** RESOURCE_* → value, as written in ~/.pegasusrc. */
  env: Record<string, string>;
  /** True when ~/.pegasusrc points at Studio's own pool (#474). */
  studio_pool: boolean;
  /** "compute" with a catalog or Studio's own pool, else "condorpool". */
  site: string;
  pegasus_version: string | null;
  pegasus_series: string | null;
  /** The catalog in use, described (label, fields it needs), or empty for
   *  Studio's own pool. No longer a list to pick from (#532). */
  catalogs: SiteCatalogOption[];
  deployment: Deployment;
  /** The user's Slurm accounts, where sacctmgr exists; else empty. */
  slurm_accounts: string[];
  field_labels: Record<string, string>;
  /** Site overrides in ~/.pegasusrc for the active catalog (#478). */
  overrides: SiteOverride[];
  /** Per catalog slot ("studio", "none", or a catalog file name). */
  saved_overrides: Record<string, SiteOverride[]>;
  override_namespaces: string[];
  /** YAML of the execution site with overrides applied. */
  effective_site: string | null;
  studio_pool_available: boolean;
  /** What to call the default catalog: "Studio's own pool", or the
   *  cluster's own when an administrator supplied one (#496). */
  default_label: string;
  /** Whether the chosen cluster can be used as it stands; `missing` names
   *  the allocation fields it still needs (#516). */
  configured: boolean;
  missing: string[];
}

/** A profile set on a site over the active catalog:
 *  pegasus.catalog.site.sites.<site>.profiles.<namespace>.<key> = <value> */
export interface SiteOverride {
  site: string;
  namespace: string;
  key: string;
  value: string;
}

export async function getComputeSite() {
  return request<ComputeSite>("/settings/compute-site");
}

export async function updateComputeSite(
  catalog: string | null,
  env: Record<string, string>,
  overrides?: SiteOverride[]
) {
  return request<ComputeSite>("/settings/compute-site", {
    method: "PUT",
    body: JSON.stringify({ catalog, env, overrides }),
  });
}

// --- User profile (early-user feedback program) ---

export type ProfileRole =
  | "graduate_student"
  | "postdoc"
  | "research_scientist"
  | "faculty"
  | "research_software_engineer"
  | "other";

export type PegasusExperience = "never" | "tried" | "regular";

export type UserProfile = {
  research_field: string | null;
  role: ProfileRole | null;
  pegasus_experience: PegasusExperience | null;
  coding_comfort: number | null;
  /** Server-stamped on save; null until the user has answered (or skipped
   *  every question and saved) at least once. */
  answered_at: string | null;
};

export async function getUserProfile() {
  return request<UserProfile>("/settings/profile");
}

export async function updateUserProfile(
  profile: Omit<UserProfile, "answered_at">
) {
  return request<UserProfile>("/settings/profile", {
    method: "PUT",
    body: JSON.stringify(profile),
  });
}

// --- Jupyter ---

export async function getJupyterStatus() {
  return request<{ status: string; port: number | null }>("/jupyter/status");
}

// --- Notifications ---

export type NotificationSeverity = "info" | "success" | "warning" | "error";

export interface Notification {
  id: string;
  kind: string; // workflow_state | job_failure | resource | manual
  severity: NotificationSeverity;
  title: string;
  body: string | null;
  run_id: string | null;
  link: string | null;
  meta: Record<string, unknown>;
  read: boolean;
  created_at: string;
}

export interface NotificationList {
  notifications: Notification[];
  unread: number;
}

export async function getNotifications(limit = 100, unreadOnly = false) {
  return request<NotificationList>(
    `/notifications?limit=${limit}&unread_only=${unreadOnly}`
  );
}

export async function createNotification(data: {
  title: string;
  body?: string;
  kind?: string;
  severity?: NotificationSeverity;
  run_id?: string;
  link?: string;
  dedup_key?: string;
}) {
  return request<Notification>("/notifications", {
    method: "POST",
    body: JSON.stringify(data),
  });
}

export async function markNotificationRead(id: string) {
  return request<{ status: string }>(`/notifications/${id}/read`, {
    method: "POST",
  });
}

export async function markAllNotificationsRead() {
  return request<{ status: string }>("/notifications/read-all", {
    method: "POST",
  });
}

export async function deleteNotification(id: string) {
  return request<{ status: string }>(`/notifications/${id}`, {
    method: "DELETE",
  });
}

export async function clearNotifications() {
  return request<{ status: string }>("/notifications", { method: "DELETE" });
}

export interface NotificationPrefs {
  muted: string[]; // notification kinds that are suppressed
}

export async function getNotificationPrefs() {
  return request<NotificationPrefs>("/notifications/prefs");
}

export async function updateNotificationPrefs(muted: string[]) {
  return request<NotificationPrefs>("/notifications/prefs", {
    method: "PUT",
    body: JSON.stringify({ muted }),
  });
}

// --- AI-help feedback episodes (routers/episodes.py) ---
//
// Every `key` below is an episode id *or* a run id: the browser usually knows
// the run (chat scope, dashboard), and the server resolves the episode.

export type FeedbackAnswer =
  | "fixed"
  | "partly"
  | "no_help"
  | "did_not_try"
  | "fixed_myself"
  | "ask_ai"
  | "dismissed";

export type GiveUpTag = "wrong_direction" | "too_slow" | "error" | "other";

export interface FeedbackPrompt {
  episode_id: string;
  prompt_type: "help" | "nudge" | "help_after_nudge";
  kind: "help" | "nudge";
  workflow: string | null;
  run_id: string;
  rerun_status: string | null;
  failure_category: string | null;
  /** The card's sentence, written server-side so every surface agrees. */
  message: string;
}

export async function getPendingFeedbackPrompt(session: string) {
  return request<{ prompt: FeedbackPrompt | null; prompts_enabled: boolean }>(
    `/feedback/episodes/pending?session=${encodeURIComponent(session)}`
  );
}

export async function markEpisodeAsked(
  key: string,
  data: { conversation_id?: string; turn: boolean }
) {
  return request<{ status: string; episode_id: string }>(
    `/feedback/episodes/${encodeURIComponent(key)}/asked`,
    { method: "POST", body: JSON.stringify(data) }
  );
}

export async function answerEpisode(
  key: string,
  data: { answer: FeedbackAnswer; comment?: string; session?: string }
) {
  return request<{ status: string; answer: FeedbackAnswer }>(
    `/feedback/episodes/${encodeURIComponent(key)}/answer`,
    { method: "POST", body: JSON.stringify(data) }
  );
}

export async function recordGiveUp(data: {
  conversation_id?: string;
  episode_id?: string;
  reason: "stop" | "error";
  tag: GiveUpTag;
}) {
  return request<{ status: string }>("/feedback/episodes/giveup", {
    method: "POST",
    body: JSON.stringify(data),
  });
}
