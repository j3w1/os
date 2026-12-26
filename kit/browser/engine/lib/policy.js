'use strict';
// Mechanism refusals. The controller owns authorization; these are the calls the engine never
// makes for anyone because they end or hijack the owner's browser, switch its certificate checks
// off, or would take apart sessions the engine itself depends on. Each refusal is a fixed code.

// Certificate-error overrides switch Chromium's certificate checks off for the whole browser: never sent, for
// anyone (PES #149 R12: no global certificate override).
const FORBIDDEN_METHODS = new Set(['Browser.close', 'Browser.crash', 'Browser.crashGpuProcess',
  'CEDev.downloadTerminals',
  'Security.setIgnoreCertificateErrors', 'Security.setOverrideCertificateErrors', 'Security.handleCertificateError']);

// Session plumbing stays with the engine: on the one shared pipe Chromium never cleans up after a
// client, so a session nobody detaches (or an auto-attach that waits for a debugger) would outlive
// the call. cdp.send attaches and detaches for the caller instead; see the `target` parameter.
const SESSION_METHODS = new Set([
  'Target.attachToTarget', 'Target.attachToBrowserTarget', 'Target.detachFromTarget',
  'Target.setAutoAttach', 'Target.autoAttachRelated', 'Target.sendMessageToTarget',
  'Target.exposeDevToolsProtocol',
]);

const DOWNLOAD_BEHAVIOR_METHODS = new Set(['Browser.setDownloadBehavior', 'Page.setDownloadBehavior']);

const FORBIDDEN_MCP_TOOLS = new Set(['browser_run_code_unsafe', 'browser_install', 'browser_close']);

function cdpRefusal(method, params, { defaultContextId, targetContextId } = {}) {
  if (FORBIDDEN_METHODS.has(method)) return 'forbidden_method';
  if (DOWNLOAD_BEHAVIOR_METHODS.has(method)) {
    const p = params || {};
    if (p.behavior !== 'default') return 'forbidden_download_behavior';
    if (method === 'Browser.setDownloadBehavior') {
      if (p.browserContextId !== undefined && (!defaultContextId || p.browserContextId !== defaultContextId)) {
        return 'forbidden_download_behavior';
      }
    } else if (method === 'Page.setDownloadBehavior') {
      if (!defaultContextId || !targetContextId || targetContextId !== defaultContextId) {
        return 'forbidden_download_behavior';
      }
    }
  }
  if (method === 'Target.disposeBrowserContext') {
    const id = (params || {}).browserContextId;
    if (!id || !defaultContextId || id === defaultContextId) return 'forbidden_default_context';
  }
  if (SESSION_METHODS.has(method)) return 'session_management_reserved';
  return null;
}

module.exports = { cdpRefusal, FORBIDDEN_METHODS, SESSION_METHODS, FORBIDDEN_MCP_TOOLS };
