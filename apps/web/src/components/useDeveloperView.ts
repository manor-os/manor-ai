import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api } from "../lib/api";
import { DEVELOPER_VIEW_PREFERENCE, developerViewOn } from "../lib/developerView";

const PREFERENCES_KEY = ["preferences"] as const;

/** Whether this person turned the developer view on, and a way to change it. */
export default function useDeveloperView(enabled = true) {
  const queryClient = useQueryClient();
  const preferences = useQuery({
    queryKey: PREFERENCES_KEY,
    queryFn: () => api.admin.getPreferences(),
    enabled,
    staleTime: 60_000,
  });
  const save = useMutation({
    mutationFn: (on: boolean) => api.admin.updatePreferences({ [DEVELOPER_VIEW_PREFERENCE]: on }),
    // Show the choice at once; put the old value back if saving fails.
    onMutate: async (on: boolean) => {
      await queryClient.cancelQueries({ queryKey: PREFERENCES_KEY });
      const previous = queryClient.getQueryData<Record<string, unknown>>(PREFERENCES_KEY);
      queryClient.setQueryData(PREFERENCES_KEY, { ...(previous || {}), [DEVELOPER_VIEW_PREFERENCE]: on });
      return { previous };
    },
    onError: (_error, _on, context) => queryClient.setQueryData(PREFERENCES_KEY, context?.previous),
    onSuccess: (updated) => queryClient.setQueryData(PREFERENCES_KEY, updated),
  });
  return {
    on: developerViewOn(preferences.data),
    loaded: preferences.isSuccess,
    saving: save.isPending,
    setOn: (on: boolean) => save.mutateAsync(on),
  };
}
