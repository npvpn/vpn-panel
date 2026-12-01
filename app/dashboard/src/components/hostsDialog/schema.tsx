import { z } from "zod";
import { balancingSchema } from "./hostBalancing";
import { injectionSchema } from "./hostInjection";

const FINALMASK_ROOT_KEYS = new Set(["tcp", "udp", "quicParams"]);
const FINALMASK_MAX_BYTES = 16384;

function finalmaskLayerError(layer: unknown): string | null {
  if (!Array.isArray(layer) || layer.length === 0) return "hostsDialog.finalmask.error.json";
  for (const item of layer) {
    if (!item || typeof item !== "object" || Array.isArray(item)) return "hostsDialog.finalmask.error.json";
    const entry = item as { type?: unknown; settings?: unknown };
    if (entry.type !== "fragment") continue;
    const settings = entry.settings;
    if (!settings || typeof settings !== "object" || Array.isArray(settings)) {
      return "hostsDialog.finalmask.error.json";
    }
    const fragment = settings as Record<string, unknown>;
    if ("interval" in fragment) return "hostsDialog.finalmask.error.interval";
    if (!("packets" in fragment)) return "hostsDialog.finalmask.error.json";
    if (!("length" in fragment) && !("lengths" in fragment)) return "hostsDialog.finalmask.error.json";
    if (!("delay" in fragment) && !("delays" in fragment)) return "hostsDialog.finalmask.error.json";
  }
  return null;
}

function finalmaskError(
  value: string | null | undefined,
  fragmentSetting: string | null | undefined
): string | null {
  const text = (value ?? "").trim();
  if (!text) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return "hostsDialog.finalmask.error.json";
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    return "hostsDialog.finalmask.error.json";
  }
  const mask = parsed as Record<string, unknown>;
  const keys = Object.keys(mask);
  if (keys.length === 0 || keys.some((key) => !FINALMASK_ROOT_KEYS.has(key))) {
    return "hostsDialog.finalmask.error.json";
  }
  if (new TextEncoder().encode(JSON.stringify(mask)).length > FINALMASK_MAX_BYTES) {
    return "hostsDialog.finalmask.error.size";
  }
  for (const label of ["tcp", "udp"] as const) {
    if (mask[label] === undefined) continue;
    const layerIssue = finalmaskLayerError(mask[label]);
    if (layerIssue) return layerIssue;
  }
  if ((fragmentSetting ?? "").trim()) return "hostsDialog.finalmask.error.both";
  return null;
}

export const hostItemSchema = z
  .object({
    // NPVPN-2044: id хоста обязателен к передаче назад — без него бэкенд
    // пересоздаст хост (upsert в crud.update_hosts сопоставляет по id) и потеряет
    // отметку аренды вместе с закреплениями пользователей. undefined = новый хост.
    //
    // Поле названо host_id, а не id, НАМЕРЕННО: useFieldArray из react-hook-form
    // занимает имя `id` под свой строковый ключ строки и перетёр бы число —
    // payload уехал бы с ключом формы вместо настоящего id. Переименование
    // обратно в `id` делает groupHosts при отправке.
    host_id: z.number().optional(),
    // Manual connection settings are kept only while editing an unsubmitted binding.
    manual_route_fields: z.record(z.union([z.string(), z.number(), z.boolean(), z.array(z.number()), z.null()])).optional(),
    managed_route_id: z.number().int().positive().nullable().optional(),
    inbound_tag: z.string().min(1),
    order: z.number().int(),
    remark: z.string().min(1, "hostsDialog.errors.remarkRequired"),
    is_placeholder: z.boolean().default(false),
    address: z.string(),
    port: z
      .string()
      .or(z.number())
      .nullable()
      .transform((value) => {
        if (typeof value === "number") return value;
        if (value !== null && !isNaN(parseInt(value)))
          return Number(parseInt(value));
        return null;
      }),
    path: z.string().nullable(),
    sni: z.string().nullable(),
    host: z.string().nullable(),
    mux_enable: z.boolean().default(false),
    allowinsecure: z.boolean().nullable().default(false),
    is_disabled: z.boolean().default(true),
    fragment_setting: z.string().nullable(),
    noise_setting: z.string().nullable(),
    random_user_agent: z.boolean().default(false),
    security: z.string(),
    alpn: z.string(),
    fingerprint: z.string(),
    use_sni_as_host: z.boolean().default(false),
    finalmask: z.string().nullable().optional().default(""),
    xhttp_extra: z.string().nullable().optional(),
    bot_usernames: z.array(z.string()).default([]),
    // NPVPN-2044: боты, которым хост отмечен арендованным. Подмножество
    // bot_usernames — бэкенд отвергает аренду без привязки.
    rented_bot_usernames: z.array(z.string()).default([]),
    node_ids: z.array(z.number()).default([]),
    host_injection: injectionSchema.nullable().default(null),
    group_tag: z.string().max(128, "hostsDialog.errors.groupTagTooLong").default(""),
    is_hidden: z.boolean().default(false),
    template_injection: injectionSchema.nullable().default(null),
    balancing: balancingSchema.nullable().default(null),
    balancer_nodes_source: z.enum(["host", "selected"]).default("host"),
    balancer_node_ids: z.array(z.number().int().positive()).default([]),
    client_config_id: z.number().nullable().default(null),
    // NPVPN-2072: сужение адресов настраивается на хосте. Пустое поле = null
    // («отдавать все адреса»), а не 0 — ноль означал бы выдачу без адресов.
    address_subset_enabled: z.boolean().default(false),
    address_subset_size: z
      .string()
      .or(z.number())
      .nullable()
      .optional()
      .transform((value) => {
        if (value === null || value === undefined || value === "") return null;
        const parsed = Number(value);
        return Number.isFinite(parsed) ? Math.max(1, Math.trunc(parsed)) : null;
      }),
    address_rotation_days: z
      .string()
      .or(z.number())
      .nullable()
      .optional()
      .transform((value) => {
        if (value === null || value === undefined || value === "") return null;
        const parsed = Number(value);
        return Number.isFinite(parsed) ? Math.max(1, Math.trunc(parsed)) : null;
      }),
  })
  .superRefine((data, ctx) => {
    if (data.is_placeholder) return;
    if (data.xhttp_extra) {
      try {
        const parsed = JSON.parse(data.xhttp_extra);
        if (typeof parsed !== "object" || Array.isArray(parsed) || parsed === null) {
          ctx.addIssue({ code: z.ZodIssueCode.custom, path: ["xhttp_extra"], message: "hostsDialog.errors.invalidJson" });
        }
      } catch {
        ctx.addIssue({ code: z.ZodIssueCode.custom, path: ["xhttp_extra"], message: "hostsDialog.errors.invalidJson" });
      }
    }
    const maskIssue = finalmaskError(data.finalmask, data.fragment_setting);
    if (maskIssue) {
      ctx.addIssue({ code: z.ZodIssueCode.custom, path: ["finalmask"], message: maskIssue });
    }
    const effective = data.host_injection ?? data.template_injection;
    if (effective?.enabled && !effective.addVirtualHostAsOutbound) return;
    if (data.balancer_nodes_source === "selected" && !data.balancer_node_ids.length && !data.host_id) {
      ctx.addIssue({ code: z.ZodIssueCode.custom, path: ["balancer_node_ids"], message: "hostsDialog.errors.entryNodeRequired" });
    }
    if (data.balancer_nodes_source === "host" && !data.address && (!data.node_ids || data.node_ids.length === 0)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["address"],
        message: "hostsDialog.errors.addressOrNodes",
      });
    }
  });

export const hostsFormSchema = z.object({
  hosts: z.array(hostItemSchema),
});

/** @deprecated kept for imports that still expect record shape name */
export const hostsSchema = hostsFormSchema;
