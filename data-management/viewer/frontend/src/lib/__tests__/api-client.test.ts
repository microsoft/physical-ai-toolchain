import type { Page, Route } from '@playwright/test'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { installApiFixture } from '../../../e2e/accessibility-fixture'

vi.mock('@playwright/test', () => ({ expect: vi.fn() }))

import {
  installFetchMock,
  jsonResponse,
  mockFetch,
  mockMutationFetch,
} from '@/test-utils/fetch-mocks'

import {
  _resetCsrfToken,
  ApiClientError,
  apiPath,
  apiRequest,
  deleteAnnotations,
  fetchAnnotations,
  fetchAnnotationSummary,
  fetchCacheStats,
  fetchCapabilities,
  fetchDataset,
  fetchDatasets,
  fetchEpisode,
  fetchEpisodes,
  fetchJudgeEvidence,
  fetchJudgeInventory,
  fetchJudgeProviders,
  fetchVlmJudgeStatus,
  mutateJudgeDataset,
  mutationFetch,
  mutationHeaders,
  mutationPreconditionHeaders,
  runVlmJudge,
  saveAnnotation,
  submitJudgeJob,
  triggerAutoAnalysis,
  warmCache,
} from '../api-client'
import {
  clearDiagnosticEvents,
  disableDiagnostics,
  enableDiagnostics,
  readDiagnosticEvents,
} from '../playback-diagnostics'

beforeEach(() => {
  installFetchMock({ csrf: false })
  _resetCsrfToken()
})

afterEach(() => {
  disableDiagnostics()
  clearDiagnosticEvents()
  vi.useRealTimers()
  vi.restoreAllMocks()
})
describe('ApiClientError', () => {
  it('reads saved evidence and a revision-pinned inventory page without submitting inference', async () => {
    mockFetch
      .mockResolvedValueOnce(jsonResponse({ items: [], total: 0 }))
      .mockResolvedValueOnce(jsonResponse({ items: [1005], total: 26, snapshot_id: 'revision' }))
    await expect(fetchJudgeEvidence('synthetic', 1005)).resolves.toEqual({ items: [], total: 0 })
    await expect(fetchJudgeInventory('synthetic', 25, 'revision', 250)).resolves.toMatchObject({
      items: [1005],
      snapshotId: 'revision',
    })
    expect(mockFetch.mock.calls[0][0]).toBe(
      '/api/judge/results?dataset_id=synthetic&episode_index=1005&limit=25',
    )
    expect(mockFetch.mock.lastCall![0]).toContain('snapshot_id=revision')
    expect(
      mockFetch.mock.calls.every(([, options]) => !options.method && options.cache === 'no-store'),
    ).toBe(true)
  })

  it('submits label-only sample references without inventing annotation ownership', async () => {
    mockFetch
      .mockResolvedValueOnce(jsonResponse({ csrf_token: 'token' }))
      .mockResolvedValueOnce(jsonResponse({ id: 'sample', dataset_id: 'synthetic' }, 202))
    await submitJudgeJob(
      'synthetic',
      {
        indices: [0],
        mode: 'sample',
        samples: {
          0: { snapshotId: 'saved-input', labelsRevision: 'saved-label' },
        },
      },
      'request',
    )
    const body = JSON.parse(mockFetch.mock.lastCall![1].body as string)
    expect(body.samples).toEqual({
      0: { snapshot_id: 'saved-input', labels_revision: 'saved-label' },
    })
    expect(body.samples[0]).not.toHaveProperty('annotation_author_id')
  })

  it.each([
    [400, 'The request is invalid'],
    [401, 'Authentication is required'],
    [403, 'You do not have permission to perform this action'],
    [404, 'The requested resource was not found'],
    [409, 'The request conflicts with the current state'],
    [413, 'The request is too large'],
    [422, 'The request contains invalid data'],
    [429, 'Too many requests; try again later'],
    [418, 'The request could not be completed'],
  ])('reports a safe public message for status %i', async (status, message) => {
    mockFetch.mockResolvedValueOnce(jsonResponse({ detail: 'private details' }, status as number))
    await expect(apiRequest('/synthetic')).rejects.toMatchObject({ message, status })
  })

  it('rejects missing and contradictory mutation preconditions', () => {
    expect(() => mutationPreconditionHeaders({})).toThrow('A mutation precondition is required')
    expect(() => mutationPreconditionHeaders({ etag: 'revision', createOnly: true })).toThrow(
      'Specify only one mutation precondition',
    )
  })

  it('uses revision-bound saved-edit, label, and joint-config responses in the accessibility fixture', async () => {
    let handler: ((route: Route) => Promise<unknown>) | undefined
    await installApiFixture({
      route: async (_pattern: string, callback: typeof handler) => {
        handler = callback
      },
    } as unknown as Page)
    const request = async (
      path: string,
      method = 'GET',
      body?: unknown,
      headers: Record<string, string> = {},
    ): Promise<Response> => {
      let fulfilled: Parameters<Route['fulfill']>[0] | undefined
      await handler!({
        request: () => ({
          url: () => `http://fixture${path}`,
          method: () => method,
          headers: () => headers,
          postDataJSON: () => body,
        }),
        fulfill: async (response: Parameters<Route['fulfill']>[0]) => {
          fulfilled = response
        },
      } as unknown as Route)
      if (!fulfilled) throw new Error('Fixture did not fulfill the request')
      return new Response(fulfilled.body as string, {
        status: fulfilled.status,
        headers: fulfilled.headers,
      })
    }
    const base = '/api/datasets/a11y-synthetic'
    const episode = await (await request(`${base}/episodes/0`)).json()
    expect(episode.source_id).toBeTruthy()
    expect(episode.source_revision).toBeTruthy()
    const emptyEdits = await request(`${base}/episodes/0/edits`)
    expect(emptyEdits.status).toBe(200)
    expect(await emptyEdits.json()).toEqual({
      source_id: episode.source_id,
      source_revision: episode.source_revision,
      author_id: 'a11y-local-scope',
      saved: null,
    })
    const operations = { datasetId: 'a11y-synthetic', episodeIndex: 0, removedFrames: [1] }
    const editSave = await request(
      `${base}/episodes/0/edits`,
      'PUT',
      {
        source_id: episode.source_id,
        source_revision: episode.source_revision,
        operations,
      },
      { 'if-none-match': '*' },
    )
    expect(editSave.headers.get('ETag')).toBeTruthy()
    expect((await (await request(`${base}/episodes/0/edits`)).json()).saved.operations).toEqual(
      operations,
    )
    expect(
      (await request(`${base}/episodes/0/edits`, 'PUT', {}, { 'if-none-match': '*' })).status,
    ).toBe(412)
    const baseline = await request(`${base}/labels`)
    const revision = baseline.headers.get('ETag')
    expect(revision).toBeTruthy()
    const saved = await request(
      `${base}/episodes/0/labels`,
      'PUT',
      { labels: ['REVIEWED'] },
      { 'if-match': revision! },
    )
    expect(saved.headers.get('ETag')).not.toBe(revision)
    expect(await saved.json()).toEqual({ episode_index: 0, labels: ['REVIEWED'] })
    expect((await (await request(`${base}/labels`)).json()).episodes['0']).toEqual(['REVIEWED'])
    expect(
      (await request(`${base}/episodes/0/labels`, 'PUT', { labels: [] }, { 'if-match': revision! }))
        .status,
    ).toBe(412)

    const configPaths = [
      `${base}/joint-config`,
      '/api/datasets/a11y-secondary/joint-config',
      '/api/joint-config/defaults',
    ]
    const baselineConfig = {
      labels: { '0': 'shoulder_joint', '1': 'target_joint' },
      groups: [{ id: 'arm', label: 'Arm', indices: [0, 1] }],
    }
    for (const [index, path] of configPaths.entries()) {
      const baselineResponse = await request(path)
      expect(await baselineResponse.json()).toMatchObject(baselineConfig)
      const baselineRevision = baselineResponse.headers.get('ETag')
      expect(baselineRevision).toBeTruthy()
      const config = {
        labels: { '0': `saved-shoulder-${index}`, '1': `saved-target-${index}` },
        groups: [{ id: 'arm', label: `Saved arm ${index}`, indices: [1, 0] }],
      }
      const configSave = await request(path, 'PUT', config, { 'if-match': baselineRevision! })
      expect(configSave.status).toBe(200)
      expect(await configSave.json()).toMatchObject(config)
      const savedRevision = configSave.headers.get('ETag')
      expect(savedRevision).toBeTruthy()
      expect(savedRevision).not.toBe(baselineRevision)
      const readback = await request(path)
      expect(await readback.json()).toMatchObject(config)
      expect(readback.headers.get('ETag')).toBe(savedRevision)
      expect(
        (await request(path, 'PUT', baselineConfig, { 'if-match': baselineRevision! })).status,
      ).toBe(412)
      const afterConflict = await request(path)
      expect(await afterConflict.json()).toMatchObject(config)
      expect(afterConflict.headers.get('ETag')).toBe(savedRevision)
    }
    for (const [index, path] of configPaths.entries()) {
      expect(await (await request(path)).json()).toMatchObject({
        dataset_id: index === 2 ? '_defaults' : path.split('/')[3],
        labels: { '0': `saved-shoulder-${index}`, '1': `saved-target-${index}` },
        groups: [{ id: 'arm', label: `Saved arm ${index}`, indices: [1, 0] }],
      })
    }
    await installApiFixture(
      {
        route: async (_pattern: string, callback: typeof handler) => {
          handler = callback
        },
      } as unknown as Page,
      { jointConfig: 'conflict' },
    )
    const conflictBaseline = await request(configPaths[0])
    expect(
      (
        await request(configPaths[0], 'PUT', baselineConfig, {
          'if-match': conflictBaseline.headers.get('ETag')!,
        })
      ).status,
    ).toBe(412)
  })

  it('captures code, status, and details', () => {
    const err = new ApiClientError('not found', 'NOT_FOUND', 404, { id: '1' })
    expect(err.message).toBe('not found')
    expect(err.code).toBe('NOT_FOUND')
    expect(err.status).toBe(404)
    expect(err.details).toEqual({ id: '1' })
    expect(err.name).toBe('ApiClientError')
  })

  describe('canonical transport', () => {
    it('builds all backend paths from the shared API base', () => {
      expect(apiPath('/datasets')).toBe('/api/datasets')
      expect(apiPath('datasets/ds-1')).toBe('/api/datasets/ds-1')
    })

    describe('under a path prefix such as kubectl proxy', () => {
      const prefix = '/api/v1/namespaces/dataviewer/services/http:dataviewer-frontend:http/proxy/'
      let base: HTMLBaseElement

      beforeEach(() => {
        base = document.createElement('base')
        base.href = `http://127.0.0.1:8001${prefix}`
        document.head.append(base)
      })

      afterEach(() => {
        base.remove()
      })

      it('resolves backend paths against the document base', () => {
        expect(apiPath('/datasets')).toBe(`${prefix}api/datasets`)
      })

      it('requests data and the CSRF token under the prefix', async () => {
        mockMutationFetch(jsonResponse({ ok: true }))

        await mutationFetch(apiPath('datasets/ds-1/labels/save'), { method: 'POST' })

        expect(mockFetch.mock.calls.map(([url]) => url)).toEqual([
          `${prefix}api/csrf-token`,
          `${prefix}api/datasets/ds-1/labels/save`,
        ])
      })
    })

    it('attaches request headers and camelCases successful JSON responses', async () => {
      mockFetch.mockResolvedValueOnce(
        jsonResponse({
          dataset_id: 'ds-1',
          nested_value: { frame_count: 12 },
        }),
      )

      await expect(
        apiRequest<{ datasetId: string; nestedValue: { frameCount: number } }>('/datasets/ds-1'),
      ).resolves.toEqual({
        datasetId: 'ds-1',
        nestedValue: { frameCount: 12 },
      })
      expect(mockFetch).toHaveBeenCalledWith('/api/datasets/ds-1', { headers: {} })
    })

    it('does not expose FastAPI detail text for server errors', async () => {
      mockFetch.mockResolvedValueOnce(
        jsonResponse({ detail: '/srv/data/private: permission denied' }, 500),
      )

      await expect(apiRequest('/datasets/ds-1')).rejects.toMatchObject({
        name: 'ApiClientError',
        code: 'HTTP_500',
        status: 500,
        message: 'The server could not complete the request',
      })
    })

    it('uses a generic message for 5xx even with a known code and diagnostic details', async () => {
      mockFetch.mockResolvedValueOnce(
        jsonResponse(
          {
            code: 'DATASET_NOT_FOUND',
            message: '/srv/data/private: permission denied',
            details: { path: '/srv/data/private' },
          },
          500,
        ),
      )
      await expect(apiRequest('/datasets/ds-1')).rejects.toMatchObject({
        message: 'The server could not complete the request',
        details: undefined,
      })
    })

    it('explains an episode that fails to load without exposing server text', async () => {
      mockFetch.mockResolvedValueOnce(
        jsonResponse(
          {
            code: 'EPISODE_LOAD_FAILED',
            message: "Episode 3 of dataset 'ds-1' could not be loaded",
          },
          500,
        ),
      )

      await expect(apiRequest('/datasets/ds-1/episodes/3')).rejects.toMatchObject({
        name: 'ApiClientError',
        code: 'EPISODE_LOAD_FAILED',
        status: 500,
        message: "The episode's files couldn't be read; the backend log has the cause",
      })
    })
  })
})

describe('fetchDatasets', () => {
  it('calls GET /api/datasets and returns data', async () => {
    const datasets = [{ id: 'ds-1', name: 'Test' }]
    mockFetch.mockResolvedValueOnce(jsonResponse(datasets))

    const result = await fetchDatasets()
    expect(result).toEqual(datasets)
    expect(mockFetch).toHaveBeenCalledWith('/api/datasets', { headers: {} })
  })

  it('throws ApiClientError on failure', async () => {
    mockFetch.mockResolvedValueOnce(
      jsonResponse({ code: 'SERVER_ERROR', message: 'boom' }, { status: 500 }),
    )

    await expect(fetchDatasets()).rejects.toThrow(ApiClientError)
  })
})

describe('fetchDataset', () => {
  it('calls GET /api/datasets/:id', async () => {
    const ds = { id: 'ds-1', name: 'Test' }
    mockFetch.mockResolvedValueOnce(jsonResponse(ds))

    const result = await fetchDataset('ds-1')
    expect(result).toEqual(ds)
    expect(mockFetch).toHaveBeenCalledWith('/api/datasets/ds-1', { headers: {} })
  })
})

describe('fetchEpisodes', () => {
  it('builds query params from options', async () => {
    mockFetch.mockResolvedValueOnce(jsonResponse([]))

    await fetchEpisodes('ds-1', {
      offset: 10,
      limit: 20,
      hasAnnotations: true,
      taskIndex: 2,
    })

    const url = mockFetch.mock.calls[0][0] as string
    expect(url).toContain('offset=10')
    expect(url).toContain('limit=20')
    expect(url).toContain('has_annotations=true')
    expect(url).toContain('task_index=2')
  })

  it('transforms snake_case keys to camelCase', async () => {
    mockFetch.mockResolvedValueOnce(
      jsonResponse([
        {
          episode_index: 0,
          frame_count: 100,
          task_index: 0,
          has_annotations: false,
        },
      ]),
    )

    const result = await fetchEpisodes('ds-1')
    expect(result[0]).toHaveProperty('episodeIndex', 0)
    expect(result[0]).toHaveProperty('frameCount', 100)
    expect(result[0]).toHaveProperty('hasAnnotations', false)
  })

  it('calls without query params when no options', async () => {
    mockFetch.mockResolvedValueOnce(jsonResponse([]))

    await fetchEpisodes('ds-1')
    expect(mockFetch).toHaveBeenCalledWith('/api/datasets/ds-1/episodes', { headers: {} })
  })
})

describe('fetchEpisode', () => {
  it('does not start a read that is already cancelled', async () => {
    vi.useFakeTimers()
    const controller = new AbortController()
    controller.abort()
    await expect(fetchEpisode('ds-1', 5, controller.signal)).rejects.toMatchObject({
      name: 'AbortError',
    })
    expect(mockFetch).not.toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('keeps the deadline active until the response body is read', async () => {
    vi.useFakeTimers()
    const response = jsonResponse({})
    vi.spyOn(response, 'json').mockImplementation(() => new Promise(() => {}))
    mockFetch.mockResolvedValueOnce(response)
    const failure = expect(fetchEpisode('ds-1', 5)).rejects.toMatchObject({
      code: 'EPISODE_TIMEOUT',
    })
    await vi.advanceTimersByTimeAsync(60_000)
    await failure
    expect(response.json).toHaveBeenCalledOnce()
    expect(vi.getTimerCount()).toBe(0)
  })

  it('bounds a stalled episode read and permits a fresh retry without leaking timers', async () => {
    vi.useFakeTimers()
    enableDiagnostics('workspace')
    mockFetch.mockImplementationOnce(() => new Promise<Response>(() => {}))
    const request = fetchEpisode('ds-1', 5)
    const failure = expect(request).rejects.toMatchObject({ code: 'EPISODE_TIMEOUT', status: 0 })
    await vi.advanceTimersByTimeAsync(60_000)
    await failure
    expect(mockFetch.mock.calls[0][1]?.signal?.aborted).toBe(true)
    expect(vi.getTimerCount()).toBe(0)
    mockFetch.mockResolvedValueOnce(jsonResponse({ meta: { index: 5 } }))
    await expect(fetchEpisode('ds-1', 5)).resolves.toMatchObject({ meta: { index: 5 } })
    expect(vi.getTimerCount()).toBe(0)
    expect(readDiagnosticEvents('workspace').map((event) => event.data?.outcome)).toEqual([
      'timeout',
      'success',
    ])
  })

  it('cancels an obsolete read without waiting for the deadline', async () => {
    vi.useFakeTimers()
    enableDiagnostics('workspace')
    const controller = new AbortController()
    mockFetch.mockImplementationOnce(() => new Promise<Response>(() => {}))
    const request = fetchEpisode('ds-1', 5, controller.signal)
    const failure = expect(request).rejects.toMatchObject({ name: 'AbortError' })
    await vi.advanceTimersByTimeAsync(0)
    controller.abort()
    await failure
    expect(mockFetch.mock.calls[0][1]?.signal?.aborted).toBe(true)
    expect(vi.getTimerCount()).toBe(0)
    expect(readDiagnosticEvents('workspace')[0].data?.outcome).toBe('cancelled')
  })

  it('records safe HTTP failure details and duration without provider content', async () => {
    enableDiagnostics('workspace')
    mockFetch.mockResolvedValueOnce(
      jsonResponse({ code: 'private-provider-detail', detail: 'private-body' }, 503),
    )
    await expect(fetchEpisode('ds-1', 5)).rejects.toMatchObject({ status: 503 })
    expect(readDiagnosticEvents('workspace')[0]).toMatchObject({
      type: 'episode-request-completed',
      data: { outcome: 'http-error', status: 503, durationMs: expect.any(Number) },
    })
    expect(JSON.stringify(readDiagnosticEvents('workspace'))).not.toContain('private')
  })

  it('calls GET /api/datasets/:id/episodes/:index and transforms keys', async () => {
    mockFetch.mockResolvedValueOnce(
      jsonResponse({
        meta: { episode_index: 5, frame_count: 42 },
        video_urls: { front_cam: '/v.mp4' },
        trajectory_data: [],
      }),
    )

    const result = await fetchEpisode('ds-1', 5)
    expect(mockFetch).toHaveBeenCalledWith('/api/datasets/ds-1/episodes/5', {
      cache: 'no-store',
      headers: {},
      signal: expect.any(AbortSignal),
    })
    expect(result.meta).toHaveProperty('episodeIndex', 5)
    expect(result).toHaveProperty('videoUrls')
    expect(result).toHaveProperty('trajectoryData')
  })

  it('preserves video_urls camera keys verbatim (no camelCasing)', async () => {
    mockFetch.mockResolvedValueOnce(
      jsonResponse({
        meta: { episode_index: 0 },
        video_urls: {
          'observation.images.cam_0': '/v0.mp4',
          'observation.images.wrist_cam': '/v1.mp4',
        },
        trajectory_data: [],
      }),
    )

    const result = await fetchEpisode('ds-1', 0)
    expect(result.videoUrls).toEqual({
      'observation.images.cam_0': '/v0.mp4',
      'observation.images.wrist_cam': '/v1.mp4',
    })
  })

  it('resolves backend video paths against the document base path', async () => {
    const base = document.createElement('base')
    base.href = 'http://127.0.0.1:8001/proxy/'
    document.head.append(base)
    mockFetch.mockResolvedValueOnce(
      jsonResponse({
        meta: { episode_index: 0 },
        video_urls: {
          'observation.images.scene':
            '/api/datasets/ds-1/episodes/0/video/observation.images.scene?v=7',
          external: 'https://cdn.example.com/v.mp4',
        },
        trajectory_data: [],
      }),
    )

    try {
      const result = await fetchEpisode('ds-1', 0)

      expect(result.videoUrls).toEqual({
        'observation.images.scene':
          '/proxy/api/datasets/ds-1/episodes/0/video/observation.images.scene?v=7',
        external: 'https://cdn.example.com/v.mp4',
      })
    } finally {
      base.remove()
    }
  })

  it('preserves video_time_windows camera keys and tuple values', async () => {
    mockFetch.mockResolvedValueOnce(
      jsonResponse({
        meta: { episode_index: 0 },
        video_urls: { 'observation.images.wrist_cam': '/v.mp4' },
        video_time_windows: {
          'observation.images.wrist_cam': [1.5, 4.25],
          'observation.images.overhead.cam': [0, 10],
        },
        trajectory_data: [],
      }),
    )

    const result = await fetchEpisode('ds-1', 0)
    expect(result.videoTimeWindows).toEqual({
      'observation.images.wrist_cam': [1.5, 4.25],
      'observation.images.overhead.cam': [0, 10],
    })
  })

  it('omits videoTimeWindows when the backend payload has no window map', async () => {
    mockFetch.mockResolvedValueOnce(
      jsonResponse({
        meta: { episode_index: 0 },
        video_urls: { front: '/v.mp4' },
        trajectory_data: [],
      }),
    )

    const result = await fetchEpisode('ds-1', 0)
    expect(result.videoTimeWindows).toBeUndefined()
  })

  it('preserves trajectory variable keys with dots and underscores', async () => {
    mockFetch.mockResolvedValueOnce(
      jsonResponse({
        meta: { episode_index: 0 },
        video_urls: {},
        trajectory_data: [
          {
            timestamp: 0,
            frame: 0,
            variables: {
              'observation.gripper.is_closed': 1,
              'observation.joint_0.position': 0.42,
            },
          },
        ],
      }),
    )

    const result = await fetchEpisode('ds-1', 0)
    const variables = (result.trajectoryData[0] as unknown as { variables: Record<string, number> })
      .variables
    expect(variables).toEqual({
      'observation.gripper.is_closed': 1,
      'observation.joint_0.position': 0.42,
    })
  })
})

describe('fetchAnnotations', () => {
  it.each(['read', 'save'])(
    'preserves provenance identities and opaque values on %s',
    async (operation) => {
      const response = jsonResponse(
        {
          dataset_id: 'ds',
          episode_index: 0,
          annotations: [],
          provenance: {
            user_scope: {
              schema_version: '1.0.0',
              acceptances: { result_key: ['user_scope'] },
              withdrawn: [],
              contributions: [
                { id: 'result_key', author_id: 'user_scope', value: { camera_name: 'front' } },
              ],
            },
          },
        },
        { headers: { ETag: '"revision"' } },
      )
      if (operation === 'read') mockFetch.mockResolvedValueOnce(response)
      else mockMutationFetch(response)

      const result =
        operation === 'read'
          ? await fetchAnnotations('ds', 0)
          : await saveAnnotation('ds', 0, { annotatorId: 'user_scope' } as never, {
              createOnly: true,
            })

      expect(result.data).toMatchObject({
        provenance: {
          user_scope: {
            schemaVersion: '1.0.0',
            acceptances: { result_key: ['user_scope'] },
            contributions: [
              { id: 'result_key', authorId: 'user_scope', value: { camera_name: 'front' } },
            ],
          },
        },
      })
    },
  )

  it('returns the camelCased annotation response with its revision', async () => {
    mockFetch.mockResolvedValueOnce(
      jsonResponse(
        {
          schema_version: '1.0',
          episode_index: 0,
          dataset_id: 'ds-1',
          annotations: [
            {
              annotator_id: 'u1',
              language_instruction: {
                instruction: 'Pick up the cube',
                subtask_instructions: [
                  { id: 'reach', text: 'Reach' },
                  { id: 'grasp', text: 'Grasp' },
                ],
              },
            },
          ],
        },
        { headers: { ETag: '"revision-one"' } },
      ),
    )

    const result = await fetchAnnotations('ds-1', 0)
    expect(result).toEqual({
      data: {
        schemaVersion: '1.0',
        episodeIndex: 0,
        datasetId: 'ds-1',
        annotations: [
          {
            annotatorId: 'u1',
            languageInstruction: {
              instruction: 'Pick up the cube',
              subtaskInstructions: [
                { id: 'reach', text: 'Reach' },
                { id: 'grasp', text: 'Grasp' },
              ],
            },
          },
        ],
      },
      etag: '"revision-one"',
    })
    expect(mockFetch).toHaveBeenCalledWith('/api/datasets/ds-1/episodes/0/annotations', {
      headers: {},
    })
  })
})

describe('saveAnnotation', () => {
  it('calls PUT with a create-only precondition and converts the response', async () => {
    const annotation = {
      annotatorId: 'u1',
      languageInstruction: {
        instruction: 'Pick up the cube',
        subtaskInstructions: [
          { id: 'reach', text: 'Reach' },
          { id: 'grasp', text: 'Grasp' },
        ],
      },
    }
    mockMutationFetch(
      jsonResponse(
        {
          schema_version: '1.0',
          episode_index: 0,
          dataset_id: 'ds-1',
          annotations: [
            {
              annotator_id: 'u1',
              language_instruction: {
                instruction: 'Pick up the cube',
                subtask_instructions: [
                  { id: 'reach', text: 'Reach' },
                  { id: 'grasp', text: 'Grasp' },
                ],
              },
            },
          ],
        },
        { headers: { ETag: '"created"' } },
      ),
    )

    const result = await saveAnnotation('ds-1', 0, annotation as never, { createOnly: true })

    const apiCall = mockFetch.mock.calls[1]
    expect(apiCall[0]).toBe('/api/datasets/ds-1/episodes/0/annotations')
    expect(apiCall[1]).toMatchObject({
      method: 'PUT',
      body: JSON.stringify({
        annotator_id: 'u1',
        language_instruction: {
          instruction: 'Pick up the cube',
          subtask_instructions: [
            { id: 'reach', text: 'Reach' },
            { id: 'grasp', text: 'Grasp' },
          ],
        },
      }),
    })
    expect(apiCall[1].headers).toHaveProperty('If-None-Match', '*')
    expect(result.etag).toBe('"created"')
    expect(result.data.annotations[0]?.languageInstruction?.instruction).toBe('Pick up the cube')
  })

  it('sends If-Match for an existing annotation resource', async () => {
    const annotation = { annotatorId: 'u1' }
    mockMutationFetch(jsonResponse({ success: true }, { headers: { ETag: '"updated"' } }))

    await saveAnnotation('ds-1', 0, annotation as never, { etag: '"revision-one"' })

    expect(mockFetch.mock.calls[1][1].headers).toHaveProperty('If-Match', '"revision-one"')
  })

  it('preserves the current ETag from a 412 conflict', async () => {
    const annotation = { annotatorId: 'u1' }
    mockMutationFetch(
      jsonResponse(
        {
          code: 'PRECONDITION_FAILED',
          message: 'Resource revision precondition failed',
          details: { currentEtag: '"revision-two"' },
        },
        { status: 412, headers: { ETag: '"revision-two"' } },
      ),
    )

    await expect(
      saveAnnotation('ds-1', 0, annotation as never, { etag: '"revision-one"' }),
    ).rejects.toMatchObject({
      name: 'ApiClientError',
      status: 412,
      details: { currentEtag: '"revision-two"' },
    })
  })
})

describe('deleteAnnotations', () => {
  it('calls DELETE without annotatorId', async () => {
    mockMutationFetch(jsonResponse({ deleted: true, episodeIndex: 0 }))

    await deleteAnnotations('ds-1', 0, '"revision-one"')
    const apiCall = mockFetch.mock.calls[1]
    expect(apiCall[0]).toBe('/api/datasets/ds-1/episodes/0/annotations')
    expect(apiCall[1]).toMatchObject({ method: 'DELETE' })
    expect(apiCall[1].headers).toHaveProperty('If-Match', '"revision-one"')
  })

  it('does not expose an annotator owner selector', async () => {
    mockMutationFetch(jsonResponse({ deleted: true, episodeIndex: 0 }))

    await deleteAnnotations('ds-1', 0, '"revision-one"')

    const url = mockFetch.mock.calls[1][0] as string
    expect(url).not.toContain('annotator_id')
  })
})

describe('triggerAutoAnalysis', () => {
  it('calls POST auto-analysis endpoint', async () => {
    const analysis = { episodeIndex: 0, suggestedRating: 4 }
    mockMutationFetch(jsonResponse(analysis))

    const result = await triggerAutoAnalysis('ds-1', 0)
    expect(result).toEqual(analysis)
    const apiCall = mockFetch.mock.calls[1]
    expect(apiCall[0]).toBe('/api/datasets/ds-1/episodes/0/annotations/auto')
    expect(apiCall[1]).toMatchObject({ method: 'POST' })
  })
})

describe('fetchAnnotationSummary', () => {
  it('calls GET summary endpoint', async () => {
    const summary = { datasetId: 'ds-1', totalEpisodes: 100 }
    mockFetch.mockResolvedValueOnce(jsonResponse(summary))

    const result = await fetchAnnotationSummary('ds-1')
    expect(result).toEqual(summary)
    expect(mockFetch).toHaveBeenCalledWith('/api/datasets/ds-1/annotations/summary', {
      headers: {},
    })
  })
})

describe('error handling', () => {
  it('creates ApiClientError from JSON error response', async () => {
    mockFetch.mockResolvedValueOnce(
      jsonResponse({ code: 'DATASET_NOT_FOUND', message: 'Dataset not found' }, { status: 404 }),
    )

    try {
      await fetchDataset('missing')
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).toBeInstanceOf(ApiClientError)
      const apiErr = err as ApiClientError
      expect(apiErr.code).toBe('DATASET_NOT_FOUND')
      expect(apiErr.status).toBe(404)
    }
  })

  it('handles non-JSON error responses', async () => {
    mockFetch.mockResolvedValueOnce(
      new Response('not json body', {
        status: 500,
        statusText: 'Internal Server Error',
        headers: { 'content-type': 'text/plain' },
      }),
    )

    try {
      await fetchDatasets()
      expect.fail('should have thrown')
    } catch (err) {
      expect(err).toBeInstanceOf(ApiClientError)
      const apiErr = err as ApiClientError
      expect(apiErr.code).toBe('HTTP_500')
      expect(apiErr.message).toBe('The server could not complete the request')
    }
  })
})

describe('CSRF token failures', () => {
  it('rejects mutationHeaders when the CSRF endpoint fails', async () => {
    mockFetch.mockResolvedValueOnce({ ok: false, status: 503, statusText: 'Service Unavailable' })

    await expect(mutationHeaders()).rejects.toThrow(/CSRF token/i)
  })

  it('rejects mutationHeaders when the CSRF fetch network errors', async () => {
    mockFetch.mockRejectedValueOnce(new Error('network down'))

    await expect(mutationHeaders()).rejects.toThrow(/network down/i)
  })
})

describe('fetchCapabilities', () => {
  it('GETs /api/datasets/:id/capabilities and camelCases the response', async () => {
    mockFetch.mockResolvedValueOnce(jsonResponse({ supports_annotations: true }))

    const result = await fetchCapabilities('ds-1')
    expect(result).toEqual({ supportsAnnotations: true })
    expect(mockFetch).toHaveBeenCalledWith('/api/datasets/ds-1/capabilities', { headers: {} })
  })
})

describe('fetchCacheStats', () => {
  it('GETs /api/datasets/cache/stats and camelCases the response', async () => {
    mockFetch.mockResolvedValueOnce(jsonResponse({ total_bytes: 100, max_memory_bytes: 200 }))

    const result = await fetchCacheStats()
    expect(result).toEqual({ totalBytes: 100, maxMemoryBytes: 200 })
  })
})

describe('warmCache', () => {
  it('POSTs to /api/datasets/:id/cache/warm with the count query', async () => {
    mockMutationFetch(jsonResponse({}))

    await warmCache('ds-1', 3)

    expect(mockFetch).toHaveBeenLastCalledWith(
      '/api/datasets/ds-1/cache/warm?count=3',
      expect.objectContaining({ method: 'POST' }),
    )
  })
})

describe('mutationFetch', () => {
  it('skips CSRF fetch and omits X-CSRF-Token for GET requests', async () => {
    mockFetch.mockResolvedValueOnce(jsonResponse({ ok: true }))

    await mutationFetch('/api/thing')

    expect(mockFetch).toHaveBeenCalledTimes(1)
    const [url, init] = mockFetch.mock.calls[0]
    expect(url).toBe('/api/thing')
    const headers = new Headers((init as RequestInit).headers)
    expect(headers.has('X-CSRF-Token')).toBe(false)
  })

  it('skips CSRF fetch and omits X-CSRF-Token for HEAD requests', async () => {
    mockFetch.mockResolvedValueOnce(jsonResponse({}))

    await mutationFetch('/api/thing', { method: 'HEAD' })

    expect(mockFetch).toHaveBeenCalledTimes(1)
    const [, init] = mockFetch.mock.calls[0]
    const headers = new Headers((init as RequestInit).headers)
    expect(headers.has('X-CSRF-Token')).toBe(false)
  })

  it.each(['POST', 'PUT', 'DELETE', 'PATCH'])(
    'fetches CSRF and attaches X-CSRF-Token for %s requests',
    async (method) => {
      mockMutationFetch(jsonResponse({ ok: true }))

      await mutationFetch('/api/thing', { method })

      expect(mockFetch).toHaveBeenCalledTimes(2)
      expect(mockFetch.mock.calls[0][0]).toBe('/api/csrf-token')
      const [, init] = mockFetch.mock.calls[1]
      const headers = new Headers((init as RequestInit).headers)
      expect(headers.get('X-CSRF-Token')).toBe('test-csrf-token')
    },
  )

  it('treats lowercase method names as their canonical uppercase form', async () => {
    mockMutationFetch(jsonResponse({ ok: true }))

    await mutationFetch('/api/thing', { method: 'post' })

    expect(mockFetch).toHaveBeenCalledTimes(2)
    expect(mockFetch.mock.calls[0][0]).toBe('/api/csrf-token')
    const [, init] = mockFetch.mock.calls[1]
    const headers = new Headers((init as RequestInit).headers)
    expect(headers.get('X-CSRF-Token')).toBe('test-csrf-token')
  })

  it('lets caller-provided headers win on key collision with X-CSRF-Token', async () => {
    mockMutationFetch(jsonResponse({ ok: true }))

    await mutationFetch('/api/thing', {
      method: 'POST',
      headers: { 'X-CSRF-Token': 'caller-override' },
    })

    const [, init] = mockFetch.mock.calls[1]
    const headers = new Headers((init as RequestInit).headers)
    expect(headers.get('X-CSRF-Token')).toBe('caller-override')
  })

  it('lets differently-cased caller headers replace generated headers', async () => {
    mockMutationFetch(jsonResponse({ ok: true }))

    await mutationFetch('/api/thing', {
      method: 'POST',
      headers: { 'x-csrf-token': 'caller-override' },
    })

    const [, init] = mockFetch.mock.calls[1]
    const headers = new Headers((init as RequestInit).headers)
    expect(headers.get('X-CSRF-Token')).toBe('caller-override')
    expect([...headers.keys()].filter((name) => name === 'x-csrf-token')).toHaveLength(1)
  })

  it('declares JSON for string bodies while keeping CSRF and caller overrides', async () => {
    mockMutationFetch(jsonResponse({ ok: true }))
    await mutationFetch('/api/thing', { method: 'POST', body: '{"a":1}' })
    const headers = new Headers((mockFetch.mock.calls[1][1] as RequestInit).headers)
    expect(headers.get('Content-Type')).toBe('application/json')
    expect(headers.get('X-CSRF-Token')).toBe('test-csrf-token')

    mockFetch.mockResolvedValueOnce(jsonResponse({ ok: true }))
    await mutationFetch('/api/thing', {
      method: 'POST',
      body: 'plain',
      headers: { 'content-type': 'text/plain' },
    })
    expect(
      new Headers((mockFetch.mock.calls[2][1] as RequestInit).headers).get('Content-Type'),
    ).toBe('text/plain')
  })

  it('leaves FormData and bodiless requests without a JSON content type', async () => {
    mockMutationFetch(jsonResponse({ ok: true }))
    await mutationFetch('/api/upload', { method: 'POST', body: new FormData() })
    mockFetch.mockResolvedValueOnce(jsonResponse({ ok: true }))
    await mutationFetch('/api/thing', { method: 'POST' })
    for (const call of mockFetch.mock.calls.slice(1)) {
      expect(new Headers((call[1] as RequestInit).headers).has('Content-Type')).toBe(false)
    }
  })
})

describe('judge JSON mutations', () => {
  it.each([
    [{ kind: 'apply', jobId: 'job-1', indices: [0] }, { episode_indices: [0] }],
    [
      { kind: 'approve', jobId: 'job-1', acknowledgeExceptions: true },
      { acknowledge_exceptions: true },
    ],
    [{ kind: 'cancel', jobId: 'job-1' }, {}],
    [{ kind: 'preview-reset' }, { dataset_id: 'ds-1', include_unlisted_runs: false }],
  ] as const)('sends %o as an application/json object', async (action, body) => {
    mockMutationFetch(jsonResponse({ id: 'job-1' }, 202))
    await mutateJudgeDataset('ds-1', action as never)
    const init = mockFetch.mock.calls[1][1] as RequestInit
    expect(new Headers(init.headers).get('Content-Type')).toBe('application/json')
    expect(JSON.parse(init.body as string)).toEqual(body)
  })

  it('declares JSON when submitting dataset jobs', async () => {
    mockMutationFetch(jsonResponse({ id: 'job-1' }, 202))
    await submitJudgeJob('ds-1', { indices: [0], mode: 'judge' } as never, 'request-1')
    const headers = new Headers((mockFetch.mock.calls[1][1] as RequestInit).headers)
    expect(headers.get('Content-Type')).toBe('application/json')
    expect(headers.get('Idempotency-Key')).toBe('request-1')
  })
})

describe('fetchVlmJudgeStatus', () => {
  it('maps a 404 (router not mounted) to the disabled status', async () => {
    mockFetch.mockResolvedValueOnce(jsonResponse({ detail: 'Not Found' }, { status: 404 }))

    const result = await fetchVlmJudgeStatus('ds-1', 0)
    expect(result.enabled).toBe(false)
    expect(result.result).toBeNull()
    expect(mockFetch).toHaveBeenCalledWith('/api/datasets/ds-1/episodes/0/judge', { headers: {} })
  })

  it('camelCases an enabled status payload', async () => {
    mockFetch.mockResolvedValueOnce(
      jsonResponse({
        enabled: true,
        cached: false,
        judge_model: 'Qwen/Qwen3-VL-4B-Instruct',
        prompt_version: 'outcome-mcq-v1',
        cache_key: null,
        result: null,
      }),
    )

    const result = await fetchVlmJudgeStatus('ds-1', 0)
    expect(result.enabled).toBe(true)
    expect(result.judgeModel).toBe('Qwen/Qwen3-VL-4B-Instruct')
    expect(result.promptVersion).toBe('outcome-mcq-v1')
  })

  it('appends non-default provider query parameter and fetches provider catalog', async () => {
    mockFetch
      .mockResolvedValueOnce(
        jsonResponse({
          enabled: true,
          cached: true,
          judge_model: 'nvidia/Cosmos3-Nano',
          prompt_version: 'outcome-mcq-v1',
          cache_key: 'cosmos-key',
          result: null,
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          providers: ['default', 'cosmos'],
          items: [{ id: 'cosmos', model_id: 'nvidia/Cosmos3-Nano', backend: 'openai-compat' }],
          defaults: {
            provider: 'default',
            process_method: 'gvl',
            n_frames: 12,
            frame_size: 448,
            n_outcome_samples: 3,
            voting_policy: 'majority',
            outcome_temperature: 0.6,
            outcome_top_p: 0.95,
            milestone_threshold: 0.85,
          },
          voting_policies: ['majority', 'supermajority', 'unanimous'],
          process_methods: ['gvl', 'chronological'],
        }),
      )

    const statusResult = await fetchVlmJudgeStatus('ds-1', 0, 'cosmos')
    expect(statusResult.judgeModel).toBe('nvidia/Cosmos3-Nano')
    expect(mockFetch).toHaveBeenNthCalledWith(
      1,
      '/api/datasets/ds-1/episodes/0/judge?provider=cosmos',
      { headers: {} },
    )

    const catalog = await fetchJudgeProviders()
    expect(catalog?.providers).toEqual(['default', 'cosmos'])
    expect(catalog?.defaults.votingPolicy).toBe('majority')
  })
})

describe('Tier 1 options serialization', () => {
  it('forwards bounded Tier 1 overrides in submitJudgeJob', async () => {
    mockFetch
      .mockResolvedValueOnce(jsonResponse({ csrf_token: 'token' }))
      .mockResolvedValueOnce(jsonResponse({ id: 'job-1', status: 'queued', total: 1 }, 202))

    await submitJudgeJob(
      'ds-1',
      {
        indices: [0],
        mode: 'sample',
        options: {
          provider: 'cosmos',
          processMethod: 'chronological',
          nFrames: 8,
          frameSize: 336,
          nOutcomeSamples: 5,
          votingPolicy: 'supermajority',
          outcomeTemperature: 0.4,
          outcomeTopP: 0.9,
          milestoneThreshold: 0.75,
        },
      },
      'req-tier1',
    )

    const sentBody = JSON.parse(String(mockFetch.mock.calls[1]?.[1]?.body ?? '{}'))
    expect(sentBody.options).toEqual({
      provider: 'cosmos',
      process_method: 'chronological',
      n_frames: 8,
      frame_size: 336,
      n_outcome_samples: 5,
      voting_policy: 'supermajority',
      outcome_temperature: 0.4,
      outcome_top_p: 0.9,
      milestone_threshold: 0.75,
    })
  })
})

describe('runVlmJudge', () => {
  it.each(['partial', 'failed', 'cancelled'])(
    'rejects a terminal %s job instead of reporting a result',
    async (status) => {
      mockFetch
        .mockResolvedValueOnce(jsonResponse({ csrf_token: 'token' }))
        .mockResolvedValueOnce(jsonResponse({ id: 'job', dataset_id: 'synthetic' }, 202))
        .mockResolvedValueOnce(jsonResponse({ id: 'job', dataset_id: 'synthetic', status }))
      await expect(runVlmJudge('synthetic', 0)).rejects.toThrow(`Judge job ${status}.`)
    },
  )

  it.each(['acceptance', 'poll', 'result'])(
    'rejects changed %s identity rather than accepting another scope',
    async (stage) => {
      mockFetch
        .mockResolvedValueOnce(jsonResponse({ csrf_token: 'token' }))
        .mockResolvedValueOnce(
          jsonResponse(
            { id: 'job', dataset_id: stage === 'acceptance' ? 'other' : 'synthetic' },
            202,
          ),
        )
        .mockResolvedValueOnce(
          jsonResponse({
            id: 'job',
            dataset_id: stage === 'poll' ? 'other' : 'synthetic',
            status: 'succeeded',
            config: {},
            targets: [{ episode_index: 0, result: { episode_id: 'other/episode_000000' } }],
          }),
        )
      await expect(runVlmJudge('synthetic', 0)).rejects.toThrow(
        stage === 'result' ? 'Judge result does not match' : 'Judge job scope changed',
      )
    },
  )

  it('bounds polling and reports unfinished durable work without inventing completion', async () => {
    vi.useFakeTimers()
    mockFetch
      .mockResolvedValueOnce(jsonResponse({ csrf_token: 'token' }))
      .mockResolvedValueOnce(jsonResponse({ id: 'job', dataset_id: 'synthetic' }, 202))
      .mockImplementation(async () =>
        jsonResponse({ id: 'job', dataset_id: 'synthetic', status: 'running' }),
      )
    const assertion = expect(runVlmJudge('synthetic', 0)).rejects.toThrow(
      'Judge job is still running.',
    )
    await vi.advanceTimersByTimeAsync(1_800_000)
    await assertion
  })

  it('submits durable work and reads its saved result through status polling', async () => {
    mockFetch
      .mockResolvedValueOnce(jsonResponse({ csrf_token: 'csrf-1' }))
      .mockResolvedValueOnce(
        jsonResponse({ id: 'job-1', dataset_id: 'ds-1', status: 'queued' }, 202),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          id: 'job-1',
          dataset_id: 'ds-1',
          status: 'succeeded',
          config: { process_method: 'gvl' },
          targets: [
            {
              episode_index: 0,
              status: 'succeeded',
              input: { snapshot_id: 'snapshot-1' },
              cached: true,
              result: {
                episode_id: 'ds-1/episode_000000',
                instruction: 'Pick',
                judge_model: 'Qwen/Qwen3-VL-4B-Instruct',
                prompt_version: 'outcome-mcq-v1',
                n_frames: 6,
                outcome_success: true,
                outcome_confidence: 1,
                outcome_n_valid_votes: 3,
                progress_per_frame: [100],
                voc: 1,
                milestones: [],
                failure_mode: null,
                cached: true,
              },
            },
          ],
        }),
      )

    await expect(runVlmJudge('ds-1', 0, { processMethod: 'gvl' })).resolves.toMatchObject({
      episodeId: 'ds-1/episode_000000',
      cached: true,
    })
    expect(mockFetch).toHaveBeenCalledTimes(3)
    expect(mockFetch).toHaveBeenLastCalledWith(
      '/api/judge/jobs/job-1',
      expect.objectContaining({ cache: 'no-store' }),
    )
  })
})
