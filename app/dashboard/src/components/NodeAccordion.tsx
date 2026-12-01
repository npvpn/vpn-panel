import {
  Alert,
  AlertIcon,
  Badge,
  Box,
  Button,
  Collapse,
  HStack,
  Text,
  VStack,
  useToast,
} from "@chakra-ui/react";
import { FetchNodesQueryKey, NodeType, useNodes } from "contexts/NodesContext";
import { FC, memo } from "react";
import { useTranslation } from "react-i18next";
import { useMutation, useQueryClient } from "react-query";
import "slick-carousel/slick/slick-theme.css";
import "slick-carousel/slick/slick.css";
import { generateErrorMessage } from "utils/toastHandler";
import { Status, UserApi } from "types/User";
import { useLoaderData } from "react-router-dom";
import { ReloadIcon } from "./Filters";
import { NodeModalStatusBadge } from "./NodeModalStatusBadge";
import { ManagedInboundRoutes } from "./ManagedInboundRoutes";
import { HaproxyPilotRoute } from "./HaproxyPilotRoute";
import { NodeHosts } from "./NodeHosts";
import { NodeAccordionForm } from "./NodeAccordionForm";
import { ChevronDownIcon } from "@heroicons/react/24/outline";

type AccordionInboundType = {
  onToggle: (id: number) => void;
  node: NodeType;
  isOpen: boolean;
  nodeSettings?: {
    min_node_version: string;
    certificate: string;
  };
};

export const NodeAccordion: FC<AccordionInboundType> = memo(
  ({ onToggle, node, isOpen, nodeSettings }) => {
    const { reconnectNode, setDeletingNode } = useNodes();
    const { t } = useTranslation();
    const admin = useLoaderData() as UserApi;
    const queryClient = useQueryClient();
    const toast = useToast();
    const handleDeleteNode = () => setDeletingNode(node);

    const { isLoading: isReconnecting, mutate: reconnect } = useMutation(
      reconnectNode.bind(null, node),
      {
        onSuccess: () => {
          queryClient.invalidateQueries(FetchNodesQueryKey);
        },
        onError: (error) => {
          generateErrorMessage(error, toast);
        },
      }
    );

    const nodeStatus: Status = isReconnecting
      ? "connecting"
      : node.status
      ? node.status
      : "error";

    return (
      <Box
        border="1px solid"
        _dark={{ borderColor: "gray.600" }}
        _light={{ borderColor: "gray.200" }}
        borderRadius="4px"
        p={1}
        w="full"
      >
        <Button
          variant="ghost"
          aria-expanded={isOpen}
          w="full"
          justifyContent="space-between"
          onClick={() => onToggle(node.id!)}
        >
          <HStack w="full" justifyContent="space-between" pr={2}>
            <HStack flex="1" minW={0} spacing={2}>
              <Text
                as="span"
                fontWeight="medium"
                fontSize="sm"
                textAlign="left"
                color="gray.700"
                _dark={{ color: "gray.300" }}
                noOfLines={1}
                title={node.name}
              >
                {node.name}
              </Text>
              {node.id != null && (
                <Badge
                  flexShrink={0}
                  fontFamily="mono"
                  userSelect="all"
                  onClick={(event) => event.stopPropagation()}
                >
                  ID: {node.id}
                </Badge>
              )}
            </HStack>
            <HStack>
              {node.xray_version && (
                <Badge
                  colorScheme="blue"
                  rounded="full"
                  display="inline-flex"
                  px={3}
                  py={1}
                >
                  <Text
                    textTransform="capitalize"
                    fontSize="0.7rem"
                    fontWeight="medium"
                    letterSpacing="tighter"
                  >
                    Xray {node.xray_version}
                  </Text>
                </Badge>
              )}
              {node.deletion_pending ? (
                <Badge colorScheme={node.message ? "red" : "orange"}>
                  {t(node.message ? "nodes.deletionFailed" : "nodes.deleting")}
                </Badge>
              ) : (
                node.status && <NodeModalStatusBadge status={nodeStatus} compact />
              )}
            </HStack>
          </HStack>
          <ChevronDownIcon
            width={16}
            style={{
              transform: isOpen ? "rotate(180deg)" : "rotate(0deg)",
              transition: "transform .2s",
            }}
          />
        </Button>
        <Collapse in={isOpen} animateOpacity>
          <Box px={2} pb={2}>
            <VStack pb={3} alignItems="flex-start">
              {node.message && (
                <Alert status="error" size="xs">
                  <AlertIcon w={4} />
                  <Text>{node.deletion_pending ? t("nodes.deletionRetry") : node.message}</Text>
                </Alert>
              )}
              {!node.deletion_pending && (node.status === "error" || node.status === "connecting") && (
                <Button
                  size="sm"
                  leftIcon={<ReloadIcon />}
                  onClick={() => reconnect()}
                  isLoading={isReconnecting}
                  loadingText={t("nodes.reconnecting")}
                >
                  {t("nodes.reconnect")}
                </Button>
              )}
            </VStack>
            {isOpen && admin.is_sudo && node.id != null && (
              <>
                {!node.deletion_pending && (
                  <ManagedInboundRoutes key={JSON.stringify([admin.username, node.id])} nodeId={node.id} operator={admin.username} />
                )}
                <NodeHosts nodeId={node.id} operator={admin.username} />
                {!node.deletion_pending && <HaproxyPilotRoute nodeId={node.id} operator={admin.username} />}
              </>
            )}
            {isOpen && !node.deletion_pending && (
              <NodeAccordionForm
                node={node}
                nodeSettings={nodeSettings}
                onDelete={handleDeleteNode}
              />
            )}
          </Box>
        </Collapse>
      </Box>
    );
  }
);
