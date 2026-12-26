'use strict';
// Newline-delimited JSON-RPC 2.0 over stdin/stdout. The controller is the only client.
// Requests run concurrently and are answered as they finish. Parameters are never logged.

const readline = require('node:readline');

const MAX_LINE = 16 * 1024 * 1024;

const ERR = Object.freeze({
  PARSE: -32700,
  INVALID_REQUEST: -32600,
  METHOD_NOT_FOUND: -32601,
  INVALID_PARAMS: -32602,
  INTERNAL: -32603,
  NOT_READY: -32000,   // data.state: the engine is not connected (yet or any more)
  REFUSED: -32001,     // data.refusal: a fixed refusal code; the call did nothing
  FAILED: -32002,      // data.reason: a fixed failure code; the call was attempted
});

class RpcError extends Error {
  constructor(code, message, data) {
    super(message);
    this.code = code;
    this.data = data;
  }
}

const refused = (refusal, message) => new RpcError(ERR.REFUSED, message || `refused: ${refusal}`, { refusal });
const failed = (reason, message, extra) => new RpcError(ERR.FAILED, message || reason, { reason, ...extra });
const invalid = message => new RpcError(ERR.INVALID_PARAMS, message);

class RpcServer {
  constructor({ input, output, handle, onClose, diag }) {
    this.input = input;
    this.output = output;
    this.handle = handle;
    this.onClose = onClose;
    this.diag = diag || (() => {});
    this.inflight = new Set();
  }

  start() {
    const rl = readline.createInterface({ input: this.input, crlfDelay: Infinity });
    rl.on('line', line => this._line(line));
    rl.on('close', () => this.onClose && this.onClose());
  }

  write(obj) {
    this.output.write(JSON.stringify(obj) + '\n');
  }

  notify(method, params) {
    this.write({ jsonrpc: '2.0', method, params });
  }

  _line(line) {
    if (!line.trim()) return;
    if (line.length > MAX_LINE) {
      this.write({ jsonrpc: '2.0', id: null, error: { code: ERR.INVALID_REQUEST, message: 'request too large' } });
      return;
    }
    let msg;
    try { msg = JSON.parse(line); } catch {
      this.write({ jsonrpc: '2.0', id: null, error: { code: ERR.PARSE, message: 'parse error' } });
      return;
    }
    const hasId = msg && typeof msg === 'object' && Object.prototype.hasOwnProperty.call(msg, 'id');
    const id = hasId && (typeof msg.id === 'string' || typeof msg.id === 'number' || msg.id === null) ? msg.id : null;
    if (!msg || typeof msg !== 'object' || Array.isArray(msg) || msg.jsonrpc !== '2.0' || typeof msg.method !== 'string'
      || (msg.params !== undefined && (typeof msg.params !== 'object' || msg.params === null || Array.isArray(msg.params)))) {
      this.write({ jsonrpc: '2.0', id, error: { code: ERR.INVALID_REQUEST, message: 'invalid request' } });
      return;
    }
    const run = this._run(msg.method, msg.params || {}, hasId, id);
    this.inflight.add(run);
    run.finally(() => this.inflight.delete(run));
  }

  async _run(method, params, hasId, id) {
    try {
      const result = await this.handle(method, params);
      if (hasId) this.write({ jsonrpc: '2.0', id, result: result === undefined ? {} : result });
    } catch (e) {
      if (!hasId) return;
      if (e instanceof RpcError) {
        const error = { code: e.code, message: e.message };
        if (e.data !== undefined) error.data = e.data;
        this.write({ jsonrpc: '2.0', id, error });
      } else {
        // Unexpected: say where, never what was passed in.
        this.diag(`internal error in ${method}: ${e && e.name}`);
        this.write({ jsonrpc: '2.0', id, error: { code: ERR.INTERNAL, message: 'internal error', data: { reason: 'internal_error' } } });
      }
    }
  }
}

module.exports = { RpcServer, RpcError, ERR, refused, failed, invalid };
