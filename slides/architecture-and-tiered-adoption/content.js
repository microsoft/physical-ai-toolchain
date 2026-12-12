// Copyright (c) Microsoft Corporation. Licensed under the MIT License.
(function () {
  'use strict';
  const sources = {
    readme: {
      title: 'Physical AI Toolchain README',
      url: 'https://github.com/microsoft/physical-ai-toolchain/blob/46651e30db21d085b3e157c9af8a07270f1e2b9c/README.md',
      note: 'Project purpose, lifecycle overview, default T0 path, and capability summary.'
    },
    architecture: {
      title: 'Repository Architecture',
      url: 'https://github.com/microsoft/physical-ai-toolchain/blob/46651e30db21d085b3e157c9af8a07270f1e2b9c/docs/contributing/architecture.md',
      note: 'Tier boundaries, lifecycle domains, and source-of-truth architecture.'
    },
    'tier-model': {
      title: 'Tier Model — Canonical Reference',
      url: 'https://github.com/microsoft/physical-ai-toolchain/blob/46651e30db21d085b3e157c9af8a07270f1e2b9c/docs/design/tier-model.md',
      note: 'Canonical T0-T5 IDs, names, boundaries, vocabulary, and autonomy ladder.'
    },
    'getting-started': {
      title: 'Getting Started',
      url: 'https://github.com/microsoft/physical-ai-toolchain/blob/46651e30db21d085b3e157c9af8a07270f1e2b9c/docs/getting-started/README.md',
      note: 'Default T0 on-ramp, tier picker, graduation triggers, and prerequisites.'
    },
    'architecture-image': {
      title: 'Physical AI Toolchain architecture assets',
      url: 'https://github.com/microsoft/physical-ai-toolchain/tree/46651e30db21d085b3e157c9af8a07270f1e2b9c/docs/images',
      note: 'Owned PNG and editable SVG visual references. The slide uses an HTML/CSS text-equivalent reconstruction.'
    }
  };
  const examples = {};
  const demos = {};
  function moveStep(index, action, length) {
    if (!Number.isInteger(length) || length < 1 || !Number.isInteger(index) || index < 0 || index >= length) {
      throw new Error('Invalid walkthrough state.');
    }
    if (action === 'reset') return 0;
    if (action === 'next') return Math.min(length - 1, index + 1);
    if (action === 'back') return Math.max(0, index - 1);
    throw new Error(`Unknown walkthrough action: ${action}`);
  }
  function diffStats(rows) {
    if (!Array.isArray(rows) || rows.some(row => !['add', 'remove', 'context'].includes(row.type) || typeof row.text !== 'string')) {
      throw new Error('Invalid displayed diff rows.');
    }
    return {
      added: rows.filter(row => row.type === 'add').length,
      removed: rows.filter(row => row.type === 'remove').length
    };
  }
  globalThis.DeckContent = { sources, examples, demos, moveStep, diffStats };
}());
