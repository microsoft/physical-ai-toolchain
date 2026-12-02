/**
 * Type definitions for the VLM-as-judge HTTP surface.
 *
 * All fields mirror the backend ``JudgeStatus`` / ``JudgeResponse`` Pydantic
 * models in ``data-management/viewer/backend/src/api/routers/vlm_judge.py``.
 * Snake_case keys from the backend are converted to camelCase by
 * ``transformKeys`` in ``api-client.ts``.
 */

export interface VlmJudgeMilestone {
  name: string
  completed: boolean
  frameRange: string
  evidence: string
}

export interface VlmJudgeResult {
  episodeId: string
  instruction: string
  judgeModel: string
  promptVersion: string
  nFrames: number
  outcomeSuccess: boolean | null
  outcomeConfidence: number
  outcomeNValidVotes: number
  progressPerFrame: number[]
  voc: number
  milestones: VlmJudgeMilestone[]
  failureMode: string | null
  processMethod?: string | null
  cached: boolean
}

export interface VlmJudgeStatus {
  enabled: boolean
  cached: boolean
  judgeModel: string | null
  promptVersion: string | null
  cacheKey: string | null
  backend?: string | null
  processMethod?: string | null
  processMethods?: string[]
  nFrames?: number | null
  result: VlmJudgeResult | null
}

export type JudgeVotingPolicy = 'majority' | 'supermajority' | 'unanimous'

/** Credential-free metadata describing an operator-configured judge provider. */
export interface JudgeProviderItem {
  id: string
  modelId: string
  backend: string
  revision?: string | null
}

/** Server-configured defaults for Tier 1 per-job judge settings. */
export interface JudgeDefaultSettings {
  provider: string
  processMethod: string
  nFrames: number
  frameSize: number
  nOutcomeSamples: number
  votingPolicy: JudgeVotingPolicy
  outcomeTemperature: number
  outcomeTopP: number
  milestoneThreshold: number
}

/** Provider catalog and Tier 1 default settings returned by `GET /api/judge/providers`. */
export interface JudgeProvidersCatalog {
  providers: string[]
  items: JudgeProviderItem[]
  defaults: JudgeDefaultSettings
  votingPolicies: JudgeVotingPolicy[]
  processMethods: string[]
}

export interface VlmJudgeRunOptions {
  /** Registered provider alias (`'default'` when omitted). */
  provider?: string
  snapshotId?: string
  annotationAuthorId?: string
  /** Restrict the judge to a subset of camera views. */
  views?: string[]
  /** Process-reward scoring technique: 'gvl' or 'chronological'. */
  processMethod?: string
  /** Sampled frames per episode (`2` to `24`). */
  nFrames?: number
  /** Square letterbox resolution in pixels (`128` to `1024`). */
  frameSize?: number
  /** Outcome MCQ self-consistency sample count (`1` to `9`). */
  nOutcomeSamples?: number
  /** Outcome vote aggregation rule. */
  votingPolicy?: JudgeVotingPolicy
  /** Outcome sampling temperature (`0.0` to `2.0`). */
  outcomeTemperature?: number
  /** Outcome nucleus sampling `top_p` (`0.05` to `1.0`). */
  outcomeTopP?: number
  /** Confidence threshold (`0.0` to `1.0`) below which milestone decomposition runs. */
  milestoneThreshold?: number
  /** Bypass the disk cache and force a fresh inference run. */
  force?: boolean
}

/** Persisted runtime configuration recorded on durable judge jobs and canonical evidence. */
export interface JudgePersistedConfig {
  processMethod?: string
  views?: string[]
  model?: string
  execution?: {
    backend?: string
    provider?: string
    modelId?: string
    revision?: string | null
    frames?: { nFrames?: number; targetSize?: [number, number] }
  }
  agent?: {
    nOutcomeSamples?: number
    votingPolicy?: JudgeVotingPolicy
    outcomeTemperature?: number
    outcomeTopP?: number
    milestoneThreshold?: number
    processMethod?: string
  }
}

export interface JudgeJob {
  id: string
  datasetId: string
  status: 'queued' | 'running' | 'succeeded' | 'partial' | 'failed' | 'cancelled'
  total: number
  judged: number
  applied: number
  errors: number
  applicationErrors?: number
  mode?: 'sample' | 'judge' | 'judge-and-label'
  configRevision?: string
  config: JudgePersistedConfig
  targets?: Array<{
    episodeIndex: number
    status: string
    input: SavedInputSnapshot
    result: VlmJudgeResult | null
    resultId: string | null
    cached?: boolean
    error: string | null
    applied: boolean
    comparison?: 'agreement' | 'disagreement' | 'inconclusive'
    sample?: {
      humanOutcome: 'success' | 'failure' | 'partial'
      baselineSource?: 'label'
    }
  }>
}

export interface JudgeApproval {
  id: string
  sampleJobId: string
  configRevision: string
  current: boolean
}

export interface JudgeWithdrawalField {
  episodeIndex: number
  field: string
  disposition: string
  origin?: string
  reason?: 'multiple_human_authors' | 'unlisted_machine_run' | 'legacy_value_restored'
  contributionIds?: string[]
  runIds?: string[]
  blockingContributionIds?: string[]
  blockingRunIds?: string[]
  humanAuthors?: number
}

export interface JudgeResetPreview {
  id: string
  runIds?: string[]
  summary: {
    removableFields: number
    acceptedUnchanged: number
    preservedHuman: number
    legacyUnknown: number
    conflicts: number
    episodes: number
    fields: JudgeWithdrawalField[]
    unlistedRunIds?: string[]
  }
}

export interface JudgeReset extends JudgeResetPreview {
  status: 'idle' | 'running' | 'partial' | 'conflicted' | 'succeeded'
  error?: string | null
  resources?: Array<{ key: string; status: string }>
}

export type JudgeDatasetAction =
  | { kind: 'cancel' | 'retry'; jobId: string }
  | { kind: 'apply'; jobId: string; indices: number[] }
  | { kind: 'approve'; jobId: string; acknowledgeExceptions: boolean }
  | { kind: 'preview-reset'; includeUnlistedRuns?: boolean }
  | { kind: 'retry-reset' }
  | { kind: 'confirm-reset'; previewId: string }

interface JudgeEvidenceIdentity {
  runId: string
  resultId: string
  configRevision: string
  config?: JudgePersistedConfig
  input: SavedInputSnapshot
  applicability: 'current' | 'stale' | 'withdrawn'
  applied: boolean
}

export type JudgeEvidence = JudgeEvidenceIdentity &
  (
    | { resultKind: 'judge'; result: VlmJudgeResult }
    | {
        resultKind: 'task-findings'
        result: {
          judgeModel: string
          instruction: string
          findings: {
            pickFrom: string
            object: string
            graspSuccess: boolean
            placeSuccess: boolean
            movementQuality: string
            notes: string
          }
        }
      }
  )

export interface JudgeSampleReference {
  annotationAuthorId?: string
  annotationRevision?: string
  labelsRevision?: string
  snapshotId: string
}

export interface JudgeSubmission {
  indices: number[]
  mode: 'sample' | 'judge' | 'judge-and-label'
  options?: VlmJudgeRunOptions
  approvalId?: string
  samples?: Record<number, JudgeSampleReference>
  snapshotIds?: Record<number, string>
}

export interface SavedInputSnapshot {
  snapshotId: string
  datasetId: string
  episodeIndex: number
  principalScopeId: string
  sourceId: string
  sourceRevision: string
  annotationAuthorId: string | null
  annotationRevision: string | null
  editRevision: string | null
  instruction: string
  instructionOrigin: 'annotation' | 'dataset'
}
