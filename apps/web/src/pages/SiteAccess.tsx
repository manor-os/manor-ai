/**
 * Sign-in for a members-only site (a published site or a Workspace's server).
 *
 * A site never shares this origin, so it sends an unsigned visitor here. This
 * page (behind sign-in) asks for a one-time pass and sends the browser back to
 * the site's own host, which turns the pass into a session for that host only.
 */
import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";

import LoadingSpinner from "../components/ui/LoadingSpinner";
import { api } from "../lib/api";
import { t } from "../lib/i18n";

export default function SiteAccess() {
  const [searchParams] = useSearchParams();
  const [error, setError] = useState("");
  const started = useRef(false);

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    const site = searchParams.get("site") || "";
    const host = searchParams.get("host") || "";
    const next = searchParams.get("next") || "/";
    if (!site || !host) {
      setError(t("page.site_access.bad_link"));
      return;
    }
    api.sites.pass(site, host, next)
      .then((result) => window.location.replace(result.url))
      .catch((err: { status?: number }) => {
        setError(err?.status === 403 ? t("page.site_access.not_a_member") : t("page.site_access.unavailable"));
      });
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <div style={{ minHeight: "100vh", display: "flex", alignItems: "center", justifyContent: "center", padding: 24 }}>
      {error ? (
        <div style={{ maxWidth: 380, textAlign: "center", display: "flex", flexDirection: "column", gap: 14 }}>
          <p style={{ margin: 0, color: "var(--text-default)" }}>{error}</p>
          <Link to="/">{t("page.site_access.back")}</Link>
        </div>
      ) : (
        <div style={{ display: "flex", alignItems: "center", gap: 10, color: "var(--text-muted)" }}>
          <LoadingSpinner /> {t("page.site_access.opening")}
        </div>
      )}
    </div>
  );
}
