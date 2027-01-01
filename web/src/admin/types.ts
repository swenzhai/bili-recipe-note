import type { FrameNote, TranscriptNote } from "../sync";

export type PageProps = { navigate: (path: string) => void };

export type CookingReview = {
  edition: "reading" | "original";
  verdict: "ready" | "reference";
  reason: string;
};

export type CorrectionEvidence = {
  kind: "transcript" | "caption" | "playback" | "observation" | "page";
  text: string;
  start?: number | null;
  line: number;
  page?: number | null;
  sha256?: string;
  archive?: boolean;
};

export type AiCorrection = {
  correction: string;
  reason: string;
  author?: { uploader: string; bvid: string; url: string; quote: string; description_sha256: string };
  evidence: CorrectionEvidence[];
  sources: string[];
  reviewed_at: string;
};

export type ReviewState = {
  ai_valid?: boolean;
  ai_invalid_reason?: string;
  ai_corrected_count?: number;
  ai_corrections?: Record<string, AiCorrection>;
  ai_verifications?: Record<string, AiCorrection>;
  item_decisions?: Record<string, {
    verdict: "supported" | "needs_review";
    comment?: string;
    evidence?: { text: string; start?: number }[];
  }>;
  manual_completed?: boolean;
  needs_confirmation?: boolean;
  classification?: string;
  content_fingerprint?: string;
  ai_review?: {
    classification?: string;
    reason?: string;
    confidence?: number;
    evidence?: { text: string; start?: number }[];
    item_checks?: { id: string; verdict: string; reason: string }[];
  };
  cover_review?: { verdict: "matched" | "needs_review"; source_kind: string; reason: string; title: string } | null;
  record?: { visibility_override?: string; classification_override?: string; classification_override_comment?: string };
};

export type RecipeSummary = {
  preference?: import("../kitchen").Preference;
  kitchen_edition?: number;
  kitchen_conflicts?: string[];
  cooking_review?: CookingReview | null;
  quality_score?: number;
  id: string;
  title: string;
  category: string;
  creator_name: string;
  published: boolean;
  recommended?: boolean;
  hidden: boolean;
  cover_status?: string;
  cover_url?: string | null;
  updated_at?: string;
  review_status?: string;
  ai_corrected_count?: number;
  review_focus?: string | null;
  review_issues?: number | null;
};

export type TaskSummary = {
  superseded?: boolean;
  resolved_later?: number;
  kitchen?: { ready: number; reference: number; corrected: number; pending: number };
  id: string;
  kind: string;
  title: string;
  status: string;
  total: number;
  processed: number;
  completed: number;
  failed: number;
  skipped: number;
  pending?: number;
  run_limit?: number | null;
  run_processed?: number;
  pause_reason?: string | null;
  not_found?: number;
  needs_review?: number;
  run_scope?: string;
  progress: number;
  current?: string;
  elapsed_seconds: number;
  eta_seconds?: number | null;
  updated_at: string;
  can_pause: boolean;
  can_resume: boolean;
  can_retry: boolean;
  can_retry_not_found?: boolean;
  items?: Record<string, unknown>[];
  log?: string;
  options?: Record<string, unknown>;
  already_running?: boolean;
  reused?: boolean;
  error?: string;
  current_progress?: Record<string, unknown>;
};

export type RecipeIngredient = { name: string; amount?: string | null; note?: string | null; stage?: string; evidence?: string | null; source_time?: number | null };
export type RecipeStep = { title?: string; action: string; heat?: string | null; duration?: string | null; tips?: string | null; start_time?: number; evidence?: string | null; original_step_index?: number };
export type DishInfo = {
  based_on_reading?: boolean;
  checked_for_reading?: boolean;
  summary?: string;
  method?: string;
  origin?: string;
  background?: string;
  source_note?: string;
  status?: string;
  search_status?: string;
  warnings?: string[];
  sources?: { title?: string; url?: string; excerpt?: string; match_status?: string }[];
};
export type RecipeDocument = {
  title: string;
  category?: string;
  cuisine?: string;
  creator_name?: string;
  uploader?: string;
  source_url?: string;
  servings?: string | null;
  total_time?: string | null;
  difficulty?: string | null;
  tags?: string[];
  ingredients?: RecipeIngredient[];
  seasonings?: RecipeIngredient[];
  tools?: string[];
  prep_items?: string[];
  steps?: RecipeStep[];
  summary_tips?: string[];
  uncertain_points?: string[];
  [key: string]: unknown;
};
export type RecipeDetail = {
  practices?: { id: string; cooked_on: string; notes: string; rating?: number | null }[];
  preference?: import("../kitchen").Preference;
  final_recipe?: RecipeDocument & { kitchen_edition: number; kitchen_conflicts?: string[] };
  cooking_review?: CookingReview | null;
  quality?: { score: number; summary: string; issues: { message: string; suggestion: string }[] };
  sync_warning?: string | null;
  id: string;
  recipe: RecipeDocument;
  reading_recipe?: RecipeDocument | null;
  pending_item_ids?: string[];
  frame_notes?: FrameNote[];
  transcript_notes?: TranscriptNote[];
  reading_sources?: {
    kind: 'frame' | 'observation' | 'page' | 'archive';
    archived?: boolean;
    sha256?: string;
    text: string;
    used_by: string[];
    start?: number | null;
    page?: number | null;
    url?: string | null;
  }[];
  revision: string;
  review?: ReviewState | null;
  visibility?: { hidden?: boolean; published?: boolean; reason?: string; [key: string]: unknown };
  note?: string;
  source?: Record<string, unknown>;
  transcript?: unknown;
  cover_url?: string | null;
  step_images?: { index: number; url: string; sha256?: string }[];
  supplemental_images?: { index: number; url: string; sha256?: string; page?: number | null }[];
  frame_candidate?: Record<string, unknown> | null;
  dish_info?: DishInfo | null;
  original_dish_info?: DishInfo | null;
  archive_status?: unknown;
};
