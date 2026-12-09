/**
 * lib/dbWake.ts
 * Resilience for Supabase cold starts, shared by every screen that queries.
 *
 * A "wake the DB with a silent ping" is not enough on its own: the ping is
 * fire-and-forget, so if it (or the first real query) fails there is no retry
 * and the user has to leave and re-enter. Typical cold-start failures are
 * statement timeouts (code 57014, the anon role has a very short
 * statement_timeout), 5xx/522 from the gateway, or an aborted fetch.
 * A second attempt almost always succeeds because caches are warm by then.
 *
 */
import { useSyncExternalStore } from 'react';

type Listener = () => void;

const SLOW_MS = 4000;
const MAX_ATTEMPTS = 4;
// supabase-js fetch timeout only covers the network call; a stuck auth lock
// hangs BEFORE fetch starts, so each attempt also gets its own deadline.
const ATTEMPT_TIMEOUT_MS = 20000;

let activeSlowQueries = 0;
let retrying = 0;
const listeners = new Set<Listener>();

function emit() { listeners.forEach(l => l()); }

function isWaking() { return activeSlowQueries > 0 || retrying > 0; }

let snapshot = false;
function refreshSnapshot() {
    const next = isWaking();
    if (next !== snapshot) { snapshot = next; emit(); }
}

/** True while a query is slow (>4s) or being retried after a failure. */
export function useDbWaking(): boolean {
    return useSyncExternalStore(
        (cb) => { listeners.add(cb); return () => { listeners.delete(cb); }; },
        () => snapshot,
        () => false,
    );
}


/** Client mistakes (bad filter/syntax/constraint) will never fix themselves. */
function isRetryable(e: any): boolean {
    const code = String(e?.code ?? '');
    if (code.startsWith('42') || code.startsWith('22') || code.startsWith('23') || code.startsWith('PGRST1')) return false;
    return true;
}

/**
 * Runs a supabase query (a thenable returning {data, error}) with retries.
 * Returns the last result; never throws for Postgrest errors so callers keep
 * their existing `{ data, error }` handling. Thrown network errors are
 * rethrown only after the final attempt.
 */
export async function withDbRetry<T extends { data?: any; error?: any }>(
    _label: string,
    run: (signal: AbortSignal) => PromiseLike<T>,
): Promise<T> {
    let slowFlagged = false;
    let lastResult: T | undefined;
    let lastThrown: any;

    const slowTimer = setTimeout(() => {
        slowFlagged = true;
        activeSlowQueries++;
        refreshSnapshot();
    }, SLOW_MS);

    try {
        for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
            const controller = new AbortController();
            let deadline: ReturnType<typeof setTimeout> | undefined;
            try {
                const res = await Promise.race([
                    Promise.resolve(run(controller.signal)),
                    new Promise<never>((_, rej) => {
                        deadline = setTimeout(
                            () => {
                                // Cancel the underlying fetch so retries don't pile up
                                // zombie queries on a cold DB or exhaust browser sockets.
                                controller.abort();
                                rej(Object.assign(new Error(`attempt exceeded ${ATTEMPT_TIMEOUT_MS}ms`), { name: 'AttemptTimeout' }));
                            },
                            ATTEMPT_TIMEOUT_MS,
                        );
                    }),
                ]) as T;
                lastThrown = undefined;
                lastResult = res;
                if (!res.error) return res;
                if (!isRetryable(res.error)) return res;
            } catch (e) {
                lastThrown = e;
                if (!isRetryable(e)) throw e;
            } finally {
                if (deadline) clearTimeout(deadline);
            }

            if (attempt < MAX_ATTEMPTS) {
                retrying++;
                refreshSnapshot();
                await new Promise(r => setTimeout(r, 1000 * attempt));
                retrying--;
                refreshSnapshot();
            }
        }
    } finally {
        clearTimeout(slowTimer);
        if (slowFlagged) { activeSlowQueries--; }
        refreshSnapshot();
    }

    if (lastThrown) throw lastThrown;
    return lastResult as T;
}

let wakePromise: Promise<void> | null = null;

/** Eager, retried ping. Memoised so repeated mounts do not stack pings. */
export function wakeDatabase(supabase: any): Promise<void> {
    if (!wakePromise) {
        wakePromise = withDbRetry('wake-ping', (signal) => supabase.from('players').select('id').limit(1).abortSignal(signal))
            .then(() => undefined, () => undefined)
            .finally(() => { wakePromise = null; });
    }
    return wakePromise;
}
