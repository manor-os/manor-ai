import type { DeliveryAutoSync } from "../lib/api";
import { t } from "../lib/i18n";

export default function DeliverySyncStatus({ value }: { value?: DeliveryAutoSync }) {
  const state = value?.state || "paused";
  const attention = state === "needs_attention" || state === "failed";
  return <div role={attention ? "alert" : "status"} className={`rounded-xl p-3 text-sm ${attention ? "bg-amber-50 text-amber-900" : "bg-stone-50 text-stone-600"}`}>
    <p className="font-medium">{t(`delivery_sync.${state}`)}</p>
    {value?.source_version && <p>{t("delivery_sync.source_version", { version: value.source_version })}</p>}
    {value?.reason && <p className="mt-1">{t(`delivery_sync.reason_${value.reason}`)}</p>}
    {!!value?.requirements?.length && <ul className="mt-1 list-disc pl-4">{value.requirements.map(item => <li key={item.label}>{item.label}</li>)}</ul>}
  </div>;
}
