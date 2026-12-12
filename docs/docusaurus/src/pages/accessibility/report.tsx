// Copyright (c) Microsoft Corporation.
// SPDX-License-Identifier: MIT
// cspell:words VPAT

import React, { useEffect, useState } from 'react';
import Head from '@docusaurus/Head';
import Link from '@docusaurus/Link';
import useBaseUrl from '@docusaurus/useBaseUrl';
import Layout from '@theme/Layout';

import styles from './index.module.css';

type ReportStatus = 'PASS' | 'FAIL' | 'CANT_TELL' | 'NOT_ASSESSED' | 'INAPPLICABLE';

interface PublicAccessibilityReport {
  schemaVersion: '1.0.0';
  attestation: false;
  sourceRevision: string;
  buildDigest: string;
  evaluatedAt: string;
  validUntil: string;
  scope: {
    cadence: 'release';
    journeyIds: string[];
    limitations: string[];
  };
  status: {
    verdict: ReportStatus;
    counts: Record<ReportStatus, number>;
  };
  evidence: {
    bundleDigest: string;
    validationManifestDigest: string;
    reviewRegistryDigest: string;
  };
}

type ReportState =
  | { kind: 'checking' }
  | { kind: 'unavailable' }
  | { kind: 'complete'; report: PublicAccessibilityReport };

const STATUS_VALUES = ['PASS', 'FAIL', 'CANT_TELL', 'NOT_ASSESSED', 'INAPPLICABLE'] as const;
const issueUrl =
  'https://github.com/microsoft/physical-ai-toolchain/issues/new?template=06-accessibility.yml';

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function hasExactKeys(value: Record<string, unknown>, expected: string[]): boolean {
  const actual = Object.keys(value).sort();
  return actual.length === expected.length
    && expected.slice().sort().every((key, index) => key === actual[index]);
}

function isDigest(value: unknown, length = 64): value is string {
  return typeof value === 'string' && new RegExp(`^[0-9a-f]{${length}}$`).test(value);
}

function isTimestamp(value: unknown): value is string {
  return typeof value === 'string'
    && value.endsWith('Z')
    && Number.isFinite(Date.parse(value));
}

export function parsePublicAccessibilityReport(
  value: unknown,
  now = Date.now(),
): PublicAccessibilityReport | null {
  if (!isRecord(value) || !hasExactKeys(value, [
    'schemaVersion',
    'attestation',
    'sourceRevision',
    'buildDigest',
    'evaluatedAt',
    'validUntil',
    'scope',
    'status',
    'evidence',
  ])) return null;
  if (
    value.schemaVersion !== '1.0.0'
    || value.attestation !== false
    || !isDigest(value.sourceRevision, 40)
    || !isDigest(value.buildDigest)
    || !isTimestamp(value.evaluatedAt)
    || !isTimestamp(value.validUntil)
    || Date.parse(value.validUntil) <= now
    || Date.parse(value.evaluatedAt) > now
    || Date.parse(value.evaluatedAt) >= Date.parse(value.validUntil)
  ) return null;

  const scope = value.scope;
  if (!isRecord(scope) || !hasExactKeys(scope, ['cadence', 'journeyIds', 'limitations'])) return null;
  if (
    scope.cadence !== 'release'
    || !Array.isArray(scope.journeyIds)
    || scope.journeyIds.length === 0
    || new Set(scope.journeyIds).size !== scope.journeyIds.length
    || scope.journeyIds.some((item) => typeof item !== 'string' || !/^DCS[0-9]{2}$/.test(item))
    || !Array.isArray(scope.limitations)
    || scope.limitations.length === 0
    || scope.limitations.some((item) => typeof item !== 'string' || item.trim().length === 0)
  ) return null;

  const status = value.status;
  if (!isRecord(status) || !hasExactKeys(status, ['verdict', 'counts'])) return null;
  if (status.verdict !== 'PASS' || !isRecord(status.counts)) return null;
  const counts = status.counts;
  if (!hasExactKeys(counts, [...STATUS_VALUES])) return null;
  if (
    STATUS_VALUES.some((key) =>
      !Number.isInteger(counts[key]) || (counts[key] as number) < 0,
    )
    || STATUS_VALUES.reduce((total, key) => total + (counts[key] as number), 0) === 0
    || counts.FAIL !== 0
    || counts.CANT_TELL !== 0
    || counts.NOT_ASSESSED !== 0
  ) return null;

  const evidence = value.evidence;
  if (!isRecord(evidence) || !hasExactKeys(evidence, [
    'bundleDigest',
    'validationManifestDigest',
    'reviewRegistryDigest',
  ])) return null;
  if (
    !isDigest(evidence.bundleDigest)
    || !isDigest(evidence.validationManifestDigest)
    || !isDigest(evidence.reviewRegistryDigest)
  ) return null;

  return value as unknown as PublicAccessibilityReport;
}

export default function AccessibilityReport(): React.ReactElement {
  const reportUrl = useBaseUrl('/accessibility-report.json');
  const [state, setState] = useState<ReportState>({ kind: 'checking' });

  useEffect(() => {
    const controller = new AbortController();
    void fetch(reportUrl, {
      cache: 'no-store',
      headers: { Accept: 'application/json' },
      signal: controller.signal,
    })
      .then(async (response) => {
        if (!response.ok) {
          setState({ kind: 'unavailable' });
          return;
        }
        const report = parsePublicAccessibilityReport(await response.json());
        setState(report ? { kind: 'complete', report } : { kind: 'unavailable' });
      })
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        console.error('Accessibility report could not be loaded.', error);
        setState({ kind: 'unavailable' });
      });
    return () => controller.abort();
  }, [reportUrl]);

  return (
    <Layout>
      <Head>
        <title>Accessibility report</title>
        <meta
          name="description"
          content="Current release-bound accessibility evidence for the Physical AI Toolchain documentation site"
        />
      </Head>
      <main id="main-content" className={styles.page}>
        <header className={styles.header}>
          <p className={styles.eyebrow}>Accessibility</p>
          <h1>Accessibility report</h1>
          <p className={styles.intro}>
            This page publishes only a current, release-approved evidence projection for the
            Physical AI Toolchain documentation build.
          </p>
          <p className={styles.reviewNote}>
            A passing release evidence status is not a conformance declaration, certification,
            VPAT, ACR, warranty, or legal attestation.
          </p>
        </header>

        {state.kind === 'checking' && (
          <section className={styles.statusPanel} aria-live="polite" aria-labelledby="checking-heading">
            <h2 id="checking-heading">Checking report availability</h2>
            <p>Looking for a current release-approved report.</p>
          </section>
        )}

        {state.kind === 'unavailable' && (
          <section className={styles.statusPanel} aria-labelledby="report-unavailable-heading">
            <h2 id="report-unavailable-heading">Approved report unavailable</h2>
            <p>
              No complete, current, release-approved report is available for this deployment.
              Missing, stale, malformed, expired, or inconsistent report data fails closed and is
              not shown as a pass.
            </p>
            <p>
              <Link to="/accessibility/">Read the accessibility statement</Link> for the
              accessibility target, method, limits, and feedback path.
            </p>
          </section>
        )}

        {state.kind === 'complete' && (
          <>
            <section className={styles.section} aria-labelledby="report-info-heading">
              <h2 id="report-info-heading">Report information</h2>
              <dl className={styles.definitionList}>
                <div>
                  <dt>Product</dt>
                  <dd>Physical AI Toolchain documentation site</dd>
                </div>
                <div>
                  <dt>Target</dt>
                  <dd>WCAG 2.2 Level AA</dd>
                </div>
                <div>
                  <dt>Evaluated at</dt>
                  <dd><time dateTime={state.report.evaluatedAt}>{state.report.evaluatedAt}</time></dd>
                </div>
                <div>
                  <dt>Valid until</dt>
                  <dd><time dateTime={state.report.validUntil}>{state.report.validUntil}</time></dd>
                </div>
                <div>
                  <dt>Report format</dt>
                  <dd>Public release evidence projection, schema {state.report.schemaVersion}</dd>
                </div>
              </dl>
            </section>

            <section className={styles.section} aria-labelledby="scope-heading">
              <h2 id="scope-heading">Standards and scope</h2>
              <p>
                The report covers the retained production documentation build and the reviewed
                Docusaurus journey scope. It does not extend to future builds or provider behavior.
              </p>
              <p><strong>Journeys:</strong> {state.report.scope.journeyIds.join(', ')}</p>
            </section>

            <section className={styles.section} aria-labelledby="status-heading">
              <h2 id="status-heading">Release evidence status</h2>
              <div className={styles.tableWrapper} tabIndex={0} role="group" aria-labelledby="status-heading">
                <table>
                  <thead>
                    <tr>
                      <th scope="col">Field</th>
                      <th scope="col">Value</th>
                      <th scope="col">Meaning</th>
                    </tr>
                  </thead>
                  <tbody>
                    <tr>
                      <th scope="row">Overall</th>
                      <td>{state.report.status.verdict}</td>
                      <td>The retained release evidence pipeline completed without unresolved cells.</td>
                    </tr>
                    {STATUS_VALUES.map((status) => (
                      <tr key={status}>
                        <th scope="row">{status}</th>
                        <td>{state.report.status.counts[status]}</td>
                        <td>Current evidence cells in this result class.</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>

            <section className={styles.section} aria-labelledby="report-limits-heading">
              <h2 id="report-limits-heading">Known limitations</h2>
              <ul>
                {state.report.scope.limitations.map((limitation) => (
                  <li key={limitation}>{limitation}</li>
                ))}
              </ul>
            </section>

            <section className={styles.section} aria-labelledby="identity-heading">
              <h2 id="identity-heading">Evidence identity</h2>
              <dl className={styles.definitionList}>
                <div>
                  <dt>Source revision</dt>
                  <dd><code>{state.report.sourceRevision}</code></dd>
                </div>
                <div>
                  <dt>Build digest</dt>
                  <dd><code>{state.report.buildDigest}</code></dd>
                </div>
                <div>
                  <dt>Evidence bundle digest</dt>
                  <dd><code>{state.report.evidence.bundleDigest}</code></dd>
                </div>
                <div>
                  <dt>Validation manifest digest</dt>
                  <dd><code>{state.report.evidence.validationManifestDigest}</code></dd>
                </div>
                <div>
                  <dt>Review registry digest</dt>
                  <dd><code>{state.report.evidence.reviewRegistryDigest}</code></dd>
                </div>
              </dl>
            </section>
          </>
        )}

        <section className={styles.section} aria-labelledby="report-feedback-heading">
          <h2 id="report-feedback-heading">Feedback and remediation</h2>
          <ul>
            <li><Link to="/accessibility/">View the accessibility statement</Link></li>
            <li><a href={issueUrl}>Report an accessibility barrier</a></li>
          </ul>
        </section>
      </main>
    </Layout>
  );
}
