import { Box, Button, FormControl, FormLabel, Select, Text } from "@chakra-ui/react";
import { useFormContext, useWatch } from "react-hook-form";
import { useTranslation } from "react-i18next";
import { useQuery } from "react-query";
import { fetch } from "service/http";
import { endpoint, HostRouteOption, routeFormValues } from "service/managedRouteValues";
import { hostRouteOptionsKey } from "service/managedRoutes";

export function ManagedHostRouteSelect({ path }: { path: string }) {
  const { t } = useTranslation();
  const { control, getValues, setValue } = useFormContext();
  const selected = useWatch({control, name: `${path}.managed_route_id`});
  const options = useQuery(hostRouteOptionsKey, () => fetch<HostRouteOption[]>("/managed-routes/host-options"), {retry:false});
  const choice = options.data?.find(option => option.id === selected);
  const label = (route: HostRouteOption) => `${route.entry_node_name} · ${route.entry_inbound_tag} → ${route.exit_node_name} · ${route.exit_inbound_tag} · ${route.mode === "haproxy" ? "HAProxy TCP" : "Xray"}`;
  function select(id: string) {
    const row = getValues(path);
    const option = options.data?.find(item => String(item.id) === id);
    if (id && (!option || !options.isSuccess)) return;
    if (option) {
      const values = routeFormValues(option);
      if (!row.managed_route_id) {
        const manual = Object.fromEntries(Object.keys(values).map(key => [key, row[key]]));
        setValue(`${path}.manual_route_fields`, manual);
      }
      for (const [field, value] of Object.entries(values)) setValue(`${path}.${field}`, value, {shouldDirty:true});
    } else {
      for (const [field, value] of Object.entries(row.manual_route_fields || {})) {
        setValue(`${path}.${field}`, value, {shouldDirty:true});
      }
      setValue(`${path}.manual_route_fields`, undefined);
      setValue(`${path}.managed_route_id`, null, {shouldDirty:true});
    }
  }
  return <FormControl gridColumn="1 / -1">
    <FormLabel>{t("managedRoutes.hostBinding")}</FormLabel>
    <Select size="sm" value={selected ?? ""} onChange={event => select(event.target.value)}>
      <option value="">{t("managedRoutes.manual")}</option>
      {selected && !choice && <option value={selected}>{t("managedRoutes.saved", {id:selected})}</option>}
      {options.data?.map(route => <option key={route.id} value={route.id} disabled={!options.isSuccess}>{label(route)}</option>)}
    </Select>
    {selected && <Box mt={1} fontSize="sm">
      <Text>{t("managedRoutes.profile", {
        address: choice ? endpoint(choice.public_address, choice.public_port) : endpoint(getValues(`${path}.address`), getValues(`${path}.port`)),
        tag: choice?.profile_inbound_tag || getValues(`${path}.inbound_tag`),
      })}</Text>
      <Text>{t("managedRoutes.inherit")}</Text>
    </Box>}
    {options.isLoading && <Text fontSize="xs" role="status">{t("pilot.loading")}</Text>}
    {options.isError && <Text role="alert" fontSize="sm">{t("managedRoutes.hostLoadError")} <Button size="xs" variant="link" onClick={() => options.refetch()}>{t("pilot.retry")}</Button></Text>}
    {options.isSuccess && selected && !choice && <Text role="status" fontSize="xs">{t("managedRoutes.savedUnavailable")}</Text>}
    {options.isSuccess && !selected && !options.data.length && <Text fontSize="xs">{t("managedRoutes.noOptions")}</Text>}
  </FormControl>;
}
