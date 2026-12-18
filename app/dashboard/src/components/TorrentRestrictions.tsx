import { Box, Button, FormControl, FormHelperText, FormLabel, Input, Stack, Switch, Text } from "@chakra-ui/react";
import { useEffect, useState } from "react";
import { fetch } from "service/http";
import { PanelSettings } from "types/PanelSettings";

type Restriction = {
  user_id: number; host_id: number; revision: number; user: string;
  location: string; reason: string; until: string; state: string;
};

export function TorrentRestrictions({ settings, update }: {
  settings: PanelSettings;
  update: (patch: Partial<PanelSettings>) => void;
}) {
  const [conflicts, setConflicts] = useState<{node: number; inbound: string; locations: string[]}[]>([]);
  const [pending, setPending] = useState<{node: number; waiting_for: number[]; confirmed: boolean}[]>([]);
  const [checkFailed, setCheckFailed] = useState(false);
  useEffect(() => {
    fetch("/torrent-conflicts").then(setConflicts).catch(() => setCheckFailed(true));
  }, []);
  const [rows, setRows] = useState<Restriction[]>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const load = async (item?: Restriction) => {
    setBusy(true);
    setError("");
    let accepted = false;
    try {
      if (item) await fetch(
        `/torrent-restrictions/${item.user_id}/${item.host_id}/${item.revision}/release`,
        { method: "POST" }
      );
      accepted = !!item;
      if (settings.torrent_enabled) setPending(await fetch("/torrent-rollout"));
      setRows(await fetch("/torrent-restrictions"));
    } catch {
      setError(accepted ? "Запрос на снятие принят. Не удалось обновить журнал."
        : item ? "Снятие не подтверждено. Через пять секунд обновите журнал и проверьте состояние."
        : "Не удалось обновить журнал.");
    } finally {
      setBusy(false);
    }
  };
  useEffect(() => {
    if (busy || error || !rows?.some(row => row.state !== "released" &&
      (Date.parse(row.until) <= Date.now() || !["applied", "partial"].includes(row.state)))) return;
    const timer = window.setTimeout(() => load(), 10000);
    return () => window.clearTimeout(timer);
  }, [rows, busy, error, settings.torrent_enabled]);
  return <Stack spacing={3}>
    {checkFailed && <Text role="alert">Не удалось проверить маршруты локаций.</Text>}
    {conflicts.map(c => <Text role="alert" key={c.node + "/" + c.inbound}>
      {c.locations.join(", ")} используют общий вход {c.inbound} на ноде №{c.node}.
      Для персональных ограничений разделите входы этих локаций.
    </Text>)}
    <FormControl display="flex" alignItems="center">
      <FormLabel mb={0}>Ограничивать локацию за торренты и ботнет-трафик</FormLabel>
      <Switch isChecked={settings.torrent_enabled}
        onChange={e => update({torrent_enabled: e.target.checked})}/>
    </FormControl>
    <Text fontSize="sm">В Xray направьте BitTorrent и ботнет-трафик на отдельные выходы blackhole с тегами TORRENT и BOTNET до правила пересылки. Общий BLOCK не вызывает ограничение.</Text>
    <Text fontSize="sm">Ограничение запрещает новые подключения. Нода пытается завершить подтверждённые TCP-соединения пользователя на этой локации. Остальные передачи могут продолжаться. Первое включение и изменение схемы маршрутов могут перезапустить Xray на затронутых нодах.</Text>
    {settings.torrent_enabled && <Text fontSize="sm">Учётные записи каскада обновляются без перезапуска Xray. Новому пользователю нужен подтверждённый маршрут на выходе и входе. Обновите журнал для проверки.</Text>}
    {settings.torrent_enabled && pending.map(item => <Text role="alert" key={item.node}>
      Нода №{item.node} · {item.confirmed ? "конфигурация устарела" : "нет подтверждения конфигурации"}
      {item.waiting_for.length > 0 && " · ожидает выходы №" + item.waiting_for.join(", ")}
    </Text>)}
    <FormControl>
      <FormLabel>Срок ограничения в минутах</FormLabel>
      <Input type="number" min={1} max={525600} value={settings.torrent_minutes}
        onChange={e => update({torrent_minutes: Number(e.target.value)})}/>
      <FormHelperText>После выключения действующие ограничения сохранятся до конца срока. Их можно снять вручную.</FormHelperText>
    </FormControl>
    <Button isLoading={busy} onClick={() => load()}>Обновить журнал и состояние нод</Button>
    {error && <Text role="alert">{error}</Text>}
    {rows?.length === 0 && <Text>Ограничений пока нет</Text>}
    {rows?.map(row => <Box key={row.user_id + "/" + row.host_id}>
      <Text>{row.user} · {row.location} · {row.reason} · до {new Date(row.until).toLocaleString()}</Text>
      <Text>{row.state === "released" ? "Снято"
        : Date.parse(row.until) <= Date.now() ? "Снятие ограничения ожидает подтверждения ноды."
        : row.state === "pending" ? "Ожидаем подтверждения запрета новых подключений."
        : "Новые подключения закрыты. " + (row.state === "applied" ? "Подтверждённых TCP-соединений не осталось."
          : row.state === "partial" ? "Проверка завершена. Часть передач может продолжаться. Проверьте конфигурацию и права ноды."
          : row.state === "retry" ? "Ошибка проверки TCP. Панель повторит попытку."
          : "Проверяем оставшиеся TCP-соединения.")}</Text>
      {Date.parse(row.until) > Date.now() && <Button size="sm" isDisabled={busy}
        onClick={() => load(row)}>Снять ограничение</Button>}
    </Box>)}
  </Stack>;
}
