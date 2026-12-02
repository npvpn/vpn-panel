import { FetchError } from "ofetch";
import { useEffect, useState } from "react";
import { z } from "zod";
import { useMutation, useQuery, useQueryClient } from "react-query";
import { fetch } from "./http";
import { RouteCommand, RouteInventory } from "./managedRouteValues";
import { errorDetail } from "./haproxyPilot";

export const hostRouteOptionsKey = "managed-route-host-options";

const storedCommands = z.record(z.object({
  operation_id: z.string().uuid(),
  expected_revision: z.number().int().nonnegative(),
  entry_inbound_tag: z.string().min(1),
  exit_node_id: z.number().int().positive(),
  exit_inbound_tag: z.string().min(1),
  enabled: z.boolean(),
  mode: z.enum(["haproxy", "xray"]),
}));

export function useManagedRoutes(nodeId: number, operator: string) {
  const path = `/node/${nodeId}/routes`;
  const key = ["managed-routes", operator, nodeId];
  const storage = JSON.stringify([import.meta.env.VITE_BASE_API, ...key]);
  const client = useQueryClient();
  const [unconfirmed, setUnconfirmed] = useState<Record<string, RouteCommand>>(() => {
    try { return storedCommands.parse(JSON.parse(sessionStorage.getItem(storage) || "{}")); }
    catch { return {}; }
  });
  useEffect(() => {
    try { sessionStorage.setItem(storage, JSON.stringify(unconfirmed)); }
    catch { /* The server journal remains available when browser storage is disabled. */ }
  }, [storage, unconfirmed]);
  const query = useQuery(key, () => fetch<RouteInventory>(path, { retry: 0 }), { retry: false });
  function remember(command: RouteCommand, pending: boolean) {
    setUnconfirmed(current => {
      const updated = { ...current };
      if (pending) updated[command.entry_inbound_tag] = command;
      else delete updated[command.entry_inbound_tag];
      return updated;
    });
  }
  const mutation = useMutation(async (command: RouteCommand) => {
    await client.cancelQueries(key);
    remember(command, true);
    return fetch<RouteInventory>(path, { method: "POST", body: command, retry: 0 });
  }, {
    retry: false,
    onSuccess: async (data, command) => {
      await client.cancelQueries(key);
      client.setQueryData(key, data);
      remember(command, false);
      void client.invalidateQueries(hostRouteOptionsKey);
    },
    onError: async (error, command) => {
      if (error instanceof FetchError && [400, 403, 404, 409, 422].includes(error.statusCode || 0)) {
        remember(command, false);
      }
      await client.invalidateQueries(key);
    },
  });
  const pending = new Map<string, RouteCommand>();
  for (const command of Object.values(unconfirmed)) {
    const row = query.data?.routes.find(r => r.entry_inbound_tag === command.entry_inbound_tag);
    if (!row || (row.revision <= command.expected_revision && row.operation_id !== command.operation_id)) {
      pending.set(command.entry_inbound_tag, command);
    }
  }
  for (const route of query.data?.routes || []) {
    if (route.pending_command) pending.set(route.entry_inbound_tag, route.pending_command);
  }
  return {
    data: query.data, pending, error: errorDetail(mutation.error) || errorDetail(query.error),
    loading: query.isLoading, busy: mutation.isLoading || query.isFetching,
    current: query.isSuccess && !!query.data?.supported,
    apply: mutation.mutate,
    refresh: () => { mutation.reset(); void query.refetch(); },
  };
}
