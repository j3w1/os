'use strict';
// Local fixture site for the live tests, on 127.0.0.1 only. The same server is reachable as
// http://localhost:PORT, which Chromium treats as another site, so /login embeds an
// out-of-process iframe. Pages report field lengths, never values.

const http = require('node:http');

function pages(port) {
  const html = (title, body) => `<!doctype html><meta charset=utf-8><title>${title}</title>${body}`;
  return {
    '/': () => html('home', '<p>CE engine fixture</p>'),
    '/click': () => html('click', `<button id=b onclick="document.getElementById('out').textContent='clicked'; document.title='click:done'">Press me</button><p id=out>waiting</p>`),
    '/login': () => html('login', `
      <form id=f onsubmit="return false">
        <label>Email <input id=user name=email type=email autocomplete=username></label>
        <label>Password <input id=pw name=password type=password autocomplete=current-password></label>
        <input type=hidden name=csrf value=fixture-token>
        <input id=off type=text name=login-disabled disabled>
        <button id=go>Sign in</button>
      </form>
      <iframe id=sso src="http://localhost:${port}/frame-login" width=400 height=120></iframe>
      <script>
        const show = () => { document.title = 'login u:' + user.value.length + ' p:' + pw.value.length; };
        user.addEventListener('input', show); pw.addEventListener('input', show);
      </script>`),
    '/frame-login': () => html('frame login', `
      <input id=fpw name=password type=password>
      <script>fpw.addEventListener('input', () => { document.body.dataset.len = String(fpw.value.length); });</script>`),
    '/dialogs': () => html('dialogs', `
      <button id=b>activate</button>
      <script>
        window.doAlert = () => setTimeout(() => alert('fixture alert'), 0);
        window.doConfirm = () => setTimeout(() => { document.title = 'confirm:' + confirm('fixture confirm?'); }, 0);
        window.doPrompt = () => setTimeout(() => { const v = prompt('fixture prompt', 'default'); document.title = 'prompt:' + v; }, 0);
        addEventListener('beforeunload', e => { if (window.guard) { e.preventDefault(); e.returnValue = ''; } });
      </script>`),
    '/download': () => html('download', '<a id=dl href="/dl.txt">get file</a>'),
  };
}

function start() {
  return new Promise(resolve => {
    let table;
    const requests = [];         // 'METHOD /path' of every request, in order
    const server = http.createServer((req, res) => {
      const url = new URL(req.url, 'http://fixture');
      requests.push(`${req.method} ${url.pathname}`);
      if (url.pathname === '/dl.txt') {
        const body = 'ce engine fixture download\n';
        res.writeHead(200, { 'content-type': 'text/plain', 'content-length': Buffer.byteLength(body), 'content-disposition': 'attachment; filename="dl.txt"' });
        res.end(body);
        return;
      }
      const page = table[url.pathname];
      if (!page) { res.writeHead(404); res.end(); return; }
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
      res.end(page());
    });
    server.listen(0, '127.0.0.1', () => {
      const port = server.address().port;
      table = pages(port);
      resolve({ port, requests, origin: `http://127.0.0.1:${port}`, otherOrigin: `http://localhost:${port}`, close: () => new Promise(r => server.close(r)) });
    });
  });
}

module.exports = { start };
