#!/usr/bin/env node
'use strict';
// OM Browser engine. Spawned by the OM Browser controller; speaks newline-delimited JSON-RPC 2.0
// on stdin/stdout, writes diagnostics (never secrets) to stderr. See README.md.
//
//   node engine.js [--modules DIR]       DIR (or OM_BROWSER_ENGINE_MODULES): where npm ci installed
//                                        @playwright/mcp; the node_modules folder or its parent.
// Exit codes: 0 after engine.shutdown or when stdin closes (both only disconnect), 1 internal
// error, 2 bad usage, 3 the CDP connection was lost (the controller restarts the engine).

const redact = require('./lib/redact');
const env = require('./lib/env');
const { RpcServer, RpcError, ERR } = require('./lib/rpc');
const { Engine, EXIT } = require('./lib/engine');

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--modules' && argv[i + 1]) out.modules = argv[++i];
    else if (argv[i].startsWith('--modules=')) out.modules = argv[i].slice('--modules='.length);
    else { process.stderr.write(`om-browser-engine: unknown argument ${JSON.stringify(argv[i])}\n`); process.exit(EXIT.USAGE); }
  }
  return out;
}

function main() {
  const args = parseArgs(process.argv.slice(2));
  env.sanitize();
  redact.guardStream(process.stdout);
  redact.guardStream(process.stderr);
  const diag = msg => process.stderr.write(`[om-browser-engine] ${msg}\n`);

  let exiting = false;
  const exit = code => {
    if (exiting) return;
    exiting = true;
    process.stdout.write('', () => process.exit(code));
    setTimeout(() => process.exit(code), 2000).unref();
  };

  let rpc;
  const engine = new Engine({ notify: (m, p) => rpc.notify(m, p), diag, modulesDir: args.modules, exit });
  const methods = engine.methods();

  rpc = new RpcServer({
    input: process.stdin,
    output: process.stdout,
    diag,
    handle: async (method, params) => {
      const fn = methods[method];
      if (!fn) throw new RpcError(ERR.METHOD_NOT_FOUND, 'method not found');
      const result = await fn(params);
      if (method === 'engine.shutdown') setImmediate(() => exit(EXIT.OK));
      return result;
    },
    onClose: async () => {
      // The controller went away: disconnect the same way engine.shutdown does.
      await Promise.race([Promise.allSettled([...rpc.inflight]), new Promise(r => setTimeout(r, 5000))]);
      await engine.shutdown().catch(() => {});
      exit(EXIT.OK);
    },
  });

  process.on('unhandledRejection', e => diag(`unhandled rejection: ${e && e.name}: ${String(e && e.message).split('\n')[0]}`));
  process.on('uncaughtException', e => { diag(`fatal: ${e && e.name}: ${String(e && e.message).split('\n')[0]}`); exit(EXIT.FATAL); });
  process.on('SIGTERM', () => { engine.shutdown().catch(() => {}).finally(() => exit(EXIT.OK)); });
  rpc.start();
}

main();
