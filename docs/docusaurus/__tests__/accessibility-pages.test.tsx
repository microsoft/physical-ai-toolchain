// Copyright (c) Microsoft Corporation.
// SPDX-License-Identifier: MIT

import React, { type ReactNode } from 'react';
import { render, screen } from '@testing-library/react';
import { axe } from 'jest-axe';

const mockDecks = [
  {
    slug: 'architecture-and-tiered-adoption',
    title: 'Physical AI Toolchain: Architecture and Tiered Adoption',
    description: 'A target-owned, static architecture presentation.',
    publicationStatus: 'repository-documentation',
    sourceRevision: 'a'.repeat(40),
    sourceDigest: 'b'.repeat(64),
    bundleDigest: 'c'.repeat(64),
  },
];

jest.mock('@docusaurus/Head', () => ({
  __esModule: true,
  default: ({ children }: { children?: ReactNode }) => <>{children}</>,
}), { virtual: true });

jest.mock('@docusaurus/useDocusaurusContext', () => ({
  __esModule: true,
  default: () => ({
    siteConfig: {
      customFields: {
        slideDecks: mockDecks,
      },
    },
  }),
}), { virtual: true });

import Accessibility from '../src/pages/accessibility';
import AccessibilityReport, { parsePublicAccessibilityReport } from '../src/pages/accessibility/report';
import SlidesPage from '../src/pages/slides';

const fetchMock = jest.fn();

beforeEach(() => {
  fetchMock.mockReset();
  Object.defineProperty(globalThis, 'fetch', {
    configurable: true,
    writable: true,
    value: fetchMock,
  });
});

describe('Accessibility hub', () => {
  test('presents one named main and explicit evidence boundaries', () => {
    render(<Accessibility />);

    expect(screen.getAllByRole('main')).toHaveLength(1);
    expect(screen.getByRole('heading', { level: 1, name: 'Accessibility statement' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Conformance target' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'How evidence is evaluated' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Known limitations' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Feedback and report' })).toBeInTheDocument();
    expect(screen.getByText(/not a conformance declaration, certification, VPAT, ACR/))
      .toBeInTheDocument();
  });

  test('links policy and sanitized feedback without unsupported status claims', () => {
    const { container } = render(<Accessibility />);

    expect(screen.getByRole('link', { name: 'Read the complete accessibility method and promotion policy.' }))
      .toHaveAttribute('href', '/contributing/accessibility/');
    expect(screen.getByRole('link', { name: 'Open the accessibility issue form' })).toHaveAttribute(
      'href',
      'https://github.com/microsoft/physical-ai-toolchain/issues/new?template=06-accessibility.yml',
    );
    expect(screen.getByRole('link', { name: 'View the current accessibility report' }))
      .toHaveAttribute('href', '/accessibility/report/');
    expect(container).toHaveTextContent('Do not submit credentials, private paths, personal data');
    expect(container).not.toHaveTextContent(/Partially Supports|fully conforms|certified/i);
  });

  test('has no detectable accessibility violations', async () => {
    const { container } = render(<Accessibility />);
    expect(await axe(container)).toHaveNoViolations();
  });
});

describe('Accessibility report', () => {
  const completeReport = {
    schemaVersion: '1.0.0',
    attestation: false,
    sourceRevision: 'a'.repeat(40),
    buildDigest: 'b'.repeat(64),
    evaluatedAt: '2026-12-10T00:00:00Z',
    validUntil: '2999-12-10T00:00:00Z',
    scope: {
      cadence: 'release',
      journeyIds: ['DCS01', 'DCS02', 'DCS14'],
      limitations: ['Automated checks do not decide every accessibility success criterion.'],
    },
    status: {
      verdict: 'PASS',
      counts: {
        PASS: 190,
        FAIL: 0,
        CANT_TELL: 0,
        NOT_ASSESSED: 0,
        INAPPLICABLE: 0,
      },
    },
    evidence: {
      bundleDigest: 'c'.repeat(64),
      validationManifestDigest: 'd'.repeat(64),
      reviewRegistryDigest: 'e'.repeat(64),
    },
  };

  test('renders an unavailable state when no approved payload exists', async () => {
    fetchMock.mockResolvedValue({ ok: false } as Response);

    render(<AccessibilityReport />);

    expect(await screen.findByRole('heading', { name: 'Approved report unavailable' })).toBeInTheDocument();
    expect(screen.getByText(/fails closed/)).toBeInTheDocument();
  });

  test('rejects stale, malformed, or extra-field payloads', () => {
    expect(parsePublicAccessibilityReport({
      ...completeReport,
      validUntil: '2000-01-01T00:00:00Z',
    })).toBeNull();
    expect(parsePublicAccessibilityReport({
      ...completeReport,
      reviewerIdentity: 'private',
    })).toBeNull();
    expect(parsePublicAccessibilityReport({
      ...completeReport,
      status: {
        ...completeReport.status,
        verdict: 'PARTIALLY_SUPPORTS',
      },
    })).toBeNull();
    expect(parsePublicAccessibilityReport({
      ...completeReport,
      status: {
        ...completeReport.status,
        counts: {
          PASS: 0,
          FAIL: 0,
          CANT_TELL: 0,
          NOT_ASSESSED: 0,
          INAPPLICABLE: 0,
        },
      },
    })).toBeNull();
  });

  test('renders verified report identity and non-attestation meaning', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => completeReport,
    } as Response);

    const { container } = render(<AccessibilityReport />);

    expect(await screen.findByRole('heading', { name: 'Report information' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Release evidence status' })).toBeInTheDocument();
    expect(screen.getByText('a'.repeat(40))).toBeInTheDocument();
    expect(container).toHaveTextContent('not a conformance declaration');
    expect(container).not.toHaveTextContent('Partially Supports');
    expect(await axe(container)).toHaveNoViolations();
  });

  test('renders unavailable for a zero-cell passing projection', async () => {
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({
        ...completeReport,
        status: {
          verdict: 'PASS',
          counts: {
            PASS: 0,
            FAIL: 0,
            CANT_TELL: 0,
            NOT_ASSESSED: 0,
            INAPPLICABLE: 0,
          },
        },
      }),
    } as Response);

    render(<AccessibilityReport />);

    expect(await screen.findByRole('heading', { name: 'Approved report unavailable' })).toBeInTheDocument();
  });
});

describe('Presentations gallery', () => {
  test('lists the approved deck with open and download links', () => {
    render(<SlidesPage />);

    expect(screen.getByRole('heading', { level: 1, name: 'Presentations' })).toBeInTheDocument();
    expect(screen.getByRole('heading', {
      level: 2,
      name: 'Physical AI Toolchain: Architecture and Tiered Adoption',
    })).toBeInTheDocument();
    expect(screen.getByRole('link', {
      name: 'Open Physical AI Toolchain: Architecture and Tiered Adoption',
    })).toHaveAttribute('href', '/slides/architecture-and-tiered-adoption.html');
    expect(screen.getByRole('link', {
      name: 'Download Physical AI Toolchain: Architecture and Tiered Adoption (HTML)',
    })).toHaveAttribute('download');
  });

  test('has no detectable accessibility violations', async () => {
    const { container } = render(<SlidesPage />);
    expect(await axe(container)).toHaveNoViolations();
  });
});
