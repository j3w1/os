'use strict';
// `node --test kit/browser/extension/test` resolves this folder as a module and runs this file, which
// loads every *.test.js beside it. These are pure-logic tests; the live browser test is
// tests/test_browser_native.py (OM_LIVE_TESTS=1).

const fs = require('node:fs');
const path = require('node:path');

for (const name of fs.readdirSync(__dirname).filter((n) => n.endsWith('.test.js')).sort()) require(path.join(__dirname, name));
