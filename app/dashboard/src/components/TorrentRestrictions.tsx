import { Box, Button, FormControl, FormHelperText, FormLabel, Input, Stack, Switch, Text } from "@chakra-ui/react";
import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { fetch } from "service/http";
import { PanelSettings } from "types/PanelSettings";

type Restriction = {
  user_id: number; host_id: number; revision: number; user: string;
  location: string; reason: string; until: string; state: string;
};

const PAGE_SIZE = 20;

export function TorrentRestrictions({ settings, update }: {
  settings: PanelSettings;
  update: (patch: Partial<PanelSettings>) => void;
}) {
  const { t } = useTranslation();
  const [conflicts, setConflicts] = useState<{node: number; inbound: string; locations: string[]}[]>([]);
  const [pending, setPending] = useState<{node: number; waiting_for: number[]; confirmed: boolean}[]>([]);
  const [checkFailed, setCheckFailed] = useState(false);
  useEffect(() => {
    fetch("/torrent-conflicts").then(setConflicts).catch(() => setCheckFailed(true));
  }, []);
  const [journal, setJournal] = useState<{ page: number; rows: Restriction[]; hasNext: boolean }>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const load = useCallback(async (page: number, item?: Restriction) => {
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
      const rows = await fetch<Restriction[]>("/torrent-restrictions", {
        query: { offset: page * PAGE_SIZE, limit: PAGE_SIZE + 1 },
      });
      setJournal({ page, rows: rows.slice(0, PAGE_SIZE), hasNext: rows.length > PAGE_SIZE });
    } catch {
      setError(accepted ? "Запрос на снятие принят. Не удалось обновить журнал."
        : item ? "Снятие не подтверждено. Через пять секунд обновите журнал и проверьте состояние."
        : "Не удалось обновить журнал.");
    } finally {
      setBusy(false);
    }
  }, [settings.torrent_enabled]);
  useEffect(() => {
    if (busy || error || !journal?.rows.some(row => row.state !== "released" &&
      (Date.parse(row.until) <= Date.now() || !["applied", "partial"].includes(row.state)))) return;
    const timer = window.setTimeout(() => load(journal.page), 10000);
    return () => window.clearTimeout(timer);
  }, [journal, busy, error, load]);
  return <Stack spacing={3}>
    {checkFailed && <Text role="alert">Не удалось проверить маршруты локаций.</Text>}
    {conflicts.map(c => <Text role="alert" key={c.node + "/" + c.inbound}>
      {c.locations.join(", ")} используют общий вход {c.inbound} на ноде №{c.node}.
      Для персональных ограничений разделите входы этих локаций.
    </Text>)}
    <FormControl display="flex" alignItems="center">
      <FormLabel mb={0}>{t("panelSettings.torrentEnabled")}</FormLabel>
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
      <FormLabel>{t("panelSettings.torrentMinutes")}</FormLabel>
      <Input type="number" min={1} max={525600} value={settings.torrent_minutes}
        onChange={e => update({torrent_minutes: Number(e.target.value)})}/>
      <FormHelperText>После выключения действующие ограничения сохранятся до конца срока. Их можно снять вручную.</FormHelperText>
    </FormControl>
    <Button isLoading={busy} onClick={() => load(journal?.page ?? 0)}>Обновить журнал и состояние нод</Button>
    {error && <Text role="alert">{error}</Text>}
    {journal && (journal.page > 0 || journal.hasNext) && (
      <Stack direction="row" align="center">
        <Button size="sm" isDisabled={busy || journal.page === 0} onClick={() => load(journal.page - 1)}>
          {t("previous")}
        </Button>
        <Text aria-live="polite">{t("panelSettings.torrentJournalPage", { page: journal.page + 1 })}</Text>
        <Button size="sm" isDisabled={busy || !journal.hasNext} onClick={() => load(journal.page + 1)}>
          {t("next")}
        </Button>
      </Stack>
    )}
    {journal?.rows.length === 0 && <Text>{t(journal.page === 0 ? "panelSettings.torrentEmpty" : "panelSettings.torrentPageEmpty")}</Text>}
    {journal?.rows.map(row => <Box key={row.user_id + "/" + row.host_id}>
      <Text>{row.user} · {row.location} · {row.reason} · до {new Date(row.until).toLocaleString()}</Text>
      <Text>{row.state === "released" ? "Снято"
        : Date.parse(row.until) <= Date.now() ? "Снятие ограничения ожидает подтверждения ноды."
        : row.state === "pending" ? "Ожидаем подтверждения запрета новых подключений."
        : "Новые подключения закрыты. " + (row.state === "applied" ? "Подтверждённых TCP-соединений не осталось."
          : row.state === "partial" ? "Проверка завершена. Часть передач может продолжаться. Проверьте конфигурацию и права ноды."
          : row.state === "retry" ? "Ошибка проверки TCP. Панель повторит попытку."
          : "Проверяем оставшиеся TCP-соединения.")}</Text>
      {Date.parse(row.until) > Date.now() && <Button size="sm" isDisabled={busy}
        onClick={() => load(journal.page, row)}>Снять ограничение</Button>}
    </Box>)}
  </Stack>;
}
