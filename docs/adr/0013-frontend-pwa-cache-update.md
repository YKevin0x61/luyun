---
status: accepted
---

# Frontend PWA caching and prompted updates

Admin SPA and KDS H5 use Service Workers to cache only application resources: generated HTML, JavaScript, CSS, fonts, manifests, and icons. Business APIs, WebSocket traffic, uploads, downloads, credentials, and protected images remain network-only. A successful first visit installs the shell; later visits can open from Cache Storage and an unavailable API still fails normally rather than serving stale business data.

The Admin build uses `vite-plugin-pwa` with `generateSW` in prompt mode. Its root-scope worker precaches the complete Admin build and excludes `/kds/`, `/api/`, `/ws/`, documentation, and other non-SPA routes from navigation fallback. Two role manifests select the installed identity by route: the workbench manifest covers `/workbench` and `/workbench/*` plus the staff registration page (`/register`), with `start_url` and `scope` both `/workbench` and its worker at `/workbench/sw.js` (scope `/workbench`, served with `Service-Worker-Allowed: /workbench`); the Admin manifest is the fallback for everything else. `/login` belongs to Admin deliberately — one path serves both identities and the path alone cannot pick a panel. Those manifests are static files (`admin-web/public/pwa/manifests/`) served by FastAPI at `/pwa/manifests/*.webmanifest`; the plugin's own manifest generation is disabled. `apple-mobile-web-app-title` is switched together with the manifest so an iOS home-screen label follows the app of the page it was installed from.

KDS uses a separate `/kds/sw.js` scoped to `/kds/`. `scripts/build_kds.sh` invokes `scripts/generate_kds_pwa.py` after the uni-app H5 build to inject the manifest and a cache name derived from `APP_VERSION` plus the complete build fingerprint. Navigation and hashed assets are cache-first; Google Fonts are best-effort stale-while-revalidate. API and WebSocket requests are never cached.

Both clients check for an updated worker when the application starts. KDS also re-checks every 30 minutes and whenever the page returns to the foreground, because a kitchen display can stay open for days without a cold start. A waiting worker is pre-cached, then shown as a non-blocking “new version ready” prompt. The user explicitly applies the update: the client waits for the new worker to finish installing and to take control, and only then activates it and reloads the page — a timeout or an unactivated worker leaves the page on the old version and reports the failure instead of reloading blindly. KDS additionally confirms before reloading when persisted print jobs are pending or failed.

New Release Bundles contain both Admin and KDS PWA artifacts, and publish-time validation requires them. Runtime Bundle validators intentionally continue to require only the legacy core paths so an operator can still roll back to a Release created before this ADR.

## Consequences

- HTTPS (or localhost) is required for Service Workers; insecure LAN HTTP falls back to normal browser behavior.
- The first visit remains online-only, and offline support does not extend to business data or write operations.
- Service Worker caches are namespaced and never delete the separate hygiene standard-photo cache.
- Every published frontend change requires rebuilding its manifest/service-worker bundle; shop machines remain Node-free.
