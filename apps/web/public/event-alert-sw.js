import { claimAlert } from "./event-alert-dedup.js";

const validId = (id) =>
  typeof id === "string" &&
  /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id);

self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});
self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("push", (event) => {
  event.waitUntil(
    (async () => {
      let payload;
      try {
        payload = event.data?.json();
      } catch {
        return;
      }
      if (!payload || typeof payload.body !== "string") return;
      if (validId(payload.warning)) {
        const start = performance.now();
        try {
          const response = await fetch("/api/v1/event-alerts/monitor", {
            cache: "no-store",
            credentials: "omit",
          });
          if (!response.ok) return;
          const { signals, shock, server_now } = await response.json();
          const candidate =
            shock?.warnings.find((item) => item.id === payload.warning) ??
            signals.find(({ warning }) => warning?.id === payload.warning)
              ?.warning;
          if (!candidate) return;
          const elapsed = performance.now() - start;
          const now = Date.parse(server_now) + elapsed;
          const ttl =
            Math.min(
              Date.parse(candidate.expires_at),
              Date.parse(payload.expires),
            ) - now;
          const dedup = Date.parse(candidate.dedup_until) - now;
          if (!(ttl > 0 && dedup > 0)) return;
          const key = "early:" + candidate.id;
          const until = Date.now() + dedup;
          if (!(await claimAlert(key + ":push", until).catch(() => false)))
            return;
          await claimAlert(key, until).catch(() => false);
          await self.registration.showNotification(
            String(payload.title).slice(0, 40),
            {
              body: payload.body.slice(0, 160),
              tag: key,
              silent: true,
              icon: "/event-alert-icon/192",
            },
          );
        } catch {
          // Skip warnings when current eligibility cannot be verified.
        }
        return;
      }
      const test = payload.test === "true";
      const id = test ? null : payload.signal;
      let expires = 0;
      if (!test) {
        if (!validId(id)) return;
        try {
          const start = performance.now();
          const response = await fetch("/api/v1/event-alerts/signals/" + id, {
            cache: "no-store",
            credentials: "omit",
          });
          if (!response.ok) return;
          const { signal, server_now: now } = await response.json();
          if (signal?.signal_id !== id) return;
          const ttl =
            Math.min(
              Date.parse(signal.expires_at),
              Date.parse(payload.expires),
            ) -
            Date.parse(now) -
            (performance.now() - start);
          if (!Number.isFinite(ttl) || ttl <= 0) return;
          expires = Date.now() + ttl;
        } catch {
          return;
        }
      }
      if (!test && !(await claimAlert(id + ":push", expires).catch(() => true)))
        return;
      const fresh = test || (await claimAlert(id, expires).catch(() => true));
      await self.registration.showNotification(
        test
          ? "ALPHA RADAR"
          : String(payload.title ?? "ALPHA RADAR").slice(0, 40),
        {
          body: payload.body.slice(0, 160),
          tag: test ? "alpha-radar-test" : id,
          silent: !fresh,
          renotify: false,
          icon: "/event-alert-icon/192",
          data: { signal: id },
        },
      );
    })(),
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const id = event.notification.data?.signal;
  const legacy = event.notification.data?.intent;
  const path = validId(id)
    ? "/event-contracts?signal=" + id
    : validId(legacy)
      ? "/event-contracts?intent=" + legacy
      : "/event-contracts";
  event.waitUntil(
    (async () => {
      const url = new URL(path, self.location.origin).href;
      const windows = await self.clients.matchAll({
        type: "window",
        includeUncontrolled: true,
      });
      const existing =
        windows.find((client) => client.url === url) ??
        windows.find((client) => client.visibilityState === "visible") ??
        windows[0];
      if (existing) {
        await existing.focus();
        if (existing.url === url) return;
        const channel = new MessageChannel();
        const accepted = await new Promise((resolve) => {
          const timeout = setTimeout(() => resolve(false), 450);
          channel.port1.onmessage = () => {
            clearTimeout(timeout);
            resolve(true);
          };
          existing.postMessage(
            {
              type: "event-alert-open",
              signal: validId(id) ? id : null,
              intent: validId(legacy) ? legacy : null,
            },
            [channel.port2],
          );
        });
        channel.port1.close();
        if (!accepted) await existing.navigate(url);
      } else {
        await self.clients.openWindow(url);
      }
    })(),
  );
});
