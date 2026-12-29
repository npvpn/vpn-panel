import {
  Badge,
  Box,
  Button,
  Flex,
  SimpleGrid,
  FormControl,
  FormHelperText,
  FormLabel,
  Input,
  Stack,
  Switch,
  Text,
} from "@chakra-ui/react";
import { useCallback, useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { fetch } from "service/http";
import { PanelSettings } from "types/PanelSettings";

type Restriction = {
  id: string;
  started: string | null;
  scheduled_until: string;
  user_id: number;
  host_id: number;
  revision: number | null;
  user: string;
  location: string;
  reason: string;
  until: string;
  state: string;
};

const PAGE_SIZE = 10;
const emptyFilters = { user: "", location: "", from: "", to: "" };
type Filters = typeof emptyFilters;

function dateBoundary(day: string, nextDay = false) {
  const local = new Date(day + "T00:00:00");
  if (nextDay) local.setDate(local.getDate() + 1);
  return local.toISOString();
}

export function TorrentRestrictions({
  settings,
  update,
}: {
  settings: PanelSettings;
  update: (patch: Partial<PanelSettings>) => void;
}) {
  const { t } = useTranslation();
  const [conflicts, setConflicts] = useState<
    { node: number; inbound: string; locations: string[] }[]
  >([]);
  const [pending, setPending] = useState<
    {
      node: number;
      waiting_for: number[];
      confirmed: boolean;
      source: string | null;
      backlog: boolean;
      current: boolean;
    }[]
  >([]);
  const [checkFailed, setCheckFailed] = useState(false);
  useEffect(() => {
    fetch("/torrent-conflicts")
      .then(setConflicts)
      .catch(() => setCheckFailed(true));
  }, []);
  const [filters, setFilters] = useState(emptyFilters);
  const [journal, setJournal] = useState<{
    filters: Filters;
    page: number;
    rows: Restriction[];
    hasNext: boolean;
  }>();
  const [error, setError] = useState("");
  const [nodeError, setNodeError] = useState(false);
  const [busy, setBusy] = useState(false);
  const load = useCallback(
    async (page: number, applied: Filters, item?: Restriction) => {
      setBusy(true);
      setError("");
      let accepted = false;
      try {
        if (item)
          await fetch(
            `/torrent-restrictions/${item.user_id}/${item.host_id}/${item.revision}/release`,
            { method: "POST" }
          );
        accepted = !!item;
        setNodeError(false);
        if (settings.torrent_enabled) {
          try {
            setPending(await fetch("/torrent-rollout"));
          } catch {
            setPending([]);
            setNodeError(true);
          }
        }
        const rows = await fetch<Restriction[]>("/torrent-journal", {
          query: {
            offset: page * PAGE_SIZE,
            limit: PAGE_SIZE + 1,
            user: applied.user.trim(),
            location: applied.location.trim(),
            ...(applied.from && { since: dateBoundary(applied.from) }),
            ...(applied.to && { before: dateBoundary(applied.to, true) }),
          },
        });
        setJournal({
          filters: applied,
          page,
          rows: rows.slice(0, PAGE_SIZE),
          hasNext: rows.length > PAGE_SIZE,
        });
      } catch {
        setError(
          accepted
            ? "Запрос на снятие принят. Не удалось обновить журнал."
            : item
            ? "Снятие не подтверждено. Через пять секунд обновите журнал и проверьте состояние."
            : "Не удалось обновить журнал."
        );
      } finally {
        setBusy(false);
      }
    },
    [settings.torrent_enabled]
  );
  useEffect(() => {
    if (
      busy ||
      error ||
      !journal?.rows.some(
        (row) =>
          row.state !== "released" &&
          row.state !== "archived" &&
          (Date.parse(row.until) <= Date.now() ||
            !["applied", "partial"].includes(row.state))
      )
    )
      return;
    const timer = window.setTimeout(
      () => load(journal.page, journal.filters),
      10000
    );
    return () => window.clearTimeout(timer);
  }, [journal, busy, error, load]);
  return (
    <Stack spacing={3}>
      {checkFailed && (
        <Text role="alert">Не удалось проверить маршруты локаций.</Text>
      )}
      {conflicts.map((c) => (
        <Text role="alert" key={c.node + "/" + c.inbound}>
          {c.locations.join(", ")} используют общий вход {c.inbound} на ноде №
          {c.node}. Для персональных ограничений разделите входы этих локаций.
        </Text>
      ))}
      <FormControl display="flex" alignItems="center">
        <FormLabel mb={0}>{t("panelSettings.torrentEnabled")}</FormLabel>
        <Switch
          isChecked={settings.torrent_enabled}
          onChange={(e) => update({ torrent_enabled: e.target.checked })}
        />
      </FormControl>
      <Text fontSize="sm">
        В Xray направьте BitTorrent и ботнет-трафик на отдельные выходы
        blackhole с тегами TORRENT и BOTNET до правила пересылки. Общий BLOCK не
        вызывает ограничение.
      </Text>
      <Text fontSize="sm">
        Ограничение запрещает новые подключения. Нода пытается завершить
        подтверждённые TCP-соединения пользователя на этой локации. Остальные
        передачи могут продолжаться. Включение, выключение и изменение схемы
        маршрутов могут перезапустить Xray на затронутых нодах.
      </Text>
      {settings.torrent_enabled && (
        <Text fontSize="sm">
          Учётные записи каскада обновляются без перезапуска Xray. Новому
          пользователю нужен подтверждённый маршрут на выходе и входе. Обновите
          журнал для проверки.
        </Text>
      )}
      {settings.torrent_enabled &&
        pending.map((item) => (
          <Text role="alert" key={item.node}>
            Нода №{item.node} ·{" "}
            {!item.source
              ? "нет подтверждения конфигурации"
              : item.source === "lagging"
              ? "чтение журнала отстаёт"
              : item.source === "missing"
              ? "файл access.log отсутствует"
              : item.source === "disabled"
              ? "журнал доступа Xray выключен"
              : item.source === "paused"
              ? "сбор событий приостановлен"
              : item.source === "unknown"
              ? "обновите ноду для проверки журнала"
              : item.source !== "ready"
              ? "ошибка чтения журнала доступа"
              : !item.current
              ? "конфигурация устарела"
              : "идёт доставка событий"}
            {item.backlog && " · в очереди есть ещё события"}
            {item.waiting_for.length > 0 &&
              " · ожидает выходы №" + item.waiting_for.join(", ")}
          </Text>
        ))}
      <FormControl>
        <FormLabel>{t("panelSettings.torrentMinutes")}</FormLabel>
        <Input
          type="number"
          min={1}
          max={525600}
          value={settings.torrent_minutes}
          onChange={(e) => update({ torrent_minutes: Number(e.target.value) })}
        />
        <FormHelperText>
          После выключения действующие ограничения сохранятся до конца срока. Их
          можно снять вручную.
        </FormHelperText>
      </FormControl>
      <Box borderTopWidth="1px" pt={4}>
        <Text fontWeight="semibold">Журнал ограничений</Text>
        <Text fontSize="sm" mb={3}>
          Новые записи сверху. Период отбирается по началу ограничения, время
          местное. Старые записи без даты начала сортируются по окончанию и не
          попадают в отбор по датам.
        </Text>
        <SimpleGrid columns={{ base: 1, sm: 2 }} spacing={3}>
          <FormControl>
            <FormLabel>Пользователь</FormLabel>
            <Input
              size="sm"
              placeholder="Имя или ID"
              maxLength={64}
              value={filters.user}
              onChange={(e) => setFilters({ ...filters, user: e.target.value })}
            />
          </FormControl>
          <FormControl>
            <FormLabel>Локация</FormLabel>
            <Input
              size="sm"
              placeholder="Название или ID"
              maxLength={256}
              value={filters.location}
              onChange={(e) =>
                setFilters({ ...filters, location: e.target.value })
              }
            />
          </FormControl>
          <FormControl>
            <FormLabel>С даты</FormLabel>
            <Input
              type="date"
              size="sm"
              value={filters.from}
              max={filters.to || undefined}
              onChange={(e) => setFilters({ ...filters, from: e.target.value })}
            />
          </FormControl>
          <FormControl>
            <FormLabel>По дату включительно</FormLabel>
            <Input
              type="date"
              size="sm"
              value={filters.to}
              min={filters.from || undefined}
              onChange={(e) => setFilters({ ...filters, to: e.target.value })}
            />
          </FormControl>
        </SimpleGrid>
      </Box>
      {filters.from > filters.to && filters.to && (
        <Text role="alert">Конец периода раньше начала.</Text>
      )}
      <Stack direction={{ base: "column", sm: "row" }}>
        <Button
          flex="1"
          isLoading={busy}
          isDisabled={!!filters.to && filters.from > filters.to}
          onClick={() => load(0, filters)}
          whiteSpace="normal"
          minH={10}
        >
          {journal
            ? "Обновить журнал и состояние нод"
            : "Открыть журнал и состояние нод"}
        </Button>
        <Button
          variant="outline"
          isDisabled={busy}
          onClick={() => {
            setFilters(emptyFilters);
            void load(0, emptyFilters);
          }}
        >
          Сбросить фильтры
        </Button>
      </Stack>
      {nodeError && settings.torrent_enabled && (
        <Text role="alert">Не удалось обновить состояние нод.</Text>
      )}
      {error && <Text role="alert">{error}</Text>}
      {journal &&
        Object.keys(filters).some(
          (key) =>
            filters[key as keyof Filters] !==
            journal.filters[key as keyof Filters]
        ) && (
          <Text fontSize="sm">
            Фильтры изменены. Обновите журнал, чтобы применить их.
          </Text>
        )}
      {journal?.rows.length === 0 && (
        <Text>
          {journal.page
            ? t("panelSettings.torrentPageEmpty")
            : "Ограничений не найдено."}
        </Text>
      )}
      {journal && (
        <Stack
          key={journal.page}
          spacing={2}
          maxH="48vh"
          overflowY="auto"
          role="region"
          aria-label="История ограничений"
          tabIndex={0}
        >
          {journal.rows.map((row) => {
            const archived = row.state === "archived";
            const released = row.state === "released" || archived;
            const expired = Date.parse(row.until) <= Date.now();
            return (
              <Box
                key={row.id}
                borderWidth="1px"
                rounded="md"
                p={3}
                fontSize="sm"
                overflowWrap="anywhere"
              >
                <Flex wrap="wrap" align="center" gap={2}>
                  <Text fontWeight="semibold">
                    {row.user} · {row.location}
                  </Text>
                  <Badge>{row.reason}</Badge>
                  <Badge
                    colorScheme={released ? "gray" : expired ? "orange" : "red"}
                  >
                    {archived
                      ? "Архив"
                      : released
                      ? "Снято"
                      : expired
                      ? "Снимается"
                      : "Ограничение"}
                  </Badge>
                </Flex>
                <Text mt={1}>
                  {row.started
                    ? new Date(row.started).toLocaleString()
                    : "Начало неизвестно"}{" "}
                  — {new Date(row.until).toLocaleString()}
                </Text>
                {row.until !== row.scheduled_until && (
                  <Text>
                    {row.state === "released"
                      ? "Снято досрочно."
                      : "Запрошено досрочное снятие."}{" "}
                    Плановый срок до{" "}
                    {new Date(row.scheduled_until).toLocaleString()}
                  </Text>
                )}
                {!released && (
                  <Text>
                    {expired
                      ? "Ожидаем подтверждения снятия от ноды."
                      : row.state === "pending"
                      ? "Ожидаем подтверждения запрета новых подключений."
                      : row.state === "applied"
                      ? "Новые подключения закрыты. Подтверждённых TCP-соединений не осталось."
                      : row.state === "partial"
                      ? "Часть передач может продолжаться. Проверьте конфигурацию и права ноды."
                      : row.state === "retry"
                      ? "Ошибка проверки TCP. Панель повторит попытку."
                      : "Проверяем оставшиеся TCP-соединения."}
                  </Text>
                )}
                {!released && !expired && row.revision !== null && (
                  <Button
                    mt={2}
                    size="sm"
                    isDisabled={busy}
                    onClick={() => load(journal.page, journal.filters, row)}
                  >
                    Снять ограничение
                  </Button>
                )}
              </Box>
            );
          })}
        </Stack>
      )}
      {journal &&
        (journal.page > 0 || journal.hasNext) &&
        (journal.page === 0 ? (
          <Button isDisabled={busy} onClick={() => load(1, journal.filters)}>
            Показать остальные · по 10
          </Button>
        ) : (
          <Flex wrap="wrap" align="center" gap={2}>
            <Button
              size="sm"
              isDisabled={busy}
              onClick={() => load(journal.page - 1, journal.filters)}
            >
              {t("previous")}
            </Button>
            <Text aria-live="polite">
              {t("panelSettings.torrentJournalPage", {
                page: journal.page + 1,
              })}
            </Text>
            <Button
              size="sm"
              isDisabled={busy || !journal.hasNext}
              onClick={() => load(journal.page + 1, journal.filters)}
            >
              {t("next")}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              isDisabled={busy}
              onClick={() => load(0, journal.filters)}
            >
              К первым 10
            </Button>
          </Flex>
        ))}
    </Stack>
  );
}
