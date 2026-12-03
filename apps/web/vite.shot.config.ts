import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import { resolve } from "path";

// What opens a file someone picks (a diagram, a slide deck, a sheet, a PDF, a
// photo) and never draws on the page as it first shows. A screenshot opens no
// file, so each stands in as an empty module that answers any name.
const FILE_VIEWERS = /^(heic-to|mermaid|@mermaid-js\/|pptxviewjs|highlight\.js|cytoscape|xlsx|pdf-lib|@pdf-lib\/|pdfjs-dist|katex|refractor|react-syntax-highlighter|@novnc\/)/;
const STUB = "\0page-shot-stub";

function fileViewersStubbed(): Plugin {
  return {
    name: "page-shot-file-viewers",
    enforce: "pre",
    resolveId(id) {
      return FILE_VIEWERS.test(id) || /\?(url|worker)$/.test(id) ? STUB : null;
    },
    load(id) {
      if (id !== STUB) return null;
      return {
        code: "const stub = new Proxy(function () { return stub; }, { get: (_t, key) => key === 'then' ? undefined : stub, construct: () => stub });\nexport default stub;",
        syntheticNamedExports: true,
      };
    },
  };
}

// Carlito is the document editor's stand-in for Calibri; no App page uses it.
function withoutDocumentFonts(): Plugin {
  return {
    name: "page-shot-without-document-fonts",
    enforce: "post",
    generateBundle(_options, bundle) {
      for (const file of Object.values(bundle)) {
        if (file.type === "asset" && file.fileName.endsWith(".css")) {
          file.source = String(file.source).replace(/@font-face\s*\{[^}]*Carlito[^}]*\}/g, "");
        }
      }
    },
  };
}

// The App page alone, for the screenshot check (src/appPageShot.tsx). One script
// and one stylesheet that open from a file with no network, in a sandbox that
// has none; packages/core/services/workspace_page_shot.py reads them from
// dist-shot/. Fonts and pictures the stylesheet names are inlined.
export default defineConfig({
  define: {
    __APP_VERSION__: JSON.stringify("page-shot"),
    "process.env.NODE_ENV": JSON.stringify("production"),
  },
  plugins: [fileViewersStubbed(), react(), withoutDocumentFonts()],
  build: {
    target: "es2022",
    outDir: resolve(__dirname, "dist-shot"),
    emptyOutDir: true,
    copyPublicDir: false,
    cssCodeSplit: false,
    assetsInlineLimit: () => true,
    lib: {
      entry: resolve(__dirname, "src/appPageShot.tsx"),
      formats: ["iife"],
      name: "ManorPageShot",
      fileName: () => "app-page-shot.js",
    },
    rollupOptions: {
      output: { inlineDynamicImports: true, assetFileNames: "app-page-shot[extname]" },
    },
  },
});
