export type RouteMode = "haproxy" | "xray";
export type RouteSettings = {
  entry_inbound_tag: string;
  mode: RouteMode;
  exit_node_id: number;
  exit_inbound_tag: string;
  enabled: boolean;
};
export type RouteCommand = RouteSettings & { operation_id: string; expected_revision: number };
export type ManagedRoute = RouteSettings & {
  id: number;
  entry_node_id: number;
  listen_address: string;
  listen_port: number;
  revision: number;
  status: "active" | "disabled" | "pending" | "error" | "unknown";
  detail: string | null;
  operation_id: string | null;
  pending_command: RouteCommand | null;
  previous: RouteSettings | null;
  host_count: number;
};
export type EntryInbound = { tag: string; port: number; listen_address: string; legacy_cascade: boolean };
type ExitInbound = { tag: string; port: number; cascade: boolean };
type ExitNode = { haproxy_compatible?: boolean; id: number; name: string; address: string; inbounds: ExitInbound[] };
export type RouteInventory = {
  supported: boolean;
  detail: string | null;
  inbounds: EntryInbound[];
  exits: ExitNode[];
  routes: ManagedRoute[];
};
export type HostRouteOption = {
  id: number;
  mode: RouteMode;
  entry_node_id: number;
  entry_node_name: string;
  entry_inbound_tag: string;
  exit_node_id: number;
  exit_node_name: string;
  exit_inbound_tag: string;
  public_address: string;
  public_port: number;
  profile_inbound_tag: string;
};

export function freeInbounds(catalog: RouteInventory) {
  return catalog.inbounds.filter(s => !s.legacy_cascade && !catalog.routes.some(r => r.entry_inbound_tag === s.tag));
}

export function compatibleExits(exits: ExitNode[], mode: RouteMode) {
  return exits.filter(node => mode !== "haproxy" || node.haproxy_compatible !== false).map(node => ({
    ...node, inbounds: node.inbounds.filter(inbound => mode === "haproxy" || inbound.cascade),
  })).filter(node => node.inbounds.length > 0);
}

export function routeFormValues(route: HostRouteOption) {
  return {
    managed_route_id: route.id, inbound_tag: route.profile_inbound_tag,
    address: route.public_address, port: route.public_port,
    node_ids: [route.entry_node_id], balancer_nodes_source: "host" as const, balancer_node_ids: [],
    security: "inbound_default", sni: "", path: "", host: "", alpn: "", allowinsecure: false,
    use_sni_as_host: false, xhttp_extra: "",
  };
}

export function endpoint(address: string, port: number) {
  return address.includes(":") && !address.startsWith("[") ? `[${address}]:${port}` : `${address}:${port}`;
}
