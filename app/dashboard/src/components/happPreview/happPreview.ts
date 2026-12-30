import { PanelSettings, SubscriptionMessageServerField } from "types/PanelSettings";

export type HappPreviewScenario =
  | "normal"
  | "expired"
  | "disabled"
  | "revoked"
  | "unsupported"
  | "device"
  | "bs"
  | "torrent";

export type HappPreviewHost = {
  remark: string;
  is_disabled?: boolean | null;
  bot_usernames?: string[];
  node_ids?: number[];
  order?: number | null;
};

export type HappPreviewServer = {
  name: string;
  isStub: boolean;
};

const SCENARIO_SERVER_FIELD: Record<
  Exclude<HappPreviewScenario, "normal" | "bs" | "torrent">,
  SubscriptionMessageServerField
> = {
  expired: "sub_expired_server_text",
  disabled: "sub_disabled_server_text",
  revoked: "sub_revoked_server_text",
  unsupported: "sub_unsupported_client_server_text",
  device: "sub_device_limit_server_text",
};

const SCENARIO_ANNOUNCE_FIELD: Record<
  Exclude<HappPreviewScenario, "normal">,
  keyof PanelSettings
> = {
  expired: "sub_expired_announce_text",
  disabled: "sub_disabled_announce_text",
  revoked: "sub_revoked_announce_text",
  unsupported: "sub_unsupported_client_announce_text",
  device: "sub_device_limit_announce_text",
  bs: "sub_bs_limit_announce_text",
  torrent: "sub_torrent_block_announce_text",
};

export const FIELD_SCENARIO: Record<string, HappPreviewScenario> = {
  sub_client_note: "normal",
  sub_expired_announce_text: "expired",
  sub_expired_server_text: "expired",
  sub_disabled_announce_text: "disabled",
  sub_disabled_server_text: "disabled",
  sub_revoked_announce_text: "revoked",
  sub_revoked_server_text: "revoked",
  sub_unsupported_client_announce_text: "unsupported",
  sub_unsupported_client_server_text: "unsupported",
  sub_device_limit_announce_text: "device",
  sub_device_limit_server_text: "device",
  sub_bs_limit_announce_text: "bs",
  sub_bs_limit_server_text: "bs",
  sub_torrent_block_announce_text: "torrent",
  sub_torrent_block_server_text: "torrent",
};

export function flattenHosts(
  hostsByInbound: Record<string, HappPreviewHost[]>
): HappPreviewHost[] {
  const hosts: HappPreviewHost[] = [];
  for (const list of Object.values(hostsByInbound || {})) {
    if (!Array.isArray(list)) continue;
    hosts.push(...list);
  }
  return hosts.sort((a, b) => (a.order ?? 0) - (b.order ?? 0));
}

export function bsStubRemark(lines: string[]): string {
  return lines.map((line) => line.trim()).filter(Boolean).join(" ");
}

export function previewAnnounce(
  settings: PanelSettings,
  scenario: HappPreviewScenario
): string {
  const fallback = substitutePlaceholders(settings.sub_client_note);
  if (scenario === "normal") return fallback;
  if (scenario === "disabled" && !settings.sub_disabled_announce_text.trim())
    return "Подписка выключена";
  const key = SCENARIO_ANNOUNCE_FIELD[scenario];
  const text = substitutePlaceholders(String(settings[key] || ""));
  if (!text.trim()) return fallback;
  if (scenario !== "torrent") return text;
  return text
    .replace(/<torrent_duration>/g, "24 ч")
    .replace(/<torrent_remaining>/g, "1 ч 15 мин")
    .replace(/<torrent_until>/g, "16.12.2026 12:00:00 UTC");
}

export function previewServers(
  settings: PanelSettings,
  scenario: HappPreviewScenario,
  hosts: Array<HappPreviewHost & { isBs: boolean }>,
  deviceHardMode: boolean
): HappPreviewServer[] {
  if (scenario === "normal") {
    return hosts.map((host) => ({
      name: host.remark || "—",
      isStub: false,
    }));
  }
  if (scenario === "bs") {
    const stub = bsStubRemark(settings.sub_bs_limit_server_text) || "—";
    return hosts.map((host) =>
      host.isBs
        ? { name: stub, isStub: true }
        : { name: host.remark || "—", isStub: false }
    );
  }
  if (scenario === "torrent") {
    const stub = bsStubRemark(settings.sub_torrent_block_server_text) || "—";
    if (hosts.length === 0) return [{ name: stub, isStub: true }];
    return hosts.map((host, index) =>
      index === 0
        ? { name: stub, isStub: true }
        : { name: host.remark || "—", isStub: false }
    );
  }
  const lines = settings[SCENARIO_SERVER_FIELD[scenario]] || [];
  if (scenario === "disabled" && !lines.some((line) => line.trim()))
    return [{ name: "Подписка выключена", isStub: true }];
  const stubs: HappPreviewServer[] = (lines.length ? lines : ["—"]).map(
    (name) => ({ name, isStub: true })
  );
  if (scenario === "device" && !deviceHardMode) {
    return [
      ...stubs,
      ...hosts.map((host) => ({ name: host.remark || "—", isStub: false })),
    ];
  }
  return stubs;
}

export function substitutePlaceholders(value: string): string {
  return (value || "")
    .replace(/<tg_id>/g, "420757333")
    .replace(/<days_left>/g, "7");
}
