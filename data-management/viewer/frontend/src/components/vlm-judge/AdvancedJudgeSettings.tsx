import { ChevronDown, ChevronRight } from 'lucide-react'
import { useState } from 'react'

import { Button } from '@/components/ui/button'
import type {
  JudgeDefaultSettings,
  JudgePersistedConfig,
  JudgeVotingPolicy,
  VlmJudgeRunOptions,
} from '@/types/vlm-judge'

/** Editable string draft for Tier 1 per-job judge settings; empty strings defer to server defaults. */
export interface Tier1DraftState {
  votingPolicy: JudgeVotingPolicy | ''
  nOutcomeSamples: string
  outcomeTemperature: string
  outcomeTopP: string
  milestoneThreshold: string
  nFrames: string
  frameSize: string
}

export const EMPTY_TIER1_DRAFT: Tier1DraftState = {
  votingPolicy: '',
  nOutcomeSamples: '',
  outcomeTemperature: '',
  outcomeTopP: '',
  milestoneThreshold: '',
  nFrames: '',
  frameSize: '',
}

const FALLBACK_DEFAULTS: JudgeDefaultSettings = {
  provider: 'default',
  processMethod: 'gvl',
  nFrames: 12,
  frameSize: 448,
  nOutcomeSamples: 3,
  votingPolicy: 'majority',
  outcomeTemperature: 0.6,
  outcomeTopP: 0.95,
  milestoneThreshold: 0.85,
}

const VOTING_POLICY_LABELS: Record<JudgeVotingPolicy, string> = {
  majority: 'Majority (>50%)',
  supermajority: 'Supermajority (>=2/3)',
  unanimous: 'Unanimous (100%)',
}

function parseIntField(
  raw: string,
  label: string,
  minimum: number,
  maximum: number,
): { value?: number; error?: string } {
  const trimmed = raw.trim()
  if (!trimmed) return {}
  if (!/^-?\d+$/.test(trimmed)) return { error: `${label} must be a whole number.` }
  const parsed = Number(trimmed)
  if (!Number.isSafeInteger(parsed) || parsed < minimum || parsed > maximum) {
    return { error: `${label} must be between ${minimum} and ${maximum}.` }
  }
  return { value: parsed }
}

function parseFloatField(
  raw: string,
  label: string,
  minimum: number,
  maximum: number,
): { value?: number; error?: string } {
  const trimmed = raw.trim()
  if (!trimmed) return {}
  const parsed = Number(trimmed)
  if (!Number.isFinite(parsed) || parsed < minimum || parsed > maximum) {
    return { error: `${label} must be between ${minimum} and ${maximum}.` }
  }
  return { value: parsed }
}

/**
 * Validate and convert a `Tier1DraftState` into sparse `VlmJudgeRunOptions` overrides.
 *
 * @returns Parsed overrides (containing only fields the user explicitly set), an inline
 *   validation message when any field is out of range, and whether any override is active.
 */
export function resolveTier1Draft(draft: Tier1DraftState): {
  options: Partial<VlmJudgeRunOptions>
  error: string | null
  hasOverrides: boolean
} {
  const options: Partial<VlmJudgeRunOptions> = {}
  if (draft.votingPolicy) options.votingPolicy = draft.votingPolicy

  const checks: Array<{
    key: keyof VlmJudgeRunOptions
    parsed: { value?: number; error?: string }
  }> = [
    {
      key: 'nOutcomeSamples',
      parsed: parseIntField(draft.nOutcomeSamples, 'Outcome votes', 1, 9),
    },
    {
      key: 'outcomeTemperature',
      parsed: parseFloatField(draft.outcomeTemperature, 'Temperature', 0, 2),
    },
    {
      key: 'outcomeTopP',
      parsed: parseFloatField(draft.outcomeTopP, 'Top-p', 0.05, 1),
    },
    {
      key: 'milestoneThreshold',
      parsed: parseFloatField(draft.milestoneThreshold, 'Milestone threshold', 0, 1),
    },
    {
      key: 'nFrames',
      parsed: parseIntField(draft.nFrames, 'Sampled frames', 2, 24),
    },
    {
      key: 'frameSize',
      parsed: parseIntField(draft.frameSize, 'Frame size', 128, 1024),
    },
  ]

  for (const { key, parsed } of checks) {
    if (parsed.error) return { options: {}, error: parsed.error, hasOverrides: true }
    if (parsed.value !== undefined) {
      ;(options as Record<string, unknown>)[key] = parsed.value
    }
  }

  return { options, error: null, hasOverrides: Object.keys(options).length > 0 }
}

/**
 * Reconstruct sparse `VlmJudgeRunOptions` from a persisted sample job's `config` so batch
 * target submissions match the approved `configRevision`.
 */
export function tier1OptionsFromJobConfig(
  config: JudgePersistedConfig | undefined,
  defaults?: JudgeDefaultSettings,
): Partial<VlmJudgeRunOptions> {
  if (!config) return {}
  const base = defaults ?? FALLBACK_DEFAULTS
  const out: Partial<VlmJudgeRunOptions> = {}
  const provider = config.execution?.provider
  if (provider && provider !== 'default') out.provider = provider
  const nFrames = config.execution?.frames?.nFrames
  if (nFrames !== undefined && nFrames !== base.nFrames) out.nFrames = nFrames
  const frameSize = config.execution?.frames?.targetSize?.[0]
  if (frameSize !== undefined && frameSize !== base.frameSize) out.frameSize = frameSize
  const agent = config.agent
  if (agent) {
    if (agent.nOutcomeSamples !== undefined && agent.nOutcomeSamples !== base.nOutcomeSamples) {
      out.nOutcomeSamples = agent.nOutcomeSamples
    }
    if (agent.votingPolicy !== undefined && agent.votingPolicy !== base.votingPolicy) {
      out.votingPolicy = agent.votingPolicy
    }
    if (
      agent.outcomeTemperature !== undefined &&
      agent.outcomeTemperature !== base.outcomeTemperature
    ) {
      out.outcomeTemperature = agent.outcomeTemperature
    }
    if (agent.outcomeTopP !== undefined && agent.outcomeTopP !== base.outcomeTopP) {
      out.outcomeTopP = agent.outcomeTopP
    }
    if (
      agent.milestoneThreshold !== undefined &&
      agent.milestoneThreshold !== base.milestoneThreshold
    ) {
      out.milestoneThreshold = agent.milestoneThreshold
    }
  }
  return out
}

export interface AdvancedJudgeSettingsProps {
  /** Prefix ensuring unique DOM IDs when rendered in both episode and dataset panels. */
  idPrefix: string
  draft: Tier1DraftState
  defaults?: JudgeDefaultSettings
  lockedConfig?: JudgePersistedConfig
  disabled?: boolean
  /** Invoked whenever the user edits or resets a Tier 1 setting. */
  onChange: (next: Tier1DraftState) => void
}

/**
 * Collapsible disclosure exposing bounded Tier 1 voting, sampling, and frame settings.
 */
export function AdvancedJudgeSettings({
  idPrefix,
  draft,
  defaults,
  lockedConfig,
  disabled = false,
  onChange,
}: AdvancedJudgeSettingsProps) {
  const [open, setOpen] = useState(false)
  const base = defaults ?? FALLBACK_DEFAULTS
  const { error, hasOverrides } = resolveTier1Draft(draft)
  const lockedFrames = lockedConfig?.execution?.frames
  const lockedAgent = lockedConfig?.agent
  const votingValue = lockedAgent?.votingPolicy ?? draft.votingPolicy
  const panelId = `${idPrefix}-advanced-panel`

  const update = <K extends keyof Tier1DraftState>(key: K, value: Tier1DraftState[K]) => {
    onChange({ ...draft, [key]: value })
  }

  return (
    <div className="w-full rounded border px-2.5 py-1.5 text-xs">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen((prev) => !prev)}
        className="flex w-full items-center gap-1 text-left font-medium"
      >
        {open ? (
          <ChevronDown aria-hidden="true" className="size-3.5 shrink-0" />
        ) : (
          <ChevronRight aria-hidden="true" className="size-3.5 shrink-0" />
        )}
        <span>Advanced judge settings</span>
        {hasOverrides && !lockedConfig && (
          <span className="text-muted-foreground ml-1 font-normal">(customized)</span>
        )}
      </button>
      {open && (
        <fieldset id={panelId} disabled={disabled} className="mt-2 space-y-2">
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <div className="grid gap-1">
              <label htmlFor={`${idPrefix}-voting-policy`} className="text-muted-foreground">
                Voting rule
              </label>
              <select
                id={`${idPrefix}-voting-policy`}
                value={votingValue}
                onChange={(event) =>
                  update('votingPolicy', event.target.value as JudgeVotingPolicy | '')
                }
                className="bg-background rounded border px-2 py-1 text-xs"
              >
                <option value="">Default ({VOTING_POLICY_LABELS[base.votingPolicy]})</option>
                {(Object.keys(VOTING_POLICY_LABELS) as JudgeVotingPolicy[]).map((policy) => (
                  <option key={policy} value={policy}>
                    {VOTING_POLICY_LABELS[policy]}
                  </option>
                ))}
              </select>
            </div>

            <div className="grid gap-1">
              <label htmlFor={`${idPrefix}-outcome-samples`} className="text-muted-foreground">
                Outcome votes
              </label>
              <input
                id={`${idPrefix}-outcome-samples`}
                type="number"
                min={1}
                max={9}
                step={1}
                placeholder={String(base.nOutcomeSamples)}
                value={
                  lockedAgent?.nOutcomeSamples !== undefined
                    ? String(lockedAgent.nOutcomeSamples)
                    : draft.nOutcomeSamples
                }
                onChange={(event) => update('nOutcomeSamples', event.target.value)}
                className="bg-background rounded border px-2 py-1 text-xs"
              />
            </div>

            <div className="grid gap-1">
              <label htmlFor={`${idPrefix}-outcome-temperature`} className="text-muted-foreground">
                Temperature
              </label>
              <input
                id={`${idPrefix}-outcome-temperature`}
                type="number"
                min={0}
                max={2}
                step={0.05}
                placeholder={String(base.outcomeTemperature)}
                value={
                  lockedAgent?.outcomeTemperature !== undefined
                    ? String(lockedAgent.outcomeTemperature)
                    : draft.outcomeTemperature
                }
                onChange={(event) => update('outcomeTemperature', event.target.value)}
                className="bg-background rounded border px-2 py-1 text-xs"
              />
            </div>

            <div className="grid gap-1">
              <label htmlFor={`${idPrefix}-outcome-top-p`} className="text-muted-foreground">
                Top-p
              </label>
              <input
                id={`${idPrefix}-outcome-top-p`}
                type="number"
                min={0.05}
                max={1}
                step={0.05}
                placeholder={String(base.outcomeTopP)}
                value={
                  lockedAgent?.outcomeTopP !== undefined
                    ? String(lockedAgent.outcomeTopP)
                    : draft.outcomeTopP
                }
                onChange={(event) => update('outcomeTopP', event.target.value)}
                className="bg-background rounded border px-2 py-1 text-xs"
              />
            </div>

            <div className="grid gap-1">
              <label htmlFor={`${idPrefix}-milestone-threshold`} className="text-muted-foreground">
                Milestone threshold
              </label>
              <input
                id={`${idPrefix}-milestone-threshold`}
                type="number"
                min={0}
                max={1}
                step={0.05}
                placeholder={String(base.milestoneThreshold)}
                value={
                  lockedAgent?.milestoneThreshold !== undefined
                    ? String(lockedAgent.milestoneThreshold)
                    : draft.milestoneThreshold
                }
                onChange={(event) => update('milestoneThreshold', event.target.value)}
                className="bg-background rounded border px-2 py-1 text-xs"
              />
            </div>

            <div className="grid gap-1">
              <label htmlFor={`${idPrefix}-n-frames`} className="text-muted-foreground">
                Sampled frames
              </label>
              <input
                id={`${idPrefix}-n-frames`}
                type="number"
                min={2}
                max={24}
                step={1}
                placeholder={String(base.nFrames)}
                value={
                  lockedFrames?.nFrames !== undefined ? String(lockedFrames.nFrames) : draft.nFrames
                }
                onChange={(event) => update('nFrames', event.target.value)}
                className="bg-background rounded border px-2 py-1 text-xs"
              />
            </div>

            <div className="grid gap-1">
              <label htmlFor={`${idPrefix}-frame-size`} className="text-muted-foreground">
                Frame size (px)
              </label>
              <input
                id={`${idPrefix}-frame-size`}
                type="number"
                min={128}
                max={1024}
                step={32}
                placeholder={String(base.frameSize)}
                value={
                  lockedFrames?.targetSize?.[0] !== undefined
                    ? String(lockedFrames.targetSize[0])
                    : draft.frameSize
                }
                onChange={(event) => update('frameSize', event.target.value)}
                className="bg-background rounded border px-2 py-1 text-xs"
              />
            </div>
          </div>

          {error && (
            <p role="alert" className="text-destructive text-xs">
              {error}
            </p>
          )}

          {hasOverrides && !lockedConfig && (
            <div>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                className="h-6 px-2 text-xs"
                onClick={() => onChange(EMPTY_TIER1_DRAFT)}
              >
                Reset overrides
              </Button>
            </div>
          )}
        </fieldset>
      )}
    </div>
  )
}
