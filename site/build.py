"""Build the six hash routes into one offline page with the pinned docs styles.

From a clean checkout run npm ci --prefix site --ignore-scripts and python3 site/build.py.
Only site/dist/index.html is for publication.
"""
from base64 import b64encode
import json
from pathlib import Path
import re
import subprocess

SITE = Path(__file__).resolve().parent
UI = SITE / 'node_modules/@j3w1/ui'
PAGES = [
    ('start', 'Start'),
    ('fix', 'Follow one change'),
    ('turn', 'Whose turn is it?'),
    ('reach', 'What can reach what?'),
    ('server', 'Is it on my server?'),
    ('parts', 'The parts'),
]


def pager_link(index, direction, label):
    if not 0 <= index < len(PAGES):
        return '<span class="j3-pager-spacer" aria-hidden="true"></span>'
    key, name = PAGES[index]
    return (f'<a href="#{key}" class="j3-pager-link j3-pager-{direction}">'
            f'<small class="j3-pager-dir">{label}</small>'
            f'<span class="j3-pager-label">{name}</span></a>')


def render(commit):
    icons = json.loads((SITE / 'icons.json').read_text())
    links, pages = [], []
    for index, (key, name) in enumerate(PAGES):
        links.append(f'<a class="j3-sidebar-nav-item" href="#{key}">'
                     f'<span class="j3-sidebar-nav-label">{name}</span></a>')
        content = (SITE / 'pages' / f'{key}.html').read_text()
        pages.append(f'<div data-page="{key}" hidden="hidden">{content}'
                     '<footer class="docs-footer"><nav aria-label="Previous and next page" class="j3-pager">'
                     + pager_link(index - 1, 'prev', 'Previous') + pager_link(index + 1, 'next', 'Next')
                     + f'</nav><div class="docs-footer-meta"><span>Commit {commit}</span>'
                     '<button class="docs-footer-top">{{up}}Back to top</button></div></footer></div>')
    frame = (SITE / 'frame.html').read_text()
    frame = frame.replace('__nav__', ''.join(links)).replace('__pages__', ''.join(pages))
    scripts = '\n'.join((SITE / name).read_text() for name in ('paths.js', 'nav.js'))
    return re.sub(r'{{([\w-]+)}}', lambda m: icons[m[1]], frame.replace('__js__', scripts))


def font_faces():
    for weight in (400, 700):
        data = b64encode((SITE / f'hack-{weight}.woff2').read_bytes()).decode('ascii')
        yield ('@font-face{font-family:"Hack Nerd Font";'
               f'font-weight:{weight};src:url(data:font/woff2;base64,{data}) format("woff2")}}')


def styles():
    # The pinned package emits a separate CSS layer block per component.
    # Keep the base, tokens and only the components used by this frame.
    css = (UI / 'dist/styles.css').read_text()
    base, *blocks = css.split('@layer j3.components{')
    components = {'.j3-' + name for name in (
        'app-bar', 'button', 'kbd', 'docs-layout', 'sidebar-nav', 'docs-search',
        'docs-outline', 'prose', 'pager', 'callout', 'code')}
    yield base
    for block in blocks:
        if block.partition('{')[0] in components:
            yield '@layer j3.components{' + block
    yield (UI / 'dist/docs/vitepress.css').read_text()
    yield from font_faces()
    yield (SITE / 'draw.css').read_text()
    yield (SITE / 'phone.css').read_text()


def main():
    git = ['git', '-C', str(SITE)]
    commit = subprocess.check_output([*git, 'rev-parse', '--verify', 'HEAD'], text=True).strip()
    if subprocess.check_output([*git, 'status', '--porcelain', '--', '.']):
        raise SystemExit('Commit the site sources before building a reading copy.')
    license_text = (UI / 'LICENSE.md').read_text().split('## MIT License', 1)[1].split('## CC BY', 1)[0]
    notices = license_text + (SITE / 'FONT-LICENSE.md').read_text()
    html = render(commit).replace('__css__', '\n'.join(styles()))
    output = SITE / 'dist' / 'index.html'
    output.parent.mkdir(exist_ok=True)
    output.write_text(html + '\n<!--\n' + notices + '\n-->\n')
    print(f'{commit}  {output}')


if __name__ == '__main__':
    main()
