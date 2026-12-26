'use strict';
// Embedded Playwright MCP: one MCP server per controller-side client session, each created with
// @playwright/mcp's createConnection(config, contextGetter) and bound to the one shared default
// context of the engine's single CDP connection. Messages travel through an in-process transport;
// the engine filters tools/list and refuses tools/call for tools that are not allowed.

const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const redact = require('./redact');
const { refused, failed, invalid } = require('./rpc');
const { FORBIDDEN_MCP_TOOLS } = require('./policy');

// Tools whose effect lets later page content end up in a recording, trace or video. While one of
// them is running, page.fill_secret refuses (capture_active).
const CAPTURE_START = { browser_start_tracing: 'tracing', browser_start_recording: 'recording', browser_start_video: 'video' };
const CAPTURE_STOP = { browser_stop_tracing: 'tracing', browser_stop_recording: 'recording', browser_stop_video: 'video' };

class InProcessTransport {
  constructor(onUnsolicited) {
    this.pending = new Map();
    this.onUnsolicited = onUnsolicited;
  }
  async start() {}
  async send(message) {
    const isResponse = message && message.id !== undefined && message.method === undefined;
    if (isResponse && this.pending.has(message.id)) {
      const resolve = this.pending.get(message.id);
      this.pending.delete(message.id);
      resolve(message);
      return;
    }
    // Server-to-client requests and notifications go to the controller as event.mcp.
    this.onUnsolicited(message);
  }
  async close() {
    for (const resolve of this.pending.values()) resolve(null);
    this.pending.clear();
    if (this.onclose) this.onclose();
  }
  deliver(message) {
    if (this.onmessage) this.onmessage(message);
  }
  request(message) {
    if (this.pending.has(message.id)) throw refused('duplicate_request_id');
    return new Promise(resolve => { this.pending.set(message.id, resolve); this.deliver(message); });
  }
}

function toolAllowed(name, allowed) {
  if (FORBIDDEN_MCP_TOOLS.has(name)) return false;
  return allowed.has('*') || allowed.has(name);
}

function capabilitiesFor(allowed, browserTools, explicit) {
  if (Array.isArray(explicit)) return explicit;
  const caps = new Set();
  for (const tool of browserTools || []) {
    const cap = tool.capability;
    if (!cap || cap.startsWith('core')) continue;
    if (allowed.has(tool.schema && tool.schema.name)) caps.add(cap);
  }
  return [...caps];
}

class McpSessions {
  constructor({ mcp, coreBundle, getContext, outputDir, allowedTools, capabilities, notify, diag }) {
    this.mcp = mcp;
    this.getContext = getContext;
    this.outputDir = outputDir;
    this.allowed = new Set(allowedTools);
    this.capabilities = capabilitiesFor(this.allowed, coreBundle && coreBundle.tools && coreBundle.tools.browserTools, capabilities);
    this.notify = notify;
    this.diag = diag;
    this.sessions = new Map();
    // Called once at engine creation, before any session can exist. A crash loses the export set;
    // all previous MCP session artifacts are stale, so remove their private output folders.
    for (const entry of fs.readdirSync(outputDir, { withFileTypes: true })) {
      if (/^[a-f0-9]{16}$/.test(entry.name))
        fs.rmSync(path.join(outputDir, entry.name), { recursive: true, force: true });
    }
  }

  _session(name) {
    if (typeof name !== 'string' || !name) throw invalid('session must be a non-empty string');
    const s = this.sessions.get(name);
    if (!s) throw refused('unknown_session');
    return s;
  }

  async open({ session, allowed_tools: narrow }) {
    if (typeof session !== 'string' || !session || session.length > 200) throw invalid('session must be a non-empty string (at most 200 characters)');
    if (this.sessions.has(session)) throw refused('session_exists');
    if (narrow !== undefined && (!Array.isArray(narrow) || narrow.some(t => typeof t !== 'string'))) throw invalid('allowed_tools must be a list of names');
    let allowed = this.allowed;
    if (narrow) allowed = new Set(narrow.filter(t => this.allowed.has('*') || this.allowed.has(t)));
    const dirName = crypto.createHash('sha256').update(session).digest('hex').slice(0, 16);
    const config = {
      browser: { isolated: false },
      capabilities: this.capabilities,
      allowUnrestrictedFileAccess: true, // File navigation uses checked copies; EVERY caller filename is confined below.
      outputDir: path.join(this.outputDir, dirName),
    };
    const entry = { name: session, allowed, capture: new Set(), exports: new Map(), binary: new Set(), closed: false,
      server: null, transport: null, outputDir: config.outputDir };
    entry.transport = new InProcessTransport(message => this.notify('event.mcp', { session, message }));
    try {
      entry.server = await this.mcp.createConnection(config, async () => this.getContext());
      await entry.server.connect(entry.transport);
    } catch (e) {
      this.diag(`mcp.open failed: ${e && e.message}`);
      throw failed('mcp_open_failed', 'could not create the MCP server');
    }
    this.sessions.set(session, entry);
    return { session, output_dir: config.outputDir, tools_allowed: allowed.has('*') ? ['*'] : [...allowed].filter(t => !FORBIDDEN_MCP_TOOLS.has(t)) };
  }

  async message({ session, message }) {
    const s = this._session(session);
    if (!message || typeof message !== 'object' || Array.isArray(message) || message.jsonrpc !== '2.0')
      throw invalid('message must be one JSON-RPC 2.0 object');
    const isRequest = typeof message.method === 'string' && message.id !== undefined && message.id !== null;
    if (message.method === 'tools/call' && isRequest) {
      const name = message.params && message.params.name;
      if (typeof name !== 'string' || !toolAllowed(name, s.allowed)) {
        return { response: { jsonrpc: '2.0', id: message.id, error: { code: -32602, message: 'tool not allowed', data: { refusal: 'tool_not_allowed', tool: typeof name === 'string' ? name.slice(0, 100) : null } } } };
      }
    }
    // The navigation option also disables upstream filename confinement. Replace it for EVERY tool:
    // one new direct child of this private output folder, never state, uploads, extensions or evidence.
    let outputFile;
    const isExport = message.method === 'tools/call' && message.params?.name === 'browser_storage_state';
    if (message.method === 'tools/call' && isRequest && (isExport || message.params.arguments?.filename !== undefined)) {
      const args = message.params.arguments || {};
      const filename = args.filename === undefined ? `storage-state-${crypto.randomUUID()}.json` : args.filename;
      const name = typeof filename === 'string' ? path.basename(filename) : '';
      if (!/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,120}$/.test(name) ||
          (filename !== name && (isExport || filename !== path.join(s.outputDir, name))) ||
          (isExport && !name.endsWith('.json')))
        throw refused('export_path', 'outputs use a new direct child of the private session output directory');
      fs.mkdirSync(s.outputDir, { recursive: true, mode: 0o700 });
      if (fs.realpathSync(s.outputDir) !== s.outputDir) throw refused('export_path');
      fs.chmodSync(s.outputDir, 0o700);
      outputFile = path.join(s.outputDir, name);
      try { fs.closeSync(fs.openSync(outputFile, fs.constants.O_WRONLY | fs.constants.O_CREAT |
        fs.constants.O_EXCL | fs.constants.O_NOFOLLOW, 0o600)); }
      catch { throw refused('export_path', 'outputs never replace an existing file'); }
      if (isExport) s.exports.set(outputFile, message.id);
      if (['browser_take_screenshot', 'browser_pdf_save'].includes(message.params.name)) s.binary.add(outputFile);
      message = { ...message, params: { ...message.params, arguments: { ...args, filename: outputFile } } };
    }
    // A trace or recording started now would capture a value the engine filled into a page.
    if (message.method === 'tools/call' && isRequest && CAPTURE_START[message.params.name] && redact.count() > 0) {
      return { response: { jsonrpc: '2.0', id: message.id, error: { code: -32602, message: 'a filled credential may still be in a page', data: { refusal: 'secret_in_page', tool: message.params.name } } } };
    }
    if (!isRequest) {
      // A notification, or the controller's answer to a server-to-client request.
      s.transport.deliver(message);
      return { response: null };
    }
    const started = Date.now();
    let response;
    try { response = await s.transport.request(message); }
    catch (e) {
      if (outputFile) { fs.rmSync(outputFile, { force: true }); s.binary.delete(outputFile); }
      throw e;
    }
    if (outputFile && (s.closed || !response || response.error || response.result?.isError)) {
      fs.rmSync(outputFile, { force: true });
      s.exports.delete(outputFile);
      s.binary.delete(outputFile);
    }
    if (!response) throw failed('session_closed', 'the MCP session closed before it answered');
    if (redact.count() > 0) this._scrubFiles(s.outputDir, started, s.binary);
    if (message.method === 'tools/list' && response.result && Array.isArray(response.result.tools)) {
      response.result.tools = response.result.tools.filter(t => toolAllowed(t.name, s.allowed));
      for (const tool of response.result.tools) {
        if (tool.inputSchema?.properties?.filename)
          tool.inputSchema.properties.filename.description = 'New direct child of the private session output folder; paths outside it, existing files and links are refused.';
      }
    }
    if (message.method === 'tools/call' && !response.error && !(response.result && response.result.isError)) {
      const name = message.params.name;
      if (CAPTURE_START[name]) s.capture.add(CAPTURE_START[name]);
      if (CAPTURE_STOP[name]) s.capture.delete(CAPTURE_STOP[name]);
    }
    return { response };
  }

  // Snapshots and logs Playwright MCP wrote for this call: no filled value stays in them.
  _scrubFiles(dir, since, binaryFiles) {
    let names = [];
    try { names = fs.readdirSync(dir); } catch { return; }
    for (const name of names) {
      const file = path.join(dir, name);
      if (binaryFiles.has(file)) continue;
      try {
        const stat = fs.lstatSync(file);
        if (stat.isFile() && stat.mtimeMs >= since - 1000) redact.scrubFile(file);
      } catch { /* removed meanwhile */ }
    }
  }

  async close({ session }) {
    const s = this._session(session);
    s.closed = true;
    this.sessions.delete(session);
    try { await s.server.close(); } catch (e) { this.diag(`mcp.close: ${e && e.message}`); }
    this.clearExports(s);
    return { closed: true };
  }

  clearExports(session, requestId) {
    const s = typeof session === 'string' ? this._session(session) : session;
    for (const [file, id] of s.exports) {
      if (requestId !== undefined && id !== requestId) continue;
      fs.rmSync(file, { force: true });
      s.exports.delete(file);
    }
    return { cleared: true };
  }

  async closeAll() {
    for (const name of [...this.sessions.keys()]) await this.close({ session: name });
  }

  activeCapture() {
    const out = [];
    for (const s of this.sessions.values()) for (const kind of s.capture) out.push({ session: s.name, kind });
    return out;
  }

  list() { return [...this.sessions.keys()]; }
}

module.exports = { McpSessions, toolAllowed, capabilitiesFor };
