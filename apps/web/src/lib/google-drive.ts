/**
 * Google Drive Picker integration.
 *
 * The Google Picker runs in the browser, but it never asks Google for a
 * token itself: the caller supplies a short-lived access token that Manor's
 * server returns for the person's connected Google Drive (connected with the
 * Authorization Code + PKCE flow). Only the picked file's id goes back to the
 * server, which downloads it with the same server-held connection.
 */

const GOOGLE_API_KEY =
  import.meta.env.VITE_GOOGLE_DRIVE_API_KEY || (window as any).__MANOR_ENV__?.VITE_GOOGLE_DRIVE_API_KEY || "";

let gapiInited = false;
let gapiInitPromise: Promise<void> | null = null;

const GOOGLE_API_SCRIPT = "https://apis.google.com/js/api.js";
const GOOGLE_SCRIPT_TIMEOUT_MS = 15_000;
const scriptLoadPromises = new Map<string, Promise<void>>();

class GoogleDriveInitializationError extends Error {
  constructor() {
    super("Google Drive could not start. Check your network or content blocker, then try again.");
    this.name = "GoogleDriveInitializationError";
  }
}

// ---------------------------------------------------------------------------
// Script loaders
// ---------------------------------------------------------------------------

function loadScript(src: string, isReady: () => boolean): Promise<void> {
  if (isReady()) return Promise.resolve();

  const pending = scriptLoadPromises.get(src);
  if (pending) return pending;

  let trackedPromise: Promise<void>;
  const loadPromise = new Promise<void>((resolve, reject) => {
    let script = document.querySelector<HTMLScriptElement>(`script[src="${src}"]`);
    const created = !script;
    script ||= document.createElement("script");

    let settled = false;
    let timeoutId: number | undefined;
    const cleanup = () => {
      script.removeEventListener("load", handleLoad);
      script.removeEventListener("error", handleError);
      if (timeoutId !== undefined) window.clearTimeout(timeoutId);
    };
    const finish = (error?: GoogleDriveInitializationError) => {
      if (settled) return;
      settled = true;
      cleanup();
      if (error) {
        script.remove();
        reject(error);
        return;
      }
      script.dataset.manorGoogleDriveLoaded = "true";
      resolve();
    };
    const verifyReady = () => {
      finish(isReady() ? undefined : new GoogleDriveInitializationError());
    };
    function handleLoad() {
      verifyReady();
    }
    function handleError() {
      finish(new GoogleDriveInitializationError());
    }

    script.addEventListener("load", handleLoad, { once: true });
    script.addEventListener("error", handleError, { once: true });
    timeoutId = window.setTimeout(() => {
      finish(isReady() ? undefined : new GoogleDriveInitializationError());
    }, GOOGLE_SCRIPT_TIMEOUT_MS);

    if (created) {
      script.src = src;
      script.async = true;
      document.head.appendChild(script);
    } else if (script.dataset.manorGoogleDriveLoaded === "true" || isReady()) {
      verifyReady();
    }
  });

  trackedPromise = loadPromise.catch((error) => {
    if (scriptLoadPromises.get(src) === trackedPromise) {
      scriptLoadPromises.delete(src);
    }
    throw error;
  });
  scriptLoadPromises.set(src, trackedPromise);
  return trackedPromise;
}

async function initGapi() {
  if (gapiInited) return;
  if (!gapiInitPromise) {
    gapiInitPromise = (async () => {
      await loadScript(GOOGLE_API_SCRIPT, () => typeof window.gapi?.load === "function");
      await new Promise<void>((resolve, reject) => {
        const fail = () => reject(new GoogleDriveInitializationError());
        try {
          window.gapi.load("picker", {
            callback: () => {
              if (!window.google?.picker) {
                fail();
                return;
              }
              resolve();
            },
            onerror: fail,
            timeout: GOOGLE_SCRIPT_TIMEOUT_MS,
            ontimeout: fail,
          });
        } catch {
          fail();
        }
      });
      gapiInited = true;
    })().catch((error) => {
      gapiInitPromise = null;
      throw error;
    });
  }
  await gapiInitPromise;
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

/** The file the person picked. The server reads its details from Drive again. */
export interface GoogleDriveFile {
  id: string;
  name: string;
  mimeType: string;
}

/** Returns a short-lived access token for the person's connected Google Drive. */
export type GoogleDrivePickerTokenSource = () => Promise<string>;

export function isConfigured(): boolean {
  return !!GOOGLE_API_KEY && GOOGLE_API_KEY !== "YOUR_API_KEY";
}

const PICKER_MIME_TYPES = [
  "application/pdf",
  "application/vnd.google-apps.document",
  "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "application/msword",
  "text/plain",
  "text/csv",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  "application/vnd.ms-excel",
  "application/vnd.google-apps.spreadsheet",
];

/**
 * Open the Google Drive file picker with a token from ``getToken``.
 * Resolves null when the person cancels. Errors from ``getToken`` (for
 * example "Google Drive is not connected") are passed through unchanged.
 */
export async function pickFile(getToken: GoogleDrivePickerTokenSource): Promise<GoogleDriveFile | null> {
  const [, accessToken] = await Promise.all([initGapi(), getToken()]);

  return new Promise((resolve) => {
    const view = new window.google.picker.DocsView(
      window.google.picker.ViewId.DOCS,
    );
    view.setMimeTypes(PICKER_MIME_TYPES.join(","));

    const picker = new window.google.picker.PickerBuilder()
      .addView(view)
      .setOAuthToken(accessToken)
      .setDeveloperKey(GOOGLE_API_KEY)
      .setCallback((data: any) => {
        if (data.action === window.google.picker.Action.PICKED) {
          const doc = data.docs?.[0];
          resolve(doc
            ? { id: String(doc.id), name: String(doc.name || ""), mimeType: String(doc.mimeType || "") }
            : null);
        } else if (data.action === window.google.picker.Action.CANCEL) {
          resolve(null);
        }
      })
      .setTitle("Select a file from Google Drive")
      .build();
    picker.setVisible(true);
  });
}
