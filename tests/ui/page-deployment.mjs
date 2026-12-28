// Node drivers without a page need the same deployment metadata as the browser.
globalThis.document = {
  querySelector: s => s === 'meta[name="om-deployment"]' ? { content: '{"timeZone":"Asia/Shanghai"}' } : null,
};
