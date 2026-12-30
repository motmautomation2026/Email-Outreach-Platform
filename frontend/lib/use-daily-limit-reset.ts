import { useQuery } from "@tanstack/react-query";

import { getWorkspace } from "@/lib/workspaces-api";

/** How daily limits count, for people: "per day (resets at midnight, Asia/Kolkata)". */
export function useDailyLimitReset(workspaceId: string | null) {
  const { data } = useQuery({
    queryKey: ["workspace", workspaceId],
    queryFn: () => getWorkspace(workspaceId as string),
    enabled: Boolean(workspaceId),
  });
  return `per day (resets at midnight${data?.timezone ? `, ${data.timezone}` : ""})`;
}
