// Copyright (c) Microsoft Corporation.
// SPDX-License-Identifier: MIT
// Adapted from microsoft/hve-core docs/docusaurus/src/pages/slides.tsx as of commit d059ef41abdd1364a717014a544e9b65ef6bb944

import React from 'react';
import Head from '@docusaurus/Head';
import useBaseUrl from '@docusaurus/useBaseUrl';
import useDocusaurusContext from '@docusaurus/useDocusaurusContext';
import Layout from '@theme/Layout';

import labelData from '../data/labelRegistry.cjs';
import styles from './slides.module.css';

type SlideDeck = {
  slug: string;
  title: string;
  description: string;
  publicationStatus: 'repository-documentation';
  sourceRevision: string;
  sourceDigest: string;
  bundleDigest: string;
};

function isSlideDeck(value: unknown): value is SlideDeck {
  return typeof value === 'object'
    && value !== null
    && 'slug' in value
    && typeof value.slug === 'string'
    && /^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/.test(value.slug)
    && 'title' in value
    && typeof value.title === 'string'
    && value.title.trim().length > 0
    && 'description' in value
    && typeof value.description === 'string'
    && value.description.trim().length > 0
    && 'publicationStatus' in value
    && value.publicationStatus === 'repository-documentation'
    && 'sourceRevision' in value
    && typeof value.sourceRevision === 'string'
    && /^[0-9a-f]{40}$/.test(value.sourceRevision)
    && 'sourceDigest' in value
    && typeof value.sourceDigest === 'string'
    && /^[0-9a-f]{64}$/.test(value.sourceDigest)
    && 'bundleDigest' in value
    && typeof value.bundleDigest === 'string'
    && /^[0-9a-f]{64}$/.test(value.bundleDigest);
}

function SlideLinks({
  slug,
  title,
  description,
  sourceRevision,
  sourceDigest,
  bundleDigest,
}: SlideDeck): React.ReactElement {
  const href = useBaseUrl(`/slides/${slug}.html`);
  return (
    <li className={styles.deck}>
      <h2>{title}</h2>
      <p>{description}</p>
      <div className={styles.actions}>
        <a className={styles.open} href={href}>Open {title}</a>
        <a href={href} download>Download {title} (HTML)</a>
      </div>
      <details className={styles.identity}>
        <summary>Publication details</summary>
        <dl>
          <div><dt>Deck ID</dt><dd><code>{slug}</code></dd></div>
          <div><dt>Publication</dt><dd>Repository documentation</dd></div>
          <div><dt>Source revision</dt><dd><code>{sourceRevision}</code></dd></div>
          <div><dt>Source digest</dt><dd><code>{sourceDigest}</code></dd></div>
          <div><dt>Bundle digest</dt><dd><code>{bundleDigest}</code></dd></div>
        </dl>
      </details>
    </li>
  );
}

export default function SlidesPage(): React.ReactElement {
  const { siteConfig } = useDocusaurusContext();
  const decks = siteConfig.customFields?.slideDecks;
  if (!Array.isArray(decks) || !decks.every(isSlideDeck)) {
    throw new Error('The presentation catalog is missing or invalid. Rebuild the documentation site.');
  }

  return (
    <Layout>
      <Head>
        <title>{labelData.labelRegistry.presentations}</title>
        <meta
          name="description"
          content="Browse and download accessible standalone Physical AI Toolchain presentations."
        />
      </Head>
      <main className={styles.page}>
        <header className={styles.header}>
          <p className={styles.eyebrow}>Physical AI Toolchain documentation</p>
          <h1>{labelData.labelRegistry.presentations}</h1>
          <p className={styles.intro}>
            Open a presentation in the browser or download its self-contained HTML file for
            offline use. Each deck keeps slide notes and source links in the file.
          </p>
        </header>
        <section className={styles.section} aria-labelledby="available-presentations-heading">
          <h2 id="available-presentations-heading">Available presentations</h2>
          {decks.length > 0 ? (
            <ul className={styles.catalog}>
              {decks.map((deck) => <SlideLinks key={deck.slug} {...deck} />)}
            </ul>
          ) : (
            <p>No presentations have been published yet.</p>
          )}
        </section>
      </main>
    </Layout>
  );
}
