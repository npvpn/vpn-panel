import {
  Alert, AlertIcon, Badge, Box, Button, Flex, FormControl, FormLabel, Select, SimpleGrid,
  Table, TableContainer, Tbody, Td, Text, Th, Thead, Tr, VStack,
} from "@chakra-ui/react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { operationId } from "service/haproxyPilot";
import {
  compatibleExits, endpoint, freeInbounds, ManagedRoute, RouteCommand, RouteInventory, RouteMode, RouteSettings,
} from "service/managedRouteValues";
import { useManagedRoutes } from "service/managedRoutes";

function modeName(mode: RouteMode) {
  return mode === "haproxy" ? "HAProxy TCP" : "Xray";
}

function RouteEditor({ data, row, busy, pending, onClose, apply }: {
  data: RouteInventory; row?: ManagedRoute; busy: boolean; pending: ReadonlyMap<string, RouteCommand>;
  onClose: () => void; apply: (command: RouteCommand) => void;
}) {
  const { t } = useTranslation();
  const [entry, setEntry] = useState(row?.entry_inbound_tag || "");
  const [mode, setMode] = useState<RouteMode>(row?.mode || "haproxy");
  const [exit, setExit] = useState(row?.exit_node_id || 0);
  const [tag, setTag] = useState(row?.exit_inbound_tag || "");
  const [confirmation, setConfirmation] = useState<RouteCommand | null>(null);
  const entries = row ? [{ tag: row.entry_inbound_tag, port: row.listen_port, listen_address: row.listen_address }] : freeInbounds(data).filter(source => !pending.has(source.tag));
  const inbound = entries.find(i => i.tag === entry);
  const exits = compatibleExits(data.exits, mode);
  const destination = exits.find(n => n.id === exit);
  const valid = inbound && destination?.inbounds.some(i => i.tag === tag);
  const changed = !row?.enabled || mode !== row.mode || exit !== row.exit_node_id || tag !== row.exit_inbound_tag;

  function prepare(settings: RouteSettings) {
    setConfirmation({
      entry_inbound_tag: settings.entry_inbound_tag, mode: settings.mode, exit_node_id: settings.exit_node_id,
      exit_inbound_tag: settings.exit_inbound_tag, enabled: settings.enabled,
      expected_revision: row?.revision ?? 0, operation_id: operationId(),
    });
  }
  const confirmedExit = data.exits.find(n => n.id === confirmation?.exit_node_id);
  return (
    <Box borderWidth="1px" borderRadius="md" p={3}>
      <SimpleGrid columns={{base:1, md:2}} spacing={2} as="fieldset" disabled={busy || !!confirmation}>
        <FormControl>
          <FormLabel>{t("managedRoutes.source")}</FormLabel>
          <Select size="sm" isDisabled={!!row} value={entry} onChange={e => setEntry(e.target.value)}>
            <option value="">{t("managedRoutes.choose")}</option>
            {entries.map(i => <option key={i.tag} value={i.tag}>{i.tag} · {endpoint(i.listen_address, i.port)}</option>)}
          </Select>
        </FormControl>
        <FormControl>
          <FormLabel>{t("managedRoutes.mode")}</FormLabel>
          <Select size="sm" value={mode} onChange={e => { setMode(e.target.value as RouteMode); setExit(0); setTag(""); }}>
            <option value="haproxy">HAProxy TCP</option>
            <option value="xray">Xray</option>
          </Select>
        </FormControl>
        <FormControl>
          <FormLabel>{t("managedRoutes.exit")}</FormLabel>
          <Select size="sm" value={exit || ""} onChange={e => { setExit(Number(e.target.value)); setTag(""); }}>
            <option value="">{t("managedRoutes.choose")}</option>
            {exits.map(n => <option key={n.id} value={n.id}>{n.name} · {n.address}</option>)}
          </Select>
        </FormControl>
        <FormControl>
          <FormLabel>{t("managedRoutes.exitInbound")}</FormLabel>
          <Select size="sm" value={tag} isDisabled={!destination} onChange={e => setTag(e.target.value)}>
            <option value="">{t("managedRoutes.choose")}</option>
            {destination?.inbounds.map(i => <option key={i.tag} value={i.tag}>{i.tag} · {i.port}</option>)}
          </Select>
        </FormControl>
      </SimpleGrid>
      {confirmation && <Alert status="warning" mt={3} alignItems="start"><AlertIcon />
        <Box>
          <Text>{t(!confirmation.enabled ? "managedRoutes.release" :
            confirmation.mode === "haproxy" ? "managedRoutes.takeover" : "managedRoutes.cascade")}</Text>
          <Text fontWeight="semibold">{entry} · {inbound && endpoint(inbound.listen_address, inbound.port)} → {confirmedExit?.name || confirmation.exit_node_id} · {confirmation.exit_inbound_tag} · {modeName(confirmation.mode)}</Text>
          {row && <Text>{t("managedRoutes.affected", { count: row.host_count })}</Text>}
          {!(row?.enabled && row.mode === "haproxy" && confirmation.enabled && confirmation.mode === "haproxy") &&
            <Text>{t("managedRoutes.restartNotice")}</Text>}
          {row && row.host_count > 0 && confirmation.enabled &&
            (row.mode !== confirmation.mode || (row.mode === "haproxy" && row.exit_inbound_tag !== confirmation.exit_inbound_tag)) &&
            <Text>{t("managedRoutes.refreshProfile")}</Text>}
        </Box>
      </Alert>}
      <Flex gap={2} wrap="wrap" mt={3}>
        <Button size="sm" onClick={confirmation ? () => setConfirmation(null) : onClose}>{t("cancel")}</Button>
        {confirmation
          ? <Button size="sm" colorScheme="orange" isDisabled={busy} onClick={() => { apply(confirmation); onClose(); }}>{t("managedRoutes.confirm")}</Button>
          : <>
            <Button size="sm" colorScheme="primary" isDisabled={busy || !valid || !changed}
              onClick={() => prepare({entry_inbound_tag:entry, mode, exit_node_id:exit, exit_inbound_tag:tag, enabled:true})}>{t("managedRoutes.apply")}</Button>
            {row?.enabled && <Button size="sm" isDisabled={busy} onClick={() => prepare({...row, enabled:false})}>{t("managedRoutes.disable")}</Button>}
            {row?.previous && <Button size="sm" isDisabled={busy} onClick={() => prepare(row.previous!)}>{t("managedRoutes.restore")}</Button>}
          </>}
      </Flex>
    </Box>
  );
}

export function ManagedInboundRoutes({nodeId, operator}: {nodeId:number; operator:string}) {
  const { t } = useTranslation();
  const routes = useManagedRoutes(nodeId, operator);
  const { data, busy, current, pending } = routes;
  const [editor, setEditor] = useState<{id:number | null; revision:number} | null>(null);
  const row = data?.routes.find(item => item.id === editor?.id);
  const adding = editor?.id === null;
  const canEdit = current && !busy;
  return (
    <VStack as="section" aria-label={t("managedRoutes.title")} align="stretch" p={3} borderWidth="1px" borderRadius="md" my={3} spacing={3}>
      <Flex justify="space-between" align="center" wrap="wrap" gap={2}>
        <Text as="h3" fontWeight="semibold">{t("managedRoutes.title")}</Text>
        <Button size="xs" variant="outline" isDisabled={busy} onClick={routes.refresh}>{t("pilot.refresh")}</Button>
      </Flex>
      {routes.loading && <Text role="status">{t("pilot.loading")}</Text>}
      {routes.error && <Alert status="error"><AlertIcon />{routes.error}</Alert>}
      {data && !data.supported && <Text>{data.detail || t("managedRoutes.unsupported")}</Text>}
      {data && (data.supported || data.routes.length > 0) && <>
        {data.routes.length > 0 ? <TableContainer>
          <Table size="sm">
            <Thead><Tr>{["source","mode","exit","status","hosts","actions"].map(k => <Th key={k}>{t(`managedRoutes.${k}`)}</Th>)}</Tr></Thead>
            <Tbody>{data.routes.map(item => {
              const dest = data.exits.find(n => n.id === item.exit_node_id);
              return <Tr key={item.id}>
                <Td>{item.entry_inbound_tag}<Text fontSize="xs">{endpoint(item.listen_address, item.listen_port)}</Text></Td>
                <Td>{modeName(item.mode)}</Td>
                <Td>{dest?.name || `#${item.exit_node_id}`}<Text fontSize="xs">{item.exit_inbound_tag}</Text></Td>
                <Td whiteSpace="normal"><Badge colorScheme={({active:"green",disabled:"gray",pending:"orange",error:"red",unknown:"gray"})[item.status]}>{t(`managedRoutes.${item.status}`)}</Badge>
                  {item.detail && <Text fontSize="xs">{item.detail}</Text>}
                </Td>
                <Td isNumeric>{item.host_count}</Td>
                <Td><Button size="xs" isDisabled={!canEdit || pending.has(item.entry_inbound_tag)}
                  onClick={() => setEditor({id:item.id, revision:item.revision})}>{t("managedRoutes.edit")}</Button></Td>
              </Tr>;
            })}</Tbody>
          </Table>
        </TableContainer> : <Text fontSize="sm">{t("managedRoutes.empty")}</Text>}
        {freeInbounds(data).some(source => !pending.has(source.tag)) && <Button size="sm" alignSelf="start" isDisabled={!canEdit || adding}
          onClick={() => setEditor({id:null,revision:0})}>{t("managedRoutes.add")}</Button>}
        {editor && (adding || (row && row.revision === editor.revision)) && current &&
          <RouteEditor key={editor.id ?? "new"} data={data} row={row}
            pending={pending} busy={busy || !!(row && pending.has(row.entry_inbound_tag))} onClose={() => setEditor(null)}
            apply={command => { if (!pending.has(command.entry_inbound_tag)) routes.apply(command); }} />}
        {editor && !adding && row?.revision !== editor.revision && <Text role="status">{t("managedRoutes.stale")}</Text>}
      </>}
      {Array.from(pending.values()).map(command => <Box key={command.operation_id} role="status">
        <Text>{t("managedRoutes.unconfirmed", {tag:command.entry_inbound_tag})}</Text>
        <Button size="xs" variant="outline" isDisabled={!canEdit} onClick={() => routes.apply(command)}>{t("pilot.retry")}</Button>
      </Box>)}
    </VStack>
  );
}
