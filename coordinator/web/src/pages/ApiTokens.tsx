import { useState } from "react";
import {
  Box, Button, Code, Heading, HStack, Table, Tbody, Td, Text, Th, Thead, Tr,
  Modal, ModalBody, ModalContent, ModalCloseButton, ModalFooter, ModalHeader, ModalOverlay,
  FormControl, FormLabel, Input, Select, useDisclosure, useToast, Alert, AlertIcon,
} from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { authApi, ApiToken } from "../api/auth";

const EXPIRY_OPTIONS: { label: string; days: number | null }[] = [
  { label: "30 days", days: 30 },
  { label: "90 days", days: 90 },
  { label: "1 year", days: 365 },
  { label: "Never", days: null },
];

function fmtDate(ts: number | null): string {
  return ts ? new Date(ts * 1000).toLocaleString() : "—";
}

export default function ApiTokens() {
  const qc = useQueryClient();
  const toast = useToast();
  const { data: tokens = [] } = useQuery({ queryKey: ["api-tokens"], queryFn: authApi.listTokens });
  const invalidate = () => qc.invalidateQueries({ queryKey: ["api-tokens"] });

  const create = useDisclosure();
  const [name, setName] = useState("");
  const [expiry, setExpiry] = useState("90");
  // Plaintext of a just-created token. Held only in component state and
  // dropped when the dialog closes; the API never returns it again.
  const [plaintext, setPlaintext] = useState<string | null>(null);

  const createM = useMutation({
    mutationFn: () => authApi.createToken(name, expiry === "never" ? null : Number(expiry)),
    onSuccess: (t) => {
      invalidate();
      create.onClose();
      setName("");
      setExpiry("90");
      setPlaintext(t.token);
    },
    onError: (e: unknown) =>
      toast({ status: "error", title: e instanceof Error ? e.message : String(e) }),
  });

  const [pendingRevoke, setPendingRevoke] = useState<ApiToken | null>(null);
  const revokeM = useMutation({
    mutationFn: (id: number) => authApi.revokeToken(id),
    onSuccess: () => { invalidate(); setPendingRevoke(null); },
    onError: (e: unknown) =>
      toast({ status: "error", title: e instanceof Error ? e.message : String(e) }),
  });

  const copy = async () => {
    if (!plaintext) return;
    try {
      await navigator.clipboard.writeText(plaintext);
      toast({ status: "success", title: "Copied to clipboard" });
    } catch {
      toast({ status: "warning", title: "Copy failed — select the token and copy it manually" });
    }
  };

  return (
    <Box p={4}>
      <HStack mb={2}>
        <Heading size="md">API tokens</Heading>
        <Button ml="auto" onClick={create.onOpen}>New token</Button>
      </HStack>
      <Text mb={4} fontSize="sm" color="text.secondary">
        Personal tokens let scripts and agents call the API as you, with your role. Send as{" "}
        <Code>Authorization: Bearer &lt;token&gt;</Code>.
      </Text>

      {tokens.length === 0 ? (
        <Text fontSize="sm" color="text.secondary">No tokens yet.</Text>
      ) : (
        <Table size="sm">
          <Thead>
            <Tr>
              <Th>Name</Th>
              <Th>Token</Th>
              <Th>Created</Th>
              <Th>Expires</Th>
              <Th>Last used</Th>
              <Th></Th>
            </Tr>
          </Thead>
          <Tbody>
            {tokens.map((t) => (
              <Tr key={t.id}>
                <Td>{t.name}</Td>
                <Td><Code fontSize="xs">{t.prefix}…</Code></Td>
                <Td>{fmtDate(t.created_at)}</Td>
                <Td>{t.expires_at ? fmtDate(t.expires_at) : "never"}</Td>
                <Td>{t.last_used_at ? fmtDate(t.last_used_at) : "never"}</Td>
                <Td>
                  <Button size="xs" colorScheme="red" onClick={() => setPendingRevoke(t)}>
                    Revoke
                  </Button>
                </Td>
              </Tr>
            ))}
          </Tbody>
        </Table>
      )}

      {/* Create modal */}
      <Modal isOpen={create.isOpen} onClose={create.onClose}>
        <ModalOverlay />
        <ModalContent>
          <ModalHeader>New API token</ModalHeader>
          <ModalCloseButton />
          <ModalBody>
            <FormControl mb={3}>
              <FormLabel htmlFor="token-name">Name</FormLabel>
              <Input
                id="token-name"
                placeholder="e.g. health-check-bot"
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            </FormControl>
            <FormControl>
              <FormLabel htmlFor="token-expiry">Expires</FormLabel>
              <Select id="token-expiry" value={expiry} onChange={(e) => setExpiry(e.target.value)}>
                {EXPIRY_OPTIONS.map((o) => (
                  <option key={o.label} value={o.days === null ? "never" : String(o.days)}>
                    {o.label}
                  </option>
                ))}
              </Select>
            </FormControl>
          </ModalBody>
          <ModalFooter>
            <Button mr={2} onClick={create.onClose}>Cancel</Button>
            <Button
              onClick={() => createM.mutate()}
              isLoading={createM.isPending}
              isDisabled={!name.trim()}
            >
              Create
            </Button>
          </ModalFooter>
        </ModalContent>
      </Modal>

      {/* Show-once plaintext */}
      <Modal isOpen={!!plaintext} onClose={() => setPlaintext(null)} size="xl">
        <ModalOverlay />
        <ModalContent>
          <ModalHeader>Copy your new token</ModalHeader>
          <ModalBody>
            <Alert status="warning" mb={3} fontSize="sm">
              <AlertIcon />
              This is the only time the token is shown. Store it somewhere safe.
            </Alert>
            <Code
              data-testid="new-token"
              display="block"
              p={2}
              whiteSpace="pre-wrap"
              wordBreak="break-all"
            >
              {plaintext}
            </Code>
          </ModalBody>
          <ModalFooter>
            <Button mr={2} onClick={copy}>Copy</Button>
            <Button onClick={() => setPlaintext(null)}>Done</Button>
          </ModalFooter>
        </ModalContent>
      </Modal>

      {/* Revoke confirm */}
      <Modal isOpen={!!pendingRevoke} onClose={() => setPendingRevoke(null)}>
        <ModalOverlay />
        <ModalContent>
          <ModalHeader>Revoke token?</ModalHeader>
          <ModalBody>
            Revoke <b>{pendingRevoke?.name}</b>? Anything using it will stop working immediately.
          </ModalBody>
          <ModalFooter>
            <Button mr={2} onClick={() => setPendingRevoke(null)}>Cancel</Button>
            <Button
              colorScheme="red"
              onClick={() => revokeM.mutate(pendingRevoke!.id)}
              isLoading={revokeM.isPending}
            >
              Confirm revoke
            </Button>
          </ModalFooter>
        </ModalContent>
      </Modal>
    </Box>
  );
}
