'use strict';
// Shared by the content scripts and the service worker: origins and the words shown for each
// refusal. Pure functions only; Node loads this file for the tests.

(function (root) {
  const CODES = ['agent_in_control', 'no_offer', 'expired', 'unavailable', 'refused'];

  const MESSAGES = {
    agent_in_control: 'An agent has control of OM Browser. Take control in the viewer, then try again.',
    no_offer: 'That login is no longer waiting to be saved.',
    expired: 'That login waited too long and was not saved.',
    unavailable: 'The OS Password Manager is not available right now.',
    refused: 'The OS Password Manager refused that.',
  };

  function messageFor(reply) {
    const code = reply && CODES.includes(reply.code) ? reply.code : 'unavailable';
    return MESSAGES[code];
  }

  const DEFAULT_PORTS = { 'http:': '80', 'https:': '443' };

  // The canonical origin of a URL or origin text: scheme://host[:port], lowercase, http or https only,
  // default port left out. null for anything else (opaque origins, file:, chrome-extension:, data:).
  function canonicalOrigin(text) {
    if (typeof text !== 'string' || text.length > 2048) return null;
    let url;
    try {
      url = new URL(text);
    } catch (e) {
      return null;
    }
    if (!(url.protocol in DEFAULT_PORTS) || !url.hostname || url.username || url.password) return null;
    const port = url.port && url.port !== DEFAULT_PORTS[url.protocol] ? ':' + url.port : '';
    const origin = url.protocol + '//' + url.hostname.toLowerCase() + port;
    return origin.length <= 300 ? origin : null;
  }

  function isCrossOrigin(top, frame) {
    return !!top && !!frame && top !== frame;
  }

  const api = { CODES, MESSAGES, messageFor, canonicalOrigin, isCrossOrigin };
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.CEPMCommon = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
