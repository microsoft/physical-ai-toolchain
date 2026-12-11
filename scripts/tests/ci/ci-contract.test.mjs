// Copyright (c) Microsoft Corporation.
// SPDX-License-Identifier: MIT

import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import fs, {
  chmodSync,
  cpSync,
  existsSync,
  mkdirSync,
  readFileSync,
  renameSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from 'node:fs';
import { createRequire, syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { dirname, join, matchesGlob } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { parse as parseYaml } from 'yaml';
import { buildSummary, evaluateChecks, readReceiptTools, requiredLanes, visibleLanes } from '../../ci/evaluate-checks.mjs';
import { aggregateOutcomes, inspectReport, outcomeOutputs, publishOutcome, recordOutcome } from '../../ci/publish-outcome.mjs';
import { fullValidation, resolveWorkflowChangeRange } from '../../ci/resolve-workflow-change-range.mjs';
import { comparePaths, loadContract, parseChangedPaths, selectChecks, selectionOutputs } from '../../ci/select-checks.mjs';
import { readWorkflowGraph, validateWorkflows } from '../../ci/validate-workflows.mjs';
import { validateSkillPackages } from '../../ci/validate-skills.mjs';

const root = fileURLToPath(new URL('../../../', import.meta.url));
const selectorPath = join(root, 'scripts/ci/select-checks.mjs');
const evaluatorPath = join(root, 'scripts/ci/evaluate-checks.mjs');
const validatorPath = join(root, 'scripts/ci/validate-workflows.mjs');
const resolverPath = join(root, 'scripts/ci/resolve-workflow-change-range.mjs');
const skillValidatorPath = join(root, 'scripts/ci/validate-skills.mjs');
const contract = loadContract();
const graph = readWorkflowGraph(root);
const allSelectors = [
  'training', 'rl', 'il', 'vla', 'evaluation', 'osmo_replay', 'dm_tools', 'data_pipeline',
  'inference', 'gpu_offload', 'gpu_offload_e2e', 'shared_ci', 'dv_backend', 'dv_frontend',
  'accessibility', 'fuzz', 'docusaurus', 'pester', 'containers',
];
const pythonConsumers = [
  'training', 'rl', 'il', 'vla', 'evaluation', 'osmo_replay', 'dm_tools', 'data_pipeline',
  'inference', 'gpu_offload', 'gpu_offload_e2e', 'shared_ci', 'dv_backend', 'fuzz',
];
const imageConsumers = ['rl', 'il', 'vla', 'evaluation', 'osmo_replay', 'dv_backend', 'containers'];
const cpuDomains = ['rl', 'il', 'vla', 'evaluation', 'vlm-judge', 'osmo-replay'];
const prPath = '.github/workflows/pr-validation.yml';
const mainPath = '.github/workflows/main.yml';
const docsPath = '.github/workflows/deploy-docs.yml';
const promotionPath = '.github/workflows/docusaurus-accessibility-promotion.yml';
const smokePath = '.github/workflows/smoke-cpu.yml';
const weeklyPath = '.github/workflows/weekly-validation.yml';
const dependencyReviewPath = '.github/workflows/dependency-review.yml';
const publicFeedsPath = '.github/workflows/public-dependency-feeds.yml';
const publicFeedsReport = 'logs/public-dependency-feeds-results.json';
const summaryId = 'pr-validation-summary';
const unknownSha = '0'.repeat(40);

test('product workspace: fuzz installs the backend and reuses the frozen environment', () => {
  const steps = graph['.github/workflows/fuzz-regression-tests.yml'].jobs['fuzz-regression'].steps;
  assert.match(steps.find(step => step.name === 'Install dependencies').run, /--all-packages --frozen --group dev/);
  assert.match(steps.find(step => step.id === 'test').run, /uv run --all-packages --no-sync --frozen pytest/);
});

test('product workspace: accessibility restores the same environment used by Playwright', () => {
  const job = graph['.github/workflows/accessibility-evidence.yml'].jobs['product-evidence'];
  assert.equal(job.env.UV_PROJECT_ENVIRONMENT, '${{ github.workspace }}/data-management/viewer/backend/.venv');
  const install = job.steps.find(step => step.name === 'Install Dataviewer API dependencies').run;
  assert.match(install, /uv sync --project \. --all-packages --frozen --group dev/);
  for (const extra of ['analysis', 'hdf5', 'export', 'auth', 'azure', 'api', 'openai']) {
    assert.ok(install.includes(`--extra ${extra}`));
  }
});

test('Pester provisions uv and Python for lock consistency integration tests', () => {
  const steps = graph['.github/workflows/pester-tests.yml'].jobs.pester.steps;
  const setup = steps.find(step => step.name === 'Setup uv');
  assert.ok(setup);
  assert.equal(setup.with.version, '0.12.20');
  assert.equal(setup.with['python-version'], '3.12');
  assert.ok(steps.indexOf(setup) < steps.findIndex(step => step.id === 'pester'));
  assert.ok(steps.slice(steps.indexOf(setup) + 1, steps.findIndex(step => step.id === 'pester'))
    .some(step => step.run === 'uv python install (Get-Content .python-version -Raw).Trim()'));
});

test('skill packages: repository packages satisfy the contract', () => {
  assert.deepEqual(validateSkillPackages(root), []);
});

test('skill packages: reject mismatched names, unsupported fields and missing local links', t => {
  const temporaryRoot = temporaryDirectory(t);
  const skillRoot = join(temporaryRoot, '.github', 'skills', 'sample-skill');
  mkdirSync(skillRoot, { recursive: true });
  writeFileSync(join(skillRoot, 'SKILL.md'), [
    '---',
    'name: wrong-name',
    'description: ""',
    'unexpected: true',
    '---',
    '',
    '# Sample',
    '',
    '[Missing](scripts/missing.sh)',
    '',
  ].join('\n'));

  const errors = validateSkillPackages(temporaryRoot);
  assert.ok(errors.some(error => error.includes("name 'wrong-name' must match directory 'sample-skill'")));
  assert.ok(errors.some(error => error.includes("unsupported frontmatter field 'unexpected'")));
  assert.ok(errors.some(error => error.includes('description must be a non-empty string')));
  assert.ok(errors.some(error => error.includes('local link does not exist')));
});

test('skill packages: accept invocation fields with boolean values', t => {
  const temporaryRoot = temporaryDirectory(t);
  const skillRoot = join(temporaryRoot, '.github', 'skills', 'sample-skill');
  mkdirSync(skillRoot, { recursive: true });
  writeFileSync(join(skillRoot, 'SKILL.md'), [
    '---',
    'name: sample-skill',
    "description: 'Sample workflow skill'",
    "argument-hint: '[target=value]'",
    'disable-model-invocation: true',
    'user-invocable: false',
    '---',
    '',
    '# Sample',
    '',
  ].join('\n'));

  assert.deepEqual(validateSkillPackages(temporaryRoot), []);
});

test('skill packages: reject non-boolean invocation fields', t => {
  const temporaryRoot = temporaryDirectory(t);
  const skillRoot = join(temporaryRoot, '.github', 'skills', 'sample-skill');
  mkdirSync(skillRoot, { recursive: true });
  writeFileSync(join(skillRoot, 'SKILL.md'), [
    '---',
    'name: sample-skill',
    'description: Sample workflow skill',
    'disable-model-invocation: yes',
    "user-invocable: 'sometimes'",
    '---',
    '',
  ].join('\n'));

  const errors = validateSkillPackages(temporaryRoot);
  assert.ok(errors.some(error => error.includes('disable-model-invocation must be true or false')));
  assert.ok(errors.some(error => error.includes('user-invocable must be true or false')));
  assert.equal(errors.some(error => error.includes('unsupported frontmatter field')), false);
});

test('skill packages: reject quoted invocation booleans', t => {
  const temporaryRoot = temporaryDirectory(t);
  const skillRoot = join(temporaryRoot, '.github', 'skills', 'sample-skill');
  mkdirSync(skillRoot, { recursive: true });
  writeFileSync(join(skillRoot, 'SKILL.md'), [
    '---',
    'name: sample-skill',
    'description: Sample workflow skill',
    "disable-model-invocation: 'true'",
    'user-invocable: "false"',
    '---',
    '',
  ].join('\n'));

  const errors = validateSkillPackages(temporaryRoot);
  assert.ok(errors.some(error => error.includes('disable-model-invocation must be true or false')));
  assert.ok(errors.some(error => error.includes('user-invocable must be true or false')));
});

test('skill packages: CLI reports invalid repositories', t => {
  const temporaryRoot = temporaryDirectory(t);
  const result = spawnSync(process.execPath, [skillValidatorPath, temporaryRoot], {
    cwd: root,
    env: nodeEnvironment,
    encoding: 'utf8',
  });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /skills directory does not exist/);
});

test('product workspace: judge tests and coverage remain required in the backend owner', () => {
  assert.equal(graph['.github/workflows/dataviewer-backend-pytests.yml'].jobs['pytest-dataviewer']['timeout-minutes'], 60);
  const steps = graph['.github/workflows/dataviewer-backend-pytests.yml'].jobs['pytest-dataviewer'].steps;
  const install = steps.find(step => step.id === 'install').run;
  assert.match(install, /--project \.\.\/\.\.\/\.\. --all-packages --frozen/);
  for (const extra of ['analysis', 'hdf5', 'export', 'auth', 'azure', 'api', 'openai', 'qwen3-vl']) {
    assert.ok(install.includes(`--extra ${extra}`));
  }
  assert.equal(install.includes('--all-groups'), false);
  assert.equal(install.includes('azureml-tracking'), false);
  const judgeStep = steps.find(step => step.id === 'judge_unit');
  assert.equal(judgeStep.env.COVERAGE_FILE, '${{ github.workspace }}/logs/coverage-vlm-judge/.coverage');
  const judge = judgeStep.run;
  assert.match(judge, /--no-sync --frozen pytest/);
  assert.ok(judge.includes('evaluation/vlm_judge/pyproject.toml'));
  assert.ok(judge.includes('evaluation/tests/vlm_judge'));
  assert.ok(judge.includes('--cov-fail-under=35'));
  const owner = contract.execution['dataviewer-backend-pytests'].jobs['pytest-dataviewer'];
  assert.ok(owner['required-steps'].includes('judge_unit'));
  assert.ok(owner.reports.some(report => report.path === 'logs/pytest-vlm-judge-results.xml'));
  const backendGate = steps.find(step => step.id === 'backend_coverage_gate');
  const judgeGate = steps.find(step => step.id === 'judge_backend_coverage_gate');

  assert.ok(backendGate);
  assert.ok(judgeGate);

  assert.ok(backendGate.run.includes('--fail-under=90'));
  assert.ok(judgeGate.run.includes('--fail-under=70'));

  assert.match(backendGate.run, /backend_valid/);
  assert.match(judgeGate.run, /judge_backend_valid/);

  const generate = steps.find(step => step.id === 'coverage_generate');
  assert.ok(generate);
  assert.match(generate.if, /!cancelled\(\)/);
  assert.match(generate.if, /steps\.install\.outcome == 'success'/);
  assert.ok(generate.run.includes('coverage xml'));
  assert.ok(generate.run.includes('! -s ../../../logs/coverage-dataviewer/.coverage'));
  assert.ok(generate.run.includes('backend_status=$?'));
  assert.ok(generate.run.includes('judge_status=$?'));
  assert.ok(generate.run.includes('rm -f'));
  assert.ok(generate.run.includes('coverage-dataviewer.xml'));
  assert.ok(generate.run.includes('coverage-vlm-judge-backend.xml'));
  assert.equal(generate["continue-on-error"], true);

  const validate = steps.find(step => step.id === 'coverage_validate');
  assert.ok(validate);
  assert.ok(validate.run.includes('ET.parse'));
  assert.ok(validate.run.includes('lines-valid'));
  assert.ok(validate.run.includes('line-rate'));
  assert.equal(validate["continue-on-error"], true);

  for (const gate of [backendGate, judgeGate]) {
    assert.match(gate.if, /!cancelled\(\)/);
    assert.match(gate.if, /steps\.install\.outcome == 'success'/);
  }

  const backendUpload = steps.find(step =>
    step.uses?.startsWith('codecov/codecov-action') &&
    step.with?.name === 'pytest-dataviewer-coverage'
  );
  assert.ok(backendUpload);
  assert.equal(backendUpload.with.disable_search, true);
  assert.equal(backendUpload.with.files, 'logs/coverage-dataviewer.xml');
  assert.match(backendUpload.if, /backend_valid == 'true'/);

  const judgeBackendUpload = steps.find(step =>
    step.uses?.startsWith('codecov/codecov-action') &&
    step.with?.name === 'pytest-vlm-judge-backend-coverage'
  );
  assert.ok(judgeBackendUpload);
  assert.equal(judgeBackendUpload.with.disable_search, true);
  assert.equal(judgeBackendUpload.with.files, 'logs/coverage-vlm-judge-backend.xml');
  assert.match(judgeBackendUpload.if, /judge_backend_valid == 'true'/);
});


test('backend coverage: invalid backend XML does not reject valid judge XML', t => {
  const workspace = temporaryDirectory(t);
  const cwd = join(workspace, 'data-management/viewer/backend');

  mkdirSync(cwd, { recursive: true });
  writeFixture(workspace, 'logs/coverage-dataviewer/.coverage', 'fixture');
  writeFixture(workspace, 'logs/coverage-dataviewer.xml', '<coverage');
  writeFixture(
    workspace,
    'logs/coverage-vlm-judge-backend.xml',
    '<coverage lines-valid="1" line-rate="1"/>'
  );

  const output = join(workspace, 'outputs');
  const steps = graph['.github/workflows/dataviewer-backend-pytests.yml']
    .jobs['pytest-dataviewer'].steps;
  const validate = steps.find(step => step.id === 'coverage_validate');

  const result = spawnSync('bash', ['-e', '-o', 'pipefail', '-c', validate.run], {
    cwd,
    encoding: 'utf8',
    timeout: 30_000,
    env: { ...process.env, GITHUB_OUTPUT: output },
  });

  assert.ifError(result.error);
  assert.equal(result.status, 0, result.stdout + result.stderr);

  const outputs = Object.fromEntries(
    readFileSync(output, 'utf8')
      .trim()
      .split(/\r?\n/)
      .map(line => line.split('='))
  );

  assert.deepEqual(outputs, {
    backend_valid: 'false',
    judge_backend_valid: 'true',
    curation_valid: 'false',
    dataset_io_valid: 'false',
  });

  assert.match(result.stdout, /::warning::Coverage report unavailable or invalid/);
});

test('backend coverage: judge report generation runs after backend generation fails', t => {
  const workspace = temporaryDirectory(t);
  const cwd = join(workspace, 'data-management/viewer/backend');
  const bin = join(workspace, 'bin');

  mkdirSync(cwd, { recursive: true });
  mkdirSync(bin, { recursive: true });
  writeFixture(workspace, 'logs/coverage-dataviewer/.coverage', 'fixture');

  const uv = join(bin, 'uv');
  const log = join(workspace, 'uv.log');

  writeFileSync(uv, `#!/bin/bash
printf '%s\\n' "$*" >> "$UV_LOG"

output=""
previous=""

for arg in "$@"; do
  if [ "$previous" = "-o" ]; then
    output="$arg"
    break
  fi
  previous="$arg"
done

case "$*" in
  *backend/src*)
    exit 7
    ;;
  *evaluation/vlm_judge*|*physical_ai_curation*|*physical_ai_dataset_io*)
    mkdir -p "$(dirname "$output")"
    printf '<coverage lines-valid="1" line-rate="1"/>\\n' > "$output"
    exit 0
    ;;
esac

exit 99
`);

  chmodSync(uv, 0o755);

  const steps = graph['.github/workflows/dataviewer-backend-pytests.yml']
    .jobs['pytest-dataviewer'].steps;
  const generate = steps.find(step => step.id === 'coverage_generate');

  const result = spawnSync('bash', ['-e', '-o', 'pipefail', '-c', generate.run], {
    cwd,
    encoding: 'utf8',
    timeout: 30_000,
    env: {
      ...process.env,
      PATH: `${bin}:${process.env.PATH}`,
      UV_LOG: log,
    },
  });

  assert.ifError(result.error);
  assert.equal(result.status, 1, result.stdout + result.stderr);

  const calls = readFileSync(log, 'utf8').trim().split(/\r?\n/);

  assert.equal(calls.length, 4);
  assert.match(calls[0], /backend\/src/);
  assert.match(calls[1], /evaluation\/vlm_judge/);
  assert.match(calls[2], /physical_ai_curation/);
  assert.match(calls[3], /physical_ai_dataset_io/);

  assert.equal(
    existsSync(join(workspace, 'logs/coverage-dataviewer.xml')),
    false
  );

  assert.equal(
    existsSync(join(workspace, 'logs/coverage-vlm-judge-backend.xml')),
    true
  );

  for (const report of ['coverage-curation.xml', 'coverage-dataset-io.xml']) {
    assert.equal(existsSync(join(workspace, 'logs', report)), true);
  }

  assert.match(
    result.stdout,
    /One or more scoped coverage reports could not be generated/
  );
});

test('product workspace: curation and dataset-I/O coverage is collected and uploaded separately', () => {
  const steps = graph['.github/workflows/dataviewer-backend-pytests.yml'].jobs['pytest-dataviewer'].steps;
  const codecov = parseYaml(readFileSync(join(root, 'codecov.yml'), 'utf8'));
  for (const [directory, packageName] of [
    ['curation', 'physical_ai_curation'],
    ['dataset-io', 'physical_ai_dataset_io'],
  ]) {
    const report = `logs/coverage-${directory}.xml`;
    const flag = `pytest-${directory}`;
    const source = `data-management/${directory}/${packageName}/`;
    assert.ok(steps.find(step => step.id === 'test').run.includes(`--cov=../../${directory}/${packageName}`));
    const generation = steps.find(step => step.id === 'coverage_generate').run;
    assert.ok(generation.includes(`--include='*/${packageName}/*' --fail-under=0`));
    assert.ok(generation.includes(`-o ../../../${report}`));
    assert.ok(steps.find(step => step.id === 'coverage_report').run.includes(`test -s ../../../${report}`));
    assert.ok(steps.find(step => step.id === 'coverage_upload').with.path.split(/\r?\n/).includes(report));
    const upload = steps.find(step => step.with?.flags === flag);
    assert.equal(upload.with.files, report);
    assert.equal(upload.with.disable_search, true);
    assert.equal(upload.with.use_oidc, true);
    const gateId = `${directory.replaceAll('-', '_')}_coverage_gate`;
    const gate = steps.find(step => step.id === gateId);
    assert.ok(gate, `Missing required gate: ${directory}`);
    assert.ok(gate.run.includes('--fail-under=90'));
    assert.ok(gate.run.includes(`${directory.replaceAll('-', '_')}_valid`));
    const owner = contract.execution['dataviewer-backend-pytests'].jobs['pytest-dataviewer'];
    assert.ok(owner['required-steps'].includes(gateId));
    assert.ok(owner.reports.some(candidate => candidate.path === report));
    assert.deepEqual(codecov.flags[flag].paths, [source]);
    const component = codecov.component_management.individual_components
      .find(candidate => candidate.component_id === `data-management-${directory}`);
    assert.deepEqual(component.paths, [`${source}**`]);
  }
});

for (const [label, report, curationExpected, datasetIoExpected] of [
  ['absent', null, 'false', 'false'],
  ['malformed', '<coverage', 'false', 'false'],
  ['below 90% combined coverage', '<coverage lines-valid="100" lines-covered="100" branches-valid="100" branches-covered="79" line-rate="1" branch-rate="0.79"/>', 'false', 'false'],
  ['exact 90% combined coverage', '<coverage lines-valid="100" lines-covered="100" branches-valid="100" branches-covered="80" line-rate="1" branch-rate="0.8"/>', 'true', 'true'],
  ['above 90% combined coverage', '<coverage lines-valid="100" lines-covered="100" branches-valid="100" branches-covered="81" line-rate="1" branch-rate="0.81"/>', 'true', 'true'],
  ['complete combined coverage', '<coverage lines-valid="100" lines-covered="100" branches-valid="100" branches-covered="100" line-rate="1" branch-rate="1"/>', 'true', 'true'],
]) {
  test(`release coverage: ${label} reports produce the correct required-gate input`, t => {
    const workspace = temporaryDirectory(t);
    const cwd = join(workspace, 'data-management/viewer/backend');
    mkdirSync(cwd, { recursive: true });
    if (report !== null) {
      for (const library of ['curation', 'dataset-io']) {
        writeFixture(workspace, `logs/coverage-${library}.xml`, report);
      }
    }
    const output = join(workspace, 'outputs');
    const steps = graph['.github/workflows/dataviewer-backend-pytests.yml'].jobs['pytest-dataviewer'].steps;
    const validation = steps.find(step => step.id === 'coverage_validate');
    const result = spawnSync('bash', ['-e', '-o', 'pipefail', '-c', validation.run], {
      cwd,
      encoding: 'utf8',
      timeout: 30_000,
      env: { ...process.env, GITHUB_OUTPUT: output },
    });
    assert.ifError(result.error);
    assert.equal(result.status, 0, result.stdout + result.stderr);
    const outputs = Object.fromEntries(readFileSync(output, 'utf8').trim().split(/\r?\n/).map(line => line.split('=')));
    assert.equal(outputs.curation_valid, curationExpected);
    assert.equal(outputs.dataset_io_valid, datasetIoExpected);
  });
}

test('product workspace: independent evaluation keeps its own gate without judge coverage', () => {
  const steps = graph['.github/workflows/evaluation-pytests.yml'].jobs.pytest.steps;
  assert.equal(steps.find(step => step.id === 'install').run, 'uv sync --frozen --only-group dev');
  assert.equal(steps.some(step => step.run?.includes('vlm_judge')), false);
  assert.equal(steps.some(step => step.with?.flags === 'pytest-vlm-judge'), false);
  assert.ok(steps.find(step => step.id === 'coverage_gate').run.includes('--fail-under=80'));
});

for (const owner of [prPath, mainPath]) {
  for (const jobId of ['accessibility-evidence', 'docusaurus-tests']) {
    test(`reusable permissions: ${owner}:${jobId} grants coverage OIDC through the entire call chain`, () => {
      assert.equal(graph[owner].jobs[jobId].permissions['id-token'], 'write');
      const candidate = structuredClone(graph);
      const policy = structuredClone(contract);
      delete candidate[owner].jobs[jobId].permissions['id-token'];
      policy.permissionProfiles['missing-oidc'] = { contents: 'read' };
      const lane = policy.lanes.find(item => item.id === jobId);
      lane.permissionProfile = 'missing-oidc';
      assert.ok(validateWorkflows(candidate, policy).some(message =>
        message.includes(`${owner}:${jobId}`) && message.includes('callee permission id-token: write')));
    });
  }
}

test('reusable permissions: skipped scheduled callers still require upstream permission grants', () => {
  const candidate = structuredClone(graph);
  delete candidate['.github/workflows/accessibility-evidence.yml'].jobs['scheduled-docusaurus'].permissions['id-token'];
  assert.ok(validateWorkflows(candidate, contract).some(message =>
    message.includes('scheduled-docusaurus') && message.includes('callee permission id-token: write')));
});
test('dependency review evidence passes only required-step statuses, not action outputs', () => {
  const producer = graph[dependencyReviewPath].jobs['dependency-review'].steps.find(step => step.id === 'outcome');
  assert.equal(producer.with['steps-json'],
    '{"review":{"outcome":"${{ steps.review.outcome }}","conclusion":"${{ steps.review.conclusion }}"}}');

  const candidate = structuredClone(graph);
  candidate[dependencyReviewPath].jobs['dependency-review'].steps.find(step => step.id === 'outcome')
    .with['steps-json'] = '${{ toJSON(steps) }}';
  assert.ok(validateWorkflows(candidate, contract).some(message =>
    message.includes('dependency-review:dependency-review: incorrect producer identity or step context')));
});
const nodeEnvironment = { ...process.env, NODE_DISABLE_COMPILE_CACHE: '1' };

test('action operation bindings accept ref bumps but reject substituted actions', () => {
  const codeqlPath = '.github/workflows/codeql-analysis.yml';
  const initStep = candidate => candidate.graph[codeqlPath].jobs.analyze.steps.find(step => step.id === 'init');
  const errorsFor = mutate => {
    const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
    mutate(candidate);
    return validateWorkflows(candidate.graph, candidate.contract);
  };

  assert.deepEqual(errorsFor(candidate => {
    initStep(candidate).uses = `github/codeql-action/init@${'a'.repeat(40)}`;
  }), []);
  assert.ok(errorsFor(candidate => {
    initStep(candidate).uses = `github/codeql-action/upload-sarif@${'a'.repeat(40)}`;
  }).some(message => message.includes('codeql-analysis:analyze:init: required operation implementation mismatch')));
  assert.ok(errorsFor(candidate => {
    candidate.contract.execution['codeql-analysis'].jobs.analyze.bindings.init.uses = `github/codeql-action/init@${'a'.repeat(40)}`;
  }).some(message => message.includes('codeql-analysis:analyze:init: operation binding must name the action path without a ref')));
});

const rootTestModules = [
  'tests/test_accessibility_evidence.py', 'tests/test_accessibility_promotion.py',
  'tests/test_e2e_polling.py', 'tests/test_redis_tls_client.py', 'tests/test_future_contract.py',
];
const retainedCoverageSources = [
  'tests/fuzz_harness.py', 'training/utils/metrics.py',
  'data-management/viewer/backend/src/api/validation.py', 'scripts/accessibility/evidence_gate.py',
];

test('coverage boundary: root collection retains test modules, harness and product sources', () => {
  const manifest = readFileSync(join(root, 'pyproject.toml'), 'utf8');
  const run = manifest.split('[tool.coverage.run]')[1]?.split('[tool.coverage.report]')[0];
  assert.ok(run, 'Missing coverage run configuration');
  const omit = run.match(/^omit = \[([\s\S]*?)^\]/m);
  assert.ok(omit, 'Missing coverage run omissions');
  const patterns = [...omit[1].matchAll(/^\s*"([^"]+)"/gm)].map(match => match[1]);
  assert.equal(patterns.includes('tests/test_*.py'), false, 'Root test modules must remain coverage sources');
  for (const path of rootTestModules) {
    assert.equal(patterns.some(pattern => matchesGlob(path, pattern)), false, `Test module was omitted: ${path}`);
  }
  for (const path of retainedCoverageSources) {
    assert.equal(patterns.some(pattern => matchesGlob(path, pattern)), false, `Source was omitted: ${path}`);
  }
});

test('coverage boundary: Codecov retains root test modules, fuzz and product coverage', () => {
  const config = parseYaml(readFileSync(join(root, 'codecov.yml'), 'utf8'));
  assert.equal(config.ignore.includes('tests/test_*.py'), false, 'Codecov must retain root test-module coverage');
  for (const path of rootTestModules) {
    assert.equal(config.ignore.some(pattern => matchesGlob(path, pattern)), false, `Test module was ignored: ${path}`);
  }
  for (const path of retainedCoverageSources) {
    assert.equal(config.ignore.some(pattern => matchesGlob(path, pattern)), false, `Source was ignored: ${path}`);
  }
  assert.deepEqual(config.flags['pytest-fuzz'].paths, ['tests/', 'data-management/viewer/backend/src/', 'training/']);
  assert.deepEqual(config.component_management.individual_components.find(item => item.component_id === 'fuzz-suite').paths,
    ['tests/fuzz_harness.py', 'tests/fuzz-corpus/**']);
});

test('coverage boundary: fuzz workflow retains test selection and all measured source directories', () => {
  const steps = graph['.github/workflows/fuzz-regression-tests.yml'].jobs['fuzz-regression'].steps;
  const run = steps.find(step => step.name === 'Run fuzz regression tests').run;
  assert.match(run, /pytest -o addopts="" tests\/fuzz_harness\.py\s/);
  assert.deepEqual([...run.matchAll(/--cov=([^\s]+)/g)].map(match => match[1]),
    ['tests', 'data-management/viewer/backend/src', 'training']);
  const upload = steps.find(step => step.name === 'Upload coverage to Codecov');
  assert.equal(upload.with.flags, 'pytest-fuzz');
  assert.equal(upload.with.files, 'logs/coverage-fuzz.xml');
});

test('frontend coverage: each upload uses one flag and only the explicit report', () => {
  const steps = graph['.github/workflows/dataviewer-frontend-tests.yml'].jobs['frontend-checks'].steps;
  const uploads = steps.filter(step => step.uses?.startsWith('codecov/codecov-action@'));
  assert.deepEqual(uploads.map(step => step.with.flags), [
    'vitest', 'vitest-components', 'vitest-features', 'vitest-lib', 'vitest-state', 'vitest-app',
  ]);
  assert.equal(new Set(uploads.map(step => step.with.name)).size, uploads.length);
  for (const upload of uploads) {
    assert.equal(upload.with.files, 'data-management/viewer/frontend/coverage/cobertura-coverage.xml');
    assert.equal(upload.with.disable_search, true);
    assert.equal(upload.with.use_oidc, true);
    assert.equal(upload.if, '${{ inputs.code-coverage && always() }}');
  }
});

test('Docusaurus coverage: LCOV sources and upload network use the repository root', () => {
  const require = createRequire(import.meta.url);
  const config = require(join(root, 'docs/docusaurus/jest.config.js'));
  const reporter = config.coverageReporters.find(item => Array.isArray(item) && item[0] === 'lcov');
  assert.ok(reporter, 'LCOV must explicitly configure its source-path root');
  assert.equal(reporter[1].projectRoot, root.replace(/[\\/]+$/, ''));
  const steps = graph['.github/workflows/docusaurus-tests.yml'].jobs['docusaurus-codecov'].steps;
  const upload = steps.find(step => step.id === 'codecov');
  assert.equal(upload.with.files, 'coverage/lcov.info');
  assert.equal(upload.with.root_dir, undefined);
  assert.equal(upload.with.disable_search, true);
  assert.equal(upload.with.flags, 'docusaurus');
});

test('accessibility coverage: exact report upload isolates OIDC and fails closed', () => {
  const workflow = graph['.github/workflows/accessibility-evidence.yml'];
  const verify = candidate => {
    const producer = candidate.jobs.evidence;
    assert.deepEqual(producer.permissions, { contents: 'read' });
    const artifacts = producer.steps.filter(step => step.name === 'Upload Python coverage artifact');
    assert.equal(artifacts.length, 1, 'Expected one dedicated Python coverage artifact');
    const artifact = artifacts[0];
    assert.match(artifact.uses, /^actions\/upload-artifact@[a-f0-9]{40}$/);
    assert.equal(artifact.if, 'always()');
    assert.equal(artifact['continue-on-error'], undefined);
    assert.deepEqual(artifact.with, {
      name: 'pytest-accessibility-coverage-xml', path: 'logs/coverage-accessibility.xml',
      'if-no-files-found': 'error', 'retention-days': 30,
    });
    const uploader = candidate.jobs['accessibility-python-codecov'];
    assert.ok(uploader, 'Missing dedicated Python coverage uploader');
    assert.equal(uploader.needs, 'evidence');
    assert.equal(uploader.if, 'always()');
    assert.equal(uploader['continue-on-error'], undefined);
    assert.deepEqual(uploader.permissions, { contents: 'read', 'id-token': 'write' });
    assert.equal(uploader.steps.length, 3);
    const [checkout, download, upload] = uploader.steps;
    assert.match(checkout.uses, /^actions\/checkout@[a-f0-9]{40}$/);
    assert.deepEqual(checkout.with, { 'persist-credentials': false });
    assert.match(download.uses, /^actions\/download-artifact@[a-f0-9]{40}$/);
    assert.deepEqual(download.with, { name: 'pytest-accessibility-coverage-xml', path: 'coverage' });
    assert.match(upload.uses, /^codecov\/codecov-action@[a-f0-9]{40}$/);
    assert.deepEqual(upload.with, {
      files: 'coverage/coverage-accessibility.xml', disable_search: true, use_oidc: true,
      use_pypi: true, fail_ci_if_error: true,
      url: 'https://codecov.io', flags: 'pytest-accessibility',
      name: 'pytest-accessibility-coverage',
    });
    for (const step of uploader.steps) {
      assert.equal(step.if, undefined);
      assert.equal(step['continue-on-error'], undefined);
      assert.equal(step.run, undefined);
    }
  };
  verify(workflow);
  for (const mutate of [
    candidate => { candidate.jobs.evidence.steps.find(step => step.name === 'Upload Python coverage artifact').with['if-no-files-found'] = 'warn'; },
    candidate => { delete candidate.jobs['accessibility-python-codecov'].permissions['id-token']; },
    candidate => { candidate.jobs['accessibility-python-codecov'].steps[1].with.name = 'other-report'; },
    candidate => { candidate.jobs['accessibility-python-codecov'].steps[2].with.files = 'other.xml'; },
    candidate => { candidate.jobs['accessibility-python-codecov'].steps[2].with.flags = 'pytest-fuzz'; },
    candidate => { candidate.jobs['accessibility-python-codecov'].steps[2].with.fail_ci_if_error = false; },
  ]) {
    const candidate = structuredClone(workflow);
    mutate(candidate);
    assert.throws(() => verify(candidate), assert.AssertionError);
  }
});

test('accessibility coverage: flag retains test and product measurements without new gates', () => {
  const config = parseYaml(readFileSync(join(root, 'codecov.yml'), 'utf8'));
  const paths = [
    'scripts/accessibility/', 'tests/test_accessibility_evidence.py', 'tests/test_accessibility_promotion.py',
  ];
  assert.deepEqual(config.flags['pytest-accessibility'], { paths, carryforward: true });
  assert.equal(config.coverage.status.project['pytest-accessibility'], undefined);
  assert.equal(config.component_management.individual_components.some(item => item.component_id === 'pytest-accessibility'), false);
  for (const path of [...rootTestModules, ...retainedCoverageSources, 'scripts/accessibility/promotion.py']) {
    assert.equal(config.ignore.some(pattern => matchesGlob(path, pattern)), false, `Coverage was ignored: ${path}`);
  }
});

test('gitleaks: tested-revision helper and native regressions own scan and summary policy', () => {
  const workflow = graph['.github/workflows/gitleaks-scan.yml'];
  assert.deepEqual(Object.keys(workflow.on).sort(), ['pull_request', 'push', 'workflow_call']);
  assert.deepEqual(workflow.on.push.branches, ['main']);
  assert.equal(workflow.on.workflow_call.inputs['soft-fail'].default, false);
  const job = workflow.jobs.scan;
  assert.equal(job.name, 'Gitleaks Secret Scan');
  assert.deepEqual(job.permissions, { contents: 'read', 'security-events': 'write' });
  const steps = job.steps;
  const checkout = steps.find(step => step.uses?.startsWith('actions/checkout@'));
  assert.equal(checkout.with['fetch-depth'], 0);
  assert.equal(checkout.with['persist-credentials'], false);
  const download = steps.findIndex(step => step.name === 'Download and verify gitleaks');
  const nativeTests = steps.findIndex(step => step.name === 'Test Gitleaks scan contracts');
  const scanIndex = steps.findIndex(step => step.id === 'gitleaks');
  assert.ok(nativeTests > download && nativeTests < scanIndex);
  assert.equal(steps[nativeTests].run, 'node --test scripts/tests/security/gitleaks-scan.test.mjs');
  assert.equal(steps[nativeTests].env.GITLEAKS_BIN, '${{ github.workspace }}/gitleaks');
  assert.equal(steps[nativeTests].if, undefined);
  assert.equal(steps[nativeTests]['continue-on-error'], undefined);
  assert.equal(steps[scanIndex].run, 'node scripts/security/gitleaks-scan.mjs scan');
  assert.equal(steps[scanIndex].env.GITLEAKS_BIN, '${{ github.workspace }}/gitleaks');
  assert.equal(steps[scanIndex].env.SOFT_FAIL, '${{ inputs.soft-fail == true }}');
  assert.equal(steps[scanIndex]['continue-on-error'], undefined);
  const summary = steps.find(step => step.name === 'Add job summary');
  assert.equal(summary.if, 'always()');
  assert.equal(summary.run, 'node scripts/security/gitleaks-scan.mjs summary');
  assert.deepEqual(summary.env, {
    SCAN_STATUS: '${{ steps.gitleaks.outputs.scan-status }}',
    SCAN_REVISION: '${{ steps.gitleaks.outputs.scan-revision }}',
    SCAN_EXIT_CODE: '${{ steps.gitleaks.outputs.scan-exit-code }}',
    SCAN_OUTCOME: '${{ steps.gitleaks.outcome }}',
  });
  const setup = steps.findIndex(step => step.uses?.startsWith('actions/setup-node@'));
  assert.ok(setup >= 0 && setup < nativeTests);
  assert.equal(steps[setup].with['node-version'], '24.14.1');
  const report = steps.find(step => step.name === 'Upload scan results');
  assert.equal(report.if, 'always()');
  assert.equal(report.with.name, 'gitleaks-results');
  assert.equal(report.with.path, 'logs/gitleaks-results.sarif');
  assert.equal(report.with['retention-days'], 90);
  assert.ok(steps[download].run.includes('GITLEAKS_VERSION="8.30.0"'));
  assert.ok(steps[download].run.includes('sha256sum -c -'));
});

function expectedSelection(selected, strings = false) {
  return Object.fromEntries(allSelectors.map(key => [key, strings ? String(selected.includes(key)) : selected.includes(key)]));
}

function expectedReasons(selected, reason = 'path-or-dependency-match') {
  return JSON.stringify(Object.fromEntries(allSelectors.map(key => [key, selected.includes(key) ? reason : 'not-selected'])));
}

function executionOutputs(overrides = {}) {
  return {
    'work-status': 'success', 'expected-count': '2', 'executed-count': '2', 'test-count': '3',
    'skipped-count': '0', 'first-failure': '', 'artifact-id': '10',
    'artifact-url': 'https://github.com/microsoft/physical-ai-toolchain/actions/runs/123/artifacts/10',
    ...overrides,
  };
}

function assertSelection(actual, selected) {
  assert.deepEqual(actual, expectedSelection(selected));
}

function temporaryDirectory(t) {
  const directory = join(root, 'logs', 'ci-contract-fixtures', randomUUID());
  mkdirSync(directory, { recursive: true });
  t.after(() => rmSync(directory, { recursive: true, force: true, maxRetries: 8, retryDelay: 50 }));
  return directory;
}

function writeFixture(directory, path, content) {
  const destination = join(directory, path);
  mkdirSync(dirname(destination), { recursive: true });
  writeFileSync(destination, content, 'utf8');
}

function createRepository(t, files = {}) {
  const cwd = temporaryDirectory(t);
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.toUpperCase().startsWith('GIT_')));
  Object.assign(env, {
    GIT_CONFIG_NOSYSTEM: '1',
    GIT_CONFIG_GLOBAL: join(cwd, 'unused-global-config'),
    GIT_AUTHOR_NAME: 'CI Contract Tests',
    GIT_AUTHOR_EMAIL: 'ci-contract@example.invalid',
    GIT_COMMITTER_NAME: 'CI Contract Tests',
    GIT_COMMITTER_EMAIL: 'ci-contract@example.invalid',
    GIT_AUTHOR_DATE: '2026-01-01T00:00:00Z',
    GIT_COMMITTER_DATE: '2026-01-01T00:00:00Z',
    GIT_TERMINAL_PROMPT: '0',
  });
  const git = (...args) => {
    const result = spawnSync('git', [
      '-c', 'core.autocrlf=false', '-c', `core.hooksPath=${join(cwd, 'unused-hooks')}`, ...args,
    ], { cwd, env, encoding: 'utf8', timeout: 30_000 });
    assert.ifError(result.error);
    assert.equal(result.status, 0, `git ${args.join(' ')}: ${result.stderr}`);
    return result.stdout;
  };
  const commit = () => {
    git('add', '--all', '--', '.');
    git('commit', '--quiet', '--no-gpg-sign', '--allow-empty', '-m', 'CI fixture');
    return git('rev-parse', 'HEAD').trim();
  };
  git('init', '--quiet', '--initial-branch=main', '--object-format=sha1', '--template=');
  for (const [path, content] of Object.entries(files)) writeFixture(cwd, path, content);
  return { cwd, env, git, commit, base: commit() };
}

function runSelector(repo, base, head, output, args = []) {
  const result = spawnSync(process.execPath, [selectorPath, ...args], {
    cwd: repo.cwd,
    env: { ...repo.env, NODE_DISABLE_COMPILE_CACHE: '1', BASE_SHA: base, HEAD_SHA: head, GITHUB_OUTPUT: output },
    encoding: 'utf8',
    timeout: 30_000,
  });
  assert.ifError(result.error);
  return result;
}

function mergeFixture(t) {
  const repo = createRepository(t, { 'base.txt': 'base\n' });
  repo.git('checkout', '--quiet', '-b', 'feature');
  writeFixture(repo.cwd, 'feature.txt', 'feature\n');
  const pullRequestHead = repo.commit();
  repo.git('checkout', '--quiet', 'main');
  writeFixture(repo.cwd, 'main.txt', 'main\n');
  const base = repo.commit();
  repo.git('merge', '--quiet', '--no-ff', '--no-gpg-sign', '-m', 'Test merge', 'feature');
  const head = repo.git('rev-parse', 'HEAD').trim();
  return { ...repo, base, head, pullRequestHead };
}

test('range resolver: pull request proves the test-merge parent structure', t => {
  const repo = mergeFixture(t);
  assert.deepEqual(resolveWorkflowChangeRange({
    eventName: 'pull_request', headSha: repo.head, pullRequestHeadSha: repo.pullRequestHead, cwd: repo.cwd,
  }), { mode: 'range', base_sha: repo.base, head_sha: repo.head });
});

test('range resolver: merge group uses immutable payload commits', t => {
  const repo = mergeFixture(t);
  assert.deepEqual(resolveWorkflowChangeRange({
    eventName: 'merge_group', baseSha: repo.base, headSha: repo.head, cwd: repo.cwd,
  }), { mode: 'range', base_sha: repo.base, head_sha: repo.head });
});

for (const [name, resolveRange] of [
  ['malformed object ID', repo => ({ eventName: 'merge_group', baseSha: 'HEAD', headSha: repo.head })],
  ['missing commit', repo => ({ eventName: 'merge_group', baseSha: unknownSha, headSha: repo.head })],
  ['checked-out head mismatch', repo => ({ eventName: 'merge_group', baseSha: repo.base, headSha: repo.pullRequestHead })],
  ['equal base and head', repo => ({ eventName: 'merge_group', baseSha: repo.head, headSha: repo.head })],
  ['wrong pull request second parent', repo => ({ eventName: 'pull_request', headSha: repo.head, pullRequestHeadSha: repo.base })],
  ['unsupported event', repo => ({ eventName: 'push', baseSha: repo.base, headSha: repo.head })],
]) {
  test(`range resolver: ${name} selects full validation`, t => {
    const repo = mergeFixture(t);
    assert.deepEqual(resolveWorkflowChangeRange({ ...resolveRange(repo), cwd: repo.cwd }), fullValidation);
  });
}

test('range resolver: non-ancestor base selects full validation', t => {
  const repo = mergeFixture(t);
  repo.git('checkout', '--quiet', '--orphan', 'unrelated');
  repo.git('rm', '--quiet', '-rf', '.');
  writeFixture(repo.cwd, 'unrelated.txt', 'unrelated\n');
  const unrelated = repo.commit();
  repo.git('checkout', '--quiet', repo.head);
  assert.deepEqual(resolveWorkflowChangeRange({
    eventName: 'merge_group', baseSha: unrelated, headSha: repo.head, cwd: repo.cwd,
  }), fullValidation);
});

test('range resolver: pair without a computable diff selects full validation', t => {
  const repo = mergeFixture(t);
  const git = (args, cwd) => args[0] === 'diff'
    ? { status: 1, stdout: '', stderr: 'cannot compute diff' }
    : spawnSync('git', args, { cwd, encoding: 'utf8' });
  assert.deepEqual(resolveWorkflowChangeRange({
    eventName: 'merge_group', baseSha: repo.base, headSha: repo.head, cwd: repo.cwd, git,
  }), fullValidation);
});

test('range resolver: infrastructure crashes fail explicitly', () => {
  assert.throws(() => resolveWorkflowChangeRange({
    eventName: 'merge_group', baseSha: unknownSha, headSha: unknownSha,
    git: () => { throw new Error('git unavailable'); },
  }), /git unavailable/);
});

test('range resolver CLI: writes verified outputs and fails on infrastructure errors', t => {
  const repo = mergeFixture(t);
  const output = join(repo.cwd, 'range-output');
  const success = spawnSync(process.execPath, [resolverPath], {
    cwd: repo.cwd,
    env: {
      ...repo.env, NODE_DISABLE_COMPILE_CACHE: '1', EVENT_NAME: 'merge_group',
      BASE_SHA: repo.base, HEAD_SHA: repo.head, GITHUB_OUTPUT: output,
    },
    encoding: 'utf8',
  });
  assert.ifError(success.error);
  assert.equal(success.status, 0, success.stderr);
  assert.equal(readFileSync(output, 'utf8'), `mode=range\nbase_sha=${repo.base}\nhead_sha=${repo.head}\n`);
  const failure = spawnSync(process.execPath, [resolverPath], {
    cwd: temporaryDirectory(t),
    env: { ...nodeEnvironment, PATH: '', EVENT_NAME: 'merge_group', BASE_SHA: repo.base, HEAD_SHA: repo.head },
    encoding: 'utf8',
  });
  assert.ifError(failure.error);
  assert.equal(failure.status, 1);
  assert.match(failure.stderr, /Workflow change-range resolution failed/);
});

const selectionCases = [
  ['root uv.lock selects every Python consumer', 'uv.lock', [...pythonConsumers, 'containers']],
  ['root pyproject selects every Python consumer', 'pyproject.toml', [...pythonConsumers, 'containers']],
  ['root conftest selects every Python consumer', 'tests/conftest.py', pythonConsumers],
  ['shared fixtures select every Python consumer', 'tests/fixtures/episodes/sample.json', pythonConsumers],
  ['docs source outside the site selects Docusaurus', 'docs/training/overview.md', ['docusaurus']],
  ['lint wrapper changes select every consumer', 'scripts/linting/Invoke-TerraformValidation.ps1', allSelectors],
  ['workflow changes select every consumer', '.github/workflows/python-lint.yml', allSelectors],
  ['local action changes select every consumer', '.github/actions/setup/action.yml', allSelectors],
  ['training image defaults also select training, accessibility, and fuzz tests', 'training/setup/defaults.conf', [...imageConsumers, 'training', 'accessibility', 'fuzz', 'pester']],
  ['shared shell defaults conservatively select every consumer', 'scripts/lib/common.sh', allSelectors],
  ['shared image scripts also select their own tests', 'shared/ci/smoke-image.sh', [...imageConsumers, 'shared_ci', 'pester']],
  ['OpenSSF proposal changes select shared CI', '.bestpractices.json', ['shared_ci']],
  ['OpenSSF collector changes select shared CI', '.github/skills/openssf-badge-audit/scripts/audit_badge.py', ['shared_ci', 'pester']],
  ['E2E infrastructure skill changes select shared CI', '.github/skills/e2e-infrastructure/scripts/manage-e2e-infrastructure.sh', ['shared_ci', 'pester']],
  ['E2E test skill changes select shared CI', '.github/skills/e2e-tests/scripts/run-e2e-tests.sh', ['shared_ci', 'pester']],
  ['E2E skill tests select shared CI and fuzz', 'tests/test_e2e_skills.py', ['shared_ci', 'fuzz']],
  ['Terraform root variables select shared CI and accessibility', 'infrastructure/terraform/variables.tf', ['shared_ci', 'accessibility', 'pester']],
  ['VLM judge selects evaluation, the viewer backend, and accessibility', 'evaluation/vlm_judge/judge.py', ['evaluation', 'dv_backend', 'accessibility', 'pester']],
  ['retained judge tests select their product owner', 'evaluation/tests/vlm_judge/test_run.py', ['evaluation', 'dv_backend', 'accessibility', 'pester']],
  ['independent evaluation source does not select the product owner', 'evaluation/sil/policy_evaluation.py', ['evaluation', 'accessibility', 'pester']],
  ...['physical_ai_curation/jobs.py', 'tests/test_jobs.py', 'pyproject.toml', 'uv.lock'].map(path => [
    `curation package ${path} selects backend, fuzz, and accessibility`,
    `data-management/curation/${path}`,
    ['dv_backend', 'fuzz', 'accessibility', 'pester', ...(path === 'pyproject.toml' ? ['containers'] : [])],
  ]),
  ...['physical_ai_dataset_io/lerobot.py', 'tests/test_lerobot.py', 'pyproject.toml', 'uv.lock'].map(path => [
    `dataset-I/O package ${path} selects evaluator, backend, fuzz, and accessibility`,
    `data-management/dataset-io/${path}`,
    ['evaluation', 'dv_backend', 'fuzz', 'accessibility', 'pester', ...(path === 'pyproject.toml' ? ['containers'] : [])],
  ]),
  ['data-pipeline config selects its Python and accessibility tests', 'data-pipeline/pyproject.toml', ['data_pipeline', 'accessibility', 'pester']],
  ['Terraform provider locks retain unconditional validation and accessibility', 'infrastructure/terraform/.terraform.lock.hcl', ['accessibility', 'pester']],
  ['accessibility contracts select evidence and docs', '.github/accessibility/surfaces.yaml', ['accessibility', 'docusaurus', 'pester']],
  ['issue templates select evidence', '.github/ISSUE_TEMPLATE/bug_report.yml', ['accessibility', 'pester']],
  ['code ownership selects evidence', '.github/CODEOWNERS', ['accessibility', 'pester']],
  ['viewer agent changes select evidence', '.github/agents/dataviewer-developer.agent.md', ['accessibility', 'pester']],
  ['evidence adapter changes select evidence and docs', 'scripts/accessibility/evidence_gate.py', ['accessibility', 'docusaurus', 'pester']],
  ['evidence tests select evidence, docs, and fuzz', 'tests/test_accessibility_evidence.py', ['accessibility', 'docusaurus', 'fuzz']],
  ['viewer frontend changes select evidence and frontend tests', 'data-management/viewer/frontend/src/App.tsx', ['accessibility', 'dv_frontend', 'pester']],
  ['viewer backend changes select evidence, backend, and fuzz tests', 'data-management/viewer/backend/src/main.py', ['accessibility', 'dv_backend', 'fuzz', 'pester']],
  ['fleet deployment selects evidence', 'fleet-deployment/README.md', ['accessibility', 'pester']],
  ['fleet intelligence selects evidence', 'fleet-intelligence/README.md', ['accessibility', 'pester']],
  ['developer setup selects evidence', 'setup-dev.sh', ['accessibility']],
  ['readme changes select evidence and docs', 'README.md', ['accessibility', 'docusaurus']],
  ['support changes select evidence and docs', 'SUPPORT.md', ['accessibility', 'docusaurus']],
  ['accessibility documentation selects evidence and docs', 'docs/contributing/accessibility.md', ['accessibility', 'docusaurus']],
  ['root workspace lock changes select every consumer', 'package-lock.json', allSelectors],
  ['unrelated data does not select conditional consumers', 'archives/episode.bin', []],
];

const threatModelRuntimePaths = [
  'infrastructure/terraform/main.tf',
  'data-pipeline/example.py',
  'data-management/example.py',
  'training/example.py',
  'evaluation/example.py',
  'fleet-deployment/example.yaml',
  'gpu-offload/example.yaml',
  'AVOPS/example.py',
  'synthetic-data/example.py',
  'fleet-intelligence/example.py',
];

const threatModelControlPaths = [
  'infrastructure/SECURITY.md',
  'scripts/security/threat-model-components.json',
  'scripts/security/Test-ThreatModelConsistency.ps1',
  'scripts/tests/security/Test-ThreatModelConsistency.Tests.ps1',
  'docs/security/threat-model.md',
  'docs/security/README.md',
  '.github/instructions/threat-model.instructions.md',
  '.github/PULL_REQUEST_TEMPLATE.md',
  '.github/workflows/pester-tests.yml',
  'docs/contributing/security-review.md',
  'release-please-config.json',
  'release-please-manifest.json',
  'workflows/example.yaml',
  'shared/example.ps1',
];

test('selector: registered runtime scopes select Pester for threat-model maintenance', () => {
  for (const path of threatModelRuntimePaths) {
    assert.equal(selectChecks([path], contract).pester, true, path);
  }
});

test('selector: threat-model and shared control surfaces select Pester', () => {
  for (const path of threatModelControlPaths) {
    assert.equal(selectChecks([path], contract).pester, true, path);
  }
});

test('selector: an unrelated runtime-free path does not select Pester', () => {
  assert.equal(selectChecks(['archives/episode.bin'], contract).pester, false);
});
for (const [name, path, expected] of selectionCases) {
  test(`selector: ${name}`, () => assertSelection(selectChecks([path], contract), expected));
}

for (const path of [
  'pyproject.toml', 'uv.lock',
  'data-management/curation/pyproject.toml',
  'data-management/dataset-io/pyproject.toml',
  'data-management/viewer/backend/pyproject.toml',
  'evaluation/vlm_judge/pyproject.toml',
]) {
  test(`selector: product dependency ${path} requires container validation`, () => {
    const selected = selectChecks([path], contract);
    assert.equal(selected.containers, true, 'Product dependency changes must exercise shipped containers');
    assert.equal(selected.dv_backend, true, 'Product dependency changes must exercise backend consumers');
  });
}

test('selector: full mode selects every consumer even without changed paths', () => {
  assertSelection(selectChecks([], contract, true), allSelectors);
});

const fileContent = 'Stable content for rename detection.\n'.repeat(40);
const gitCases = [
  { name: 'added path', initial: {}, path: 'docs/new guide.md', operation: 'add', expected: ['docusaurus'] },
  { name: 'modified path', initial: { 'docs/guide.md': fileContent }, path: 'docs/guide.md', operation: 'modify', expected: ['docusaurus'] },
  { name: 'deleted path', initial: { 'docs/guide.md': fileContent }, path: 'docs/guide.md', operation: 'delete', expected: ['docusaurus'] },
  { name: 'rename between consumers', initial: { 'docs/guide.md': fileContent }, path: 'docs/guide.md', to: 'data-pipeline/config.txt', expected: ['docusaurus', 'data_pipeline', 'accessibility', 'pester'] },
  { name: 'reverse rename between consumers', initial: { 'data-pipeline/config.txt': fileContent }, path: 'data-pipeline/config.txt', to: 'docs/guide.md', expected: ['docusaurus', 'data_pipeline', 'accessibility', 'pester'] },
  { name: 'rename where only the old path matches', initial: { 'docs/guide.md': fileContent }, path: 'docs/guide.md', to: 'archives/guide.txt', expected: ['docusaurus'] },
  { name: 'rename where only the new path matches', initial: { 'archives/guide.txt': fileContent }, path: 'archives/guide.txt', to: 'docs/guide.md', expected: ['docusaurus'] },
  { name: 'rename away from accessibility input', initial: { 'scripts/accessibility/evidence.py': fileContent },   path: 'scripts/accessibility/evidence.py', to: 'archives/evidence.py', expected: ['accessibility', 'docusaurus', 'pester'] },
    { name: 'deleted accessibility input', initial: { '.github/accessibility/surfaces.yaml': fileContent }, path: '.github/accessibility/surfaces.yaml', operation: 'delete', expected: ['accessibility', 'docusaurus', 'pester'] },
];

for (const fixture of gitCases) {
  test(`Git comparison: ${fixture.name}`, t => {
    const repo = createRepository(t, fixture.initial);
    if (fixture.to) {
      mkdirSync(dirname(join(repo.cwd, fixture.to)), { recursive: true });
      repo.git('mv', '--', fixture.path, fixture.to);
    } else if (fixture.operation === 'delete') {
      rmSync(join(repo.cwd, fixture.path));
    } else {
      writeFixture(repo.cwd, fixture.path, `${fileContent}Changed.\n`);
    }
    const head = repo.commit();
    const expectedPaths = fixture.to ? [fixture.path, fixture.to] : [fixture.path];
    assert.deepEqual(comparePaths(repo.base, head, repo.cwd), expectedPaths);
    if (fixture.to || fixture.operation === 'delete') assert.equal(existsSync(join(repo.cwd, fixture.path)), false);
    assert.deepEqual(selectionOutputs({ ...repo, head, contract }), {
      ...expectedSelection(fixture.expected, true),
      selection_reasons: expectedReasons(fixture.expected),
      selection_status: 'verified', base_sha: repo.base, head_sha: head, file_count: String(expectedPaths.length),
    });
  });
}

test('Git comparison: identical trees provide verified-empty evidence, not a failed comparison', t => {
  const repo = createRepository(t);
  const head = repo.commit();
  assert.notEqual(head, repo.base);
  assert.deepEqual(comparePaths(repo.base, repo.base, repo.cwd), []);
  assert.deepEqual(selectionOutputs({ ...repo, head, contract }), {
    ...expectedSelection([], true),
    selection_reasons: expectedReasons([]),
    selection_status: 'verified-empty', base_sha: repo.base, head_sha: head, file_count: '0',
  });
});

test('Git comparison: symbolic or option-like refs cannot replace exact SHAs', t => {
  const repo = createRepository(t);
  assert.throws(() => comparePaths('--help', repo.base, repo.cwd), /exact base and tested commit SHAs/);
  assert.throws(() => comparePaths(repo.base, 'HEAD', repo.cwd), /exact base and tested commit SHAs/);
});

test('Git comparison: unavailable commit objects fail closed', t => {
  const repo = createRepository(t);
  assert.throws(() => selectionOutputs({ ...repo, head: unknownSha, contract }), /Git comparison failed/);
});

for (const [name, base, head, message] of [
  ['invalid SHA', 'HEAD', unknownSha, 'Comparison requires exact base and tested commit SHAs'],
  ['failed Git comparison', unknownSha, unknownSha, 'Git comparison failed'],
]) {
  test(`selector CLI: ${name} writes no outputs`, t => {
    const repo = createRepository(t);
    const output = join(repo.cwd, 'github-output');
    const sentinel = 'existing_output=preserved\n';
    writeFileSync(output, sentinel);
    const result = runSelector(repo, base, head, output);
    assert.equal(result.status, 1);
    assert.equal(result.stdout, '');
    assert.ok(result.stderr.includes(message), result.stderr);
    assert.equal(readFileSync(output, 'utf8'), sentinel);
  });
}

test('selector CLI: committed changes emit complete matching JSON and GitHub outputs', t => {
  const repo = createRepository(t);
  writeFixture(repo.cwd, 'docs/new guide.md', fileContent);
  const head = repo.commit();
  const output = join(repo.cwd, 'github-output');
  const result = runSelector(repo, repo.base, head, output);
  assert.equal(result.status, 0, result.stderr);
  const expected = selectionOutputs({ ...repo, head, contract });
  assert.deepEqual(JSON.parse(result.stdout), expected);
  const rows = readFileSync(output, 'utf8').trimEnd().split(/\r?\n/);
  assert.equal(rows.length, Object.keys(expected).length);
  assert.deepEqual(Object.fromEntries(rows.map(row => row.split('='))), expected);
});

for (const [name, repo, args] of [
  ['argument', { env: process.env }, ['--full']],
  ['resolver environment', { env: { ...process.env, SELECTION_MODE: 'full' } }, []],
]) test(`selector CLI: ${name} full mode needs no repository or comparison SHAs`, t => {
  const cwd = temporaryDirectory(t);
  const output = join(cwd, 'github-output');
  const result = runSelector({ cwd, ...repo }, '', '', output, args);
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(JSON.parse(result.stdout), {
    ...expectedSelection(allSelectors, true),
    selection_reasons: expectedReasons(allSelectors, 'full-run'),
    selection_status: 'full', base_sha: '', head_sha: '', file_count: '0',
  });
});

test('Git parser: an empty NUL stream has no paths', () => {
  assert.deepEqual(parseChangedPaths(''), []);
});

test('Git parser: NUL delimiters preserve spaces, tabs, newlines, and Unicode', () => {
  const paths = ['docs/a guide.md', 'docs/line\nbreak.md', 'docs/tab\tname.md', 'docs/로봇.md'];
  assert.deepEqual(parseChangedPaths(paths.map(path => `M\0${path}\0`).join('')), paths);
});

test('Git parser: rename and copy include both paths and deduplicate without losing order', () => {
  const stream = ['R100', 'docs/old.md', 'archives/new.txt', 'C075', 'archives/new.txt', 'data-pipeline/copy.txt', 'D', 'docs/old.md', ''].join('\0');
  assert.deepEqual(parseChangedPaths(stream), ['docs/old.md', 'archives/new.txt', 'data-pipeline/copy.txt']);
});

for (const [name, stream] of [
  ['truncated final field', 'M\0docs/page.md'],
  ['unsupported status', 'Q\0docs/page.md\0'],
  ['missing path', 'M\0'],
  ['missing rename destination', 'R100\0docs/old.md\0'],
  ['out-of-range similarity score', 'R101\0docs/old.md\0docs/new.md\0'],
]) {
  test(`Git parser: rejects ${name}`, () => {
    assert.throws(() => parseChangedPaths(stream), Error, `Invalid Git record accepted: ${JSON.stringify(stream)}`);
  });
}

test('workflow graph: actual parsed repository and declared invariants pass', () => {
  assert.deepEqual(validateWorkflows(graph, contract), []);
  assert.deepEqual(graph[smokePath].jobs['import-smoke'].strategy.matrix.domain, cpuDomains);
  for (const [owner, path, aggregate] of [['pr', prPath, summaryId], ['main', mainPath, 'main-validation-summary']]) {
    assert.deepEqual([...graph[path].jobs[aggregate].needs].sort(), visibleLanes(contract, owner).map(lane => lane.owners[owner]).sort());
  }
  const osv = contract.lanes.find(lane => lane.id === 'osv-scanner');
  assert.equal(osv.classification, 'advisory');
  assert.equal(osv.outcomeSchema, 'advisory');
  assert.equal(graph[prPath].jobs[summaryId].needs.includes('osv-scanner'), true);
  assert.deepEqual(Object.keys(graph[docsPath].on), ['workflow_run']);
  assert.equal(graph[docsPath].jobs.test, undefined);
  assert.equal(graph[docsPath].jobs.build.needs, undefined);
  assert.equal(graph[docsPath].jobs.deploy.needs, 'build');
  assert.deepEqual(Object.keys(graph[promotionPath].on), ['workflow_dispatch']);
  assert.deepEqual(Object.keys(graph[promotionPath].jobs), ['promote']);
});

test('workflow graph: accessibility evidence is conditional on PRs and required on main', () => {
  const lane = contract.lanes.find(lane => lane.id === 'accessibility-evidence');
  assert.equal(lane.selector, 'accessibility');
  assert.equal(lane.classification, 'mandatory');
  assert.equal(lane.outcomeSchema, 'required');
  for (const [owner, path] of [['pr', prPath], ['main', mainPath]]) {
    const job = graph[path].jobs[lane.owners[owner]];
    assert.equal(job.uses, './.github/workflows/accessibility-evidence.yml');
    assert.equal(job.with['run-product-evidence'], true);
    assert.equal(job.if, owner === 'pr' ? "needs.changes.outputs.accessibility == 'true'" : undefined);
    assert.ok(requiredLanes(contract, owner).some(required => required.id === lane.id));
  }
});

test('workflow graph: Docusaurus retains evidence composition and build-first coverage', () => {
  const steps = graph['.github/workflows/docusaurus-tests.yml'].jobs.docusaurus.steps;
  const scripts = JSON.parse(readFileSync(join(root, 'docs/docusaurus/package.json'), 'utf8')).scripts;
  const coverage = steps.find(step => step.id === 'test-coverage').run;
  assert.match(coverage, /^set -euo pipefail\nnpm run typecheck\nnpm run build\nnpx --no-install jest --coverage --json /);
  assert.ok(coverage.includes('--outputFile="$GITHUB_WORKSPACE/logs/docusaurus-jest.json"'));
  assert.ok(coverage.includes('--test-reporter-destination="$GITHUB_WORKSPACE/logs/docusaurus-node.xml"'));
  assert.ok(coverage.includes('scripts/validate-mermaid-accessibility.test.mjs\nnode scripts/validate-mermaid-accessibility.mjs'));
  assert.match(scripts['test:coverage'], /^npm run typecheck && npm run build && jest --coverage\b/);
  assert.equal(steps.find(step => step.id === 'label-consistency').run, 'npm run lint:label-registry');
  assert.ok(steps.some(step => step.run?.includes('--prepare-docusaurus-composition')));
  assert.ok(steps.some(step => step.run?.includes('--prepare-docusaurus-source-manifest')));
  assert.equal(steps.some(step => step.name === 'Build verification'), false);
  assert.equal(graph[mainPath].jobs['docusaurus-tests'].with['evidence-cadence'], 'release');
  assert.equal(graph[mainPath].jobs['docusaurus-tests'].with['required-completeness'], 'automated');
});

test('workflow graph: accessibility promotion owns the only Pages deployment trigger', () => {
  assert.equal(graph[promotionPath].name, 'Docusaurus Accessibility Promotion');
  assert.deepEqual(graph[promotionPath].permissions, { contents: 'read', actions: 'read' });
  assert.deepEqual(graph[promotionPath].jobs.promote.permissions, { contents: 'read', actions: 'read' });
  assert.deepEqual(graph[docsPath].permissions, { contents: 'read', actions: 'read' });
  assert.deepEqual(graph[docsPath].jobs.build.permissions, { contents: 'read', actions: 'read', pages: 'write' });
  assert.deepEqual(graph[docsPath].jobs.deploy.permissions, { contents: 'read', actions: 'read', pages: 'write', 'id-token': 'write' });
  assert.deepEqual(graph[docsPath].on.workflow_run.workflows, [graph[promotionPath].name]);
  assert.deepEqual(graph[docsPath].on.workflow_run.types, ['completed']);
  assert.deepEqual(contract.lanes.find(lane => lane.id === 'docusaurus-tests').owners, {
    pr: 'docusaurus-tests', main: 'docusaurus-tests',
  });
});

test('workflow graph: promotion origin guards allow equivalent ordering and expression wrappers', () => {
  const candidate = structuredClone(graph);
  candidate[docsPath].jobs.build.if = [
    'github.event.workflow_run.head_repository.full_name==github.repository',
    'github.event.workflow_run.repository.full_name==github.repository',
    "github.event.workflow_run.head_branch=='main'",
    "github.event.workflow_run.event=='workflow_dispatch'",
    "github.event.workflow_run.conclusion=='success'",
  ].join(' && ');
  candidate[docsPath].jobs.deploy.needs = ['build'];
  assert.deepEqual(validateWorkflows(candidate, contract), []);
});

for (const combined of [false, true]) {
  test(`workflow graph: final evidence verification precedes current-main check (${combined ? 'combined' : 'separate'} steps)`, () => {
    const candidate = structuredClone(graph);
    const steps = candidate[docsPath].jobs.deploy.steps;
    const publishIndex = steps.findIndex(step => step.uses?.startsWith('actions/deploy-pages@'));
    const verify = 'python -m scripts.accessibility.promotion verify-promoted';
    const current = 'python -m scripts.accessibility.promotion check-current';
    const checks = combined
      ? [{ run: `set -euo pipefail\n${verify}\n${current}\n`, shell: 'bash' }]
      : [{ run: verify, shell: 'bash' }, { run: current, shell: 'bash' }];
    steps.splice(publishIndex - 1, 1, ...checks);
    assert.deepEqual(validateWorkflows(candidate, contract), []);
  });
}

function writeActionGraph(cwd) {
  writeFixture(cwd, '.github/workflows/test.yml', 'on: workflow_call\njobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/outer\n');
  writeFixture(cwd, '.github/actions/outer/action.yml', 'name: Outer\nruns:\n  using: composite\n  steps:\n    - uses: ./.github/actions/inner\n');
}

test('workflow reader: rejects a composite action cycle with its traversal chain', t => {
  const cwd = temporaryDirectory(t);
  writeActionGraph(cwd);
  writeFixture(cwd, '.github/actions/inner/action.yaml', 'name: Inner\nruns:\n  using: composite\n  steps:\n    - uses: ./.github/actions/outer\n');
  assert.throws(() => readWorkflowGraph(cwd), {
    message: 'Cyclic local action reference: .github/actions/outer/action.yml -> .github/actions/inner/action.yaml -> .github/actions/outer/action.yml',
  });
});

test('workflow reader: recursively parses acyclic local composite action references', t => {
  const cwd = temporaryDirectory(t);
  writeActionGraph(cwd);
  writeFixture(cwd, '.github/actions/inner/action.yaml', 'name: Inner\nruns:\n  using: composite\n  steps:\n    - run: echo done\n      shell: bash\n');
  const actual = readWorkflowGraph(cwd);
  assert.deepEqual(Object.keys(actual).sort(), [
    '.github/actions/inner/action.yaml', '.github/actions/outer/action.yml', '.github/workflows/test.yml',
  ]);
  assert.equal(actual['.github/actions/outer/action.yml'].runs.steps[0].uses, './.github/actions/inner');
  assert.equal(actual['.github/actions/inner/action.yaml'].runs.steps[0].run, 'echo done');
});

test('workflow reader: rejects a direct composite self-cycle', t => {
  const cwd = temporaryDirectory(t);
  writeActionGraph(cwd);
  writeFixture(cwd, '.github/actions/inner/action.yaml', 'name: Inner\nruns:\n  using: composite\n  steps:\n    - uses: ./.github/actions/inner\n');
  assert.throws(() => readWorkflowGraph(cwd), {
    message: 'Cyclic local action reference: .github/actions/outer/action.yml -> .github/actions/inner/action.yaml -> .github/actions/inner/action.yaml',
  });
});

test('workflow reader: accepts shared descendants and repeated actions across jobs and workflows', t => {
  const cwd = temporaryDirectory(t);
  writeFixture(cwd, '.github/workflows/test.yml', 'on: workflow_call\njobs:\n  first:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/outer-a\n      - uses: ./.github/actions/outer-b\n      - uses: ./.github/actions/outer-a\n  second:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/outer-b\n');
  writeFixture(cwd, '.github/workflows/reuse.yml', 'on: workflow_call\njobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/outer-a\n');
  for (const name of ['outer-a', 'outer-b']) {
    writeFixture(cwd, `.github/actions/${name}/action.yml`, `name: ${name}\nruns:\n  using: composite\n  steps:\n    - uses: ./.github/actions/shared\n`);
  }
  writeFixture(cwd, '.github/actions/shared/action.yaml', 'name: Shared\nruns:\n  using: composite\n  steps:\n    - run: echo shared\n      shell: bash\n');
  const actual = readWorkflowGraph(cwd);
  assert.deepEqual(Object.keys(actual).sort(), [
    '.github/actions/outer-a/action.yml', '.github/actions/outer-b/action.yml', '.github/actions/shared/action.yaml',
    '.github/workflows/reuse.yml', '.github/workflows/test.yml',
  ]);
  for (const name of ['outer-a', 'outer-b']) {
    assert.equal(actual[`.github/actions/${name}/action.yml`].runs.steps[0].uses, './.github/actions/shared');
  }
  assert.equal(actual['.github/actions/shared/action.yaml'].runs.steps[0].run, 'echo shared');
});

test('workflow reader: excludes completed siblings from a later cycle diagnostic', t => {
  const cwd = temporaryDirectory(t);
  writeActionGraph(cwd);
  writeFixture(cwd, '.github/actions/outer/action.yml', 'name: Outer\nruns:\n  using: composite\n  steps:\n    - uses: ./.github/actions/shared\n    - uses: ./.github/actions/inner\n');
  writeFixture(cwd, '.github/actions/shared/action.yml', 'name: Shared\nruns:\n  using: node24\n  main: index.js\n');
  writeFixture(cwd, '.github/actions/inner/action.yaml', 'name: Inner\nruns:\n  using: composite\n  steps:\n    - uses: ./.github/actions/outer\n');
  assert.throws(() => readWorkflowGraph(cwd), {
    message: 'Cyclic local action reference: .github/actions/outer/action.yml -> .github/actions/inner/action.yaml -> .github/actions/outer/action.yml',
  });
});

test('workflow reader: propagates malformed nested action YAML', t => {
  const cwd = temporaryDirectory(t);
  writeActionGraph(cwd);
  writeFixture(cwd, '.github/actions/inner/action.yaml', 'name: Inner\nname: Duplicate\n');
  assert.throws(() => readWorkflowGraph(cwd), /inner\/action\.yaml: Map keys must be unique/);
});

test('workflow reader: rejects an unresolved nested local action', t => {
  const cwd = temporaryDirectory(t);
  writeActionGraph(cwd);
  assert.throws(() => readWorkflowGraph(cwd), /Unresolved local action: \.\/\.github\/actions\/inner/);
});

for (const on of [{ schedule: [{ cron: '0 9 * * 1' }], workflow_dispatch: null }, 'workflow_dispatch', ['schedule', 'workflow_dispatch']]) {
  test(`secondary callers: explicitly declared weekly events pass (${JSON.stringify(on)})`, () => {
    const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
    assert.deepEqual(candidate.contract.secondaryCallers[weeklyPath].jobs, {
      'msdate-freshness': 'msdate-freshness-check.yml', 'container-rescan': 'container-scan.yml',
    });
    candidate.graph[weeklyPath].on = on;
    candidate.contract.secondaryCallers[weeklyPath].events = typeof on === 'string' ? [on] : Array.isArray(on) ? on : Object.keys(on);
    assert.deepEqual(validateWorkflows(candidate.graph, candidate.contract), []);
  });
}

test('secondary callers: callable weekly root preserves its own declared reuse', () => {
  const candidate = structuredClone(graph);
  candidate[weeklyPath].on.workflow_call = {};
  assert.deepEqual(validateWorkflows(candidate, contract), []);
});

test('secondary callers: a separately declared caller passes without a validator-specific exception', () => {
  const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
  const caller = '.github/workflows/manual-validation.yml';
  candidate.graph[caller] = { on: 'workflow_dispatch', jobs: { check: { uses: './.github/workflows/spell-check.yml' } } };
  candidate.contract.secondaryCallers[caller] = { events: ['workflow_dispatch'], jobs: { check: 'spell-check.yml' } };
  assert.deepEqual(validateWorkflows(candidate.graph, candidate.contract), []);
});

function eventGatedCaller(condition, rootEvents = ['push', 'pull_request']) {
  const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
  const caller = '.github/workflows/cadenced-check.yml';
  const root = '.github/workflows/consumer.yml';
  candidate.graph[caller] = {
    on: { workflow_call: {}, schedule: [{ cron: '0 9 * * 1' }], workflow_dispatch: {} },
    jobs: { check: { if: condition, uses: './.github/workflows/spell-check.yml' } },
  };
  candidate.contract.secondaryCallers[caller] = {
    events: ['schedule', 'workflow_dispatch'], jobs: { check: 'spell-check.yml' },
  };
  candidate.graph[root] = { on: rootEvents, jobs: { nested: { uses: `./${caller}` } } };
  return { ...candidate, caller, root };
}

for (const condition of [
  "${{ github.event_name == 'schedule' || github.event_name == 'workflow_dispatch' }}",
  "github.event_name=='schedule'||github.event_name=='workflow_dispatch'",
  "github.event_name == 'schedule'",
  "${{ github.event_name == 'SCHEDULE' }}",
]) {
  test(`secondary callers: registered event guard excludes every root event (${condition})`, () => {
    const candidate = eventGatedCaller(condition);
    assert.deepEqual(validateWorkflows(candidate.graph, candidate.contract), []);
  });
}

for (const [name, condition, rootEvents] of [
  ['missing guard', undefined, ['push']],
  ['boolean guard', false, ['push']],
  ['one overlapping root event', "github.event_name == 'schedule'", ['push', 'schedule']],
  ['case-insensitive overlapping event', "github.event_name == 'SCHEDULE'", ['schedule']],
  ['undeclared guard event', "github.event_name == 'pull_request_target'", ['push']],
  ['additional truthy branch', "github.event_name == 'schedule' || true", ['push']],
  ['unsupported comparison', "github.event_name != 'push'", ['push']],
  ['unsupported function', "contains('schedule', github.event_name)", ['push']],
  ['incomplete expression wrapper', "${{ github.event_name == 'schedule'", ['push']],
  ['extra expression wrapper', "${{ github.event_name == 'schedule' }} || true", ['push']],
]) {
  test(`secondary callers: event guard rejects ${name}`, () => {
    const candidate = eventGatedCaller(condition, rootEvents);
    const errors = validateWorkflows(candidate.graph, candidate.contract);
    assert.ok(errors.some(error => error.includes(`${candidate.caller}:check`)
      && error.includes(`from executable root ${candidate.root}`) && error.includes('duplicate event ownership')), JSON.stringify(errors));
  });
}

test('secondary callers: an event-excluded undeclared call still fails', () => {
  const candidate = eventGatedCaller("github.event_name == 'schedule'");
  delete candidate.contract.secondaryCallers[candidate.caller];
  const errors = validateWorkflows(candidate.graph, candidate.contract);
  assert.ok(errors.some(error => error.includes(`${candidate.caller}:check`)
    && error.includes(`from executable root ${candidate.root}`) && error.includes('duplicate event ownership')), JSON.stringify(errors));
});

test('secondary callers: an event-excluded call cannot inherit an invalid declaration', () => {
  const candidate = eventGatedCaller("github.event_name == 'schedule'");
  candidate.contract.secondaryCallers[candidate.caller].events = ['schedule'];
  const errors = validateWorkflows(candidate.graph, candidate.contract);
  assert.ok(errors.some(error => error.includes('secondary caller event mismatch')), JSON.stringify(errors));
  assert.ok(errors.some(error => error.includes(`${candidate.caller}:check`)
    && error.includes(`from executable root ${candidate.root}`) && error.includes('duplicate event ownership')), JSON.stringify(errors));
});

test('secondary callers: event-excluded registered calls still validate descendant ownership', () => {
  const candidate = eventGatedCaller("github.event_name == 'schedule'");
  candidate.graph['.github/workflows/spell-check.yml'].jobs.nested = { uses: './.github/workflows/markdown-lint.yml' };
  const errors = validateWorkflows(candidate.graph, candidate.contract);
  assert.ok(errors.some(error => error.includes('spell-check.yml:nested')
    && error.includes(`from executable root ${candidate.root}`) && error.includes('duplicate event ownership')), JSON.stringify(errors));
});

test('secondary callers: pure reusable workflows without an executable root are not event owners', () => {
  const candidate = structuredClone(graph);
  candidate['.github/workflows/unused-wrapper.yml'] = {
    on: 'workflow_call', jobs: { check: { uses: './.github/workflows/spell-check.yml' } },
  };
  assert.deepEqual(validateWorkflows(candidate, contract), []);
});

for (const on of [
  { workflow_dispatch: {} }, { schedule: [{ cron: '0 9 * * 1' }] },
  { workflow_run: { workflows: ['CI'], types: ['completed'] } }, { merge_group: {} },
  'workflow_dispatch', ['workflow_call', 'workflow_dispatch'], { workflow_call: {}, workflow_dispatch: {} },
]) {
  test(`secondary callers: undeclared executable root is rejected (${JSON.stringify(on)})`, () => {
    const candidate = structuredClone(graph);
    const caller = '.github/workflows/undeclared.yml';
    candidate[caller] = { on, jobs: { check: { uses: './.github/workflows/spell-check.yml' } } };
    const errors = validateWorkflows(candidate, contract);
    assert.ok(errors.some(error => error.includes(`${caller}:check`) && error.includes('spell-check.yml') && error.includes('duplicate event ownership')), JSON.stringify(errors));
  });
}

test('secondary callers: nested rejection identifies the executable root and immediate caller', () => {
  const candidate = structuredClone(graph);
  candidate['.github/workflows/undeclared.yml'] = {
    on: { workflow_dispatch: {} }, jobs: { nested: { uses: './.github/workflows/wrapper.yml' } },
  };
  candidate['.github/workflows/wrapper.yml'] = {
    on: 'workflow_call', jobs: { check: { uses: './.github/workflows/spell-check.yml' } },
  };
  const errors = validateWorkflows(candidate, contract);
  assert.ok(errors.some(error => error.includes('undeclared.yml') && error.includes('wrapper.yml:check') && error.includes('spell-check.yml')), JSON.stringify(errors));
});

test('secondary callers: an undeclared root cannot inherit a weekly caller permission', () => {
  const candidate = structuredClone(graph);
  candidate[weeklyPath].on.workflow_call = {};
  candidate['.github/workflows/undeclared.yml'] = {
    on: 'workflow_dispatch', jobs: { nested: { uses: `./${weeklyPath}` } },
  };
  const errors = validateWorkflows(candidate, contract);
  assert.ok(errors.some(error => error.includes('undeclared.yml') && error.includes(`${weeklyPath}:container-rescan`) && error.includes('container-scan.yml')), JSON.stringify(errors));
});

test('secondary callers: workflow cycles from manual roots still fail', () => {
  const candidate = structuredClone(graph);
  candidate['.github/workflows/cycle.yml'] = {
    on: { workflow_dispatch: {}, workflow_call: {} }, jobs: { again: { uses: './.github/workflows/cycle.yml' } },
  };
  assert.ok(validateWorkflows(candidate, contract).some(error => error.includes('Cyclic local workflow call: .github/workflows/cycle.yml')));
});

test('secondary callers: an undeclared root cannot inherit primary ownership', () => {
  const candidate = structuredClone(graph);
  candidate[mainPath].on.workflow_call = {};
  candidate['.github/workflows/undeclared.yml'] = {
    on: 'workflow_dispatch', jobs: { nested: { uses: `./${mainPath}` } },
  };
  const errors = validateWorkflows(candidate, contract);
  assert.ok(errors.some(error => error.includes('undeclared.yml') && error.includes(`${mainPath}:spell-check`) && error.includes('duplicate event ownership')), JSON.stringify(errors));
});

test('secondary callers: allowed targets do not stop descendant ownership checks', () => {
  const candidate = structuredClone(graph);
  candidate['.github/workflows/container-scan.yml'].jobs.nested = { uses: './.github/workflows/spell-check.yml' };
  const errors = validateWorkflows(candidate, contract);
  assert.ok(errors.some(error => error.includes(weeklyPath) && error.includes('container-scan.yml:nested') && error.includes('spell-check.yml')), JSON.stringify(errors));
});

for (const [name, mutate, diagnostic] of [
  ['missing policy', candidate => { delete candidate.contract.secondaryCallers; }, 'secondaryCallers must be an object'],
  ['null policy', candidate => { candidate.contract.secondaryCallers = null; }, 'secondaryCallers must be an object'],
  ['array policy', candidate => { candidate.contract.secondaryCallers = []; }, 'secondaryCallers must be an object'],
  ['null declaration', candidate => { candidate.contract.secondaryCallers[weeklyPath] = null; }, 'invalid secondary caller declaration'],
  ['missing caller', candidate => { delete candidate.graph[weeklyPath]; }, 'missing secondary caller workflow'],
  ['non-workflow caller', candidate => { candidate.contract.secondaryCallers['.github/actions/setup-node-deps/action.yml'] = candidate.contract.secondaryCallers[weeklyPath]; }, 'invalid secondary caller path'],
  ['scalar events', candidate => { candidate.contract.secondaryCallers[weeklyPath].events = 'workflow_dispatch'; }, 'secondary caller events must be a nonempty array'],
  ['empty events', candidate => { candidate.contract.secondaryCallers[weeklyPath].events = []; }, 'secondary caller events must be a nonempty array'],
  ['duplicate events', candidate => { candidate.contract.secondaryCallers[weeklyPath].events.push('schedule'); }, 'secondary caller events must be unique'],
  ['non-string event', candidate => { candidate.contract.secondaryCallers[weeklyPath].events = [null]; }, 'secondary caller events must be a nonempty array'],
  ['workflow_call permission', candidate => { candidate.contract.secondaryCallers[weeklyPath].events.push('workflow_call'); }, 'workflow_call is not a secondary caller event'],
  ['event drift', candidate => { candidate.graph[weeklyPath].on.push = {}; }, 'secondary caller event mismatch'],
  ['non-executable caller', candidate => { candidate.graph[weeklyPath].on = 'workflow_call'; }, 'secondary caller event mismatch'],
  ['missing jobs', candidate => { delete candidate.contract.secondaryCallers[weeklyPath].jobs; }, 'secondary caller jobs must be a nonempty object'],
  ['empty jobs', candidate => { candidate.contract.secondaryCallers[weeklyPath].jobs = {}; }, 'secondary caller jobs must be a nonempty object'],
  ['array jobs', candidate => { candidate.contract.secondaryCallers[weeklyPath].jobs = []; }, 'secondary caller jobs must be a nonempty object'],
  ['missing job', candidate => { delete candidate.graph[weeklyPath].jobs['container-rescan']; }, 'secondary caller target mismatch'],
  ['unprotected target', candidate => { candidate.contract.secondaryCallers[weeklyPath].jobs['container-rescan'] = 'create-stale-docs-issues.yml'; }, 'unknown secondary caller target'],
  ['non-string target', candidate => { candidate.contract.secondaryCallers[weeklyPath].jobs['container-rescan'] = null; }, 'unknown secondary caller target'],
  ['target substitution', candidate => { candidate.graph[weeklyPath].jobs['container-rescan'].uses = './.github/workflows/spell-check.yml'; }, 'secondary caller target mismatch'],
  ['undeclared weekly job', candidate => { candidate.graph[weeklyPath].jobs.duplicate = { uses: './.github/workflows/container-scan.yml' }; }, 'weekly-validation.yml:duplicate: duplicate event ownership'],
  ['removed weekly exception', candidate => { delete candidate.contract.secondaryCallers[weeklyPath].jobs['container-rescan']; }, 'weekly-validation.yml:container-rescan: duplicate event ownership'],
]) {
  test(`secondary callers: rejects ${name}`, () => {
    const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
    mutate(candidate);
    const errors = validateWorkflows(candidate.graph, candidate.contract);
    assert.ok(errors.some(error => error.includes(diagnostic)), `Expected ${diagnostic}; received ${JSON.stringify(errors)}`);
  });
}

const graphMutations = [
  ['main summary no always', ({ main }) => { delete main['main-validation-summary'].if; }, 'Required summary must always execute'],
  ['main evaluator wrong owner', ({ main }) => { main['main-validation-summary'].steps.find(step => step.env?.NEEDS_JSON).env.CI_OWNER = 'pr'; }, 'unconditional canonical evaluator'],
  ['summary receipt directory omitted', ({ summary }) => { delete summary.steps.find(step => step.env?.NEEDS_JSON).env.CI_RECEIPTS_DIRECTORY; }, 'summary comparison and receipt context mismatch'],
  ['main comparison head replaced', ({ main }) => { main['main-validation-summary'].steps.find(step => step.env?.NEEDS_JSON).env.HEAD_SHA = 'HEAD'; }, 'summary comparison and receipt context mismatch'],
  ['summary cancellation context omitted', ({ summary }) => { delete summary.steps.find(step => step.env?.NEEDS_JSON).env.CI_CANCELLED; }, 'explicit workflow cancellation context'],
  ['main cancellation context forced false', ({ main }) => { main['main-validation-summary'].steps.find(step => step.env?.NEEDS_JSON).env.CI_CANCELLED = 'false'; }, 'explicit workflow cancellation context'],
  ['cancellation capture condition inverted', ({ summary }) => { summary.steps.find(step => step.id === 'cancellation').if = '!cancelled()'; }, 'explicit workflow cancellation context'],
  ['cancellation capture falsifies output', ({ summary }) => { summary.steps.find(step => step.id === 'cancellation').run = 'echo cancelled=false'; }, 'explicit workflow cancellation context'],
  ['release bypasses complete main gate', ({ main }) => { main['release-please'].needs = ['workflow-refs-check']; }, 'depend only on the main validation summary'],
  ['PR concurrency missing workflow identity', ({ graph }) => { graph[prPath].concurrency.group = 'pr-${{ github.event.pull_request.number }}'; }, 'PR concurrency must isolate'],
  ['PR concurrency missing cancellation', ({ graph }) => { graph[prPath].concurrency['cancel-in-progress'] = false; }, 'PR concurrency must isolate'],
  ['main global cancellation', ({ graph }) => { graph[mainPath].concurrency = { group: 'main', 'cancel-in-progress': true }; }, 'Main and release cancellation is forbidden'],
  ['release cancellation', ({ main }) => { main['release-please'].concurrency['cancel-in-progress'] = true; }, 'Main and release cancellation is forbidden'],
  ['summary timeout removed', ({ summary }) => { delete summary['timeout-minutes']; }, 'summary timeout exceeds budget'],
  ['summary timeout unbounded', ({ summary }) => { summary['timeout-minutes'] = 60; }, 'summary timeout exceeds budget'],
  ['discovery timeout removed', ({ pr }) => { delete pr.changes['timeout-minutes']; }, 'Discovery and advisory jobs require bounded timeouts'],
  ['summary artifact publication removed', ({ summary }) => { summary.steps = summary.steps.filter(step => !step.uses?.startsWith('actions/upload-artifact@')); }, 'summary artifacts must always publish'],
  ['advisory visibility removed', ({ summary }) => { summary.needs = summary.needs.filter(id => id !== 'terraform-security'); }, 'aggregate must include exactly all mandatory jobs'],
  ['main full-run declaration absent', ({ main }) => { delete main['go-tests'].with['changed-files-only']; }, 'explicitly disable it'],
  ['whole-step tolerated lane promoted', ({ contract }) => { contract.lanes.find(lane => lane.id === 'terraform-tests').classification = 'mandatory'; }, 'whole-step tolerated execution must remain advisory'],
  ['container execution made advisory', ({ contract }) => { contract.lanes.find(lane => lane.id === 'container-scan').classification = 'advisory'; }, 'execution remains mandatory'],
  ['execution contract missing', ({ contract }) => { delete contract.execution; }, 'Missing execution contract'],
  ['execution metadata missing workflow', ({ contract }) => { delete contract.execution['python-lint']; }, 'missing execution job metadata'],
  ['execution metadata stale workflow', ({ contract }) => { contract.execution.stale = { jobs: {} }; }, 'stale execution contract'],
  ['missing workflow_call', ({ graph }) => { delete graph['.github/workflows/python-lint.yml'].on.workflow_call; }, 'missing workflow_call'],
  ['unresolved nested local workflow', ({ graph }) => {
    graph[smokePath].jobs.nested = { uses: './.github/workflows/missing-contract-fixture.yml' };
  }, 'unresolved local call'],
  ['duplicate event owner through a separate workflow wrapper', ({ graph, pr }) => {
    graph['.github/workflows/wrapper.yml'] = { on: { workflow_call: {} }, jobs: { duplicate: structuredClone(pr['spell-check']) } };
    graph['.github/workflows/duplicate-owner.yml'] = { on: { push: {} }, jobs: { wrapper: { uses: './.github/workflows/wrapper.yml' } } };
  }, 'duplicate event ownership'],
  ['new duplicate call in the PR owner', ({ pr }) => { pr.duplicate = structuredClone(pr['spell-check']); }, 'duplicate event ownership'],
  ['push trigger on a reusable validation', ({ graph }) => { graph['.github/workflows/python-lint.yml'].on.push = {}; }, 'duplicate event ownership (push)'],
  ['PR trigger on a reusable validation', ({ graph }) => { graph['.github/workflows/python-lint.yml'].on.pull_request = {}; }, 'duplicate event ownership (pull_request)'],
  ['inline owned validation implementation', ({ pr }) => {
    delete pr['python-lint'].uses;
    pr['python-lint']['runs-on'] = 'ubuntu-latest';
    pr['python-lint'].steps = [{ run: 'ruff check .' }];
  }, 'inline duplication or incorrect reusable target'],
  ['inline validation inside the discovery exception', ({ pr }) => { pr.changes.steps.push({ run: 'npm run lint:yaml' }); }, 'inline duplication of validation logic'],
  ['missing mandatory PR aggregate need', ({ summary }) => { summary.needs = summary.needs.filter(id => id !== 'go-tests'); }, 'aggregate must include exactly all mandatory jobs'],
  ['missing mandatory main aggregate need', ({ main }) => { main['main-validation-summary'].needs = main['main-validation-summary'].needs.filter(id => id !== 'uv-lock-consistency'); }, 'aggregate must include exactly all mandatory jobs'],
  ['caller permission escalation', ({ pr }) => { pr['python-lint'].permissions.contents = 'write'; }, 'permission profile mismatch'],
  ['substitution with a different callable target', ({ pr }) => { pr['python-lint'].uses = './.github/workflows/shellcheck.yml'; }, 'incorrect reusable target'],
  ['secondary PR changed-file filter', ({ pr }) => { pr['terraform-validation'].with['changed-files-only'] = true; }, 'secondary changed-file filter'],
  ['secondary main changed-file filter', ({ main }) => { main['pester-tests'].with['changed-files-only'] = true; }, 'secondary changed-file filter'],
  ['CPU domain drift', ({ cpu }) => { cpu.strategy.matrix.domain = cpu.strategy.matrix.domain.filter(domain => domain !== 'vla'); }, 'CPU smoke domain matrix changed'],
  ['boolean-false CPU smoke condition', ({ cpu }) => { cpu.if = false; }, 'CPU smoke must remain unconditional'],
  ['PR head substituted for verified base SHA', ({ pr }) => { pr.changes.steps.find(step => step.id === 'filter').env.BASE_SHA = '${{ github.event.pull_request.head.sha }}'; }, 'verified resolver outputs'],
  ['PR head substituted for verified tested SHA', ({ pr }) => { pr.changes.steps.find(step => step.id === 'filter').env.HEAD_SHA = '${{ github.event.pull_request.head.sha }}'; }, 'verified resolver outputs'],
  ['renamed required summary job ID', ({ pr, summary }) => { pr['renamed-summary'] = summary; delete pr[summaryId]; }, 'Missing owned job'],
  ['renamed required summary check context', ({ summary }) => { summary.name = 'Different Required Check'; }, 'check context must remain stable'],
  ['required summary without always', ({ summary }) => { summary.if = 'success()'; }, 'Required summary must always execute'],
  ['summary bypassing the evaluator', ({ summary }) => {
    summary.steps.find(step => step.env?.NEEDS_JSON).run = 'node scripts/ci/select-checks.mjs';
  }, 'unconditional canonical evaluator'],
  ['main VLA image smoke disabled', ({ main }) => { main.smoke.with.vla = false; }, 'Main must run smoke input: vla'],
  ['OSV scanner made blocking', ({ pr }) => {
    pr['osv-scanner'].steps.find(step => step.uses?.startsWith('google/osv-scanner-action/'))['continue-on-error'] = false;
  }, 'OSV must remain advisory'],
  ['OSV advisory scan outcome hidden', ({ pr }) => { pr['osv-scanner'].outputs['work-status'] = '${{ steps.osv-scan.conclusion }}'; }, 'OSV advisory summary must expose the scan outcome'],
  ['docs chained to CI instead of accessibility promotion', ({ docs }) => {
    docs.on.workflow_run = { workflows: ['CI'], types: ['completed'] };
  }, 'Documentation deployment must consume only completed accessibility promotion runs'],
  ['additional deployment workflow allowlist entry', ({ docs }) => {
    docs.on.workflow_run.workflows.push('CI');
  }, 'Documentation deployment must consume only completed accessibility promotion runs'],
  ['requested rather than completed promotion trigger', ({ docs }) => {
    docs.on.workflow_run.types = ['requested'];
  }, 'Documentation deployment must consume only completed accessibility promotion runs'],
  ['non-main promotion branch filter', ({ docs }) => {
    docs.on.workflow_run.branches = ['release'];
  }, 'Documentation deployment must consume only completed accessibility promotion runs'],
  ['manual deployment bypass', ({ docs }) => { docs.on.workflow_dispatch = {}; }, 'event ownership mismatch'],
  ['push deployment bypass', ({ docs }) => { docs.on.push = {}; }, 'event ownership mismatch'],
  ['automatically triggered promotion', ({ promotion }) => { promotion.on.push = {}; }, 'event ownership mismatch'],
  ['renamed promotion workflow', ({ promotion }) => { promotion.name = 'Different Promotion'; }, 'workflow name mismatch'],
  ['unregistered promotion job', ({ promotion }) => {
    promotion.jobs.extra = { 'runs-on': 'ubuntu-latest', steps: [] };
  }, 'undeclared job extra'],
  ['unregistered deployment job', ({ docs }) => {
    docs.jobs.extra = { 'runs-on': 'ubuntu-latest', steps: [] };
  }, 'undeclared job extra'],
  ['synchronous documentation retesting', ({ docs }) => {
    docs.jobs.test = { uses: './.github/workflows/docusaurus-tests.yml' };
  }, 'undeclared job test'],
  ['promotion workflow write permissions', ({ promotion }) => {
    promotion.permissions.contents = 'write';
  }, 'workflow permission profile mismatch'],
  ['deployment workflow Pages permission escalation', ({ docs }) => {
    docs.permissions.pages = 'write';
  }, 'workflow permission profile mismatch'],
  ['promotion job Pages permissions', ({ promotion }) => {
    promotion.jobs.promote.permissions.pages = 'write';
  }, 'permission profile mismatch'],
  ['deployment build OIDC permissions', ({ docs }) => {
    docs.jobs.build.permissions['id-token'] = 'write';
  }, 'permission profile mismatch'],
  ['missing promotion approval environment', ({ promotion }) => {
    delete promotion.jobs.promote.environment;
  }, 'protected accessibility-release environment'],
  ['promotion failure suppression', ({ promotion }) => {
    promotion.jobs.promote['continue-on-error'] = true;
  }, 'fail-closed manual execution'],
  ['promotion skip condition', ({ promotion }) => {
    promotion.jobs.promote.if = 'false';
  }, 'fail-closed manual execution'],
  ['artifact verification without origin guards', ({ docs }) => {
    delete docs.jobs.build.if;
  }, 'successful main-branch same-repository promotion'],
  ['artifact verification with disjunctive origin guards', ({ docs }) => {
    docs.jobs.build.if = docs.jobs.build.if.replace('&&', '||');
  }, 'successful main-branch same-repository promotion'],
  ['artifact verification accepts failed promotion', ({ docs }) => {
    docs.jobs.build.if = docs.jobs.build.if.replace("'success'", "'failure'");
  }, 'successful main-branch same-repository promotion'],
  ['artifact verification accepts untrusted branch', ({ docs }) => {
    docs.jobs.build.if = docs.jobs.build.if.replace("'main'", "'feature'");
  }, 'successful main-branch same-repository promotion'],
  ['artifact verification failure suppression', ({ docs }) => {
    docs.jobs.build['continue-on-error'] = true;
  }, 'artifact verification must execute without failure suppression'],
  ['deployment bypasses artifact verification', ({ docs }) => {
    delete docs.jobs.deploy.needs;
  }, 'deployment must require successful artifact verification'],
  ['deployment ignores failed artifact verification', ({ docs }) => {
    docs.jobs.deploy.if = 'always()';
  }, 'deployment must require successful artifact verification'],
  ['deployment failure suppression', ({ docs }) => {
    docs.jobs.deploy['continue-on-error'] = true;
  }, 'deployment must require successful artifact verification'],
  ['missing Pages environment', ({ docs }) => {
    delete docs.jobs.deploy.environment;
  }, 'github-pages environment'],
  ['promotion checks out untrusted artifact revision', ({ promotion }) => {
    promotion.jobs.promote.steps.find(step => step.uses?.startsWith('actions/checkout@')).with.ref = '${{ inputs.source_revision }}';
  }, 'promotion must check out trusted main'],
  ['deployment checks out source run revision', ({ docs }) => {
    docs.jobs.build.steps.find(step => step.uses?.startsWith('actions/checkout@')).with.ref = '${{ github.event.workflow_run.head_sha }}';
  }, 'artifact verification must check out trusted main'],
  ['deployment rebuilds downloaded documentation', ({ docs }) => {
    docs.jobs.build.steps.push({ run: 'npm run build' });
  }, 'retained build without rebuilding or retesting'],
  ['conditional Pages artifact publication', ({ docs }) => {
    docs.jobs.build.steps.find(step => step.uses?.startsWith('actions/upload-pages-artifact@')).if = 'false';
  }, 'one unconditional Pages artifact'],
  ['suppressed Pages deployment failure', ({ docs }) => {
    docs.jobs.deploy.steps.find(step => step.uses?.startsWith('actions/deploy-pages@'))['continue-on-error'] = true;
  }, 'one unconditional Pages deployment'],
  ['promotion downloads artifact by mutable name', ({ promotion }) => {
    const step = promotion.jobs.promote.steps.find(step => step.uses?.startsWith('actions/download-artifact@'));
    delete step.with['artifact-ids'];
    step.with.name = 'latest-evidence';
  }, 'validate producer identity before downloading the exact same-repository artifact'],
  ['deployment downloads from an unverified run', ({ docs }) => {
    docs.jobs.build.steps.find(step => step.uses?.startsWith('actions/download-artifact@')).with['run-id'] = '${{ github.run_id }}';
  }, 'validate producer identity before downloading the exact same-repository artifact'],
  ['deployment downloads from another repository', ({ docs }) => {
    docs.jobs.build.steps.find(step => step.uses?.startsWith('actions/download-artifact@')).with.repository = 'other/repository';
  }, 'validate producer identity before downloading the exact same-repository artifact'],
  ['producer validation after artifact download', ({ docs }) => {
    const steps = docs.jobs.build.steps;
    const checkIndex = steps.findIndex(step => step.id === 'promotion');
    const downloadIndex = steps.findIndex(step => step.uses?.startsWith('actions/download-artifact@'));
    [steps[checkIndex], steps[downloadIndex]] = [steps[downloadIndex], steps[checkIndex]];
  }, 'validate producer identity before downloading the exact same-repository artifact'],
  ['suppressed producer validation failure', ({ docs }) => {
    docs.jobs.build.steps.find(step => step.id === 'promotion')['continue-on-error'] = true;
  }, 'validate producer identity before downloading the exact same-repository artifact'],
  ['promotion omits hidden retained files', ({ promotion }) => {
    promotion.jobs.promote.steps.find(step => step.uses?.startsWith('actions/upload-artifact@')).with['include-hidden-files'] = false;
  }, 'immediately before retaining the complete package'],
  ['promotion accepts an empty retained package', ({ promotion }) => {
    promotion.jobs.promote.steps.find(step => step.uses?.startsWith('actions/upload-artifact@')).with['if-no-files-found'] = 'warn';
  }, 'immediately before retaining the complete package'],
  ['promotion loses run-bound artifact identity', ({ promotion }) => {
    promotion.jobs.promote.steps.find(step => step.uses?.startsWith('actions/upload-artifact@')).with.name = 'latest-promotion';
  }, 'immediately before retaining the complete package'],
  ['promotion suppresses final verification', ({ promotion }) => {
    const steps = promotion.jobs.promote.steps;
    steps[steps.findIndex(step => step.uses?.startsWith('actions/upload-artifact@')) - 1]['continue-on-error'] = true;
  }, 'immediately before retaining the complete package'],
  ['promotion lowers required completeness', ({ promotion }) => {
    const step = promotion.jobs.promote.steps.find(step => step.run?.includes('--require-completeness release'));
    step.run = step.run.replace('--require-completeness release', '--require-completeness automated');
  }, 'release-complete recomposition'],
  ['Pages uploads a different build directory', ({ docs }) => {
    docs.jobs.build.steps.find(step => step.uses?.startsWith('actions/upload-pages-artifact@')).with.path = 'docs/docusaurus/build';
  }, 'verify the exact retained build before Pages upload'],
  ['conditional retained build verification', ({ docs }) => {
    docs.jobs.build.steps.find(step => step.id === 'verify').if = 'false';
  }, 'verify the exact retained build before Pages upload'],
  ['missing final current-main check', ({ docs }) => {
    const steps = docs.jobs.deploy.steps;
    steps.splice(steps.findIndex(step => step.uses?.startsWith('actions/deploy-pages@')) - 1, 1);
  }, 'recheck current main immediately before publication'],
  ['suppressed final current-main check', ({ docs }) => {
    const steps = docs.jobs.deploy.steps;
    steps[steps.findIndex(step => step.uses?.startsWith('actions/deploy-pages@')) - 1]['continue-on-error'] = true;
  }, 'recheck current main immediately before publication'],
  ['intervening step after current-main check', ({ docs }) => {
    const steps = docs.jobs.deploy.steps;
    steps.splice(steps.findIndex(step => step.uses?.startsWith('actions/deploy-pages@')), 0, { run: 'echo unchecked' });
  }, 'recheck current main immediately before publication'],
  ['final current-main check uses an unrelated revision', ({ docs }) => {
    docs.jobs.deploy.env.SOURCE_SHA = '${{ github.sha }}';
  }, 'recheck current main immediately before publication'],
  ['post-approval verification downloads another artifact', ({ docs }) => {
    docs.jobs.deploy.steps.find(step => step.uses?.startsWith('actions/download-artifact@')).with['artifact-ids'] = '123';
  }, 'revalidate the same retained package after environment approval'],
  ['post-approval evidence verification is suppressed', ({ docs }) => {
    docs.jobs.deploy.steps.find(step => step.run?.includes('verify-promoted'))['continue-on-error'] = true;
  }, 'revalidate the same retained package after environment approval'],
  ['combined final verification follows current-main check', ({ docs }) => {
    const steps = docs.jobs.deploy.steps;
    const finalCheck = steps[steps.findIndex(step => step.uses?.startsWith('actions/deploy-pages@')) - 1];
    finalCheck.run = 'set -euo pipefail\npython -m scripts.accessibility.promotion check-current\npython -m scripts.accessibility.promotion verify-promoted\n';
  }, 'revalidate the same retained package after environment approval'],
  ['missing selector output wiring', ({ pr }) => { delete pr.changes.outputs.dv_backend; }, 'Missing selector output: dv_backend'],
  ['inverted selection allowing an unexpected skip', ({ pr }) => { pr['docusaurus-tests'].if = "needs.changes.outputs.docusaurus == 'false'"; }, 'selector condition mismatch'],
  ['required outcome schema permitting selected skips', ({ contract }) => { contract.outcomeSchemas.required.selected.push('skipped'); }, 'Required outcomes must fail closed'],
  ['OSV promoted to mandatory by contract and aggregate', ({ contract, summary }) => {
    const osv = contract.lanes.find(lane => lane.id === 'osv-scanner');
    osv.classification = 'mandatory';
    osv.outcomeSchema = 'required';
    summary.needs.push('osv-scanner');
  }, 'OSV must remain advisory'],
  ['summary omitting complete needs evidence', ({ summary }) => {
    summary.steps.find(step => step.env?.NEEDS_JSON).env.NEEDS_JSON = '${{ toJSON(needs.changes) }}';
  }, 'complete needs evidence'],
  ['summary evaluator condition', ({ summary }) => {
    summary.steps.find(step => step.env?.NEEDS_JSON).if = 'false';
  }, 'unconditional canonical evaluator'],
  ['summary evaluator failure suppression', ({ summary }) => {
    summary.steps.find(step => step.env?.NEEDS_JSON)['continue-on-error'] = true;
  }, 'unconditional canonical evaluator'],
  ['release coordinator always condition', ({ main }) => { main['release-please'].if = 'always()'; }, 'Release coordinator must retain success gating'],
  ['release coordinator failure suppression', ({ main }) => { main['release-please']['continue-on-error'] = true; }, 'Release coordinator must retain success gating'],
  ['contract test step condition', ({ graph }) => {
    graph['.github/workflows/workflow-refs-check.yml'].jobs['workflow-refs-check'].steps.find(step => step.run === 'npm run test:ci').if = 'false';
  }, 'unconditional canonical command: npm run test:ci'],
  ['contract job prerequisite', ({ graph }) => {
    graph['.github/workflows/workflow-refs-check.yml'].jobs.setup = { 'runs-on': 'ubuntu-latest', steps: [] };
    graph['.github/workflows/workflow-refs-check.yml'].jobs['workflow-refs-check'].needs = 'setup';
  }, 'CI contract job must remain present and unconditional'],
  ['hard-fail caller escalation', ({ pr }) => { pr['go-tests'].with['soft-fail'] = true; }, 'effective soft-fail policy mismatch'],
  ['callee-default escalation', ({ graph }) => { graph['.github/workflows/python-lint.yml'].on.workflow_call.inputs['soft-fail'].default = true; }, 'effective soft-fail policy mismatch'],
  ['malformed caller soft-fail expression', ({ pr }) => { pr['go-tests'].with['soft-fail'] = '${{ always() }}'; }, 'soft-fail must resolve from a boolean'],
  ['malformed callee soft-fail default', ({ graph }) => { graph['.github/workflows/go-tests.yml'].on.workflow_call.inputs['soft-fail'].default = 'false'; }, 'soft-fail must resolve from a boolean'],
  ['missing callee soft-fail declaration', ({ graph }) => { delete graph['.github/workflows/go-tests.yml'].on.workflow_call.inputs['soft-fail']; }, 'soft-fail policy declaration mismatch'],
  ['missing declared soft-fail policy', ({ contract }) => { delete contract.lanes.find(lane => lane.id === 'go-tests').softFailPolicy; }, 'soft-fail policy declaration mismatch'],
  ['duplicate contract lane ownership', ({ contract }) => { contract.lanes.push(structuredClone(contract.lanes.find(lane => lane.id === 'python-lint'))); }, 'Duplicate job ownership'],
  ['mandatory lane assigned advisory outcomes', ({ contract }) => { contract.lanes.find(lane => lane.id === 'python-lint').outcomeSchema = 'advisory'; }, 'mandatory outcomes cannot be advisory'],
];

for (const [name, mutate, diagnostic] of graphMutations) {
  test(`workflow mutation: rejects ${name}`, () => {
    const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
    assert.deepEqual(validateWorkflows(candidate.graph, candidate.contract), [], 'Original graph must be valid');
    const pr = candidate.graph[prPath].jobs;
    mutate({
      ...candidate, pr, main: candidate.graph[mainPath].jobs, docs: candidate.graph[docsPath], promotion: candidate.graph[promotionPath],
      summary: pr[summaryId], cpu: candidate.graph[smokePath].jobs['import-smoke'],
    });
    const errors = validateWorkflows(candidate.graph, candidate.contract);
    assert.ok(errors.length > 0, `Validator accepted invalid mutation: ${name}`);
    assert.ok(errors.some(error => error.includes(diagnostic)), `Expected ${diagnostic}; received ${JSON.stringify(errors)}`);
  });
}

for (const [workflow, job, minutes, valid] of [
  ['dataviewer-backend-pytests', 'pytest-dataviewer', 60, true],
  ['dataviewer-backend-pytests', 'pytest-dataviewer', 61, false],
  ['fuzz-regression-tests', 'fuzz-regression', 20, true],
  ['fuzz-regression-tests', 'fuzz-regression', 21, false],
]) {
  test(`execution budget: ${workflow} ${minutes} minutes is ${valid ? 'allowed' : 'rejected'}`, () => {
    const candidate = structuredClone(graph);
    candidate[`.github/workflows/${workflow}.yml`].jobs[job]['timeout-minutes'] = minutes;
    const errors = validateWorkflows(candidate, contract);
    if (valid) {
      assert.deepEqual(errors, []);
    } else {
      assert.ok(errors.includes(`${workflow}:${job}: timeout must be within the execution budget`));
    }
  });
}

const executionMutations = [
  ['missing reusable output', ({ workflow }) => { delete workflow.on.workflow_call.outputs['work-status']; }, 'broken reusable output work-status'],
  ['constant reusable output', ({ workflow }) => { workflow.on.workflow_call.outputs['expected-count'].value = '1'; }, 'broken reusable output expected-count'],
  ['incorrect job output source', ({ job }) => { job.outputs['executed-count'] = '${{ steps.fake.outputs.executed-count }}'; }, 'broken producer output executed-count'],
  ['deleted evidence producer', ({ job, producer }) => { job.steps = job.steps.filter(step => step !== producer); }, 'missing unique evidence producer'],
  ['evidence condition suppression', ({ producer }) => { producer.if = 'success()'; }, 'evidence publication must always execute'],
  ['evidence failure suppression', ({ producer }) => { producer['continue-on-error'] = true; }, 'evidence publication must always execute'],
  ['producer implementation replacement', ({ producer }) => { producer.uses = 'actions/upload-artifact@fake'; }, 'missing unique evidence producer'],
  ['missing declared operation', ({ producer }) => { producer.with['required-steps'] = '[]'; }, 'required operation declaration mismatch'],
  ['malformed declared operation', ({ producer }) => { producer.with['required-steps'] = '{'; }, 'required operation declaration mismatch'],
  ['removed operation implementation', ({ job, metadata }) => { job.steps = job.steps.filter(step => step.id !== metadata['required-steps'][0]); }, 'required operation implementation mismatch'],
  ['substituted operation implementation', ({ job, metadata }) => { const step = job.steps.find(step => step.id === metadata['required-steps'][0]); delete step.uses; step.run = 'echo bypass'; }, 'required operation implementation mismatch'],
  ['conditional operation', ({ job, metadata }) => { job.steps.find(step => step.id === metadata['required-steps'][0]).if = 'false'; }, 'unexpected operation condition'],
  ['producer before operations', ({ job, producer }) => { job.steps = [producer, ...job.steps.filter(step => step !== producer)]; }, 'evidence precedes operation'],
  ['partial step context', ({ producer }) => { producer.with['steps-json'] = '${{ toJSON(steps.checkout) }}'; }, 'incorrect producer identity or step context'],
  ['wrong producing workflow', ({ producer }) => { producer.with.workflow = 'other'; }, 'incorrect producer identity or step context'],
  ['unexpected target substitution', ({ producer }) => { producer.with.target = 'other'; }, 'shard or target identity mismatch'],
  ['evidence disables required failures', ({ producer }) => { producer.with['fail-on-error'] = 'false'; }, 'required producer cannot suppress evidence failure'],
  ['selected work forced skip', ({ producer }) => { producer.with.selected = 'false'; }, 'selected execution cannot become a planned skip'],
  ['record replaced by aggregation', ({ producer }) => { producer.with['expected-shards'] = '{}'; }, 'record producer cannot aggregate instead'],
  ['missing budget', ({ job }) => { delete job['timeout-minutes']; }, 'timeout must be within the execution budget'],
  ['excessive budget', ({ job }) => { job['timeout-minutes'] = 999; }, 'timeout must be within the execution budget'],
  ['producer permission escalation', ({ job }) => { job.permissions = { contents: 'write' }; }, 'producer permission escalation'],
  ['missing operation bindings', ({ metadata }) => { delete metadata.bindings; }, 'required operation bindings incomplete'],
  ['duplicate step identity', ({ job, metadata }) => { job.steps.push(structuredClone(job.steps.find(step => step.id === metadata['required-steps'][0]))); }, 'duplicate step identity'],
  ['missing expected shards', ({ metadata }) => { metadata.shards = []; }, 'missing or duplicate expected shards'],
  ['stale execution job entry', ({ spec }) => { spec.jobs.stale = structuredClone(Object.values(spec.jobs)[0]); }, 'stale execution job metadata'],
  ['invalid report kind', ({ metadata }) => { metadata.reports = [{ kind: 'unknown', path: 'file' }]; }, 'invalid required report metadata'],
  ['matrix added behind single outputs', ({ job }) => { job.strategy = { matrix: { shard: ['a', 'b'] } }; }, 'single non-matrix producer'],
];

for (const [name, mutate, diagnostic] of executionMutations) {
  test(`execution graph mutation: rejects ${name}`, () => {
    const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
    const spec = candidate.contract.execution['python-lint'];
    const workflow = candidate.graph['.github/workflows/python-lint.yml'];
    const metadata = spec.jobs[spec['output-job']];
    const job = workflow.jobs[spec['output-job']];
    const producer = job.steps.find(step => step.id === metadata.producer);
    mutate({ spec, workflow, metadata, job, producer });
    const errors = validateWorkflows(candidate.graph, candidate.contract);
    assert.ok(errors.some(error => error.includes(diagnostic)), `Expected ${diagnostic}; received ${JSON.stringify(errors)}`);
  });
}

for (const [name, mutate, diagnostic] of [
  ['omitted matrix shard', ({ metadata }) => { metadata.shards = metadata.shards.slice(1); }, 'aggregate expected shard inventory mismatch'],
  ['altered matrix', ({ job }) => { job.strategy.matrix = { shard: ['fake'] }; }, 'execution matrix mismatch'],
  ['removed aggregate dependency', ({ aggregate }) => { aggregate.needs = []; }, 'complete execution inventory'],
  ['changed aggregate expected inventory', ({ producer }) => { producer.with['expected-shards'] = '{}'; }, 'aggregate expected shards mismatch'],
  ['matrix output producer', ({ aggregate }) => { aggregate.strategy = { matrix: { shard: ['a'] } }; }, 'non-matrix producer'],
  ['conditional aggregate', ({ aggregate }) => { aggregate.if = 'success()'; }, 'aggregate must always execute'],
  ['missing aggregate context', ({ producer }) => { producer.with['needs-json'] = '{}'; }, 'aggregate identity or needs context mismatch'],
  ['wrong aggregate output shard', ({ producer }) => { producer.with.shard = 'other'; }, 'aggregate output shard mismatch'],
  ['aggregate suppresses evidence failure', ({ producer }) => { producer.with['fail-on-error'] = 'false'; }, 'aggregate cannot suppress evidence failure'],
]) {
  test(`aggregate graph mutation: rejects ${name}`, () => {
    const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
    const spec = candidate.contract.execution['pytest-gpu-offload'];
    const workflow = candidate.graph['.github/workflows/pytest-gpu-offload.yml'];
    const [id, metadata] = Object.entries(spec.jobs)[0];
    const aggregate = workflow.jobs[spec.aggregate.job];
    const producer = aggregate.steps.find(step => step.id === spec.aggregate.producer);
    mutate({ metadata, job: workflow.jobs[id], aggregate, producer });
    const errors = validateWorkflows(candidate.graph, candidate.contract);
    assert.ok(errors.some(error => error.includes(diagnostic)), `Expected ${diagnostic}; received ${JSON.stringify(errors)}`);
  });
}

for (const [name, mutate, diagnostic] of [
  ['constant status output', action => { action.outputs['work-status'].value = 'success'; }, 'Shared action output chain mismatch'],
  ['wrong artifact output source', action => { action.outputs['artifact-id'].value = '${{ steps.receipt.outputs.artifact-id }}'; }, 'Shared action output chain mismatch'],
  ['replaced publisher command', action => { action.runs.steps.find(step => step.id === 'receipt').run = 'echo success'; }, 'canonical receipt publisher'],
  ['publisher partial input context', action => { action.runs.steps.find(step => step.id === 'receipt').env.INPUT_STEPS_JSON = '{}'; }, 'Shared action input chain mismatch'],
  ['missing report upload requirement', action => { action.runs.steps.find(step => step.id === 'upload').with['if-no-files-found'] = 'ignore'; }, 'publish the validated artifact'],
  ['unrelated artifact publication', action => { action.runs.steps.find(step => step.id === 'upload').with.path = '.'; }, 'publish the validated artifact'],
  ['upload failure suppression', action => { action.runs.steps.find(step => step.id === 'upload')['continue-on-error'] = true; }, 'publish the validated artifact'],
  ['missing final failure enforcement', action => { action.runs.steps.pop(); }, 'enforce published status'],
  ['failure enforcement bypass', action => { action.runs.steps.at(-1).run = 'exit 0'; }, 'enforce published status'],
  ['status enforcement context changed', action => { action.runs.steps.at(-1).env.WORK_STATUS = 'success'; }, 'enforce published status'],
]) {
  test(`shared output graph mutation: rejects ${name}`, () => {
    const candidate = structuredClone(graph);
    mutate(candidate['.github/actions/ci-outcome/action.yml']);
    const errors = validateWorkflows(candidate, contract);
    assert.ok(errors.some(error => error.includes(diagnostic)), `Expected ${diagnostic}; received ${JSON.stringify(errors)}`);
  });
}

for (const [name, mutate, diagnostic] of [
  ['missing discovery target output', workflow => { delete workflow.jobs.discover.outputs.targets; }, 'discovered target output chain mismatch'],
  ['wrong discovery output source', workflow => { workflow.jobs.discover.outputs.shards = '${{ steps.outcome.outputs.shards }}'; }, 'discovered target output chain mismatch'],
  ['missing scanner discovery dependency', workflow => { workflow.jobs.scan.needs = []; }, 'dynamic matrix requires verified discovery'],
  ['missing expected target mapping', workflow => { delete workflow.jobs.aggregate.steps.find(step => step.id === 'outcome').with['expected-targets']; }, 'aggregate expected targets mismatch'],
  ['different image scanned than recorded', workflow => { workflow.jobs.scan.steps.find(step => step.id === 'scan').with['image-ref'] = 'another-image'; }, 'required action input context mismatch'],
  ['different scanner report location', workflow => { workflow.jobs.scan.steps.find(step => step.id === 'scan').with.output = 'other.sarif'; }, 'required action input context mismatch'],
  ['scanner report tool identity removed', workflow => {
    const producer = workflow.jobs.scan.steps.find(step => step.id === 'outcome');
    const reports = JSON.parse(producer.with.reports);
    delete reports[0].tool;
    producer.with.reports = JSON.stringify(reports);
  }, 'required report declaration mismatch'],
  ['scanner report tool identity substituted', workflow => {
    const producer = workflow.jobs.scan.steps.find(step => step.id === 'outcome');
    const reports = JSON.parse(producer.with.reports);
    reports[0].tool = 'Other scanner';
    producer.with.reports = JSON.stringify(reports);
  }, 'required report declaration mismatch'],
]) {
  test(`scanner identity mutation: rejects ${name}`, () => {
    const candidate = structuredClone(graph);
    mutate(candidate['.github/workflows/container-scan.yml']);
    const errors = validateWorkflows(candidate, contract);
    assert.ok(errors.some(error => error.includes(diagnostic)), `Expected ${diagnostic}; received ${JSON.stringify(errors)}`);
  });
}

for (const [name, mutate, diagnostic] of [
  ['canonical CPU shard omitted', ({ spec }) => { spec.jobs['import-smoke'].shards = spec.jobs['import-smoke'].shards.filter(shard => shard !== 'cpu-vla'); }, 'canonical shards must cover the complete matrix'],
  ['CPU aggregate shard omitted even with matching declaration', ({ producer, spec }) => {
    producer.with['expected-shards'] = producer.with['expected-shards'].replace('"cpu-vla", ', '');
    spec.aggregate['expected-shards'] = producer.with['expected-shards'];
  }, 'aggregate expected shard inventory mismatch'],
  ['wrong aggregate job mapping even with matching declaration', ({ producer, spec }) => {
    producer.with['expected-shards'] = '{"wrong-job":["cpu-rl"]}';
    spec.aggregate['expected-shards'] = producer.with['expected-shards'];
  }, 'aggregate expected jobs mismatch'],
  ['selected VLA image expectation replaced by empty array', ({ producer, spec }) => {
    producer.with['expected-shards'] = producer.with['expected-shards'].replace("${{ inputs.vla && '[\"image-vla\"]' || '[]' }}", '[]');
    spec.aggregate['expected-shards'] = producer.with['expected-shards'];
  }, 'aggregate expected shard inventory mismatch'],
]) {
  test(`smoke inventory mutation: rejects ${name}`, () => {
    const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
    const spec = candidate.contract.execution['smoke-cpu'];
    const producer = candidate.graph[smokePath].jobs.outcome.steps.find(step => step.id === 'evidence');
    mutate({ producer, spec });
    const errors = validateWorkflows(candidate.graph, candidate.contract);
    assert.ok(errors.some(error => error.includes(diagnostic)), `Expected ${diagnostic}; received ${JSON.stringify(errors)}`);
  });
}

const smokeChildren = {
  rl: ['image-smoke-rl', 'image-rl'],
  il: ['image-smoke-il', 'image-il'],
  evaluation: ['image-smoke-evaluation', 'image-evaluation'],
  vla: ['image-smoke-vla', 'image-vla'],
  osmo_replay: ['image-smoke-osmo-replay', 'image-osmo-replay'],
  dataviewer: ['build-smoke-dataviewer', 'compose-dataviewer'],
};

for (const selected of [[], Object.keys(smokeChildren), ...Object.keys(smokeChildren).map(input => [input])]) {
  test(`smoke selection: exact shards and operation counts for ${selected.join(', ') || 'CPU only'}`, () => {
    const workflow = graph[smokePath];
    const spec = contract.execution['smoke-cpu'];
    const producer = workflow.jobs.outcome.steps.find(step => step.id === 'evidence');
    const inventory = JSON.parse(producer.with['expected-shards'].replace(
      /\$\{\{\s*inputs\.(\w+)\s*&&\s*'(\[[^']*\])'\s*\|\|\s*'\[\]'\s*\}\}/g,
      (_, input, shards) => selected.includes(input) ? shards : '[]',
    ));
    const expected = {
      'import-smoke': cpuDomains.map(domain => `cpu-${domain}`),
      ...Object.fromEntries(Object.entries(smokeChildren).map(([input, [job, shard]]) => [
        job, selected.includes(input) ? [shard] : [],
      ])),
    };
    assert.deepEqual(inventory, expected);
    assert.deepEqual([...workflow.jobs.outcome.needs].sort(), Object.keys(expected).sort());
    assert.deepEqual(Object.keys(spec.jobs).sort(), Object.keys(expected).sort());
    const operations = Object.entries(inventory).reduce((total, [job, shards]) =>
      total + shards.length * spec.jobs[job]['required-steps'].length, 0);
    assert.equal(operations, 6 + selected.length);
    assert.equal(new Set(Object.values(inventory).flat()).size, operations);
    for (const [input, [job]] of Object.entries(smokeChildren)) {
      assert.equal(workflow.jobs[job].if, `inputs.${input}`);
    }
    if (selected.includes('vla')) assert.deepEqual(inventory['image-smoke-vla'], ['image-vla']);
  });
}

test('smoke budgets: preserve CPU/image/compose/aggregate and fuzz/kind limits', () => {
  const jobs = graph[smokePath].jobs;
  assert.equal(jobs['import-smoke']['timeout-minutes'], 10);
  for (const [input, [job]] of Object.entries(smokeChildren)) {
    assert.equal(jobs[job]['timeout-minutes'], input === 'dataviewer' ? 20 : 15);
  }
  assert.equal(jobs.outcome['timeout-minutes'], 10);
  assert.equal(graph['.github/workflows/fuzz-regression-tests.yml'].jobs['fuzz-regression']['timeout-minutes'], 20);
  assert.equal(graph['.github/workflows/gpu-offload-kind-smoke.yml'].jobs['kind-smoke']['timeout-minutes'], 20);
});

function outcomeFixture(t, { all = false, empty = false } = {}) {
  const repo = createRepository(t);
  if (!empty) writeFixture(repo.cwd, all ? '.github/workflows/fixture.yml' : 'docs/guide.md', fileContent);
  const head = repo.commit();
  const outputs = selectionOutputs({ ...repo, head, contract });
  const needs = Object.fromEntries(requiredLanes(contract, 'pr').map(lane => [lane.owners.pr, {
    result: lane.selector === 'always' || outputs[lane.selector] === 'true' ? 'success' : 'skipped',
    outputs: executionOutputs(),
  }]));
  needs.changes.outputs = outputs;
  return needs;
}

function freshEvidence(t, needs, owner = 'main') {
  const workspace = temporaryDirectory(t);
  const context = {
    runId: '123', runAttempt: '2', head: needs.changes?.outputs?.head_sha ?? 'b'.repeat(40),
    base: 'a'.repeat(40), receiptsDirectory: join(workspace, 'downloads'),
  };
  mkdirSync(context.receiptsDirectory);
  const roots = new Map();
  const artifacts = [];
  const image = `registry.example/image:stable@sha256:${'a'.repeat(64)}`;
  const inventory = [{ shard: 'image', image }];
  const writeReport = report => {
    let content;
    if (report.kind === 'junit') {
      content = '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase classname="fixture" name="passes"/></testsuite>';
    } else if (report.kind === 'nunit') {
      content = '<test-results total="1" errors="0" failures="0" not-run="0"><test-suite name="fixture"><results><test-case name="passes" executed="True" result="Success"/></results></test-suite></test-results>';
    } else if (report.kind === 'jest') {
      content = JSON.stringify({ success: true, numTotalTests: 1, numPassedTests: 1, numFailedTests: 0,
        numPendingTests: 0, numTodoTests: 0,
        testResults: [{ name: 'suite.test.js', status: 'passed', assertionResults: [{ fullName: 'passes', status: 'passed' }] }] });
    } else if (report.kind === 'sarif') {
      content = JSON.stringify({ version: '2.1.0', runs: [{ tool: { driver: { name: report.tool } }, results: [] }] });
    } else if (report.kind === 'json') {
      content = JSON.stringify(report.path === 'logs/container/manifest.json'
        ? { summary: { images_count: inventory.length, overall_passed: true }, results: inventory }
        : report.path === publicFeedsReport
          ? { filesScanned: 1, sourcesValidated: 1, allowedHosts: ['registry.npmjs.org'], violationCount: 0, violations: [] }
          : { projects_count: 1, drift_count: 0, check_passed: true, results: [{ Project: '.', Passed: true }] });
    } else {
      content = 'Native fixture operation completed.\n';
    }
    writeFixture(workspace, report.kind === 'sarif' && !report.path.endsWith('.sarif') ? `${report.path}/result.sarif` : report.path, content);
  };
  const publish = receipt => {
    receipt.tools = { node: process.version, git: 'git version 2.50.0' };
    const outputs = publishOutcome(receipt, { workspace, outputDirectory: `downloads/${receipt['artifact-name']}` });
    const entry = { receipt, path: join(outputs['artifact-path'], 'receipt.json'), directory: outputs['artifact-path'] };
    artifacts.push(entry);
    return entry;
  };
  for (const lane of visibleLanes(contract, owner).filter(lane => lane.target)) {
    if (owner === 'pr' && lane.selector !== 'always' && needs.changes.outputs[lane.selector] !== 'true') continue;
    const workflow = lane.target.replace(/\.ya?ml$/, '');
    const spec = contract.execution[workflow];
    const children = [];
    const artifactRoots = new Map();
    const expectedShards = {};
    const expectedTargets = {};
    const innerNeeds = {};
    for (const [job, metadata] of Object.entries(spec.jobs)) {
      const input = metadata.if?.match(/^inputs\.(\w+)$/)?.[1];
      const selected = !input || owner === 'main' || contract.smokeInputs[input].some(selector => needs.changes.outputs[selector] === 'true');
      const shards = metadata.discovery ? inventory.map(item => item.shard) : selected ? metadata.shards : [];
      expectedShards[job] = shards;
      innerNeeds[job] ??= { result: selected ? 'success' : 'skipped' };
      if (metadata.discovery) {
        expectedTargets[job] = Object.fromEntries(inventory.map(item => [item.shard, item.image]));
        innerNeeds[metadata.discovery.job] = { result: 'success', outputs: {
          [metadata.discovery['shards-output']]: JSON.stringify(shards),
          [metadata.discovery['targets-output']]: JSON.stringify(expectedTargets[job]),
        } };
      }
      for (const shard of shards) {
        const reports = metadata.reports.map(report => ({ ...report, path: report.path.replaceAll('{shard}', shard) }));
        reports.forEach(writeReport);
        const receipt = recordOutcome({
          workflow, job, shard, target: expectedTargets[job]?.[shard] ?? shard,
          runId: context.runId, runAttempt: context.runAttempt, sha: context.head,
          selected: true, selectionReason: 'Selected fixture operation', tools: [], workspace,
          requiredSteps: metadata['required-steps'], reports,
          steps: Object.fromEntries(metadata['required-steps'].map(id => [id, { outcome: 'success', conclusion: 'success' }])),
        }, contract);
        assert.equal(receipt['work-status'], 'success', `${workflow}/${job}: ${receipt.errors.join('; ')}`);
        const artifact = publish(receipt);
        children.push(receipt);
        artifactRoots.set(receipt, artifact.directory);
      }
    }
    let root = artifacts.find(artifact => artifact.receipt.workflow === workflow && artifact.receipt.job === spec['output-job']);
    if (spec.aggregate) {
      const receipt = aggregateOutcomes({
        workflow, job: spec['output-job'], shard: spec.aggregate.shard ?? 'default',
        runId: context.runId, runAttempt: context.runAttempt, sha: context.head,
        selected: true, selectionReason: 'All selected fixture shards', tools: [],
        expectedShards, expectedTargets, needs: innerNeeds, artifactRoots,
      }, contract, children);
      assert.equal(receipt['work-status'], 'success', `${workflow}: ${receipt.errors.join('; ')}`);
      root = publish(receipt);
    }
    roots.set(workflow, root);
    const id = String(artifacts.length);
    needs[lane.owners[owner]] ??= { result: 'success' };
    needs[lane.owners[owner]].outputs = {
      ...outcomeOutputs(root.receipt), 'artifact-id': id,
      'artifact-url': `https://github.com/microsoft/physical-ai-toolchain/actions/runs/${context.runId}/artifacts/${id}`,
    };
  }
  return { context, roots, artifacts, workspace, env: {
    CI_RECEIPTS_DIRECTORY: context.receiptsDirectory, GITHUB_RUN_ID: context.runId,
    GITHUB_RUN_ATTEMPT: context.runAttempt, HEAD_SHA: context.head, BASE_SHA: context.base, CI_CANCELLED: 'false',
  } };
}

test('outcomes: every selected and unconditional lane succeeds', t => {
  const needs = outcomeFixture(t, { all: true });
  assert.ok(Object.values(needs).every(job => job.result === 'success'));
  assert.deepEqual(evaluateChecks(needs, contract), []);
});

test('outcomes: GitHub may omit the empty first-failure output after successful publication', t => {
  const needs = outcomeFixture(t);
  delete needs.smoke.outputs['first-failure'];
  assert.deepEqual(evaluateChecks(needs, contract), []);
  delete needs.smoke.outputs['work-status'];
  assert.ok(evaluateChecks(needs, contract).some(error => error.startsWith('smoke:')));
});

test('outcomes: verified unselected lanes may legitimately skip', t => {
  const needs = outcomeFixture(t);
  assert.equal(needs.changes.outputs.training, 'false');
  assert.equal(needs['pytest-training'].result, 'skipped');
  assert.equal(needs['docusaurus-tests'].result, 'success');
  assert.deepEqual(evaluateChecks(needs, contract), []);
});

test('outcomes: selected accessibility evidence must succeed', t => {
  const needs = outcomeFixture(t, { all: true });
  needs['accessibility-evidence'].result = 'skipped';
  assert.ok(evaluateChecks(needs, contract).includes('accessibility-evidence: expected success but received skipped'));
});

test('outcomes: unselected accessibility evidence may skip', t => {
  const needs = outcomeFixture(t);
  assert.equal(needs.changes.outputs.accessibility, 'false');
  assert.equal(needs['accessibility-evidence'].result, 'skipped');
  assert.deepEqual(evaluateChecks(needs, contract), []);
});

const outcomeMutations = [
  ['missing execution evidence despite green result', needs => { delete needs['docusaurus-tests'].outputs; }, 'docusaurus-tests: expected work-status success but received missing'],
  ['selected lane reports planned skip', needs => { needs['docusaurus-tests'].outputs['work-status'] = 'planned-skip'; }, 'docusaurus-tests: expected work-status success but received planned-skip'],
  ['cancelled evidence masked by green job', needs => { needs['docusaurus-tests'].outputs['work-status'] = 'cancelled'; }, 'docusaurus-tests: expected work-status success but received cancelled'],
  ['missing expected count', needs => { delete needs.smoke.outputs['expected-count']; }, 'smoke: invalid or missing expected-count'],
  ['missing executed count', needs => { delete needs.smoke.outputs['executed-count']; }, 'smoke: invalid or missing executed-count'],
  ['partial operations', needs => { needs.smoke.outputs['executed-count'] = '1'; }, 'smoke: incomplete execution counts'],
  ['no expected work', needs => { needs.smoke.outputs['expected-count'] = '0'; needs.smoke.outputs['executed-count'] = '0'; }, 'smoke: incomplete execution counts'],
  ['unsafe integer count', needs => { needs.smoke.outputs['test-count'] = '9007199254740992'; }, 'smoke: invalid or missing test-count'],
  ['negative skipped count', needs => { needs.smoke.outputs['skipped-count'] = '-1'; }, 'smoke: invalid or missing skipped-count'],
  ['zero executed tests', needs => { needs['docusaurus-tests'].outputs['test-count'] = '0'; }, 'docusaurus-tests: no executed testcases'],
  ['missing artifact identity', needs => { delete needs.smoke.outputs['artifact-id']; }, 'smoke: missing or invalid artifact identity'],
  ['artifact URL mismatch', needs => { needs.smoke.outputs['artifact-id'] = '11'; }, 'smoke: missing or invalid artifact identity'],
  ['unsafe artifact link', needs => { needs.smoke.outputs['artifact-url'] = 'javascript:alert(1)'; }, 'smoke: missing or invalid artifact identity'],
  ['failed operation masked by green result', needs => { needs.smoke.outputs['first-failure'] = 'smoke'; }, 'smoke: first-failure contradicts successful evidence'],
  ['missing selection reasons', needs => { delete needs.changes.outputs.selection_reasons; }, 'Invalid selection reason: training'],
  ['malformed selection reasons', needs => { needs.changes.outputs.selection_reasons = '{'; }, 'Invalid selection reason: training'],
  ['non-object selection reasons', needs => { needs.changes.outputs.selection_reasons = '[]'; }, 'Invalid selection reason: training'],
  ['selected lane skips', needs => { needs['docusaurus-tests'].result = 'skipped'; }, 'docusaurus-tests: expected success but received skipped'],
  ['unconditional lane skips', needs => { needs.smoke.result = 'skipped'; }, 'smoke: expected success but received skipped'],
  ['selected lane cancelled', needs => { needs['docusaurus-tests'].result = 'cancelled'; }, 'docusaurus-tests: expected success but received cancelled'],
  ['unselected lane failed', needs => { needs['pytest-training'].result = 'failure'; }, 'pytest-training: expected success/skipped but received failure'],
  ['missing result', needs => { delete needs['docusaurus-tests'].result; }, 'docusaurus-tests: expected success but received missing'],
  ['missing required job', needs => { delete needs.smoke; }, 'smoke: expected success but received missing'],
  ['missing selector outputs', needs => { delete needs.changes.outputs; }, 'Missing verified selection evidence'],
  ['invalid comparison SHA', needs => { needs.changes.outputs.base_sha = 'HEAD'; }, 'Missing comparison SHAs'],
  ['unverified full comparison metadata on PR', needs => { needs.changes.outputs.selection_status = 'full'; }, 'Missing verified selection evidence'],
  ['malformed boolean output', needs => { needs.changes.outputs.training = true; }, 'Invalid selection output: training'],
  ['invalid comparison file count', needs => { needs.changes.outputs.file_count = '-1'; }, 'Invalid comparison file count'],
  ['verified-empty status contradicts changed-file count', needs => { needs.changes.outputs.selection_status = 'verified-empty'; }, 'Invalid comparison file count'],
  ['verified-empty metadata contradicts selected lanes', needs => {
    needs.changes.outputs.selection_status = 'verified-empty';
    needs.changes.outputs.file_count = '0';
  }, 'Nonempty selection for verified-empty comparison: docusaurus'],
];

for (const [name, mutate, diagnostic] of outcomeMutations) {
  test(`outcome mutation: rejects ${name}`, t => {
    const needs = outcomeFixture(t);
    assert.deepEqual(evaluateChecks(needs, contract), [], 'Original outcomes must be valid');
    mutate(needs);
    const errors = evaluateChecks(needs, contract);
    assert.ok(errors.includes(diagnostic), `Expected ${diagnostic}; received ${JSON.stringify(errors)}`);
  });
}

test('outcomes: a real verified-empty comparison still requires unconditional success', t => {
  const needs = outcomeFixture(t, { empty: true });
  assert.equal(needs.changes.outputs.selection_status, 'verified-empty');
  assert.equal(needs.smoke.result, 'success');
  assert.equal(needs['docusaurus-tests'].result, 'skipped');
  assert.deepEqual(evaluateChecks(needs, contract), []);
});

test('outcomes: advisory OSV and Terraform security cannot block the required aggregate', t => {
  const needs = outcomeFixture(t);
  needs['osv-scanner'] = { result: 'failure' };
  needs['terraform-security'] = { result: 'cancelled' };
  assert.deepEqual(evaluateChecks(needs, contract), []);
});

test('ms.date freshness: PR scans are advisory while weekly scans remain strict', () => {
  assert.equal(graph[prPath].jobs['msdate-freshness'].with['soft-fail'], true);
  assert.equal(graph[prPath].jobs['msdate-freshness'].with['changed-files-only'], true);
  assert.ok(graph[prPath].jobs[summaryId].needs.includes('msdate-freshness'));
  assert.equal(graph[weeklyPath].jobs['msdate-freshness'].with['soft-fail'], false);
  assert.equal(graph[weeklyPath].jobs['msdate-freshness'].with['changed-files-only'], false);
  assert.equal(graph[weeklyPath].jobs['create-stale-docs-issues'].if,
    "failure() && needs.msdate-freshness.result == 'failure'");
  assert.equal(graph['.github/workflows/msdate-freshness-check.yml'].on.workflow_call.inputs['soft-fail'].default, false);
  const candidate = structuredClone(graph);
  candidate[prPath].jobs['msdate-freshness'].with['changed-files-only'] = false;
  assert.ok(validateWorkflows(candidate, contract).some(message =>
    message.includes('msdate-freshness: advisory freshness must check changed files only')));
});

test('ms.date freshness: tolerated findings remain visible without blocking PR validation', t => {
  const needs = outcomeFixture(t);
  const { context } = freshEvidence(t, needs, 'pr');
  needs['msdate-freshness'] = {
    result: 'success',
    outputs: executionOutputs({ 'work-status': 'failure', 'first-failure': 'freshness' }),
  };
  assert.deepEqual(evaluateChecks(needs, contract), []);
  const summary = buildSummary(needs, contract, 'pr', context);
  assert.equal(summary.report.status, 'success');
  const row = summary.report.rows.find(item => item.job === 'msdate-freshness');
  assert.equal(row.classification, 'advisory');
  assert.equal(row.status, 'failure');
});

test('outcomes: all whole-step tolerated lanes remain advisory but container execution is required', t => {
  const needs = outcomeFixture(t, { all: true });
  for (const id of ['msdate-freshness', 'markdown-link-check', 'terraform-tests', 'terraform-docs-check']) needs[id] = { result: 'failure' };
  assert.deepEqual(evaluateChecks(needs, contract), []);
  needs['container-scan'].outputs['work-status'] = 'failure';
  assert.ok(evaluateChecks(needs, contract).some(error => error.startsWith('container-scan:')));
});

test('outcomes: unselected successful job requires an explicit zero-work planned-skip receipt', t => {
  const needs = outcomeFixture(t);
  needs['pytest-training'] = { result: 'success', outputs: executionOutputs({
    'work-status': 'planned-skip', 'expected-count': '0', 'executed-count': '0', 'test-count': '0',
  }) };
  assert.deepEqual(evaluateChecks(needs, contract), []);
  needs['pytest-training'].outputs['test-count'] = '2';
  assert.ok(evaluateChecks(needs, contract).includes('pytest-training: planned skip has executed testcases'));
  needs['pytest-training'].outputs['expected-count'] = '2';
  assert.ok(evaluateChecks(needs, contract).includes('pytest-training: incomplete execution counts'));
});

test('outcomes: main requires every lane without PR selection metadata', () => {
  const needs = Object.fromEntries(requiredLanes(contract, 'main').map(lane => [
    lane.owners.main, { result: 'success', outputs: executionOutputs() },
  ]));
  assert.deepEqual(evaluateChecks(needs, contract, 'main'), []);
  needs['pytest-training'].result = 'skipped';
  assert.ok(evaluateChecks(needs, contract, 'main').includes('pytest-training: expected success but received skipped'));
  assert.deepEqual(evaluateChecks(needs, contract, 'unknown'), ['Unknown validation owner']);
  assert.deepEqual(evaluateChecks([], contract), ['Missing needs object']);
});

test('summary: cancellation differs from failure and advisory results are visible', t => {
  const needs = outcomeFixture(t);
  needs['docusaurus-tests'].result = 'cancelled';
  needs['terraform-security'] = { result: 'failure', outputs: executionOutputs({ 'work-status': 'failure', 'first-failure': 'checkov' }) };
  const summary = buildSummary(needs, contract);
  assert.equal(summary.report.status, 'cancelled');
  assert.equal(summary.report.rows.find(row => row.job === 'docusaurus-tests').status, 'cancelled');
  assert.equal(summary.report.rows.find(row => row.job === 'pytest-training').status, 'planned-skip');
  assert.equal(summary.report.rows.find(row => row.job === 'terraform-security').classification, 'advisory');
  assert.ok(summary.markdown.includes('### Advisory checks'));
  assert.ok(summary.markdown.includes('[artifact](https://github.com/'));
  assert.equal(summary.report.comparison.base, needs.changes.outputs.base_sha);
  assert.equal(summary.report.tools.node, process.version);
  needs['docusaurus-tests'].result = 'failure';
  assert.equal(buildSummary(needs, contract).report.status, 'failure');
});

test('summary: cancellation before any child starts is not mislabeled as validation failure', () => {
  const needs = Object.fromEntries(visibleLanes(contract, 'pr').map(lane => [lane.owners.pr, { result: 'skipped' }]));
  assert.ok(Object.values(needs).every(job => job.result !== 'cancelled'));
  const summary = buildSummary(needs, contract, 'pr', { cancelled: true });
  assert.equal(summary.report.status, 'cancelled');
  assert.ok(summary.report.rows.every(row => row.status === 'cancelled'));
  assert.ok(summary.report.errors.includes('Workflow run was cancelled or superseded'));
  assert.ok(summary.markdown.includes('PR validation: cancelled'));
  assert.equal(buildSummary({}, contract, 'pr', { cancelled: true }).report.status, 'cancelled');
});

test('summary: explicit cancellation never permits release despite successful child receipts', t => {
  const needs = Object.fromEntries(visibleLanes(contract, 'main').map(lane => [
    lane.owners.main, { result: 'success', outputs: executionOutputs() },
  ]));
  const { context } = freshEvidence(t, needs);
  const summary = buildSummary(needs, contract, 'main', { ...context, cancelled: true });
  assert.equal(summary.report.status, 'cancelled');
  assert.ok(summary.report.rows.every(row => row.status === 'success'));
  assert.deepEqual(summary.report.errors, ['Workflow run was cancelled or superseded']);
  assert.equal(buildSummary(needs, contract, 'main', { ...context, cancelled: false }).report.status, 'success');
  assert.deepEqual(buildSummary(needs, contract, 'main', { ...context, cancelled: 'invalid' }).report.errors, ['Invalid workflow cancellation context']);
});

test('summary: verified unselected lanes retain planned-skip identity during cancellation', t => {
  const needs = outcomeFixture(t);
  needs['docusaurus-tests'].result = 'skipped';
  const summary = buildSummary(needs, contract, 'pr', { cancelled: true });
  assert.equal(summary.report.rows.find(row => row.job === 'pytest-training').status, 'planned-skip');
  assert.equal(summary.report.rows.find(row => row.job === 'docusaurus-tests').status, 'cancelled');
  assert.equal(summary.report.status, 'cancelled');
});

test('summary CLI: explicit run cancellation fails the gate and persists cancellation evidence', t => {
  const cwd = temporaryDirectory(t);
  const needs = Object.fromEntries(visibleLanes(contract, 'main').map(lane => [
    lane.owners.main, { result: 'success', outputs: executionOutputs() },
  ]));
  const evidence = freshEvidence(t, needs);
  for (const [cancelled, exitCode, status] of [['true', 1, 'cancelled'], ['false', 0, 'success'], ['invalid', 1, 'failure']]) {
    const path = join(cwd, `${cancelled}.json`);
    const result = spawnSync(process.execPath, [evaluatorPath], {
      cwd, encoding: 'utf8', env: {
        ...process.env, ...evidence.env, NEEDS_JSON: JSON.stringify(needs), CI_OWNER: 'main',
        CI_CANCELLED: cancelled, CI_SUMMARY_PATH: path,
      },
    });
    assert.equal(result.status, exitCode, result.stderr);
    assert.equal(JSON.parse(readFileSync(path, 'utf8')).status, status);
  }
});

test('summary: bounds and escapes display text and omits unsafe artifacts and arbitrary outputs', t => {
  const needs = outcomeFixture(t);
  needs.smoke.outputs['first-failure'] = '<script>|[link](javascript:bad)\n' + 'a'.repeat(400);
  needs.smoke.outputs['artifact-url'] = 'https://evil.invalid/secret';
  needs.smoke.outputs.secret = 'DO_NOT_SERIALIZE';
  const summary = buildSummary(needs, contract);
  assert.ok(!summary.markdown.includes('<script>'));
  assert.ok(summary.markdown.includes('&#60;script&#62;'));
  assert.ok(!JSON.stringify(summary.report).includes('DO_NOT_SERIALIZE'));
  assert.ok(!JSON.stringify(summary.report).includes('evil.invalid'));
  assert.equal(summary.report.rows.find(row => row.job === 'smoke').firstFailure.length, 300);
  const missing = buildSummary(null, contract, 'main', { base: 'bad', head: unknownSha });
  assert.equal(missing.report.comparison.base, '');
  assert.equal(missing.report.comparison.head, unknownSha);
  assert.equal(missing.report.rows[0].expected, null);
});

test('summary: main reports full selection and supplied comparison SHAs', t => {
  const needs = Object.fromEntries(visibleLanes(contract, 'main').map(lane => [
    lane.owners.main, { result: 'success', outputs: executionOutputs() },
  ]));
  const { context } = freshEvidence(t, needs);
  const summary = buildSummary(needs, contract, 'main', context);
  assert.equal(summary.report.status, 'success');
  assert.equal(summary.report.comparison.status, 'full');
  assert.equal(summary.report.comparison.base, 'a'.repeat(40));
  assert.ok(summary.report.rows.every(row => row.selected && row.reason === 'full-run'));
});

function mainSuccessNeeds() {
  return Object.fromEntries(visibleLanes(contract, 'main').map(lane => [
    lane.owners.main, { result: 'success', outputs: executionOutputs() },
  ]));
}

test('CodeQL contract: native producer reports satisfy every language shard', t => {
  const workspace = temporaryDirectory(t);
  const metadata = contract.execution['codeql-analysis'].jobs.analyze;
  for (const shard of metadata.shards) {
    const spec = { ...metadata.reports[0], path: metadata.reports[0].path.replaceAll('{shard}', shard) };
    const path = `${spec.path}/results.sarif`;
    writeFixture(workspace, path, JSON.stringify({
      version: '2.1.0',
      runs: [{ tool: { driver: { name: 'CodeQL' } }, invocations: [{ executionSuccessful: true }], results: [] }],
    }));
    assert.equal(spec.tool, 'CodeQL');
    assert.equal(inspectReport(workspace, spec).successful, true);
    assert.throws(() => inspectReport(workspace, { ...spec, tool: 'unrelated-scanner' }), /Wrong SARIF tool/);
  }
});

test('public dependency feeds: mandatory checker, native report upload and receipt remain gated', () => {
  const lane = contract.lanes.find(item => item.id === 'public-dependency-feeds');
  assert.equal(lane.classification, 'mandatory');
  assert.equal(lane.selector, 'always');
  const metadata = contract.execution['public-dependency-feeds'].jobs['public-dependency-feeds'];
  assert.deepEqual(metadata['required-steps'], ['check']);
  assert.deepEqual(metadata.reports, [{ path: publicFeedsReport, kind: 'json' }]);
  const steps = graph[publicFeedsPath].jobs['public-dependency-feeds'].steps;
  const check = steps.find(step => step.id === 'check');
  const upload = steps.find(step => step.uses?.startsWith('actions/upload-artifact@'));
  const producer = steps.find(step => step.id === 'outcome');
  assert.equal(check.run, './scripts/security/Test-PublicDependencyFeeds.ps1 -FailOnViolation');
  assert.equal(upload.if, 'always()');
  assert.equal(upload['continue-on-error'], undefined);
  assert.equal(upload.with.path, publicFeedsReport);
  assert.equal(upload.with['if-no-files-found'], 'error');
  assert.ok(steps.indexOf(check) < steps.indexOf(upload) && steps.indexOf(upload) < steps.indexOf(producer));
  for (const [owner, path] of [['pr', prPath], ['main', mainPath]]) {
    assert.ok(requiredLanes(contract, owner).includes(lane));
    assert.ok(graph[path].jobs[contract.orchestrators[owner].aggregate].needs.includes(lane.owners[owner]));
  }
});

for (const [name, mutate, diagnostic] of [
  ['removed checker operation', ({ job }) => { job.steps = job.steps.filter(step => step.id !== 'check'); },
    'public-dependency-feeds:public-dependency-feeds:check: required operation implementation mismatch'],
  ['checker without violation enforcement', ({ job }) => { job.steps.find(step => step.id === 'check').run = './scripts/security/Test-PublicDependencyFeeds.ps1'; },
    'public-dependency-feeds:public-dependency-feeds:check: required operation implementation mismatch'],
  ['removed native report measurement', ({ producer }) => { producer.with.reports = '[]'; },
    'public-dependency-feeds:public-dependency-feeds: required report declaration mismatch'],
  ['missing execution metadata', ({ contract }) => { delete contract.execution['public-dependency-feeds']; },
    'public-dependency-feeds: missing execution job metadata'],
  ['suppressed receipt failure', ({ producer }) => { producer.with['fail-on-error'] = 'false'; },
    'public-dependency-feeds:public-dependency-feeds: required producer cannot suppress evidence failure'],
  ['excessive budget', ({ job }) => { job['timeout-minutes'] = 30; },
    'public-dependency-feeds:public-dependency-feeds: timeout must be within the execution budget'],
  ['PR caller removed', ({ graph }) => { delete graph[prPath].jobs['public-dependency-feeds']; },
    `Missing owned job: ${prPath}:public-dependency-feeds`],
  ['PR caller soft-fail', ({ graph }) => { graph[prPath].jobs['public-dependency-feeds'].with['soft-fail'] = true; },
    `${prPath}:public-dependency-feeds: effective soft-fail policy mismatch`],
  ['PR gate omission', ({ graph }) => {
    const summary = graph[prPath].jobs[summaryId];
    summary.needs = summary.needs.filter(need => need !== 'public-dependency-feeds');
  }, `${prPath}: aggregate must include exactly all mandatory jobs`],
  ['main gate omission', ({ graph }) => {
    const summary = graph[mainPath].jobs['main-validation-summary'];
    summary.needs = summary.needs.filter(need => need !== 'public-dependency-feeds');
  }, `${mainPath}: aggregate must include exactly all mandatory jobs`],
]) {
  test(`public dependency feeds mutation: rejects ${name}`, () => {
    const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
    const job = candidate.graph[publicFeedsPath].jobs['public-dependency-feeds'];
    mutate({ ...candidate, job, producer: job.steps.find(step => step.id === 'outcome') });
    const errors = validateWorkflows(candidate.graph, candidate.contract);
    assert.ok(errors.some(error => error.includes(diagnostic)), `Expected ${diagnostic}; received ${JSON.stringify(errors)}`);
  });
}

for (const scenario of ['success', 'transient', 'exhausted', 'import-failure']) {
  test(`Pester YAML setup: ${scenario} preserves bounded retries and pinned public installation`, () => {
    const step = graph['.github/workflows/pester-tests.yml'].jobs.pester.steps.find(item => item.id === 'install-yaml');
    assert.equal(step['timeout-minutes'], 3);
    const script = `
      $ErrorActionPreference = 'Stop'
      $WarningPreference = 'SilentlyContinue'
      $script:Attempts = 0
      $script:Imports = 0
      $script:Delays = 0
      function Install-Module {
        param($Name, $RequiredVersion, $Repository, [switch]$Force, [switch]$SkipPublisherCheck, $Scope, $ErrorAction)
        if ($Name -ne 'powershell-yaml' -or $RequiredVersion -ne '0.4.12' -or
            $Repository -ne 'PSGallery' -or $Scope -ne 'CurrentUser' -or $ErrorAction -ne 'Stop') {
          throw 'Unexpected installation parameters'
        }
        $script:Attempts++
        if ('${scenario}' -eq 'exhausted' -or ('${scenario}' -eq 'transient' -and $script:Attempts -lt 3)) {
          throw 'Package failed to download'
        }
      }
      function Import-Module {
        param($Name, $RequiredVersion, $ErrorAction)
        if ($Name -ne 'powershell-yaml' -or $RequiredVersion -ne '0.4.12' -or $ErrorAction -ne 'Stop') {
          throw 'Unexpected import parameters'
        }
        $script:Imports++
        if ('${scenario}' -eq 'import-failure') { throw 'Module import failed' }
      }
      function Start-Sleep {
        param($Seconds)
        if ($Seconds -ne 5) { throw 'Unexpected retry delay' }
        $script:Delays++
      }
      $Failure = $null
      try { & { ${step.run} } } catch { $Failure = $_.Exception.Message }
      @{ Attempts = $script:Attempts; Imports = $script:Imports; Delays = $script:Delays; Failure = $Failure } |
        ConvertTo-Json -Compress
    `;
    const result = spawnSync('pwsh', ['-NoProfile', '-NonInteractive', '-Command', script], {
      cwd: root, encoding: 'utf8', timeout: 15_000,
    });
    assert.ifError(result.error);
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(JSON.parse(result.stdout), {
      Attempts: scenario === 'success' ? 1 : 3,
      Imports: scenario === 'exhausted' ? 0 : scenario === 'import-failure' ? 3 : 1,
      Delays: scenario === 'success' ? 0 : 2,
      Failure: scenario === 'exhausted' ? 'Package failed to download' :
        scenario === 'import-failure' ? 'Module import failed' : null,
    });
  });
}

test('frontmatter workflow: booleans bind to the actual script parameters without replacing scan paths', t => {
  const workspace = temporaryDirectory(t);
  const step = graph['.github/workflows/frontmatter-validation.yml'].jobs['frontmatter-validation'].steps
    .find(item => item.id === 'frontmatter');
  for (let bits = 0; bits < 8; bits++) {
    const values = {
      'changed-files-only': Boolean(bits & 1),
      'warnings-as-errors': Boolean(bits & 2),
      'enable-schema-validation': Boolean(bits & 4),
    };
    const run = step.run.replace(/\$\{\{ inputs\.([a-z-]+) \}\}/g, (_, key) => String(values[key]));
    const script = `
      $ErrorActionPreference = 'Stop'
      $tokens = $null
      $errors = $null
      $ast = [System.Management.Automation.Language.Parser]::ParseFile($env:FRONTMATTER_SOURCE, [ref]$tokens, [ref]$errors)
      if ($errors.Count -gt 0) { throw 'Cannot parse frontmatter parameters' }
      New-Item -ItemType Directory -Path scripts/linting -Force | Out-Null
      $capture = '[PSCustomObject]@{ Paths = $Paths; ChangedFilesOnly = [bool]$ChangedFilesOnly; WarningsAsErrors = [bool]$WarningsAsErrors; EnableSchemaValidation = [bool]$EnableSchemaValidation } | ConvertTo-Json -Compress'
      Set-Content -Path scripts/linting/Invoke-FrontmatterValidation.ps1 -Value ($ast.ParamBlock.Extent.Text + [Environment]::NewLine + $capture)
      ${run}
    `;
    const result = spawnSync('pwsh', ['-NoProfile', '-NonInteractive', '-Command', script], {
      cwd: workspace, encoding: 'utf8', timeout: 30_000,
      env: { ...process.env, FRONTMATTER_SOURCE: join(root, 'scripts/linting/Invoke-FrontmatterValidation.ps1') },
    });
    assert.ifError(result.error);
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(JSON.parse(result.stdout), {
      Paths: ['.'], ChangedFilesOnly: values['changed-files-only'], WarningsAsErrors: values['warnings-as-errors'],
      EnableSchemaValidation: values['enable-schema-validation'],
    });
  }
});

test('receipt gate: real main success outputs without downloaded receipts never pass', () => {
  const summary = buildSummary(mainSuccessNeeds(), contract, 'main', { runId: '123', runAttempt: '2', head: 'b'.repeat(40) });
  assert.equal(summary.report.status, 'failure');
  for (const lane of requiredLanes(contract, 'main')) {
    assert.ok(summary.report.errors.includes(`${lane.owners.main}: Missing current-attempt output receipt`));
  }
});

test('receipt gate: a complete fresh main rerun validates every native report and matches outputs', t => {
  const needs = mainSuccessNeeds();
  const evidence = freshEvidence(t, needs);
  const summary = buildSummary(needs, contract, 'main', evidence.context);
  assert.equal(summary.report.status, 'success', JSON.stringify(summary.report.errors));
  assert.deepEqual(summary.report.errors, []);
  assert.deepEqual(summary.report.warnings, []);
  assert.equal(summary.report.rows.find(row => row.job === 'smoke').expected, 12);
  assert.equal(summary.report.rows.find(row => row.job === 'container-scan').expected, 2);
  assert.ok(summary.report.tools.producers.some(producer => producer.workflow === 'codeql-analysis' && producer.shard === 'python'));
});

test('receipt gate: partial rerun cannot reuse an earlier successful job output', t => {
  const needs = mainSuccessNeeds();
  const evidence = freshEvidence(t, needs);
  rmSync(evidence.roots.get('pytest-training').directory, { recursive: true });
  assert.equal(needs['pytest-training'].result, 'success');
  assert.equal(needs['pytest-training'].outputs['work-status'], 'success');
  const summary = buildSummary(needs, contract, 'main', evidence.context);
  assert.equal(summary.report.status, 'failure');
  assert.deepEqual(summary.report.errors, ['pytest-training: Missing current-attempt output receipt']);
});

for (const [name, mutate, diagnostic] of [
  ['stale run', ({ receipt }) => { receipt['run-id'] = '122'; }, 'Stale or mismatched output receipt identity'],
  ['stale attempt', ({ receipt }) => { receipt['run-attempt'] = '1'; }, 'Stale or mismatched output receipt identity'],
  ['stale commit', ({ receipt }) => { receipt.sha = 'c'.repeat(40); }, 'Stale or mismatched output receipt identity'],
  ['wrong output shard', ({ receipt }) => { receipt.shard = 'other'; }, 'Stale or mismatched output receipt identity'],
  ['invalid schema', ({ receipt }) => { receipt.version = 2; }, 'Invalid output receipt schema'],
  ['wrong receipt mode', ({ receipt }) => { receipt.mode = 'aggregate'; }, 'Invalid output receipt schema'],
  ['wrong workflow', ({ receipt }) => { receipt.workflow = 'other-workflow'; }, 'Stale or mismatched output receipt identity'],
  ['wrong output job', ({ receipt }) => { receipt.job = 'other-job'; }, 'Missing current-attempt output receipt'],
  ['wrong artifact identity', ({ receipt }) => { receipt['artifact-name'] = 'other-artifact'; }, 'Mismatched output artifact identity'],
  ['failure hidden by green outputs', ({ receipt }) => { receipt['work-status'] = 'failure'; }, 'Output receipt did not successfully execute'],
  ['missing required operation', ({ receipt }) => { receipt.operations.pop(); }, 'Invalid or incomplete current-attempt operations'],
  ['missing required report', ({ receipt }) => { receipt.reports = []; }, 'Invalid or incomplete current-attempt operations'],
  ['contradictory receipt counts', ({ receipt }) => { receipt.counts.executed = 99; }, 'Invalid or incomplete current-attempt operations'],
  ['contradictory exposed operation counts', ({ needs }) => {
    needs['python-lint'].outputs['expected-count'] = '4';
    needs['python-lint'].outputs['executed-count'] = '4';
  }, 'Exposed outputs contradict current-attempt receipt'],
  ['contradictory exposed test counts', ({ needs }) => { needs['python-lint'].outputs['test-count'] = '2'; }, 'Exposed outputs contradict current-attempt receipt'],
  ['contradictory exposed skipped counts', ({ needs }) => { needs['python-lint'].outputs['skipped-count'] = '2'; }, 'Exposed outputs contradict current-attempt receipt'],
  ['artifact URL from a different run', ({ needs }) => {
    needs['python-lint'].outputs['artifact-url'] = needs['python-lint'].outputs['artifact-url'].replace('/runs/123/', '/runs/122/');
  }, 'Exposed artifact belongs to another run'],
]) {
  test(`receipt gate mutation: rejects ${name}`, t => {
    const needs = mainSuccessNeeds();
    const evidence = freshEvidence(t, needs);
    const root = evidence.roots.get('python-lint');
    mutate({ needs, receipt: root.receipt });
    writeFileSync(root.path, JSON.stringify(root.receipt));
    const summary = buildSummary(needs, contract, 'main', evidence.context);
    assert.equal(summary.report.status, 'failure');
    assert.ok(summary.report.errors.some(error => error.includes(diagnostic)), JSON.stringify(summary.report.errors));
  });
}

test('receipt gate: duplicate output receipts fail even with identical successful content', t => {
  const needs = mainSuccessNeeds();
  const evidence = freshEvidence(t, needs);
  const root = evidence.roots.get('python-lint');
  cpSync(root.directory, join(evidence.context.receiptsDirectory, 'duplicate-output'), { recursive: true });
  assert.ok(buildSummary(needs, contract, 'main', evidence.context).report.errors.includes('python-lint: Duplicate output receipts'));
});

test('receipt gate: malformed mandatory receipt blocks but absent or malformed advisory evidence only warns', t => {
  const needs = mainSuccessNeeds();
  const evidence = freshEvidence(t, needs);
  const advisory = evidence.roots.get('markdown-link-check');
  writeFileSync(advisory.path, '{');
  let summary = buildSummary(needs, contract, 'main', evidence.context);
  assert.equal(summary.report.status, 'success');
  assert.ok(summary.report.warnings.includes('markdown-link-check: Malformed execution receipt artifact'));
  rmSync(advisory.directory, { recursive: true });
  summary = buildSummary(needs, contract, 'main', evidence.context);
  assert.equal(summary.report.status, 'success');
  assert.ok(summary.report.warnings.includes('markdown-link-check: Missing current-attempt output receipt'));
  writeFileSync(evidence.roots.get('python-lint').path, '{');
  assert.ok(buildSummary(needs, contract, 'main', evidence.context).report.errors.includes('python-lint: Malformed execution receipt artifact'));
});

test('receipt gate: aggregate cannot hide missing or stale child artifacts behind successful root counts', t => {
  const needs = mainSuccessNeeds();
  const evidence = freshEvidence(t, needs);
  const child = evidence.artifacts.find(artifact => artifact.receipt.workflow === 'smoke-cpu' && artifact.receipt.shard === 'cpu-vla');
  child.receipt['run-attempt'] = '1';
  writeFileSync(child.path, JSON.stringify(child.receipt));
  assert.ok(buildSummary(needs, contract, 'main', evidence.context).report.errors.some(error => error.startsWith('smoke: Invalid or incomplete')));
  child.receipt['run-attempt'] = '2';
  child.receipt['first-failure'] = 'smoke';
  writeFileSync(child.path, JSON.stringify(child.receipt));
  assert.ok(buildSummary(needs, contract, 'main', evidence.context).report.errors.includes('smoke: Receipt failure identity contradicts successful execution'));
  rmSync(child.directory, { recursive: true });
  assert.ok(buildSummary(needs, contract, 'main', evidence.context).report.errors.some(error => error.startsWith('smoke: Invalid or incomplete')));
});

test('receipt gate: aggregate output counts and child declarations must match fresh raw receipts', t => {
  const needs = mainSuccessNeeds();
  const evidence = freshEvidence(t, needs);
  const root = evidence.roots.get('smoke-cpu');
  root.receipt.counts.expected = 1;
  writeFileSync(root.path, JSON.stringify(root.receipt));
  assert.ok(buildSummary(needs, contract, 'main', evidence.context).report.errors.includes('smoke: Output receipt counts contradict validated execution'));
  root.receipt.counts.expected = 12;
  root.receipt.children.pop();
  writeFileSync(root.path, JSON.stringify(root.receipt));
  assert.ok(buildSummary(needs, contract, 'main', evidence.context).report.errors.includes('smoke: Aggregate receipt contradicts validated children'));
});

test('receipt gate: downloaded raw report changes invalidate an otherwise successful receipt', t => {
  const needs = mainSuccessNeeds();
  const evidence = freshEvidence(t, needs);
  const root = evidence.roots.get('pytest-training');
  writeFileSync(join(root.directory, 'reports', 'logs', 'pytest-training-results.xml'),
    '<testsuite tests="1"><testcase name="different"/></testsuite>');
  assert.ok(buildSummary(needs, contract, 'main', evidence.context).report.errors.some(error => error.startsWith('pytest-training: Invalid or incomplete')));
});

test('receipt gate: public dependency feed violations or missing receipts cannot pass', t => {
  for (const owner of ['pr', 'main']) {
    const needs = owner === 'pr' ? outcomeFixture(t) : mainSuccessNeeds();
    const evidence = freshEvidence(t, needs, owner);
    assert.equal(buildSummary(needs, contract, owner, evidence.context).report.status, 'success');
    const root = evidence.roots.get('public-dependency-feeds');
    writeFileSync(join(root.directory, 'reports', publicFeedsReport), JSON.stringify({
      filesScanned: 1, sourcesValidated: 1, allowedHosts: ['registry.npmjs.org'], violationCount: 1,
      violations: [{ file: '.npmrc', line: 1, source: 'https://feed.example.com/', reason: 'not approved' }],
    }));
    let summary = buildSummary(needs, contract, owner, evidence.context);
    assert.equal(summary.report.status, 'failure');
    assert.ok(summary.report.errors.some(error => error.startsWith('public-dependency-feeds: Invalid or incomplete')), JSON.stringify(summary.report.errors));
    rmSync(root.directory, { recursive: true });
    summary = buildSummary(needs, contract, owner, evidence.context);
    assert.ok(summary.report.errors.includes('public-dependency-feeds: Missing current-attempt output receipt'), JSON.stringify(summary.report.errors));
  }
});

test('receipt gate: PR image expectations come from verified selection rather than aggregate claims', t => {
  const needs = outcomeFixture(t);
  const evidence = freshEvidence(t, needs, 'pr');
  assert.equal(buildSummary(needs, contract, 'pr', evidence.context).report.status, 'success');
  needs.changes.outputs.vla = 'true';
  const reasons = JSON.parse(needs.changes.outputs.selection_reasons);
  reasons.vla = 'path-or-dependency-match';
  needs.changes.outputs.selection_reasons = JSON.stringify(reasons);
  assert.ok(buildSummary(needs, contract, 'pr', evidence.context).report.errors.some(error => error.startsWith('smoke: Invalid or incomplete')));
});

test('receipt gate CLI: advisory absence warns but retained success outputs and stale attempts fail', t => {
  const needs = mainSuccessNeeds();
  const evidence = freshEvidence(t, needs);
  const output = join(evidence.workspace, 'summary.json');
  const run = overrides => {
    const result = spawnSync(process.execPath, [evaluatorPath], {
      cwd: evidence.workspace, encoding: 'utf8', env: {
        ...process.env, ...evidence.env, NEEDS_JSON: JSON.stringify(needs), CI_OWNER: 'main',
        CI_SUMMARY_PATH: output, ...overrides,
      },
    });
    return { exitCode: result.status, report: JSON.parse(readFileSync(output, 'utf8')) };
  };
  rmSync(evidence.roots.get('markdown-link-check').directory, { recursive: true });
  let result = run({});
  assert.equal(result.exitCode, 0);
  assert.ok(result.report.warnings.includes('markdown-link-check: Missing current-attempt output receipt'));
  rmSync(evidence.roots.get('pytest-training').directory, { recursive: true });
  result = run({});
  assert.equal(result.exitCode, 1);
  assert.deepEqual(result.report.errors, ['pytest-training: Missing current-attempt output receipt']);
  result = run({ GITHUB_RUN_ATTEMPT: '3' });
  assert.equal(result.exitCode, 1);
  assert.ok(result.report.errors.some(error => error.includes('Stale or mismatched output receipt identity')));
});

test('summary tools: read current attempt producer versions without copying arbitrary fields', t => {
  const cwd = temporaryDirectory(t);
  const receipt = {
    workflow: 'pytest-training', job: 'pytest-training', shard: 'default',
    'run-id': '10', 'run-attempt': '2', sha: unknownSha,
    tools: { node: 'v24.14.1', git: 'git version 2.50.0', SECRET_TOKEN: 'not-for-publication' },
    steps: { secret: 'not-for-publication' },
  };
  writeFixture(cwd, 'ci-outcome-training/receipt.json', JSON.stringify(receipt));
  const producerTools = readReceiptTools(cwd, { runId: '10', runAttempt: '2', head: unknownSha });
  assert.deepEqual(producerTools[0].versions, { node: 'v24.14.1', git: 'git version 2.50.0' });
  const needs = Object.fromEntries(visibleLanes(contract, 'main').map(lane => [lane.owners.main, { result: 'success' }]));
  const { context, roots } = freshEvidence(t, needs);
  roots.get('pytest-training').receipt.tools.SECRET_TOKEN = 'not-for-publication';
  writeFileSync(roots.get('pytest-training').path, JSON.stringify(roots.get('pytest-training').receipt));
  const summary = buildSummary(needs, contract, 'main', context);
  assert.ok(summary.markdown.includes('### Producer tool versions'));
  assert.ok(summary.markdown.includes('git version 2.50.0'));
  assert.ok(!JSON.stringify(summary).includes('not-for-publication'));
  assert.throws(() => readReceiptTools(cwd, { runId: '10', runAttempt: '3', head: unknownSha }), /Stale summary receipt/);
  receipt.job = 'bad\njob';
  writeFixture(cwd, 'ci-outcome-training/receipt.json', JSON.stringify(receipt));
  assert.throws(() => readReceiptTools(cwd, { runId: '10', runAttempt: '2', head: unknownSha }), /Invalid summary producer/);
});

test('summary tools: reject loose files and malformed receipts', t => {
  const cwd = temporaryDirectory(t);
  writeFixture(cwd, 'untrusted.txt', 'bad');
  assert.throws(() => readReceiptTools(cwd, {}), /Invalid summary artifact directory/);
  rmSync(join(cwd, 'untrusted.txt'));
  writeFixture(cwd, 'artifact/receipt.json', '{');
  assert.throws(() => readReceiptTools(cwd, {}));
});

test('receipt readers: missing, malformed, non-file and linked receipts fail closed', t => {
  const needs = mainSuccessNeeds();
  const { context, roots } = freshEvidence(t, needs);
  const { path } = roots.get('python-lint');
  const original = readFileSync(path, 'utf8');
  for (const kind of ['missing', 'malformed', 'directory', 'link']) {
    rmSync(path, { recursive: true, force: true });
    if (kind === 'malformed') writeFileSync(path, '{');
    if (kind === 'directory') mkdirSync(path);
    if (kind === 'link') {
      const target = join(dirname(path), 'link-target');
      if (process.platform === 'win32') mkdirSync(target);
      else writeFileSync(target, original);
      symlinkSync(target, path, process.platform === 'win32' ? 'junction' : 'file');
    }
    assert.throws(() => readReceiptTools(context.receiptsDirectory, context), undefined, kind);
    const summary = buildSummary(needs, contract, 'main', context);
    assert.equal(summary.report.status, 'failure', kind);
    assert.ok(summary.report.errors.some(error => error.includes('Malformed execution receipt artifact')), kind);
  }
});

test('receipt readers: reject a replaced file identity and close the opened descriptor', t => {
  const nativeStat = fs.fstatSync;
  for (const consumer of ['tools', 'gate']) {
    const needs = mainSuccessNeeds();
    const { context, roots } = freshEvidence(t, needs);
    const { path } = roots.get('python-lint');
    const identity = fs.lstatSync(path);
    let opened;
    t.mock.method(fs, 'fstatSync', fd => {
      const stats = nativeStat(fd);
      if (opened === undefined && stats.dev === identity.dev && stats.ino === identity.ino) {
        opened = fd;
        renameSync(path, `${path}.original`);
        writeFileSync(path, '{}');
      }
      return stats;
    });
    syncBuiltinESMExports();
    try {
      if (consumer === 'tools') {
        assert.throws(() => readReceiptTools(context.receiptsDirectory, context), /Invalid receipt file identity/);
      } else {
        const summary = buildSummary(needs, contract, 'main', context);
        assert.ok(summary.report.errors.some(error => error.includes('Malformed execution receipt artifact')));
      }
      assert.notEqual(opened, undefined);
      assert.throws(() => nativeStat(opened), { code: 'EBADF' });
    } finally {
      t.mock.restoreAll();
      syncBuiltinESMExports();
    }
  }
});

test('receipt readers: retain the validated descriptor after a later path replacement and close it', t => {
  const nativeLstat = fs.lstatSync;
  const nativeStat = fs.fstatSync;
  for (const consumer of ['tools', 'gate']) {
    const needs = mainSuccessNeeds();
    const { context, roots } = freshEvidence(t, needs);
    const { path } = roots.get('python-lint');
    const identity = nativeLstat(path);
    let opened;
    t.mock.method(fs, 'fstatSync', fd => {
      const stats = nativeStat(fd);
      if (opened === undefined && stats.dev === identity.dev && stats.ino === identity.ino) opened = fd;
      return stats;
    });
    t.mock.method(fs, 'lstatSync', (...args) => {
      const stats = nativeLstat(...args);
      if (args[0] === path && opened !== undefined && stats.ino === identity.ino) {
        renameSync(path, `${path}.original`);
        writeFileSync(path, '{');
      }
      return stats;
    });
    syncBuiltinESMExports();
    try {
      if (consumer === 'tools') {
        assert.ok(readReceiptTools(context.receiptsDirectory, context).some(item => item.workflow === 'python-lint'));
      } else {
        assert.equal(buildSummary(needs, contract, 'main', context).report.status, 'success');
      }
      assert.notEqual(opened, undefined);
      assert.throws(() => nativeStat(opened), { code: 'EBADF' });
    } finally {
      t.mock.restoreAll();
      syncBuiltinESMExports();
    }
  }
});

test('summary CLI: missing receipt directory fails closed and persists JSON and Markdown', t => {
  const cwd = temporaryDirectory(t);
  const needs = outcomeFixture(t);
  const evidence = freshEvidence(t, needs, 'pr');
  const result = spawnSync(process.execPath, [evaluatorPath], {
    cwd, encoding: 'utf8', env: {
      ...process.env, ...evidence.env, NEEDS_JSON: JSON.stringify(needs), CI_OWNER: 'pr',
      CI_RECEIPTS_DIRECTORY: join(cwd, 'missing'), GITHUB_STEP_SUMMARY: join(cwd, 'step-summary.md'),
    },
  });
  assert.equal(result.status, 1, result.stderr);
  const report = JSON.parse(readFileSync(join(cwd, 'logs/ci-validation-summary.json'), 'utf8'));
  assert.equal(report.status, 'failure');
  assert.ok(report.errors.some(error => error.includes('Missing current-attempt output receipt')));
  assert.ok(readFileSync(join(cwd, 'logs/ci-validation-summary.md'), 'utf8').includes('Reporting warnings'));
  assert.ok(readFileSync(join(cwd, 'step-summary.md'), 'utf8').includes('PR validation: failure'));
});

test('soft-fail policy: explicit false overrides a mutated true callee default', () => {
  const candidate = { graph: structuredClone(graph), contract: structuredClone(contract) };
  candidate.graph['.github/workflows/go-tests.yml'].on.workflow_call.inputs['soft-fail'].default = true;
  candidate.graph[prPath].jobs['go-tests'].with['soft-fail'] = false;
  candidate.graph[mainPath].jobs['go-tests'].with['soft-fail'] = false;
  assert.deepEqual(validateWorkflows(candidate.graph, candidate.contract), []);
});

test('soft-fail policy: every declared advisory exception passes unchanged', () => {
  for (const id of ['msdate-freshness', 'markdown-link-check', 'container-scan', 'terraform-security', 'terraform-tests', 'terraform-docs-check']) {
    const lane = contract.lanes.find(candidate => candidate.id === id);
    assert.ok(Object.values(lane.softFailPolicy).every(Boolean), `${id} must remain explicitly advisory`);
  }
  assert.deepEqual(validateWorkflows(graph, contract), []);
});

for (const [name, mutate, diagnostic] of [
  ['merge_group trigger removal', candidate => { delete candidate[prPath].on.merge_group; }, 'event ownership mismatch'],
  ['merge_group branch drift', candidate => { candidate[prPath].on.merge_group.branches = ['develop']; }, 'merge_group checks_requested for main'],
  ['merge_group action drift', candidate => { candidate[prPath].on.merge_group.types = ['destroyed']; }, 'merge_group checks_requested for main'],
  ['reusable workflow concurrency collision', candidate => {
    candidate[prPath].concurrency.group = '${{ github.workflow }}-${{ github.ref }}';
  }, 'isolate and supersede event refs'],
  ['moving checkout ref', candidate => { candidate[prPath].jobs.changes.steps[0].with.ref = '${{ github.ref }}'; }, 'tested SHA'],
  ['range resolver removal', candidate => {
    candidate[prPath].jobs.changes.steps = candidate[prPath].jobs.changes.steps.filter(step => step.id !== 'range');
  }, 'event-aware range resolver'],
  ['full fallback removal', candidate => {
    delete candidate[prPath].jobs.changes.steps.find(step => step.id === 'filter').env.SELECTION_MODE;
  }, 'verified resolver outputs'],
  ['unverified range input', candidate => {
    candidate[prPath].jobs.changes.steps.find(step => step.id === 'filter').env.BASE_SHA = '${{ github.event.merge_group.base_sha }}';
  }, 'verified resolver outputs'],
  ...[
    '${{ secrets.TEST_SECRET }}',
    '${{secrets.TEST_SECRET}}',
    "${{ secrets['TEST_SECRET'] }}",
    '${{ secrets["TEST_SECRET"] }}',
    "${{ format('{0}', secrets.TEST_SECRET) }}",
    "${{ format('}}', secrets.TEST_SECRET) }}",
  ].map((reference, index) => [`secret introduction form ${index + 1}`, candidate => {
    candidate[prPath].jobs.changes.steps.find(step => step.id === 'range').env.TEST_SECRET = reference;
  }, 'merge-group-reachable secret reference']),
]) {
  test(`merge queue contract: rejects ${name}`, () => {
    const candidate = structuredClone(graph);
    mutate(candidate);
    const errors = validateWorkflows(candidate, contract);
    assert.ok(errors.some(error => error.includes(diagnostic)), JSON.stringify(errors));
  });
}

test('merge queue contract: ignores secrets-like text inside expression string literals', () => {
  const candidate = structuredClone(graph);
  candidate[prPath].env = { HARMLESS_TEXT: "${{ format('secrets.TEST_SECRET') }}" };
  assert.deepEqual(validateWorkflows(candidate, contract), []);
});

test('release policy: an explicit success condition is allowed', () => {
  const candidate = structuredClone(graph);
  candidate[mainPath].jobs['release-please'].if = 'success()';
  assert.deepEqual(validateWorkflows(candidate, contract), []);
});

test('evaluator CLI: valid needs succeed and malformed or missing input fails closed', t => {
  const needs = outcomeFixture(t);
  const evidence = freshEvidence(t, needs, 'pr');
  for (const [input, status, diagnostic] of [
    [JSON.stringify(needs), 0, 'All mandatory checks match'],
    ['{', 1, 'Expected property name'],
    [undefined, 1, 'Missing needs object'],
  ]) {
    const env = { ...nodeEnvironment, ...evidence.env, CI_SUMMARY_PATH: join(temporaryDirectory(t), 'summary.json') };
    if (input === undefined) delete env.NEEDS_JSON;
    else env.NEEDS_JSON = input;
    const result = spawnSync(process.execPath, [evaluatorPath], { cwd: root, env, encoding: 'utf8' });
    assert.ifError(result.error);
    assert.equal(result.status, status, result.stderr);
    assert.ok(`${result.stdout}${result.stderr}`.includes(diagnostic));
  }
});

test('validator CLI: repository succeeds and a missing workflow directory fails closed', t => {
  const success = spawnSync(process.execPath, [validatorPath], { cwd: root, env: nodeEnvironment, encoding: 'utf8' });
  assert.ifError(success.error);
  assert.equal(success.status, 0, success.stderr);
  assert.ok(success.stdout.includes('CI workflow graph and dependency contract are valid.'));
  const failure = spawnSync(process.execPath, [validatorPath], { cwd: temporaryDirectory(t), env: nodeEnvironment, encoding: 'utf8' });
  assert.ifError(failure.error);
  assert.equal(failure.status, 1);
  assert.ok(failure.stderr.includes('.github'));
});
