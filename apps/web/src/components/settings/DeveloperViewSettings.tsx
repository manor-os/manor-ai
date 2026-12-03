/**
 * Settings → Developer.
 *
 * One switch that shows developer surfaces to this person, and the way to the
 * developer documentation. The switch changes what is shown; it grants nothing.
 */
import { developerDocsUrl } from "../../lib/developerView";
import { getLocale, t } from "../../lib/i18n";
import { useToastStore } from "../../stores/toast";
import { ConfigGroup, ConfigPage, ConfigRow } from "../ui/GroupedList";
import Toggle from "../ui/Toggle";
import useDeveloperView from "../useDeveloperView";

export default function DeveloperViewSettings() {
  const developerView = useDeveloperView();
  const toastError = useToastStore((s) => s.error);

  const toggle = () => {
    void developerView.setOn(!developerView.on).catch(() => toastError(t("page.developer_view.save_failed")));
  };

  return (
    <ConfigPage>
      <ConfigGroup note={t("page.developer_view.switch_grants_nothing")}>
        <ConfigRow
          label={t("page.developer_view.switch")}
          note={t("page.developer_view.switch_note")}
          control={(
            <Toggle
              checked={developerView.on}
              onChange={toggle}
              disabled={!developerView.loaded || developerView.saving}
              aria-label={t("page.developer_view.switch")}
            />
          )}
        />
      </ConfigGroup>

      <ConfigGroup note={t("page.developer_view.connect_note")}>
        <ConfigRow
          label={t("page.developer_view.docs")}
          note={t("page.developer_view.docs_note")}
          chevron
          onClick={() => window.open(developerDocsUrl(getLocale()), "_blank", "noopener,noreferrer")}
        />
      </ConfigGroup>
    </ConfigPage>
  );
}
