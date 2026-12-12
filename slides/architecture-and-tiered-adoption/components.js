// Copyright (c) Microsoft Corporation. Licensed under the MIT License.
(function () {
  'use strict';
  function element(tag, className = '', text) {
    const node = document.createElement(tag);
    node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function renderExample(example) {
    if (!example || typeof example.body !== 'string') throw new Error('Missing static example body.');
    const panel = element('article', 'panel');
    panel.append(element('h3', '', example.title || 'Source example'));
    panel.append(element('p', '', example.body));
    return panel;
  }
  globalThis.DeckComponents = { element, renderExample };
}());
