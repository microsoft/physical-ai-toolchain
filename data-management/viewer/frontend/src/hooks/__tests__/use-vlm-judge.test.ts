import { act, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { useEpisodeReadiness } from '@/hooks/use-episode-readiness'
import {
  useApplyJudgeResult,
  useJudgeEvidence,
  useRunVlmJudge,
  useVlmJudgeStatus,
  vlmJudgeKeys,
} from '@/hooks/use-vlm-judge'
import {
  fetchJudgeEvidence,
  fetchJudgeJob,
  fetchVlmJudgeSnapshot,
  fetchVlmJudgeStatus,
  mutateJudgeDataset,
  runVlmJudge,
} from '@/lib/api-client'
import * as draftStorage from '@/lib/edit-draft-storage'
import {
  clearPersistedEditDraftsForTests,
  persistAnnotationDraft,
  persistEditDraft,
  persistLabelDraft,
} from '@/lib/edit-draft-storage'
import {
  assertEpisodeReadiness,
  assertSnapshotCurrent,
  checkEpisodeReadiness,
  pendingWorkspaceChanges,
} from '@/lib/episode-readiness'
import {
  useAnnotationStore,
  useDatasetStore,
  useEditStore,
  useEpisodeStore,
  useLabelStore,
} from '@/stores'
import { createTestQueryClient, renderHookWithProviders } from '@/test-utils/render'
import type { VlmJudgeResult, VlmJudgeStatus } from '@/types'

vi.mock('@/lib/api-client', () => ({
  fetchJudgeProviders: vi.fn().mockResolvedValue(null),
  fetchVlmJudgeStatus: vi.fn(),
  fetchVlmJudgeSnapshot: vi.fn(),
  runVlmJudge: vi.fn(),
  fetchJudgeEvidence: vi.fn(),
  fetchJudgeJob: vi.fn(),
  mutateJudgeDataset: vi.fn(),
}))

const mockRunVlmJudge = vi.mocked(runVlmJudge)

function judgeResult(partial: Partial<VlmJudgeResult> = {}): VlmJudgeResult {
  return {
    episodeId: 'demo/episode_000000',
    instruction: 'Pick up the orange',
    judgeModel: 'Qwen/Qwen3-VL-4B-Instruct',
    promptVersion: 'test-v1',
    nFrames: 12,
    outcomeSuccess: true,
    outcomeConfidence: 1,
    outcomeNValidVotes: 3,
    progressPerFrame: [0, 10, 20, 35, 50, 65, 75, 85, 90, 95, 100, 100],
    voc: 1,
    milestones: [],
    failureMode: null,
    cached: false,
    ...partial,
  }
}

function status(partial: Partial<VlmJudgeStatus> = {}): VlmJudgeStatus {
  return {
    enabled: true,
    cached: false,
    judgeModel: 'Qwen/Qwen3-VL-4B-Instruct',
    promptVersion: 'test-v1',
    cacheKey: 'cache-before-run',
    backend: 'openai-compat',
    processMethod: 'gvl',
    processMethods: ['gvl', 'chronological'],
    nFrames: 12,
    result: null,
    ...partial,
  }
}

beforeEach(async () => {
  useAnnotationStore.getState().clear()
  useEditStore.getState().clear()
  useLabelStore.getState().reset()
  useDatasetStore.getState().reset()
  useEpisodeStore.getState().reset()
  await clearPersistedEditDraftsForTests()
  mockRunVlmJudge.mockReset()
  vi.mocked(fetchVlmJudgeStatus).mockReset()
  vi.mocked(fetchVlmJudgeSnapshot)
    .mockReset()
    .mockResolvedValue({
      snapshotId: 'a'.repeat(64),
      datasetId: 'ds-1',
      episodeIndex: 0,
      principalScopeId: 'principal-one',
      sourceId: 'source',
      sourceRevision: 'one',
      annotationAuthorId: null,
      annotationRevision: null,
      editRevision: null,
      instruction: 'Saved',
      instructionOrigin: 'dataset',
    })
})

afterEach(() => vi.restoreAllMocks())

describe('useVlmJudgeStatus', () => {
  it.each([
    { datasetId: null, episodeIndex: 0, enabled: true },
    { datasetId: 'ds-1', episodeIndex: null, enabled: true },
    { datasetId: 'ds-1', episodeIndex: -1, enabled: true },
    { datasetId: 'ds-1', episodeIndex: 0, enabled: false },
  ])('does not fetch an unavailable selection %j', (options) => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], { scopeId: 'principal-one' })
    const { result } = renderHookWithProviders(() => useVlmJudgeStatus(options), { queryClient })

    expect(result.current.fetchStatus).toBe('idle')
    expect(fetchVlmJudgeStatus).not.toHaveBeenCalled()
  })

  it('reads disabled capability without dispatching inference', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], { scopeId: 'principal-one' })
    vi.mocked(fetchVlmJudgeStatus).mockResolvedValueOnce(status({ enabled: false }))
    const { result } = renderHookWithProviders(
      () => useVlmJudgeStatus({ datasetId: 'ds-1', episodeIndex: 0 }),
      { queryClient },
    )

    await waitFor(() => expect(result.current.isSuccess).toBe(true))
    expect(result.current.data?.enabled).toBe(false)
    expect(fetchVlmJudgeStatus).toHaveBeenCalledWith('ds-1', 0)
    expect(mockRunVlmJudge).not.toHaveBeenCalled()
  })

  it('retains a cached status after a refresh failure and recovers on retry', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity, retry: false } })
    queryClient.setQueryData(['auth', 'principal-context'], { scopeId: 'principal-one' })
    vi.mocked(fetchVlmJudgeStatus).mockResolvedValueOnce(status({ cached: true }))
    const { result } = renderHookWithProviders(
      () => useVlmJudgeStatus({ datasetId: 'ds-1', episodeIndex: 0 }),
      { queryClient },
    )
    await waitFor(() => expect(result.current.isSuccess).toBe(true))
    vi.mocked(fetchVlmJudgeStatus).mockRejectedValueOnce(new Error('Temporarily unavailable'))

    await act(async () => {
      await result.current.refetch()
    })
    await waitFor(() => expect(result.current.isError).toBe(true))
    expect(result.current.data?.cached).toBe(true)
    vi.mocked(fetchVlmJudgeStatus).mockResolvedValueOnce(status({ cached: false }))
    await act(async () => {
      await result.current.refetch()
    })
    await waitFor(() => expect(result.current.isSuccess).toBe(true))
    expect(result.current.data?.cached).toBe(false)
  })
})

describe('selected episode readiness', () => {
  it.each([[], [-1], [0.5], [Number.NaN]].map((indices) => ({ indices })))(
    'rejects an invalid selection $indices',
    async ({ indices }) => {
      const queryClient = createTestQueryClient()
      queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
      queryClient.setQueryData(['auth', 'principal-context'], { scopeId: 'principal-one' })

      await expect(assertEpisodeReadiness(queryClient, 'ds-1', indices)).rejects.toThrow(
        'Select valid episodes',
      )
    },
  )

  it.each(['dirty', 'hydrating', 'recovery', 'validation', 'baseline'] as const)(
    'blocks selected episode edits with %s state',
    async (reason) => {
      const queryClient = createTestQueryClient()
      queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
      queryClient.setQueryData(['auth', 'principal-context'], { scopeId: 'principal-one' })
      useEditStore.setState({
        datasetId: 'ds-1',
        episodeIndex: 0,
        principalScopeId: 'principal-one',
        isDirty: reason === 'dirty',
        draftHydrated: reason !== 'hydrating',
        draftError: reason === 'recovery' ? 'unavailable' : null,
        validationErrors: reason === 'validation' ? ['Invalid frame'] : [],
        serverBaseline:
          reason === 'baseline'
            ? null
            : {
                sourceId: 'source',
                sourceRevision: 'one',
                principalScopeId: 'principal-one',
                etag: null,
                operations: { datasetId: 'ds-1', episodeIndex: 0 },
              },
      })

      await expect(assertEpisodeReadiness(queryClient, 'ds-1', [0])).rejects.toThrow(
        'Episode 0: Save or resolve episode edits',
      )
    },
  )

  it('blocks an edit baseline bound to a replaced source', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], { scopeId: 'principal-one' })
    useEpisodeStore.setState({
      currentEpisode: {
        sourceId: 'source',
        sourceRevision: 'new',
        meta: { index: 0, length: 10, taskIndex: 0, hasAnnotations: false },
        cameras: [],
        videoUrls: {},
        trajectoryData: [],
      },
    })
    useEditStore.setState({
      datasetId: 'ds-1',
      episodeIndex: 0,
      principalScopeId: 'principal-one',
      draftHydrated: true,
      serverBaseline: {
        sourceId: 'source',
        sourceRevision: 'old',
        principalScopeId: 'principal-one',
        etag: null,
        operations: { datasetId: 'ds-1', episodeIndex: 0 },
      },
    })

    await expect(assertEpisodeReadiness(queryClient, 'ds-1', [0])).rejects.toThrow(
      'episode source changed',
    )
  })

  it.each(['snapshotId', 'datasetId', 'episodeIndex', 'principalScopeId'] as const)(
    'rejects a snapshot with stale %s',
    async (field) => {
      const queryClient = createTestQueryClient()
      queryClient.setQueryData(['auth', 'principal-context'], { scopeId: 'principal-one' })
      const snapshot = await fetchVlmJudgeSnapshot('ds-1', 0)
      const stale = {
        ...snapshot,
        [field]: field === 'episodeIndex' ? 1 : field === 'snapshotId' ? '' : 'other',
      }

      expect(() => assertSnapshotCurrent(queryClient, 'ds-1', 0, stale)).toThrow(
        'another episode or identity',
      )
    },
  )

  it.each(['sourceId', 'sourceRevision', 'annotationRevision', 'editRevision'] as const)(
    'rejects a snapshot whose current %s changed',
    async (field) => {
      const queryClient = createTestQueryClient()
      queryClient.setQueryData(['auth', 'principal-context'], { scopeId: 'principal-one' })
      useDatasetStore.setState({
        currentDataset: {
          id: 'ds-1',
          name: 'Dataset',
          totalEpisodes: 1,
          fps: 30,
          features: {},
          tasks: [],
        },
      })
      useEpisodeStore.setState({
        currentIndex: 0,
        currentEpisode: {
          sourceId: 'source',
          sourceRevision: 'one',
          meta: { index: 0, length: 10, taskIndex: 0, hasAnnotations: false },
          cameras: [],
          videoUrls: {},
          trajectoryData: [],
        },
      })
      useEditStore.setState({
        serverBaseline: {
          sourceId: 'source',
          sourceRevision: 'one',
          principalScopeId: 'principal-one',
          etag: null,
          operations: { datasetId: 'ds-1', episodeIndex: 0 },
        },
      })
      const snapshot = await fetchVlmJudgeSnapshot('ds-1', 0)

      expect(() =>
        assertSnapshotCurrent(queryClient, 'ds-1', 0, { ...snapshot, [field]: 'stale' }),
      ).toThrow('saved snapshot changed')
    },
  )

  it('lists all pending resource kinds and scopes dirty labels to the selected episode', () => {
    useAnnotationStore.setState({ isDirty: true, draftError: 'failed' })
    useEditStore.setState({ isDirty: true })
    useLabelStore.setState({
      isSaving: true,
      episodeLabels: { 0: ['SUCCESS'], 1: ['FAILURE'] },
      savedEpisodeLabels: {},
      conflict: { episodeIndex: 1, currentEtag: 'new', submittedLabels: ['FAILURE'] },
    })

    expect(pendingWorkspaceChanges(undefined, { episodeIndex: 1 })).toEqual([
      'annotation changes',
      'an unresolved conflict',
      'draft recovery errors',
      'a label save in progress',
      'label changes for episode 1',
      'frame or subtask edits',
    ])
  })

  it('retains evidence on refresh failure, excludes denied or replaced sources, and never runs inference', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity, retry: false } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    useDatasetStore.setState({
      currentDataset: {
        id: 'ds-1',
        name: 'Dataset',
        totalEpisodes: 2,
        fps: 30,
        features: {},
        tasks: [],
      },
    })
    const episode = {
      sourceId: 'source',
      sourceRevision: 'one',
      meta: { index: 0, length: 3, taskIndex: 0, hasAnnotations: false },
      cameras: [],
      videoUrls: {},
      trajectoryData: [],
    }
    useEpisodeStore.setState({ currentEpisode: episode })
    const input = await vi.mocked(fetchVlmJudgeSnapshot)('ds-1', 0)
    vi.mocked(fetchJudgeEvidence)
      .mockReset()
      .mockResolvedValue({
        items: [
          {
            runId: 'run',
            resultId: 'result',
            resultKind: 'judge',
            configRevision: 'config',
            input,
            applicability: 'current',
            applied: false,
            result: judgeResult(),
          },
        ],
        total: 1,
      })
    let enabled = false
    const { result, rerender } = renderHookWithProviders(
      () => useJudgeEvidence('ds-1', 0, enabled),
      {
        queryClient,
      },
    )
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['judge-evidence', 'ds-1'] })
    })
    expect(fetchJudgeEvidence).not.toHaveBeenCalled()
    expect(result.current.data).toBeUndefined()
    enabled = true
    rerender()
    await waitFor(() => expect(result.current.data?.items).toHaveLength(1))
    vi.mocked(fetchJudgeEvidence).mockRejectedValueOnce(new Error('temporary'))
    await act(async () => {
      await result.current.refetch()
    })
    expect(result.current.data?.items).toHaveLength(1)
    vi.mocked(fetchJudgeEvidence).mockRejectedValueOnce(
      Object.assign(new Error('Denied'), { status: 403 }),
    )
    await act(async () => {
      await result.current.refetch()
    })
    await waitFor(() => expect(result.current.data).toBeUndefined())
    act(() => useEpisodeStore.setState({ currentEpisode: { ...episode, sourceRevision: 'two' } }))
    await waitFor(() => expect(result.current.data?.items).toHaveLength(0))
    expect(mockRunVlmJudge).not.toHaveBeenCalled()
  })
  it.each(['identity', 'dataset'])(
    'blocks %s access failure during the persisted draft scan',
    async (scope) => {
      const queryClient = createTestQueryClient()
      queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
      queryClient.setQueryData(['auth', 'principal-context'], {
        scopeId: 'principal-one',
        authMode: 'local',
      })
      queryClient.setQueryData(['datasets', 'ds-1'], {})
      const queryKey = scope === 'identity' ? ['auth', 'principal-context'] : ['datasets', 'ds-1']
      vi.spyOn(draftStorage, 'loadPersistedLabelDraft').mockImplementationOnce(async () => {
        queryClient
          .getQueryCache()
          .find({ queryKey })!
          .setState({ status: 'error', error: new Error('Access lost') })
        return undefined
      })
      expect((await checkEpisodeReadiness(queryClient, 'ds-1', [0])).ready).toBe(false)
    },
  )

  it('reuses persisted readiness reads until a draft changes', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    const lookup = vi.spyOn(draftStorage, 'loadPersistedAnnotationDraft')
    const targets = [0, 1, 2, 3]
    expect((await checkEpisodeReadiness(queryClient, 'ds-1', targets)).ready).toBe(true)
    expect((await checkEpisodeReadiness(queryClient, 'ds-1', targets)).ready).toBe(true)
    expect(lookup).toHaveBeenCalledTimes(targets.length)
    await persistLabelDraft('ds-1', 'principal-one', {
      availableLabels: ['SUCCESS'],
      episodeLabels: { 3: ['SUCCESS'] },
      savedEpisodeLabels: {},
      baseEtag: null,
    })
    expect((await checkEpisodeReadiness(queryClient, 'ds-1', targets)).ready).toBe(false)
    expect(lookup).toHaveBeenCalledTimes(targets.length * 2)
  })

  it('blocks the active workspace until all resource contexts are initialized', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    useDatasetStore.setState({
      currentDataset: {
        id: 'ds-1',
        name: 'Dataset',
        totalEpisodes: 2,
        fps: 30,
        features: {},
        tasks: [],
      },
    })
    useEpisodeStore.setState({ currentIndex: 0 })
    expect(await checkEpisodeReadiness(queryClient, 'ds-1', [1])).toMatchObject({ ready: false })
  })

  it('blocks selected episodes while a save is pending after its control unmounts', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    let resolveSave!: () => void
    const mutation = queryClient.getMutationCache().build(queryClient, {
      mutationKey: ['episode-save', 'edits'],
      mutationFn: () =>
        new Promise<void>((resolve) => {
          resolveSave = resolve
        }),
    })
    const pending = mutation.execute(undefined)
    await waitFor(() => expect(resolveSave).toBeTypeOf('function'))
    expect(await checkEpisodeReadiness(queryClient, 'ds-1', [0])).toMatchObject({ ready: false })
    resolveSave()
    await pending
    expect(await checkEpisodeReadiness(queryClient, 'ds-1', [0])).toMatchObject({ ready: true })
  })

  it('blocks judging after source replacement even when edit stores are clean', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    useEditStore.setState({
      datasetId: 'ds-1',
      episodeIndex: 0,
      principalScopeId: 'principal-one',
      draftHydrated: true,
      serverBaseline: {
        sourceId: 'source',
        sourceRevision: 'old',
        principalScopeId: 'principal-one',
        etag: null,
        operations: { datasetId: 'ds-1', episodeIndex: 0 },
      },
    })
    useEpisodeStore.setState({
      currentEpisode: {
        sourceId: 'source',
        sourceRevision: 'new',
        meta: { index: 0, length: 3, taskIndex: 0, hasAnnotations: false },
        cameras: [],
        videoUrls: {},
        trajectoryData: [],
      },
    })
    expect(await checkEpisodeReadiness(queryClient, 'ds-1', [0])).toMatchObject({ ready: false })
  })

  it('refreshes visible readiness when an unmounted draft is resolved', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    await persistLabelDraft('ds-1', 'principal-one', {
      availableLabels: ['SUCCESS'],
      episodeLabels: { 0: [] },
      savedEpisodeLabels: { 0: ['SUCCESS'] },
      baseEtag: 'one',
    })
    const { result } = renderHookWithProviders(() => useEpisodeReadiness('ds-1', [0]), {
      queryClient,
    })
    await waitFor(() => expect(result.current.reason).toMatch(/Episode 0/))
    await act(async () => {
      await persistLabelDraft('ds-1', 'principal-one', null)
    })
    await waitFor(() => expect(result.current.ready).toBe(true))
  })

  it('fails closed on a draft lookup error', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    vi.spyOn(draftStorage, 'loadPersistedLabelDraft').mockRejectedValueOnce(
      new Error('storage unavailable'),
    )
    expect(await checkEpisodeReadiness(queryClient, 'ds-1', [0])).toMatchObject({
      ready: false,
      blockers: [expect.objectContaining({ resource: 'lookup' })],
    })
  })

  it.each(['pending', 'conflict', 'recovery'] as const)(
    'blocks selected label %s state',
    async (reason) => {
      const queryClient = createTestQueryClient()
      queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
      queryClient.setQueryData(['auth', 'principal-context'], {
        scopeId: 'principal-one',
        authMode: 'local',
      })
      useLabelStore.getState().prepareDatasetLabels('ds-1', 'principal-one')
      useLabelStore.setState({
        isLoaded: true,
        draftHydrated: true,
        isSaving: reason === 'pending',
        draftError: reason === 'recovery' ? 'failed' : null,
        conflict:
          reason === 'conflict'
            ? { episodeIndex: 0, currentEtag: 'two', submittedLabels: [] }
            : null,
      })
      expect(await checkEpisodeReadiness(queryClient, 'ds-1', [0])).toMatchObject({ ready: false })
    },
  )

  it.each(['annotation', 'episode-edit'] as const)(
    'detects an unmounted %s draft',
    async (resource) => {
      const queryClient = createTestQueryClient()
      queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
      queryClient.setQueryData(['auth', 'principal-context'], {
        scopeId: 'principal-one',
        authMode: 'local',
      })
      if (resource === 'annotation') {
        useAnnotationStore.getState().initializeAnnotation('principal-one')
        const baseline = structuredClone(useAnnotationStore.getState().currentAnnotation!)
        await persistAnnotationDraft('ds-1', 0, 'principal-one', {
          baseline,
          draft: { ...baseline, notes: 'Unsaved' },
          baseEtag: 'one',
        })
        useAnnotationStore.getState().clear()
      } else {
        await persistEditDraft('ds-1', 0, 'principal-one', {
          datasetId: 'ds-1',
          episodeIndex: 0,
          removedFrames: [2],
        })
      }
      expect(await checkEpisodeReadiness(queryClient, 'ds-1', [0])).toMatchObject({
        ready: false,
        blockers: [expect.objectContaining({ episodeIndex: 0, resource })],
      })
    },
  )

  it('blocks an unmounted selected label draft while the active episode is clean', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { retry: false, gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    await persistLabelDraft('ds-1', 'principal-one', {
      availableLabels: ['SUCCESS', 'FAILURE'],
      episodeLabels: { 0: ['FAILURE'], 1: ['SUCCESS'] },
      savedEpisodeLabels: { 0: ['SUCCESS'], 1: ['SUCCESS'] },
      baseEtag: 'one',
    })
    expect(await checkEpisodeReadiness(queryClient, 'ds-1', [0])).toMatchObject({
      ready: false,
      blockers: [expect.objectContaining({ episodeIndex: 0, resource: 'labels' })],
    })
    expect(await checkEpisodeReadiness(queryClient, 'ds-1', [1])).toMatchObject({ ready: true })
    await persistLabelDraft('ds-1', 'principal-one', null)
    expect(await checkEpisodeReadiness(queryClient, 'ds-1', [0])).toMatchObject({ ready: true })
  })

  it('fails closed when identity is unavailable', async () => {
    expect(await checkEpisodeReadiness(createTestQueryClient(), 'ds-1', [0])).toMatchObject({
      ready: false,
    })
  })
})

describe('useApplyJudgeResult', () => {
  it('rejects worker write failures without refreshing labels as successfully applied', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
    vi.mocked(mutateJudgeDataset).mockResolvedValueOnce({
      id: 'run',
      status: 'succeeded',
      applicationErrors: 1,
    } as never)
    const { result } = renderHookWithProviders(() => useApplyJudgeResult(), { queryClient })
    await act(async () => {
      await expect(
        result.current.mutateAsync({ datasetId: 'ds-1', episodeIndex: 0, runId: 'run' }),
      ).rejects.toThrow('the server could not write the label.')
    })
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ['labels', 'ds-1'] })
  })

  it('rejects an application acknowledgment after the principal changes', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    vi.mocked(mutateJudgeDataset).mockImplementationOnce(async () => {
      queryClient.setQueryData(['auth', 'principal-context'], {
        scopeId: 'principal-two',
        authMode: 'local',
      })
      return { id: 'run', status: 'succeeded' } as never
    })
    const { result } = renderHookWithProviders(() => useApplyJudgeResult(), { queryClient })
    await act(async () => {
      await expect(
        result.current.mutateAsync({ datasetId: 'ds-1', episodeIndex: 0, runId: 'run' }),
      ).rejects.toThrow('Application context changed.')
    })
  })

  it('bounds pending application polling and leaves unfinished work visible to the operator', async () => {
    vi.useFakeTimers()
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    vi.mocked(mutateJudgeDataset).mockResolvedValueOnce({ id: 'run', status: 'queued' } as never)
    vi.mocked(fetchJudgeJob).mockResolvedValue({ id: 'run', status: 'queued' } as never)
    const { result } = renderHookWithProviders(() => useApplyJudgeResult(), { queryClient })
    await act(async () => {
      const assertion = expect(
        result.current.mutateAsync({ datasetId: 'ds-1', episodeIndex: 0, runId: 'run' }),
      ).rejects.toThrow('the server has not applied it yet.')
      await vi.advanceTimersByTimeAsync(65_000)
      await assertion
    })
    vi.useRealTimers()
  })

  it('refreshes labels only after the queued server application completes', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
    vi.mocked(mutateJudgeDataset).mockResolvedValueOnce({ id: 'run', status: 'queued' } as never)
    vi.mocked(fetchJudgeJob).mockImplementationOnce(async () => {
      expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ['labels', 'ds-1'] })
      return { id: 'run', status: 'succeeded', applied: 1, applicationErrors: 0 } as never
    })
    const { result } = renderHookWithProviders(() => useApplyJudgeResult(), { queryClient })
    await act(async () => {
      await result.current.mutateAsync({ datasetId: 'ds-1', episodeIndex: 0, runId: 'run' })
    })
    expect(fetchJudgeJob).toHaveBeenCalledWith('run')
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['labels', 'ds-1'] })
  })
})

describe('useRunVlmJudge', () => {
  it('does not dispatch when the active episode changes while the snapshot loads', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], { scopeId: 'principal-one' })
    const snapshot = await fetchVlmJudgeSnapshot('ds-1', 0)
    vi.mocked(fetchVlmJudgeSnapshot).mockImplementationOnce(async () => {
      useEpisodeStore.setState({ currentIndex: 1 })
      return snapshot
    })
    const { result } = renderHookWithProviders(() => useRunVlmJudge(), { queryClient })

    await act(async () => {
      await expect(
        result.current.mutateAsync({ datasetId: 'ds-1', episodeIndex: 0 }),
      ).rejects.toThrow('Judge context changed')
    })
    expect(mockRunVlmJudge).not.toHaveBeenCalled()
  })

  it('rejects a result returned after the principal changes', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    mockRunVlmJudge.mockImplementationOnce(async () => {
      queryClient.setQueryData(['auth', 'principal-context'], {
        scopeId: 'principal-two',
        authMode: 'local',
      })
      return judgeResult()
    })
    const { result } = renderHookWithProviders(() => useRunVlmJudge(), { queryClient })
    await act(async () => {
      await expect(
        result.current.mutateAsync({ datasetId: 'ds-1', episodeIndex: 0 }),
      ).rejects.toThrow(/context changed/i)
    })
    expect(
      queryClient.getQueryData(vlmJudgeKeys.episode('ds-1', 0, 'principal-two')),
    ).toBeUndefined()
  })

  it('does not dispatch when a draft appears while the saved snapshot is loading', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    vi.mocked(fetchVlmJudgeSnapshot).mockImplementationOnce(async () => {
      await persistLabelDraft('ds-1', 'principal-one', {
        availableLabels: ['SUCCESS'],
        episodeLabels: { 0: ['SUCCESS'] },
        savedEpisodeLabels: {},
        baseEtag: null,
      })
      return {
        snapshotId: 'a'.repeat(64),
        datasetId: 'ds-1',
        episodeIndex: 0,
        principalScopeId: 'principal-one',
        sourceId: 'source',
        sourceRevision: 'one',
        annotationAuthorId: null,
        annotationRevision: null,
        editRevision: null,
        instruction: 'Saved',
        instructionOrigin: 'dataset',
      }
    })
    const { result } = renderHookWithProviders(() => useRunVlmJudge(), { queryClient })
    await act(async () => {
      await expect(
        result.current.mutateAsync({
          datasetId: 'ds-1',
          episodeIndex: 0,
          options: { force: true },
        }),
      ).rejects.toThrow(/Episode 0/)
    })
    expect(mockRunVlmJudge).not.toHaveBeenCalled()
  })

  it('does not dispatch a forced run against a recovered dirty label draft', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    await persistLabelDraft('ds-1', 'principal-one', {
      availableLabels: ['SUCCESS', 'FAILURE'],
      episodeLabels: { 0: ['FAILURE'] },
      savedEpisodeLabels: { 0: ['SUCCESS'] },
      baseEtag: 'one',
    })
    const { result } = renderHookWithProviders(() => useRunVlmJudge(), { queryClient })
    await act(async () => {
      await expect(
        result.current.mutateAsync({
          datasetId: 'ds-1',
          episodeIndex: 0,
          options: { force: true },
        }),
      ).rejects.toThrow(/Episode 0/)
    })
    expect(mockRunVlmJudge).not.toHaveBeenCalled()
  })

  it('preserves status metadata when storing a run result in the query cache', async () => {
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { retry: false, gcTime: Infinity } })
    queryClient.setQueryData(['auth', 'principal-context'], {
      scopeId: 'principal-one',
      authMode: 'local',
    })
    queryClient.setQueryData(vlmJudgeKeys.episode('ds-1', 0, 'principal-one'), status())
    mockRunVlmJudge.mockResolvedValueOnce(judgeResult({ processMethod: 'gvl' }))

    const { result } = renderHookWithProviders(() => useRunVlmJudge(), { queryClient })
    await act(async () => {
      await result.current.mutateAsync({ datasetId: 'ds-1', episodeIndex: 0 })
    })

    expect(
      queryClient.getQueryData<VlmJudgeStatus>(vlmJudgeKeys.episode('ds-1', 0, 'principal-one')),
    ).toEqual(
      expect.objectContaining({
        backend: 'openai-compat',
        processMethod: 'gvl',
        processMethods: ['gvl', 'chronological'],
        nFrames: 12,
        result: expect.objectContaining({ processMethod: 'gvl' }),
      }),
    )
  })
})
