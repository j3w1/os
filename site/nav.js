const $ = (s, t = document) => t.querySelector(s),
  all = (s, t = document) => [...t.querySelectorAll(s)];
const pages = all('[data-page]'),
  dialog = $('dialog'),
  view = $('.docs-article'),
  toc = $('.j3-docs-outline-toc'),
  field = $('input');
let current,
  heads = [],
  pendingTerm;
const title = (p) => $('h1', p).textContent;
const hash = (p) => '#' + p.dataset.page;
const matching = () => pages.find((p) => hash(p) === location.hash) || pages[0];
function focusHead(el) {
  el.focus({ preventScroll: true });
  if (el === heads[0]) view.scrollTop = 0;
  else el.scrollIntoView({ block: 'start' });
  highlight();
}
function highlight() {
  let index = 0;
  heads.forEach((h, i) => {
    if (h.getBoundingClientRect().top <= view.getBoundingClientRect().top + 96) index = i;
  });
  if (view.scrollTop > 0 && view.scrollTop + view.clientHeight >= view.scrollHeight - 2)
    index = heads.length - 1;
  all('a', toc).forEach((a, i) => {
    if (i === index) {
      a.setAttribute('aria-current', 'location');
      const mark = $('i', toc);
      mark.style.top = a.offsetTop + 'px';
      mark.style.height = a.offsetHeight + 'px';
    } else a.removeAttribute('aria-current');
  });
}
function sectionLink(h, root) {
  const el = document.createElement('a');
  el.href = hash(current);
  el.textContent = h.textContent;
  el.className = 'j3-docs-outline-link';
  el.onclick = (e) => {
    e.preventDefault();
    dialog.close();
    focusHead(h);
  };
  root.append(el);
}
function show(focus = true) {
  if (dialog.open) dialog.close();
  current = matching();
  pages.forEach((p) => (p.hidden = p !== current));
  const wide = current.dataset.page === 'parts';
  $('.docs-shell').classList.toggle('docs-shell--wide', wide);
  document.body.classList.toggle('map', wide);
  document.title = title(current) + ' · j3w1/os';
  all('.j3-sidebar-nav-item').forEach((a) => {
    if (a.hash === hash(current)) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  });
  heads = all('h1,h2,article > aside > .j3-callout-title[data-section]', current);
  toc.innerHTML = '<i class="j3-docs-outline-marker" aria-hidden="true"></i>';
  $('.toc').replaceChildren();
  heads.forEach((h) => {
    sectionLink(h, toc);
    sectionLink(h, $('.toc'));
  });
  view.scrollTop = 0;
  if (focus) heads[0].focus({ preventScroll: true });
  draw();
  if (pendingTerm) {
    const part = all('[data-name]', current).find((el) => el.dataset.name === pendingTerm);
    pendingTerm = null;
    if (part) focusHead(part);
  }
  highlight();
}
// The five drawings illustrate earlier states of the name, outside the prose.
const articleText = pages.map((page) => {
  const article = $('article', page).cloneNode(true);
  all('.sample-name', article).forEach((sample) => sample.remove());
  // Hidden pages have no layout. Separate blocks and cells explicitly, leaving
  // inline fragments of version numbers and the product name together.
  all('p, h2, h3, div, li, dt, dd, pre, .stations b, .board > span, .board > b', article).forEach((cell) => {
    cell.before(' ');
    cell.after(' ');
  });
  return article.textContent.replace(/\s+/g, ' ').trim();
});

// The index uses single spaces. Expand both edges to include whole words.
function searchExcerpt(copy, start, end) {
  const excerpt = document.createElement('span');
  start = copy.lastIndexOf(' ', start) + 1;
  const nextSpace = copy.indexOf(' ', end);
  end = nextSpace === -1 ? copy.length : nextSpace;
  let offset = start;
  for (const match of copy.matchAll(/\b(?:j3w1\/)?os\b/g)) {
    if (match.index + match[0].length <= start || match.index >= end) continue;
    excerpt.append(copy.slice(offset, match.index));
    if (match[0] === 'j3w1/os') {
      const slash = document.createElement('span');
      slash.className = 'os-slash';
      slash.textContent = '/';
      excerpt.append('j3w1', slash);
    }
    const name = document.createElement('span');
    name.className = 'os-name';
    name.textContent = 'os';
    excerpt.append(name);
    offset = match.index + match[0].length;
  }
  excerpt.append(copy.slice(offset, end));
  return excerpt;
}
function search() {
  const term = field.value.trim().toLowerCase(),
    results = $('.results');
  results.replaceChildren();
  pages.forEach((p, index) => {
    const copy = articleText[index];
    const pos = copy.toLowerCase().indexOf(term);
    const short = $('.docs-side a[href="' + hash(p) + '"]').textContent;
    const lead = $('.docs-lead', p)?.textContent ?? '';
    if (pos < 0 && ![short, title(p), lead].join(' ').toLowerCase().includes(term)) return;
    const a = document.createElement('a');
    a.href = hash(p);
    a.textContent = title(p);
    if (term && pos >= 0) {
      a.append(searchExcerpt(copy, Math.max(pos - 30, 0), pos + term.length + 38));
    }
    results.append(a);
  });
  if (!results.childElementCount) results.textContent = 'No results';
}
function openMenu(which, label) {
  for (const name of ['finder', 'browser', 'toc']) $('.' + name).hidden = name !== which;
  $('#dialog-title').textContent = label;
  dialog.classList.toggle('drawer', which === 'browser');
  dialog.showModal();
  if (which === 'finder') {
    field.value = '';
    search();
    field.focus();
  } else $('a', dialog.querySelector('.' + which)).focus();
}
document.addEventListener('click', async (e) => {
  const el = e.target.closest('a,button');
  if (!el) return;
  if (el.matches('.docs-nav-toggle')) openMenu('browser', 'Browse docs');
  else if (el.matches('.j3-docs-search-trigger')) openMenu('finder', 'Search');
  else if (el.matches('.contents')) openMenu('toc', 'Contents');
  else if (el.matches('.line button')) dialog.close();
  else if (el.matches('.docs-footer-top,.skip')) {
    e.preventDefault();
    focusHead(heads[0]);
  } else if (el.matches('.copy')) {
    try {
      await navigator.clipboard.writeText($('code', el.closest('.j3-code')).textContent);
      el.innerHTML = '{{ok}}';
      el.setAttribute('aria-label', 'Copied');
    } catch {
      const r = document.createRange();
      r.selectNodeContents($('code', el.closest('.j3-code')));
      getSelection().removeAllRanges();
      getSelection().addRange(r);
    }
  } else if (el.matches('a') && !e.defaultPrevented && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
    if (dialog.open) dialog.close();
    pendingTerm = el.dataset.term;
    if (el.getAttribute('href') === hash(current)) {
      e.preventDefault();
      focusHead(heads[0]);
    }
  }
});
dialog.onclick = (e) => {
  if (e.target === dialog) {
    const r = dialog.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)
      dialog.close();
  }
};
field.oninput = search;
document.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    openMenu('finder', 'Search');
    return;
  }
  if (!dialog.open || $('.finder').hidden) return;
  const picks = [field, ...all('.results a')],
    i = picks.indexOf(e.target);
  if (e.key === 'Enter' && i === 0) {
    picks[1]?.click();
  }
  if (['ArrowDown', 'ArrowUp'].includes(e.key)) {
    e.preventDefault();
    picks[(i + (e.key === 'ArrowDown' ? 1 : -1) + picks.length) % picks.length].focus();
  }
});
view.onscroll = highlight;
window.onresize = () => {
  highlight();
  draw();
};
window.onhashchange = () => show();
show(false);
document.fonts.ready.then(() => {
  highlight();
  draw();
});
