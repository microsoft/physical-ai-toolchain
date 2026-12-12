// Copyright (c) Microsoft Corporation.
// SPDX-License-Identifier: MIT

import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { createHash } from 'node:crypto'
import { spawnSync } from 'node:child_process'

import {
  collectBuiltRoutes,
  collectSearchRoutes,
  createSourceDocumentInventory,
  loadSourceDiscovery,
  ResolvedCaseBudgetReporter,
  validateRouteSets,
  validateRuntimeSurfaceInventory,
  validateSidebarOwnership,
  validateTierRoutes,
} from '../e2e/route-inventory'
import { resolveEvidenceCells, retainWorstEvidenceStatus } from '../e2e/evidence-cell-reporter'

const siteRoot = path.resolve(__dirname, '..')
const checkerPath = path.join(siteRoot, 'scripts', 'check-label-registry.mjs')
const { loadSlideBundles, syncSlideBundles } = require('../scripts/slide-bundles.cjs')
const contentDiscoveryCases = JSON.parse(
  fs.readFileSync(path.join(siteRoot, 'scripts', 'content-discovery-cases.json'), 'utf8'),
) as {
  documents: Array<{
    relativePath: string
    source: string
    routeBasePath: string
    expectedId: string
    expectedRoute: string
  }>
}
const fixtureFiles = [
  'docusaurus.config.js',
  'sidebars.js',
  'src/data/hubCards.tsx',
  'src/data/labelRegistry.cjs',
]

function createLabelFixture(): string {
  const fixtureRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'label-registry-'))
  for (const relativePath of fixtureFiles) {
    const destination = path.join(fixtureRoot, relativePath)
    fs.mkdirSync(path.dirname(destination), { recursive: true })
    fs.copyFileSync(path.join(siteRoot, relativePath), destination)
  }
  return fixtureRoot
}

function runLabelChecker(fixtureRoot: string) {
  return spawnSync(process.execPath, [checkerPath], {
    cwd: siteRoot,
    encoding: 'utf8',
    env: { ...process.env, LABEL_REGISTRY_ROOT: fixtureRoot },
  })
}

function updateFixture(
  fixtureRoot: string,
  relativePath: string,
  update: (contents: string) => string,
): void {
  const fixturePath = path.join(fixtureRoot, relativePath)
  fs.writeFileSync(fixturePath, update(fs.readFileSync(fixturePath, 'utf8')), 'utf8')
}

function expectLabelFailure(fixtureRoot: string, message: string): void {
  const result = runLabelChecker(fixtureRoot)
  expect(result.status).toBe(1)
  expect(result.stderr).toContain(message)
}

describe('HVE-derived file provenance', () => {
  const reviewedCommit = 'd059ef41abdd1364a717014a544e9b65ef6bb944'
  const scaffoldCommit = 'e13fbf9cdd3f93eacdfbb3c3ea0631c3cbe79e83'
  const derivedFiles = [
    {
      localPath: 'src/theme/Mermaid/index.tsx',
      upstreamPath: 'docs/docusaurus/src/theme/Mermaid/index.tsx',
    },
    {
      localPath: 'src/theme/Mermaid/styles.module.css',
      upstreamPath: 'docs/docusaurus/src/theme/Mermaid/styles.module.css',
    },
    {
      localPath: '__tests__/Mermaid.test.tsx',
      upstreamPath: 'docs/docusaurus/src/theme/Mermaid/__tests__/Mermaid.test.tsx',
    },
    {
      localPath: 'scripts/slide-bundles.cjs',
      upstreamPath: 'docs/docusaurus/scripts/slide-bundles.cjs',
    },
    {
      localPath: 'src/pages/slides.tsx',
      upstreamPath: 'docs/docusaurus/src/pages/slides.tsx',
    },
    {
      localPath: 'e2e/slides.spec.ts',
      upstreamPath: 'docs/docusaurus/e2e/slides.spec.ts',
    },
  ]

  for (const { localPath, upstreamPath } of derivedFiles) {
    it(`${localPath} retains its reviewed source header`, () => {
      const contents = fs.readFileSync(path.join(siteRoot, localPath), 'utf8')
      expect(contents).toContain(
        `Adapted from microsoft/hve-core ${upstreamPath} as of commit ${reviewedCommit}`,
      )
    })
  }

  const exactStarterBlobs = new Map([
    ['.gitignore', 'b9470778764f72c5257a3361590d2994547f90e1'],
    ['.npmrc', 'e24de3725a52e65862d8b9c2d4d6d06268d72060'],
    ['LICENSE', '7bd95a91b6c6fb9db499b17d1380351180b94aa8'],
    ['build.mjs', '64919990b0175fa42693e3789ae3aff2ea6f46a9'],
    ['components.css', '01760929f822d8a6605bf4c4105674b99481121f'],
    ['deck.js', '6b0ad2cc07ae47ccaeabcbd3f1f0cfedd127054a'],
  ])

  it('slide starter provenance maps the exact 16-file source set', () => {
    const slideRoot = path.join(siteRoot, '..', '..', 'slides', 'architecture-and-tiered-adoption')
    const contents = fs.readFileSync(path.join(slideRoot, 'README.md'), 'utf8')
    const provenance = contents.slice(contents.indexOf('## 📄 Template provenance'))
    const upstreamTemplateRoot = '.github/skills/experimental/hve-slides/templates/deck/'
    const targetNarrativeRevision = '46651e30db21d085b3e157c9af8a07270f1e2b9c'
    const sourceContractRows = provenance
      .split('\n')
      .filter((line) => line.startsWith('| '))
      .map((line) => line.split('|').slice(1, -1).map((cell) => cell.trim()))
      .filter(
        (cells) =>
          cells.length === 2 &&
          cells[0] !== 'Source contract' &&
          !cells.some((cell) => /^:?-+:?$/.test(cell)),
      )
      .map(([key, value]) => [key, value.replaceAll('`', '')])
    const rows = provenance
      .split('\n')
      .filter((line) => line.startsWith('| `'))
      .map((line) => line.split('|').slice(1, -1).map((cell) => cell.trim()))
      .map(([target, classification]) => ({
        target: target.slice(1, -1),
        classification,
      }))
    const sourceFiles = fs.readdirSync(slideRoot, { withFileTypes: true })
      .filter((entry) => entry.isFile())
      .map((entry) => entry.name)
      .sort()
    const gitBlob = (file: string) => {
      const result = spawnSync('git', ['hash-object', '--', file], {
        cwd: slideRoot,
        encoding: 'utf8',
      })
      if (result.error) throw result.error
      if (result.status !== 0) {
        throw new Error(`git hash-object failed for ${file}: ${result.stderr}`)
      }
      return result.stdout.trim()
    }

    expect(sourceContractRows).toEqual([
      ['Upstream template root', upstreamTemplateRoot],
      ['Actual scaffold source', scaffoldCommit],
      ['Reviewed equivalent', reviewedCommit],
      ['Target narrative revision', targetNarrativeRevision],
    ])
    for (const value of [
      upstreamTemplateRoot,
      scaffoldCommit,
      reviewedCommit,
      targetNarrativeRevision,
    ]) {
      expect(contents.split(value)).toHaveLength(2)
    }
    expect(rows.map(({ target }) => target).sort()).toEqual(sourceFiles)
    expect(rows.filter(({ classification }) => classification === 'Exact starter copy')).toHaveLength(6)
    expect(rows.filter(({ classification }) => classification === 'Scaffold-generated identity')).toEqual([
      { target: 'package-lock.json', classification: 'Scaffold-generated identity' },
    ])
    expect(rows.filter(({ classification }) => classification === 'Adapted starter file')).toHaveLength(9)
    expect(rows.filter(({ target }) => exactStarterBlobs.has(target)).map(({ target, classification }) => [
      target,
      classification,
    ])).toEqual([...exactStarterBlobs.keys()].map((target) => [target, 'Exact starter copy']))
    for (const [target, expected] of exactStarterBlobs) expect(gitBlob(target)).toBe(expected)

    expect(contents).not.toContain('Its files are local copies')
    expect(provenance).toContain('`docs/slides/architecture-and-tiered-adoption.html`')
    expect(provenance).toContain('`dist/` and `node_modules/`')
    expect(provenance).toContain('reveal.js license')
  })
})

describe('governed label provenance', () => {
  it('accepts the current governed labels and freeform leaf-link labels', () => {
    const fixtureRoot = createLabelFixture()
    updateFixture(fixtureRoot, 'src/data/hubCards.tsx', (contents) =>
      contents.replace("label: 'System architecture'", "label: 'Architecture overview'"),
    )

    expect(runLabelChecker(fixtureRoot).status).toBe(0)
  })

  it('rejects a literal in a governed field', () => {
    const fixtureRoot = createLabelFixture()
    updateFixture(fixtureRoot, 'sidebars.js', (contents) =>
      contents.replace('label: labelRegistry.documentation', "label: 'Docs'"),
    )

    expectLabelFailure(fixtureRoot, 'governed label must use a direct registry member')
  })

  it('rejects an unproven dynamic label in a governed sidebar field', () => {
    const fixtureRoot = createLabelFixture()
    const baseline = runLabelChecker(fixtureRoot)
    expect(baseline.status).toBe(0)

    const sidebarPath = path.join(fixtureRoot, 'sidebars.js')
    const sidebar = fs.readFileSync(sidebarPath, 'utf8')
    fs.writeFileSync(
      sidebarPath,
      sidebar.replace('label: labelRegistry.documentation', 'label: item.label'),
      'utf8',
    )

    const result = runLabelChecker(fixtureRoot)
    expect(result.status).toBe(1)
    expect(result.stderr).toContain('governed label must use a direct registry member')
  })

  it('rejects a navigation projection that does not bind its governed label', () => {
    const fixtureRoot = createLabelFixture()
    updateFixture(fixtureRoot, 'docusaurus.config.js', (contents) =>
      contents.replace(
        'tierNavigation.map(({ label, route }) => ({ label, to: route }))',
        'tierNavigation.map(({ route }) => ({ label, to: route }))',
      ),
    )

    expectLabelFailure(fixtureRoot, 'governed label must use a direct registry member')
  })

  it('rejects unknown and stale registry keys', () => {
    const unknownFixture = createLabelFixture()
    updateFixture(unknownFixture, 'sidebars.js', (contents) =>
      contents.replace('labelRegistry.documentation', 'labelRegistry.doesNotExist'),
    )
    expectLabelFailure(unknownFixture, 'unknown labelRegistry key doesNotExist')

    const staleFixture = createLabelFixture()
    updateFixture(staleFixture, 'src/data/labelRegistry.cjs', (contents) =>
      contents.replace(
        "  architectureGuide: 'Architecture Guide',",
        "  architectureGuide: 'Architecture Guide',\n  orphan: 'Orphan',",
      ),
    )
    expectLabelFailure(staleFixture, 'labelRegistry.orphan is not consumed')
  })

  it('does not count an ungoverned registry reference as consumption', () => {
    const fixtureRoot = createLabelFixture()
    updateFixture(fixtureRoot, 'src/data/labelRegistry.cjs', (contents) =>
      contents.replace(
        "  architectureGuide: 'Architecture Guide',",
        "  architectureGuide: 'Architecture Guide',\n  orphan: 'Orphan',",
      ),
    )
    updateFixture(fixtureRoot, 'src/data/hubCards.tsx', (contents) =>
      contents.replace(
        "description: 'Set up your environment and deploy the reference architecture end-to-end.',",
        'description: labelRegistry.orphan,',
      ),
    )

    expectLabelFailure(fixtureRoot, 'labelRegistry.orphan is outside a governed label field')
    expectLabelFailure(fixtureRoot, 'labelRegistry.orphan is not consumed')
  })

  it('fails when an expected consumer is missing', () => {
    const fixtureRoot = createLabelFixture()
    fs.rmSync(path.join(fixtureRoot, 'sidebars.js'))

    expectLabelFailure(fixtureRoot, 'sidebars.js: expected consumer file is missing')
  })
})

describe('slide bundle catalog', () => {
  const slideRoot = path.join(siteRoot, '..', 'slides')

  it('discovers the approved target deck metadata', () => {
    const committed = path.join(slideRoot, 'architecture-and-tiered-adoption.html')
    const html = fs.readFileSync(committed, 'utf8')
    const embedded = JSON.parse(
      html.match(/<script type="application\/json" id="hve-slide-metadata">([\s\S]*?)<\/script>/)![1],
    )

    expect(loadSlideBundles(slideRoot)).toEqual([
      {
        slug: 'architecture-and-tiered-adoption',
        title: 'Physical AI Toolchain: Architecture and Tiered Adoption',
        description: 'A target-owned, static presentation of the Physical AI Toolchain lifecycle, T0-T5 adoption model, architecture boundaries, and next actions.',
        publicationStatus: 'repository-documentation',
        sourceRevision: embedded.sourceRevision,
        sourceDigest: embedded.sourceDigest,
        bundleDigest: createHash('sha256').update(html).digest('hex'),
      },
    ])
  })

  it('stages exact committed bytes and removes stale generated bundles', () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'slide-bundles-'))
    const source = path.join(root, 'source')
    const destination = path.join(root, 'destination')
    fs.mkdirSync(source)
    fs.mkdirSync(destination)
    const html = [
      '<html><head><script type="application/json" id="hve-slide-metadata">',
      JSON.stringify({
        deckId: 'target-deck',
        title: 'Target deck',
        description: 'A target-owned deck.',
        publicationStatus: 'repository-documentation',
        sourceRevision: 'a'.repeat(40),
        sourceDigest: 'b'.repeat(64),
        allowedDownloads: ['standalone-html'],
        alternatives: ['All content is text.'],
      }),
      '</script></head><body></body></html>',
    ].join('')
    fs.writeFileSync(path.join(source, 'target-deck.html'), html)
    fs.writeFileSync(path.join(destination, 'stale.html'), 'stale')

    expect(syncSlideBundles(source, destination)).toEqual([
      {
        slug: 'target-deck',
        title: 'Target deck',
        description: 'A target-owned deck.',
        publicationStatus: 'repository-documentation',
        sourceRevision: 'a'.repeat(40),
        sourceDigest: 'b'.repeat(64),
        bundleDigest: createHash('sha256').update(html).digest('hex'),
      },
    ])
    expect(fs.readFileSync(path.join(destination, 'target-deck.html'), 'utf8')).toBe(html)
    expect(fs.existsSync(path.join(destination, 'stale.html'))).toBe(false)
  })

  it('rejects unpublished catalog entries and identity drift', () => {
    const root = fs.mkdtempSync(path.join(os.tmpdir(), 'slide-bundles-invalid-'))
    const html = [
      '<html><head><script type="application/json" id="hve-slide-metadata">',
      JSON.stringify({
        deckId: 'target-deck',
        title: 'Target deck',
        description: 'A target-owned deck.',
        publicationStatus: 'private',
        sourceRevision: 'a'.repeat(40),
        sourceDigest: 'b'.repeat(64),
        allowedDownloads: ['standalone-html'],
        alternatives: ['All content is text.'],
      }),
      '</script></head><body></body></html>',
    ].join('')
    fs.writeFileSync(path.join(root, 'target-deck.html'), html)

    expect(() => loadSlideBundles(root)).toThrow('not approved for repository publication')
    fs.writeFileSync(
      path.join(root, 'target-deck.html'),
      html.replace('"publicationStatus":"private"', '"publicationStatus":"repository-documentation"')
        .replace('"deckId":"target-deck"', '"deckId":"wrong-deck"'),
    )

    expect(() => loadSlideBundles(root)).toThrow('deck ID does not match')
  })
})

describe('authored document inventory', () => {
  const sourceFiles = [
    { relativePath: 'README.md', contents: '---\nslug: /documentation\n---\n' },
    { relativePath: 'guide.md', contents: '---\ntitle: Guide\n---\n' },
    { relativePath: 'nested/README.mdx', contents: '---\ntitle: Nested\n---\n' },
  ]

  it('normalizes scalar source metadata and fails closed on unsupported forms', () => {
    expect(createSourceDocumentInventory(sourceFiles).map(({ id, route }) => ({ id, route }))).toEqual([
      { id: 'guide', route: '/guide' },
      { id: 'nested/README', route: '/nested' },
      { id: 'README', route: '/documentation' },
    ])
    expect(() =>
      createSourceDocumentInventory([
        { relativePath: 'unsupported.md', contents: '---\nslug:\n  nested: route\n---\n' },
      ]),
    ).toThrow('unsupported slug metadata form')
  })

  it('uses the shared content discovery corpus', () => {
    for (const entry of contentDiscoveryCases.documents) {
      expect(
        createSourceDocumentInventory(
          [{ relativePath: entry.relativePath, contents: entry.source }],
          entry.routeBasePath,
        ),
      ).toEqual([
        {
          id: entry.expectedId,
          relativePath: entry.relativePath,
          route: entry.expectedRoute,
        },
      ])
    }
  })

  it('requires exactly one top-level sidebar owner for every source ID', () => {
    const documents = createSourceDocumentInventory(sourceFiles)
    const validSidebar = [
      { type: 'doc', id: 'README' },
      { type: 'doc', id: 'guide' },
      {
        type: 'category',
        link: { type: 'doc', id: 'nested/README' },
        items: [{ type: 'autogenerated', dirName: 'nested' }],
      },
    ]
    expect(validateSidebarOwnership(documents, validSidebar)).toEqual([])
    expect(validateSidebarOwnership(documents, validSidebar.slice(1))).toContain(
      'README must have exactly one top-level sidebar owner; found 0',
    )
    expect(validateSidebarOwnership(documents, [...validSidebar, { type: 'doc', id: 'guide' }])).toContain(
      'guide must have exactly one top-level sidebar owner; found 2',
    )
  })

  it('requires source routes in build and exact source-to-search equality', () => {
    const documents = createSourceDocumentInventory(sourceFiles)
    const routes = documents.map(({ route }) => route)
    expect(validateRouteSets(documents, ['/', ...routes], routes)).toEqual([])
    expect(validateRouteSets(documents, routes.slice(1), routes)).toContain(
      'authored route is missing from build: /guide',
    )
    expect(validateRouteSets(documents, routes, routes.slice(1))).toContain(
      'authored route is missing from search: /guide',
    )
    expect(validateRouteSets(documents, routes, [...routes, '/unexpected'])).toContain(
      'search contains unexpected route: /unexpected',
    )
  })

  it('loads current config, preserves navigation regressions, and coheres tier routes', async () => {
    const discovery = await loadSourceDiscovery(siteRoot)
    const searchIndex = JSON.parse(
      fs.readFileSync(path.join(siteRoot, 'build', 'search-index.json'), 'utf8'),
    )
    const labelData = require('../src/data/labelRegistry.cjs')
    const sidebarLabels = discovery.sidebarItems.map((item) => (item as { label?: string }).label)
    expect(sidebarLabels).toEqual([
      labelData.labelRegistry.documentation,
      ...labelData.tierNavigation.map(({ label }: { label: string }) => label),
      labelData.labelRegistry.lifecycle,
      labelData.labelRegistry.recipes,
      labelData.labelRegistry.referenceAndGovernance,
    ])
    expect(discovery.sidebarItems).toHaveLength(10)
    expect(validateSidebarOwnership(discovery.documents, discovery.sidebarItems)).toEqual([])
    expect(validateTierRoutes(discovery.documents, labelData.tierNavigation)).toEqual([])
    expect(discovery.documents).toHaveLength(88)
    const sourceRoutes = new Set(discovery.documents.map(({ route }) => route))
    const builtRoutes = collectBuiltRoutes()
    expect(builtRoutes.filter((route) => !sourceRoutes.has(route))).toEqual([
      '/',
      '/accessibility',
      '/accessibility/report',
      '/accessibility/screen-reader-calibration',
      '/search',
      '/slides',
      '/slides/architecture-and-tiered-adoption',
    ])
    expect(collectSearchRoutes(searchIndex, discovery.baseUrl)).toHaveLength(88)
    expect(
      validateRouteSets(
        discovery.documents,
        builtRoutes,
        collectSearchRoutes(searchIndex, discovery.baseUrl),
      ),
    ).toEqual([])

    const themeConfig = discovery.siteConfig.themeConfig as {
      docs: { sidebar: { autoCollapseCategories: boolean; hideable: boolean } }
      navbar: { items: Array<{ items?: Array<{ label: string; to: string }>; label?: string; type?: string }> }
    }
    expect(themeConfig.docs.sidebar).toMatchObject({
      autoCollapseCategories: true,
      hideable: true,
    })
    const dropdown = themeConfig.navbar.items.find(({ type }) => type === 'dropdown')
    expect(dropdown?.items).toEqual(
      labelData.tierNavigation.map(({ label, route }: { label: string; route: string }) => ({
        label,
        to: route,
      })),
    )
  }, 120_000)
})

describe('browser execution reporting', () => {
  it('reports the resolved case count without blocking required coverage', () => {
    const reporter = new ResolvedCaseBudgetReporter()
    const suite = {
      allTests: () => Array.from({ length: 142 }, () => ({})),
    }
    const log = jest.spyOn(console, 'log').mockImplementation()

    expect(() => reporter.onBegin({} as never, suite as never)).not.toThrow()
    expect(log).toHaveBeenCalledWith('Resolved Playwright cases: 142')
    log.mockRestore()
  })
})

describe('runtime surface inventory', () => {
  const configPath = path.join(siteRoot, 'a11y-runtime.config.json')
  const deployedRoutes = [
    '/',
    '/search',
    '/documentation',
    '/accessibility',
    '/accessibility/report',
    '/accessibility/screen-reader-calibration',
    '/slides',
    '/slides/architecture-and-tiered-adoption',
  ]
  const requiredSurfaceIds = [
    'home',
    'search-results',
    'documentation',
    'accessibility-hub',
    'accessibility-report',
    'screen-reader-calibration',
    'presentation-gallery',
    'presentation-player',
  ]

  it('binds every required route, state, and deciding method', () => {
    const config = JSON.parse(fs.readFileSync(configPath, 'utf8'))

    expect(validateRuntimeSurfaceInventory(config, deployedRoutes, requiredSurfaceIds)).toEqual([])
  })

  it('rejects missing surfaces and evidence-method closure', () => {
    const config = JSON.parse(fs.readFileSync(configPath, 'utf8'))
    config.surfaces = config.surfaces.filter(
      (surface: { id: string }) => surface.id !== 'accessibility-hub',
    )
    config.surfaces[0].states[0].evidence = {}

    const failures = validateRuntimeSurfaceInventory(config, deployedRoutes, requiredSurfaceIds)
    expect(failures).toContain('runtime config is missing required surface accessibility-hub')
    expect(failures).toContain(
      'runtime surface home state desktop requires recognized deciding evidence methods',
    )
    expect(failures).toContain(
      'runtime route /accessibility has an unknown or invalid surface binding',
    )
  })

  it('materializes exact DCS14 presentation evidence from the browser annotations', () => {
    const requirementLedger = JSON.parse(
      fs.readFileSync(
        path.join(siteRoot, '..', '..', '.github', 'accessibility', 'requirement-evidence.json'),
        'utf8',
      ),
    )
    const assetLedger = JSON.parse(
      fs.readFileSync(
        path.join(siteRoot, '..', '..', '.github', 'accessibility', 'asset-journeys.json'),
        'utf8',
      ),
    )
    const requiredMethods = new Map(
      assetLedger.journeys.map((journey: { journey_id: string; required_methods: string[] }) => [
        journey.journey_id,
        new Set(journey.required_methods),
      ]),
    )
    const declaration = {
      journeyId: 'DCS14',
      method: 'PLAYWRIGHT_TREE' as const,
      probe: 'project-playwright' as const,
      testId: 'presentation-semantics',
    }

    const cells = resolveEvidenceCells(
      declaration,
      'system-chrome',
      'PASS',
      requirementLedger,
      requiredMethods,
    )

    expect(cells.length).toBeGreaterThan(1)
    expect(cells.map(({ requirementId }) => requirementId)).toContain(
      'WCAG22-1.3.1:DCS14:PLAYWRIGHT_TREE',
    )
    expect(cells.every(({ journeyId, method }) =>
      journeyId === 'DCS14' && method === 'PLAYWRIGHT_TREE')).toBe(true)
  })

  it('retains failed and unknown exact-cell attempts across retries', () => {
    expect(retainWorstEvidenceStatus(undefined, 'PASS')).toBe('PASS')
    expect(retainWorstEvidenceStatus('FAIL', 'PASS')).toBe('FAIL')
    expect(retainWorstEvidenceStatus('PASS', 'FAIL')).toBe('FAIL')
    expect(retainWorstEvidenceStatus('CANT_TELL', 'PASS')).toBe('CANT_TELL')
    expect(retainWorstEvidenceStatus('PASS', 'CANT_TELL')).toBe('CANT_TELL')
  })
})
