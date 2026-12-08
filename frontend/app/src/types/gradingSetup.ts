import type { ReasoningEffort } from "./experts";
import type { TaskStatus } from "./task";

export type GradingAggregationMethod = "single" | "weighted_average" | "judge_agent";
export type GradingKnowledgeScope = "none" | "all_task_docs";
export type GradingFeedbackTone = "encouraging" | "neutral" | "strict";
export type GradingFeedbackLength = "short" | "medium" | "long";
export type GradingFeedbackLanguage = "zh" | "en";

export interface GradingSetup {
  schema_version: 1;
  selected_provider_ids: string[];
  primary_provider_id: string;
  aggregation_method: GradingAggregationMethod;
  expert_weights?: Record<string, number>;
  multi_sample_n: number;
  knowledge_scope: GradingKnowledgeScope;
  feedback_tone: GradingFeedbackTone;
  feedback_length: GradingFeedbackLength;
  feedback_language: GradingFeedbackLanguage;
  suggest_corrections: boolean;
  low_confidence_threshold: number;
}

export interface GradingSetupExpert {
  provider_id: string;
  provider_type: string;
  model: string;
  byok_connection_id?: string | null;
  byok_saved_preset?: boolean;
  reasoning_effort?: ReasoningEffort | null;
  shared_model_group_id?: string | null;
  display_name?: string | null;
  enabled: boolean;
  scope: "owner" | "shared" | string;
  is_shared: boolean;
  editable: boolean;
  max_concurrent: number;
  rpm: number;
  base_url?: string | null;
  verification_status?: string | null;
  provider_kind?: "llm" | "ocr";
  credential_id?: string | null;
}

export interface GradingSetupKnowledgeDocument {
  doc_id: string;
  filename: string;
  chunk_count: number;
  uploaded_at: number;
}

export interface GradingSetupKnowledge {
  scope_options: GradingKnowledgeScope[];
  task_doc_count: number;
  task_docs: GradingSetupKnowledgeDocument[];
}

export interface GradingSetupReadiness {
  ready: boolean;
  blocking_issues: string[];
  warnings: string[];
}

export interface GradingSetupResponse {
  task_id: string;
  task_status: TaskStatus;
  workflow_revision: number;
  configured: boolean;
  grading_setup: GradingSetup | null;
  suggested_setup: GradingSetup | null;
  default_feedback_language?: GradingFeedbackLanguage;
  grading_setup_fingerprint: string | null;
  grading_setup_updated_at: number | null;
  available_experts: GradingSetupExpert[];
  knowledge: GradingSetupKnowledge;
  readiness: GradingSetupReadiness;
  status?: "saved" | "unchanged";
}

export interface SaveGradingSetupInput {
  taskId: string;
  expectedWorkflowRevision: number;
  gradingSetup: GradingSetup;
}
