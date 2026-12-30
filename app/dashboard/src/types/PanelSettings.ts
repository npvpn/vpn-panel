export type LegacySubscriptionSecretKey = {
  secret_key: string;
  bot_username: string;
};

export type PanelSettings = {
  sub_custom_headers: string;
  torrent_enabled: boolean;
  torrent_minutes: number;
  bs_monthly_limit: number;
  sub_routing_happ: string;
  sub_routing_v2raytun: string;
  subscription_legacy_secret_keys: LegacySubscriptionSecretKey[];
  primary_jwt_secret?: string;
  sub_client_note: string;
  sub_disabled_announce_text: string;
  sub_revoked_announce_text: string;
  sub_expired_announce_text: string;
  sub_device_limit_announce_text: string;
  sub_unsupported_client_announce_text: string;
  sub_bs_limit_announce_text: string;
  sub_torrent_block_announce_text: string;
  sub_disabled_server_text: string[];
  sub_revoked_server_text: string[];
  sub_expired_server_text: string[];
  sub_device_limit_server_text: string[];
  sub_unsupported_client_server_text: string[];
  sub_bs_limit_server_text: string[];
  sub_torrent_block_server_text: string[];
  sub_device_limit_hard_mode: boolean;
  sub_update_interval: string;
};

export type SubscriptionMessageServerField =
  | "sub_disabled_server_text"
  | "sub_revoked_server_text"
  | "sub_expired_server_text"
  | "sub_device_limit_server_text"
  | "sub_unsupported_client_server_text"
  | "sub_bs_limit_server_text"
  | "sub_torrent_block_server_text";
