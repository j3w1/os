// Keep the viewer drawer's links in step with the Passwords page.
import { api } from './common.js';

export function startPanel(root) {
    const links = {
        offers: root.querySelector('#pw-needs-offers'),
        certs: root.querySelector('#pw-needs-certs'),
    };
    const sequence = { offers: 0, certs: 0 };

    async function refreshCount(kind, path) {
        const link = links[kind];
        if (!link) { return; }
        const request = ++sequence[kind];
        try {
            const result = await api('GET', path, undefined, undefined, root);
            if (request !== sequence[kind]) { return; }
            const items = kind === 'offers' ? result.offers : result.tabs;
            if (!Array.isArray(items)) { return; }
            const count = items.length;
            const badge = link.querySelector('.pm-count-badge');
            if (badge) {
                badge.textContent = String(count);
                badge.classList.toggle('outline', count === 0);
            }
            if (kind === 'certs') {
                const title = link.querySelector('.pm-count-title');
                if (title) { title.textContent = count === 1 ? 'Certificate warning' : 'Certificate warnings'; }
            }
        } catch { /* Keep the last count while the read is unavailable. */ }
    }

    const offers = () => refreshCount('offers', '/api/pm/offers');
    const certs = () => refreshCount('certs', '/api/pm/cert/tabs');
    const refresh = () => Promise.all([offers(), certs()]);
    refresh();
    return {
        refresh,
        event(type) {
            if (type === 'offer' || type === 'status') { offers(); }
            if (type === 'certificate' || type === 'engine' || type === 'status') { certs(); }
        },
    };
}
