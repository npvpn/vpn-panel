import {
  Alert,
  AlertDialog,
  AlertDialogBody,
  AlertDialogContent,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogOverlay,
  AlertIcon,
  Button,
  Badge,
  chakra,
  Flex,
  IconButton,
  ModalBody,
  Spinner,
  Text,
  Tooltip,
  VStack,
  Accordion,
  AccordionItem,
  AccordionButton,
  AccordionPanel,
  AccordionIcon,
  Divider,
  Link,
  Switch,
  FormControl,
  FormLabel,
} from "@chakra-ui/react";

import { TrashIcon } from "@heroicons/react/24/outline";
import dayjs from "dayjs";
import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { UserDevice } from "types/User";

// NPVPN-2148: несколько гео-баз и провайдер на одной странице — по РФ базы часто расходятся.
const checkIpUrl = (ip: string) =>
  `https://check-host.net/ip-info?host=${encodeURIComponent(ip)}`;

const DeleteDeviceIcon = chakra(TrashIcon, {
  baseStyle: {
    w: 4,
    h: 4,
  },
});

interface DeviceModalProps {
  devicesError: string | null;
  devicesLoading: boolean;
  devices: UserDevice[];
  deletingDeviceId: number | null;
  username: string;
  showHistory: boolean;
  setShowHistory: (value: boolean) => void;
  deleteDevice: (id: number) => void;
}

export const DevicesModal = ({
  devicesError,
  devicesLoading,
  devices,
  deletingDeviceId,
  username,
  showHistory,
  setShowHistory,
  deleteDevice,
}: DeviceModalProps) => {
  const { t } = useTranslation();
  // NPVPN-2291: корзина удаляла устройство сразу, одним кликом — его легко было
  // снести случайно. Теперь сначала подтверждение
  const [deviceToDelete, setDeviceToDelete] = useState<UserDevice | null>(null);
  const cancelDeleteRef = useRef<HTMLButtonElement>(null);

  const confirmDelete = () => {
    if (deviceToDelete) deleteDevice(deviceToDelete.id);
    setDeviceToDelete(null);
  };

  const isLinked = (status: string) => status === "active" || status === "limited";
  const visibleDevices = showHistory
    ? devices
    : devices.filter((device) => isLinked(device.status) || device.status === "disabled");

  const getStatusColor = (status?: string) => {
    if (!status || status.toLowerCase() === "active") return "green";
    if (status.toLowerCase() === "limited") return "orange";
    if (status.toLowerCase() === "revoked") return "red";
    return "gray";
  };

  return (
    // Скроллится само тело (у окна scrollBehavior="inside"). contain: докрутив
    // список до конца, колесо не прокручивает страницу под окном (лок прокрутки
    // страницы на время этого окна снят, см. UserDialog).
    <ModalBody overflow="auto" p={4} sx={{ overscrollBehavior: "contain" }}>
      <FormControl display="flex" alignItems="center" mb={3}>
        <FormLabel htmlFor="device-history" mb="0">
          {t("userDialog.showDeviceHistory")}
        </FormLabel>
        <Switch
          id="device-history"
          isChecked={showHistory}
          onChange={(event) => setShowHistory(event.target.checked)}
        />
      </FormControl>
      {devicesError && (
        <Alert status="error" mb={3}>
          <AlertIcon />
          {devicesError}
        </Alert>
      )}
      {devicesLoading ? (
        <Flex justifyContent="center" py="6">
          <Spinner />
        </Flex>
      ) : visibleDevices.length ? (
        <Accordion allowToggle>
          {visibleDevices.map((device) => (
            <AccordionItem
              key={device.id}
              borderWidth="1px"
              borderRadius="lg"
              mb={2}
            >
              {/* Удаление — рядом с AccordionButton, а не внутри: <button> в
                  <button> — невалидная разметка (React предупреждал в консоли),
                  и клик по корзине пришлось бы глушить stopPropagation. */}
              <Flex
                align="center"
                borderRadius="lg"
                _hover={{ bg: "gray.100", _dark: { bg: "gray.600" } }}
                pr={2}
              >
              <AccordionButton
                _hover={{}}
                borderRadius="lg"
                px={3}
                py={2}
                flex="1"
                minW={0}
              >
                <Flex flex="1" align="center" minW={0} gap={4}>
                  {/* HWID */}
                  <Text
                    flex={{ base: 1, md: 2 }}
                    fontSize="sm"
                    fontFamily="mono"
                    fontWeight="bold"
                    noOfLines={1}
                  >
                    {device.hwid}
                  </Text>

                  {/* Model */}
                  <Text
                    flex={1}
                    fontSize="sm"
                    color="gray.600"
                    _dark={{ color: "gray.300" }}
                    noOfLines={1}
                    display={{ base: "none", md: "block" }}
                  >
                    {device.device_model || "-"}
                  </Text>

                  {/* OS */}
                  <Text
                    flex={1}
                    fontSize="sm"
                    color="gray.600"
                    _dark={{ color: "gray.300" }}
                    noOfLines={1}
                    display={{ base: "none", lg: "block" }}
                  >
                    {device.device_os || "-"}
                  </Text>

                  {/* Version */}
                  <Text
                    flex={1}
                    fontSize="sm"
                    color="gray.600"
                    _dark={{ color: "gray.300" }}
                    noOfLines={1}
                    display={{ base: "none", xl: "block" }}
                  >
                    {device.ver_os || "-"}
                  </Text>

                  {/* IP — текстом: ссылка внутри AccordionButton раскрывала бы аккордеон */}
                  <Text
                    flex={1.2}
                    fontSize="sm"
                    fontFamily="mono"
                    color="gray.600"
                    _dark={{ color: "gray.300" }}
                    noOfLines={1}
                    display={{ base: "none", lg: "block" }}
                  >
                    {device.last_ip || "-"}
                  </Text>

                  {/* Last Seen */}
                  <Text
                    flex={1.3}
                    fontSize="sm"
                    color="gray.600"
                    _dark={{ color: "gray.300" }}
                    noOfLines={1}
                    display={{ base: "none", "2xl": "block" }}
                  >
                    {device.last_seen
                      ? dayjs(device.last_seen).format("YYYY-MM-DD HH:mm")
                      : "-"}
                  </Text>

                  <Badge
                    colorScheme={getStatusColor(device.status)}
                    flexShrink={0}
                  >
                    {t(`userDialog.deviceStatus.${device.status}`)}
                  </Badge>

                  <AccordionIcon flexShrink={0} />
                </Flex>
              </AccordionButton>
                {isLinked(device.status) && (
                  <Tooltip label={t("userDialog.unlinkDevice")} placement="top">
                    <IconButton
                      aria-label={t("userDialog.unlinkDevice")}
                      size="xs"
                      variant="ghost"
                      colorScheme="red"
                      icon={<DeleteDeviceIcon />}
                      isLoading={deletingDeviceId === device.id}
                      isDisabled={deletingDeviceId !== null || devicesLoading}
                      onClick={() => setDeviceToDelete(device)}
                      flexShrink={0}
                      minW="28px"
                      h="28px"
                    />
                  </Tooltip>
                )}
              </Flex>

              <AccordionPanel pb={4} pt={3}>
                <VStack align="start" spacing={2.5} divider={<Divider />}>
                  {/* HWID */}
                  <Flex w="full" justify="space-between" align="center">
                    <Text
                      fontSize="sm"
                      color="gray.500"
                      fontWeight="medium"
                      flexShrink={0}
                    >
                      HWID:
                    </Text>
                    <Text
                      fontSize="sm"
                      fontFamily="mono"
                      wordBreak="break-all"
                      color="gray.800"
                      _dark={{ color: "white" }}
                      textAlign="right"
                      ml={4}
                    >
                      {device.hwid}
                    </Text>
                  </Flex>

                  {/* Device OS */}
                  <Flex w="full" justify="space-between" align="center">
                    <Text
                      fontSize="sm"
                      color="gray.500"
                      fontWeight="medium"
                      flexShrink={0}
                    >
                      {t("userDialog.deviceOs")}:
                    </Text>
                    <Text
                      fontSize="sm"
                      color="gray.800"
                      _dark={{ color: "white" }}
                      textAlign="right"
                      ml={4}
                    >
                      {device.device_os || "-"}
                    </Text>
                  </Flex>

                  {/* Version OS */}
                  <Flex w="full" justify="space-between" align="center">
                    <Text
                      fontSize="sm"
                      color="gray.500"
                      fontWeight="medium"
                      flexShrink={0}
                    >
                      {t("userDialog.deviceVerOs")}:
                    </Text>
                    <Text
                      fontSize="sm"
                      color="gray.800"
                      _dark={{ color: "white" }}
                      textAlign="right"
                      ml={4}
                    >
                      {device.ver_os || "-"}
                    </Text>
                  </Flex>

                  {/* Device Model */}
                  <Flex w="full" justify="space-between" align="center">
                    <Text
                      fontSize="sm"
                      color="gray.500"
                      fontWeight="medium"
                      flexShrink={0}
                    >
                      {t("userDialog.deviceModel")}:
                    </Text>
                    <Text
                      fontSize="sm"
                      color="gray.800"
                      _dark={{ color: "white" }}
                      textAlign="right"
                      ml={4}
                    >
                      {device.device_model || "-"}
                    </Text>
                  </Flex>

                  {/* User-Agent */}
                  <Flex w="full" justify="space-between" align="flex-start">
                    <Text
                      fontSize="sm"
                      color="gray.500"
                      fontWeight="medium"
                      flexShrink={0}
                    >
                      User-Agent:
                    </Text>
                    <Text
                      fontSize="sm"
                      color="gray.800"
                      _dark={{ color: "white" }}
                      wordBreak="break-all"
                      textAlign="right"
                      ml={4}
                      flex={1}
                    >
                      {device.user_agent || "-"}
                    </Text>
                  </Flex>

                  {/* First Seen */}
                  <Flex w="full" justify="space-between" align="center">
                    <Text
                      fontSize="sm"
                      color="gray.500"
                      fontWeight="medium"
                      flexShrink={0}
                    >
                      {t("userDialog.deviceFirstSeen")}:
                    </Text>
                    <Text
                      fontSize="sm"
                      color="gray.800"
                      _dark={{ color: "white" }}
                      textAlign="right"
                      ml={4}
                    >
                      {device.first_seen
                        ? dayjs(device.first_seen).format("YYYY-MM-DD HH:mm")
                        : "-"}
                    </Text>
                  </Flex>

                  {/* IP */}
                  <Flex w="full" justify="space-between" align="center">
                    <Text
                      fontSize="sm"
                      color="gray.500"
                      fontWeight="medium"
                      flexShrink={0}
                    >
                      {t("userDialog.deviceIp")}:
                    </Text>
                    {device.last_ip ? (
                      <Link
                        href={checkIpUrl(device.last_ip)}
                        isExternal
                        rel="noopener noreferrer"
                        fontSize="sm"
                        fontFamily="mono"
                        color="blue.500"
                        textDecoration="underline"
                        _hover={{ color: "blue.600" }}
                        ml={4}
                      >
                        {device.last_ip}
                      </Link>
                    ) : (
                      <Text
                        fontSize="sm"
                        color="gray.800"
                        _dark={{ color: "white" }}
                        textAlign="right"
                        ml={4}
                      >
                        -
                      </Text>
                    )}
                  </Flex>

                  {/* Last Seen */}
                  <Flex w="full" justify="space-between" align="center">
                    <Text
                      fontSize="sm"
                      color="gray.500"
                      fontWeight="medium"
                      flexShrink={0}
                    >
                      {t("userDialog.deviceLastSeen")}:
                    </Text>
                    <Text
                      fontSize="sm"
                      color="gray.800"
                      _dark={{ color: "white" }}
                      textAlign="right"
                      ml={4}
                    >
                      {device.last_seen
                        ? dayjs(device.last_seen).format("YYYY-MM-DD HH:mm")
                        : "-"}
                    </Text>
                  </Flex>

                  {/* Status */}
                  <Flex w="full" justify="space-between" align="center">
                    <Text
                      fontSize="sm"
                      color="gray.500"
                      fontWeight="medium"
                      flexShrink={0}
                    >
                      {t("userDialog.status", "Status")}:
                    </Text>
                    <Badge colorScheme={getStatusColor(device.status)}>
                      {t(`userDialog.deviceStatus.${device.status}`)}
                    </Badge>
                  </Flex>
                </VStack>
              </AccordionPanel>
            </AccordionItem>
          ))}
        </Accordion>
      ) : (
        <Flex
          direction="column"
          align="center"
          justify="center"
          py={8}
          px={6}
        >
          <Text color="gray.500" fontSize="md" textAlign="center">
            {t(devices.length
              ? "userDialog.noLinkedDevices"
              : "userDialog.devicesEmpty"
            )}
          </Text>
        </Flex>
      )}
      {/* не по центру: окно «Устройства» стоит вверху, и подтверждение открывается
          поверх него, а не отдельно в середине экрана */}
      <AlertDialog
        isOpen={!!deviceToDelete}
        leastDestructiveRef={cancelDeleteRef}
        onClose={() => setDeviceToDelete(null)}
      >
        <AlertDialogOverlay>
          <AlertDialogContent>
            <AlertDialogHeader>
              {t("userDialog.deviceDeleteConfirm.title")}
            </AlertDialogHeader>
            <AlertDialogBody>
              <Text fontSize="sm">
                {t("userDialog.deviceDeleteConfirm.prompt", {
                  device:
                    deviceToDelete?.device_model || deviceToDelete?.hwid || "",
                  username,
                })}
              </Text>
            </AlertDialogBody>
            <AlertDialogFooter>
              <Button
                ref={cancelDeleteRef}
                onClick={() => setDeviceToDelete(null)}
              >
                {t("cancel")}
              </Button>
              <Button colorScheme="red" ml={3} onClick={confirmDelete}>
                {t("userDialog.unlinkDevice")}
              </Button>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialogOverlay>
      </AlertDialog>
    </ModalBody>
  );
};
