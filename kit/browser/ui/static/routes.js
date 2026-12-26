const PHONES = new Map([['dev-phone', 'dev phone'], ['device', 'phone']]);

export function phoneDevice({ pathname }) {
    if (pathname === '/phone') {
        return null;
    }
    return pathname?.startsWith('/phone/') ? PHONES.get(pathname.slice('/phone/'.length)) : undefined;
}

export function phonePath(device) {
    for (const [slug, name] of PHONES) {
        if (name === device) { return '/phone/' + slug; }
    }
    return '/phone';
}

export function pushPath(view, path, state = null) {
    const { pathname, search, hash } = view.location;
    if (state !== null || path !== pathname + search + hash) { view.history.pushState(state, '', path); }
}
