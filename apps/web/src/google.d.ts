/* Minimal type declarations for the Google Picker API used by google-drive.ts */

declare namespace google {
  namespace picker {
    const Action: { PICKED: string; CANCEL: string };
    const ViewId: Record<string, any>;
    const Feature: { MULTISELECT_ENABLED: string };

    class DocsView {
      constructor(viewId?: any);
      setMimeTypes(mimeTypes: string): this;
    }
    class PickerBuilder {
      addView(view: any): this;
      setOAuthToken(token: string): this;
      setDeveloperKey(key: string): this;
      setCallback(cb: (data: any) => void): this;
      setTitle(title: string): this;
      enableFeature(feature: string): this;
      build(): { setVisible(v: boolean): void };
    }
  }
}

interface Window {
  gapi: {
    load(api: string, cb: () => void): void;
    load(api: string, options: {
      callback: () => void;
      onerror?: () => void;
      timeout?: number;
      ontimeout?: () => void;
    }): void;
  };
  google: typeof google;
}
