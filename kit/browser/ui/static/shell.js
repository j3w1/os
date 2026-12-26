// The Browser and Phone viewer use one event stream and one read of the pending Default count.
import { api, pick } from './common.js';

const POLL_MS = 30000;
const PENDING_EVERY_MS = 10000;

export function startShell({ scope, onPending, onBadge }) {
    let doc = null;
    let proposals = null;
    let pendingAt = 0;
    let asking = null;

    function render() {
        const waits = doc?.waits || pick(doc, 'status.auth_waits');
        const count = Array.isArray(waits) ? waits.filter(wait => (wait.state || 'pending') === 'pending').length : 0;
        onBadge({ waits: count, proposals });
    }

    function pending(force) {
        const now = Date.now();
        if (asking || (!force && now - pendingAt < PENDING_EVERY_MS)) { return asking; }
        pendingAt = now;
        asking = (async () => {
            try {
                const response = await api('GET', '/api/pm/pending', undefined, undefined, scope);
                const before = proposals;
                proposals = Number.isSafeInteger(response.proposals) && response.proposals >= 0 ? response.proposals : null;
                render();
                await onPending(proposals, before);
            } catch {
                proposals = null;
                render();
            } finally {
                asking = null;
            }
        })();
        return asking;
    }

    render();
    pending(true);
    setInterval(() => {
        if (document.visibilityState === 'visible') { pending(true); }
    }, POLL_MS);
    return {
        update(message) {
            if (message && typeof message === 'object') { doc = message; }
            render();
            pending(false);
        },
    };
}
