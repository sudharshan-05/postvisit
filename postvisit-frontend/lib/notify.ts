/**
 * Desktop notifications for the doctor ("record ready for review"). The browser asks for
 * permission once; ask from a click (starting a recording or an upload), as browsers
 * require. Without permission, only the in-page toast is shown.
 */
export function requestNotifyPermission(): void {
  if (typeof window === "undefined" || !("Notification" in window)) return;
  if (Notification.permission === "default") {
    Notification.requestPermission().catch(() => undefined);
  }
}

export function notifyDoctor(title: string, body: string, url?: string): void {
  if (typeof window === "undefined" || !("Notification" in window)) return;
  if (Notification.permission !== "granted") return;
  try {
    const n = new Notification(title, { body, tag: url || title });
    if (url) {
      n.onclick = () => {
        window.focus();
        window.location.href = url;
        n.close();
      };
    }
  } catch {
    // Some browsers allow notifications only from a service worker; the toast still shows.
  }
}
