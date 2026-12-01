import {
  Box,
  Button,
  Flex,
  FormControl,
  IconButton,
  Switch,
  Tooltip,
} from "@chakra-ui/react";
import { zodResolver } from "@hookform/resolvers/zod";
import {
  proxyALPN,
  proxyFingerprint,
  proxyHostSecurity,
} from "constants/Proxies";
import { NodeType } from "contexts/NodesContext";
import { FC, useEffect, useState } from "react";
import { Controller, FormProvider, useForm, useWatch } from "react-hook-form";
import { useTranslation } from "react-i18next";
import { Bot } from "types/Bot";
import { z } from "zod";
import { GearIcon, hasAdvancedFieldErrors, Select } from "./constants";
import { HostAdvancedOptionsModal } from "./HostAdvancedOptionsModal";
import { HostInfoPopover } from "./HostInfoPopover";
import { RHFInput } from "./RHFInput";
import { hostItemSchema, hostsFormSchema } from "./schema";

export const EMPTY_HOST: z.infer<typeof hostItemSchema> = {
  managed_route_id: null,
  host: "",
  sni: "",
  port: null,
  path: null,
  address: "",
  remark: "",
  is_placeholder: false,
  mux_enable: false,
  allowinsecure: false,
  is_disabled: false,
  fragment_setting: "",
  noise_setting: "",
  random_user_agent: false,
  security: "inbound_default",
  alpn: "",
  fingerprint: "",
  use_sni_as_host: false,
  xhttp_extra: "",
  finalmask: "",
  bot_usernames: [],
  node_ids: [],
  client_config_id: null,
  host_injection: null,
  group_tag: "",
  is_hidden: false,
  template_injection: null,
  balancing: null,
  balancer_nodes_source: "host",
  balancer_node_ids: [],
  // NPVPN-2044: новый хост не виден никому, пока его не привязали к боту.
  rented_bot_usernames: [],
  address_subset_enabled: false,
  address_subset_size: null,
  address_rotation_days: null,
  order: 0,
  inbound_tag: "",
};

const HOST_KEY = "hosts";

type Props = {
  inboundTags: string[];
  defaultInboundTag: string;
  bots: Bot[];
  nodes: NodeType[];
  inboundMap: Map<string, any>;
  onAdded: (host: z.infer<typeof hostItemSchema>) => void;
};

export const AddHostForm: FC<Props> = ({
  inboundTags,
  defaultInboundTag,
  bots,
  nodes,
  inboundMap,
  onAdded,
}) => {
  const { t } = useTranslation();
  const initialTag = defaultInboundTag || inboundTags[0] || "";
  const emptyHost = () => ({
    ...EMPTY_HOST,
    inbound_tag: defaultInboundTag || inboundTags[0] || "",
    bot_usernames: bots.length === 1 ? [bots[0].username] : [],
  });

  const form = useForm<z.infer<typeof hostsFormSchema>>({
    resolver: zodResolver(hostsFormSchema),
    // При переключении в информационный хост часть полей размонтируется.
    // Черновик должен сохраниться до явного сохранения всей формы: пользователь
    // может включить флаг, проверить remark и сразу вернуть обычный хост.
    shouldUnregister: false,
    defaultValues: {
      hosts: [{ ...EMPTY_HOST, inbound_tag: initialTag, bot_usernames: bots.length === 1 ? [bots[0].username] : [] }],
    },
  });

  const [isAdvancedOpen, setIsAdvancedOpen] = useState(false);

  useEffect(() => {
    const tag = defaultInboundTag || inboundTags[0] || "";
    if (tag && !form.getValues("hosts.0.managed_route_id")) {
      form.setValue("hosts.0.inbound_tag", tag);
    }
  }, [defaultInboundTag, inboundTags, form]);

  useEffect(() => {
    if (bots.length === 1 && form.getValues("hosts.0.bot_usernames").length === 0) {
      form.setValue("hosts.0.bot_usernames", [bots[0].username]);
    }
  }, [bots, form]);

  const inboundTag = useWatch({
    control: form.control,
    name: "hosts.0.inbound_tag",
  });

  const routeId = useWatch({ control: form.control, name: "hosts.0.managed_route_id" });
  const remark = useWatch({ control: form.control, name: "hosts.0.remark" });
  const isPlaceholder = useWatch({ control: form.control, name: "hosts.0.is_placeholder" });

  const accordionErrors = form.formState.errors.hosts?.[0];

  const hasAdvancedErrors = !isPlaceholder && hasAdvancedFieldErrors(accordionErrors, true);

  const handleAdd = form.handleSubmit((data) => {
    onAdded(data.hosts[0]);

    form.reset({
      hosts: [
        emptyHost(),
      ],
    });

    requestAnimationFrame(() => {
      if (document.activeElement instanceof HTMLElement) {
        document.activeElement.blur();
      }
    });
  });

  return (
    <FormProvider {...form}>
      {/* Карточка того же вида, что строки таблицы хостов (hostsTableSx), но с
          рамкой primary — черновик «нулевой строки»: новый хост встаёт в
          начало списка. */}
      <Box
        border="1px solid"
        borderColor="primary.300"
        borderRadius="6px"
        px={3}
        py={2}
        w="full"
      >
        {inboundTag ? (
          <Flex wrap="wrap" gap={2} align="flex-start">
            <Controller
              control={form.control}
              name="hosts.0.is_placeholder"
              render={({ field }) => (
                <Tooltip label={t("hostsDialog.placeholderHint")}>
                  <Box as="span" alignSelf="center">
                    <Switch
                      aria-label={t("hostsDialog.placeholder")}
                      isDisabled={!!routeId}
                      isChecked={field.value}
                      onChange={(e) => field.onChange(e.target.checked)}
                    />
                  </Box>
                </Tooltip>
              )}
            />

            <FormControl w="160px" flexShrink={0}>
              <Select
                size="sm"
                aria-label={t("hostsDialog.selectInbound") ?? undefined}
                isDisabled={!!routeId}
                value={inboundTag || ""}
                onChange={(e) =>
                  form.setValue("hosts.0.inbound_tag", e.target.value, {
                    shouldValidate: true,
                  })
                }
              >
                {inboundTag && !inboundTags.includes(inboundTag) && <option value={inboundTag}>{inboundTag}</option>}
                {inboundTags.map((tag) => (
                  <option key={tag} value={tag}>
                    {tag}
                  </option>
                ))}
              </Select>
            </FormControl>

            <RHFInput
              label="Remark"
              hideLabel
              registerProps={form.register(`${HOST_KEY}.0.remark`)}
              error={accordionErrors?.remark}
              placeholder="Remark"
              rightElement={<HostInfoPopover t={t} />}
              formControlProps={{
                flex: "2",
                minW: "160px",
                position: "relative",
                zIndex: 10,
              }}
              inputProps={{
                size: "sm",
                borderRadius: "4px",
                "aria-label": "Remark",
              }}
            />

            {!isPlaceholder && (
              <RHFInput
                label="Address"
                hideLabel
                registerProps={form.register(`${HOST_KEY}.0.address`)}
                error={accordionErrors?.address}
                placeholder="{SERVER_IP}"
                rightElement={<HostInfoPopover t={t} />}
                formControlProps={{ flex: "1.5", minW: "140px" }}
                inputProps={{
                  size: "sm",
                  borderRadius: "4px",
                  isReadOnly: !!routeId,
                  "aria-label": "Address",
                }}
              />
            )}

            <Flex
              flexShrink={0}
              align="center"
              gap={2}
              h="32px"
              alignSelf="center"
            >
              {!isPlaceholder && (
                <Controller
                  control={form.control}
                  name={`${HOST_KEY}.0.is_disabled`}
                  render={({ field }) => (
                    <Tooltip label={t("hostsDialog.injection.visibilityHint")}>
                      <Box as="span">
                        <Switch
                          aria-label={t("hostsDialog.injection.enabled")}
                          colorScheme="primary"
                          isChecked={!field.value}
                          onChange={(e) => field.onChange(!e.target.checked)}
                        />
                      </Box>
                    </Tooltip>
                  )}
                />
              )}

              {!isPlaceholder && (
                <Tooltip
                label={t("hostsDialog.advancedOptions")}
                placement="top"
              >
                <Box position="relative" display="inline-block">
                  <IconButton
                    aria-label={t("hostsDialog.advancedOptions")}
                    size="xs"
                    variant="ghost"
                    onClick={() => setIsAdvancedOpen(true)}
                  >
                    <GearIcon />
                  </IconButton>

                  {hasAdvancedErrors && (
                    <Box
                      position="absolute"
                      top="1px"
                      right="1px"
                      w="8px"
                      h="8px"
                      borderRadius="full"
                      bg="red.500"
                      border="2px solid"
                      borderColor="white"
                      _dark={{ borderColor: "gray.700" }}
                      pointerEvents="none"
                    />
                  )}
                </Box>
                </Tooltip>
              )}

              <Button
                type="button"
                size="sm"
                colorScheme="primary"
                onClick={handleAdd}
              >
                {t("hostsDialog.addHost")}
              </Button>
            </Flex>
          </Flex>
        ) : null}
      </Box>

      <HostAdvancedOptionsModal
        isOpen={isAdvancedOpen}
        onClose={() => setIsAdvancedOpen(false)}
        hostKey={HOST_KEY}
        index={0}
        inbound={inboundMap.get(inboundTag)}
        register={form.register}
        control={form.control}
        accordionErrors={accordionErrors}
        t={t}
        bots={bots}
        nodes={nodes}
        proxyHostSecurity={proxyHostSecurity}
        proxyALPN={proxyALPN}
        proxyFingerprint={proxyFingerprint}
        hideRemarkAddress
        remark={remark}
      />
    </FormProvider>
  );
};
