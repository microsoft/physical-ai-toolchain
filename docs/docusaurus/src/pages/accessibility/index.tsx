// Copyright (c) Microsoft Corporation.
// SPDX-License-Identifier: MIT
// cspell:words VPAT

import React from 'react';
import Head from '@docusaurus/Head';
import Link from '@docusaurus/Link';
import Layout from '@theme/Layout';

import styles from './index.module.css';

const issueUrl =
  'https://github.com/microsoft/physical-ai-toolchain/issues/new?template=06-accessibility.yml';

export default function Accessibility(): React.ReactElement {
  return (
    <Layout>
      <Head>
        <title>Accessibility statement</title>
        <meta
          name="description"
          content="Accessibility statement, evidence boundaries, report access, privacy guidance, and feedback for the Physical AI Toolchain documentation site"
        />
      </Head>
      <main id="main-content" className={styles.page}>
        <header className={styles.header}>
          <p className={styles.eyebrow}>Accessibility</p>
          <h1>Accessibility statement</h1>
          <p className={styles.intro}>
            The Physical AI Toolchain documentation is intended to be usable with common
            assistive technologies and targets WCAG 2.2 Level AA.
          </p>
          <p className={styles.reviewNote}>
            This statement is a target-owned capability disclosure informed by configured
            automated and qualified review. It has not been independently audited and is not a
            conformance declaration, certification, VPAT, ACR, warranty, or legal attestation.
          </p>
        </header>

        <section className={styles.section} aria-labelledby="conformance-target-heading">
          <h2 id="conformance-target-heading">Conformance target</h2>
          <p>
            Project-owned web interfaces and their generated content target WCAG 2.2 Level AA.
            Documentation evidence covers the immutable local production build before publication.
          </p>
          <ul className={styles.factList}>
            <li><strong>Target:</strong> WCAG 2.2 Level AA</li>
            <li>
              <strong>Status:</strong> Capability statement; completed results require a current,
              revision-bound release projection
            </li>
            <li>
              <strong>Assessment currency:</strong> Dates appear only on a validated public report
              that identifies its source revision, build, scope, methods, and limitations
            </li>
            <li>
              <strong>Assessment method:</strong> Automated browser, keyboard, accessibility-tree,
              route, schema, source, and qualified-review evidence
            </li>
          </ul>
        </section>

        <section className={styles.section} aria-labelledby="evidence-heading">
          <h2 id="evidence-heading">How evidence is evaluated</h2>
          <div
            className={styles.tableWrapper}
            role="group"
            tabIndex={0}
            aria-labelledby="evidence-heading"
          >
            <table>
              <thead>
                <tr>
                  <th scope="col">Layer</th>
                  <th scope="col">What it establishes</th>
                  <th scope="col">What it does not establish</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <th scope="row">Source and deterministic checks</th>
                  <td>Lint, component semantics, route closure, content activation, and browser behavior</td>
                  <td>Qualified human judgment or complete accessibility</td>
                </tr>
                <tr>
                  <th scope="row">Assistive technology and qualified review</th>
                  <td>Spoken output, reading order, meaning, label quality, and graphic equivalence</td>
                  <td>An unconditional statement outside the reviewed build and evidence validity</td>
                </tr>
                <tr>
                  <th scope="row">Release promotion</th>
                  <td>Revision-bound evidence, retained build identity, and protected approval</td>
                  <td>Future builds, provider behavior, or evidence outside the approved scope</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p>
            <Link to="/contributing/accessibility/">
              Read the complete accessibility method and promotion policy.
            </Link>
          </p>
        </section>

        <section className={styles.section} aria-labelledby="limits-heading">
          <h2 id="limits-heading">Known limitations</h2>
          <p>
            A passing local build or automated scan does not prove real screen-reader behavior or
            complete conformance.
          </p>
          <ul>
            <li>
              Missing, stale, quarantined, conflicting, or incomplete evidence remains
              <code>CANT_TELL</code>, <code>NOT_ASSESSED</code>, or unavailable as appropriate.
            </li>
            <li>
              Manual and assistive-technology review is bounded to the journeys and methods named
              by the retained release evidence.
            </li>
            <li>
              GitHub Pages hosting, external providers, and organizational accommodation services
              remain separate ownership boundaries.
            </li>
            <li>
              A public report is available only from an approved retained release bundle. This
              statement is not generated report data.
            </li>
          </ul>
        </section>

        <section className={styles.section} aria-labelledby="features-heading">
          <h2 id="features-heading">Accessibility features</h2>
          <ul>
            <li>Keyboard navigation, visible focus, and skip-to-main access</li>
            <li>Light, dark, and system color modes with preserved non-color state cues</li>
            <li>Collapsible navigation, accessible search, and route-focus management</li>
            <li>Presentation reading view, slide notes, source links, and scoped shortcuts</li>
            <li>Reduced-motion, forced-color, narrow-screen, and text-resize support</li>
          </ul>
        </section>

        <section className={styles.feedback} aria-labelledby="feedback-heading">
          <h2 id="feedback-heading">Feedback and report</h2>
          <p>
            View the current release-bound report when approved evidence is available, or use the
            dedicated issue form to report a barrier.
          </p>
          <ul>
            <li>
              <Link to="/accessibility/report/">View the current accessibility report</Link>
            </li>
            <li>
              <Link to="/contributing/accessibility/">
                Read the accessibility method and release policy
              </Link>
            </li>
          </ul>
          <p>
            Describe the page, task, result, expected result, browser, operating system, input
            method, and assistive technology used. Do not submit credentials, private paths,
            personal data, restricted transcripts, raw screen-reader speech, or private recordings.
          </p>
          <a className={styles.action} href={issueUrl}>
            Open the accessibility issue form
          </a>
        </section>
      </main>
    </Layout>
  );
}
