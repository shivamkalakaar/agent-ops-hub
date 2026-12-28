export type Run = {
  id: string; agent: string; kind: string; status: string;
  started_at: string; ended_at: string | null; cost_usd: number;
  trace_url: string | null; git_sha: string | null; error: string | null;
  stats: Record<string, unknown> | null;
};
export type LlmCall = {
  id: number; run_id: string; node: string; tier: string; model: string | null;
  prompt_tokens: number | null; completion_tokens: number | null;
  cost_usd: number; latency_ms: number | null; ok: boolean; created_at: string;
};
export type Draft = {
  id: string; week: string; angle: { angle?: string; hook?: string } | null;
  post_md: string; onepager_html: string;
  sources: { url: string; title: string; source: string; origin?: "rss" | "brief" | "notes" | "notes_link" | "own"; body?: string }[] | null;
  judge_scores: Record<string, number | string | boolean | string[]> | null;
  revisions: number; status: "pending" | "approved" | "rejected" | "drafting" | "notes_failed" | "discarded";
  edited_post_md: string | null; created_at: string; approved_at: string | null; run_id: string;
  published_at: string | null; linkedin_url: string | null; series_no: number | null;
  feedback: { reasons?: string[]; note?: string; performance?: "well" | "average" | "poorly" } | null; my_take: string | null;
};

// --- Agent runs, settings and prompts ------------------------------------------------------
export type AgentStep = {
  id: number; run_id: string; seq: number; agent: string; specialist: string; kind: "decision" | "work";
  reason: string | null; summary: string | null; output: Record<string, unknown> | null;
  cost_usd: number; latency_ms: number | null; status: "running" | "ok" | "failed" | "skipped" | "blocked" | "degraded";
  started_at: string; ended_at: string | null;
};
export type AgentRegistry = {
  agent: string; specialist: string; position: number; role: string; description: string | null;
  default_model: string | null; allowed_models: string[] | null; required: boolean; default_max_calls: number | null;
};
export type AgentSetting = {
  agent: string; specialist: string; enabled: boolean; model: string | null; max_calls: number | null;
  prompt_version_id: string | null; updated_at: string;
};
export type PromptVersion = {
  id: string; agent: string; specialist: string; version: number; body: string; note: string | null; created_at: string;
};
