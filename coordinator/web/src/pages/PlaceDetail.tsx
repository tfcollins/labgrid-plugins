import { useEffect, useMemo, useState } from "react";
import { Link as RLink, useParams } from "react-router-dom";
import {
  Box, Code, Heading, HStack, Button, Badge, Table, Tbody, Td, Th, Thead, Tr,
  Text, Spinner, Modal, ModalOverlay, ModalContent, ModalHeader, ModalBody,
  ModalFooter, ModalCloseButton, FormControl, FormLabel, Select, Input,
  useDisclosure, useToast, IconButton, Tag, TagLabel, Flex, Link, Stack,
} from "@chakra-ui/react";
import StatusPill from "../components/ui/StatusPill";
import { MdDelete, MdEdit, MdAdd, MdHealing } from "react-icons/md";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api, type RecoverOptions } from "../api/client";
import { useAuth } from "../auth/AuthContext";
import { isPowerResource } from "../api/power";
import { isSDMuxResource } from "../api/sdmux";
import PowerControls from "../components/PowerControls";
import SDMuxControls from "../components/SDMuxControls";
import DownloadEnvModal from "../components/DownloadEnvModal";
import NetBoxSection from "../components/NetBoxSection";
import HoldStatusText from "../components/HoldStatusText";
import PlaceTimeoutControl from "../components/PlaceTimeoutControl";
import { useNowSeconds, usePlaceTimeouts } from "../hooks/usePlaceTimeouts";
import RelatedPanel from "../components/RelatedPanel";
import Term from "../components/Term";
import { useRelationships } from "../hooks/useRelationships";
import { useRecentPlaces } from "../hooks/useRecentPlaces";
import { useReservationsLive } from "../hooks/useReservations";
import { formatAge } from "../lib/formatAge";

const REQUIRED_TAG_KEYS = ["board-location", "carrier", "daughter-board"] as const;

interface TagRow {
  key: string;
  value: string;
}

/** Group class names with counts: ["a","a","b"] -> "2 a, 1 b". */
function summarizeByClass(classes: string[]): string {
  const counts = new Map<string, number>();
  for (const c of classes) counts.set(c, (counts.get(c) ?? 0) + 1);
  return [...counts.entries()]
    .sort()
    .map(([cls, n]) => `${n} ${cls}`)
    .join(", ");
}

export default function PlaceDetail() {
  const { name = "" } = useParams();
  const { user } = useAuth();
  const qc = useQueryClient();
  const toast = useToast();

  const { placeToExporters, placeToMissingMatches } = useRelationships();
  const { record } = useRecentPlaces();

  const matchModal = useDisclosure();
  const downloadModal = useDisclosure();
  const tagsModal = useDisclosure();
  const recoverModal = useDisclosure();
  const [tagRows, setTagRows] = useState<TagRow[]>([]);
  const [recoverySource, setRecoverySource] = useState<"release" | "image">("release");
  const [recoveryRelease, setRecoveryRelease] = useState("2023_R2_P1");
  const [recoveryImage, setRecoveryImage] = useState<File | undefined>();

  useEffect(() => {
    if (name) record(name);
  }, [name, record]);

  const { data: place, isLoading } = useQuery({
    queryKey: ["place", name],
    queryFn: () => api.getPlace(name),
    // An automatic release happens server-side; keep the holder and countdown honest.
    refetchInterval: 30_000,
  });
  const { data: timeouts } = usePlaceTimeouts();
  const now = useNowSeconds();
  const { data: allResources = [] } = useQuery({
    queryKey: ["resources"],
    queryFn: () => api.getResources(),
  });

  const { data: reservations = [] } = useReservationsLive();

  useEffect(() => {
    if (tagsModal.isOpen && place) {
      setTagRows(Object.entries(place.tags).map(([key, value]) => ({ key, value })));
    }
  }, [tagsModal.isOpen, place]);

  const myReservation = useMemo(
    () => place?.reservation ? reservations.find((r) => r.token === place.reservation) : null,
    [place, reservations],
  );

  // The API can refuse either one (someone else got there first, not the
  // owner any more); say so and show the place as it is now.
  const onHoldChangeFailed = (title: string) => (e: unknown) => {
    qc.invalidateQueries({ queryKey: ["place", name] });
    toast({ status: "error", title, description: e instanceof Error ? e.message : String(e) });
  };
  const acquireM = useMutation({
    mutationFn: () => api.acquirePlace(name),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["place", name] }),
    onError: onHoldChangeFailed("Acquire failed"),
  });
  const releaseM = useMutation({
    mutationFn: () => api.releasePlace(name),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["place", name] }),
    onError: onHoldChangeFailed("Release failed"),
  });
  const forceReleaseM = useMutation({
    // Name the hold the admin confirmed, so a place that changed hands since
    // the page last refreshed is refused instead of released.
    mutationFn: (seen: { holder: string; acquiredAt: number | null }) =>
      api.releasePlace(name, {
        force: true,
        expectedHolder: seen.holder,
        expectedAcquiredAt: seen.acquiredAt,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["place", name] });
      qc.invalidateQueries({ queryKey: ["places"] });
      toast({ status: "success", title: "Place released" });
    },
    onError: onHoldChangeFailed("Force release failed"),
  });

  const addMatchM = useMutation({
    mutationFn: (pattern: string) => api.addPlaceMatch(name, pattern),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["place", name] });
      toast({ status: "success", title: "Match added", duration: 2000 });
    },
    onError: (e: unknown) =>
      toast({ status: "error", title: e instanceof Error ? e.message : String(e) }),
  });
  const deleteMatchM = useMutation({
    mutationFn: (pattern: string) => api.deletePlaceMatch(name, pattern),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["place", name] }),
  });

  const setTagsM = useMutation({
    mutationFn: (tags: Record<string, string>) => api.setPlaceTags(name, tags),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["place", name] });
      qc.invalidateQueries({ queryKey: ["places"] });
      toast({ status: "success", title: "Tags updated" });
      tagsModal.onClose();
    },
    onError: (e: unknown) =>
      toast({
        status: "error",
        title: "Update failed",
        description: e instanceof Error ? e.message : String(e),
      }),
  });
  const recoverM = useMutation({
    mutationFn: (options: RecoverOptions) => api.recoverPlace(name, options),
    onSuccess: () => {
      toast({ status: "success", title: "Recovery complete" });
      recoverModal.onClose();
    },
    onError: (e: unknown) =>
      toast({
        status: "error",
        title: "Recovery failed",
        description: e instanceof Error ? e.message : String(e),
      }),
  });

  const [exporter, setExporter] = useState("");
  const [group, setGroup] = useState("");
  const [cls, setCls] = useState("*");

  // For dropdowns
  const exporters = useMemo(
    () => Array.from(new Set(allResources.map((r) => r.exporter))).sort(),
    [allResources]
  );
  const groups = useMemo(
    () =>
      Array.from(
        new Set(allResources.filter((r) => r.exporter === exporter).map((r) => r.group))
      ).sort(),
    [allResources, exporter]
  );
  const classes = useMemo(
    () =>
      Array.from(
        new Set(
          allResources
            .filter((r) => r.exporter === exporter && (group === "" || r.group === group))
            .map((r) => r.cls)
        )
      ).sort(),
    [allResources, exporter, group]
  );

  const placeResources = useMemo(
    () => {
      if (!place) return [];
      return allResources.filter((r) =>
        place.matches.some(
          (m) =>
            m.exporter === r.exporter &&
            m.group === r.group &&
            (m.cls === "*" || m.cls === r.cls)
        )
      );
    },
    [allResources, place]
  );

  const resourceClasses = useMemo(
    () => new Set(placeResources.map((r) => r.cls)),
    [placeResources],
  );

  if (isLoading || !place) return <Spinner />;

  const owner = place.acquired_username;
  const isOwner = owner != null && user?.username === owner;
  // Held from outside the dashboard (CI runner, labgrid-client): labgrid names
  // the holder but no dashboard user owns it.
  const holder = place.acquired;
  const canAcquire = owner == null && !holder && user != null;
  const canForceRelease = user?.role === "admin" && !!holder && !isOwner;

  const confirmForceRelease = () => {
    const who = owner ?? holder;
    if (
      window.confirm(
        `Force release ${place.name}? It is held by ${who}. ` +
          `Anything they are running on the board loses it.`,
      )
    ) {
      forceReleaseM.mutate({ holder: holder!, acquiredAt: place.acquired_at ?? null });
    }
  };
  const canEdit = user != null && (owner == null || isOwner || user.role === "admin");

  const submitMatch = () => {
    if (!exporter || !group) {
      toast({ status: "warning", title: "Pick exporter + group" });
      return;
    }
    const pattern = `${exporter}/${group}/${cls || "*"}`;
    addMatchM.mutate(pattern, {
      onSettled: () => {
        matchModal.onClose();
        setExporter(""); setGroup(""); setCls("*");
      },
    });
  };

  return (
    <Flex gap={6} align="flex-start" direction={{ base: "column", md: "row" }}>
      <Box flex="1" minW={0}>
        <HStack mb={4}>
          <Heading size="md">{place.name}</Heading>
          {owner && <StatusPill status="acquired">acquired by <Term name="acquire">{owner}</Term></StatusPill>}
          {!owner && holder && <StatusPill status="acquired">held by {holder}</StatusPill>}
          <HStack ml="auto" spacing={2}>
            <Button size="sm" variant="outline" onClick={downloadModal.onOpen}>
              Download env yaml
            </Button>
            {canAcquire && (
              <Button onClick={() => acquireM.mutate()} isLoading={acquireM.isPending}>
                Acquire
              </Button>
            )}
            {isOwner && (
              <Button colorScheme="red" onClick={() => releaseM.mutate()} isLoading={releaseM.isPending}>
                Release
              </Button>
            )}
            {canForceRelease && (
              <Button
                colorScheme="red"
                variant="outline"
                onClick={confirmForceRelease}
                isLoading={forceReleaseM.isPending}
              >
                Force release
              </Button>
            )}
            {(isOwner || user?.role === "admin") && (
              <Button colorScheme="orange" leftIcon={<MdHealing />} onClick={recoverModal.onOpen}>
                Recover
              </Button>
            )}
          </HStack>
        </HStack>

        {place.comment && <Text mb={4} color="text.secondary">{place.comment}</Text>}

        <HStack mb={4} spacing={4} flexWrap="wrap">
          <PlaceTimeoutControl placeName={place.name} />
          <HoldStatusText place={place} timeouts={timeouts} now={now} fontSize="sm" />
        </HStack>

        <HStack mb={2}>
          <Heading size="sm">Tags</Heading>
          {canEdit && (
            <Button ml="auto" size="xs" leftIcon={<MdEdit />} onClick={tagsModal.onOpen}>
              Edit tags
            </Button>
          )}
        </HStack>
        <HStack spacing={1} mb={4} flexWrap="wrap">
          {Object.entries(place.tags).length === 0 ? (
            <Text color="gray.500" fontSize="sm">No tags</Text>
          ) : (
            Object.entries(place.tags).map(([k, v]) => (
              <Tag key={k} size="sm" colorScheme="adi" variant="subtle">
                <TagLabel>{k}={v}</TagLabel>
              </Tag>
            ))
          )}
        </HStack>

        <HStack mb={2}>
          <Heading size="sm">Resource matches</Heading>
          {canEdit && (
            <Button ml="auto" size="xs" onClick={matchModal.onOpen}>
              + Add match
            </Button>
          )}
        </HStack>
        {place.matches.length === 0 ? (
          <Text color="text.secondary" mb={4} fontSize="sm">
            No matches yet — add one to attach exporter resources to this place.
          </Text>
        ) : (
          <Table size="sm" mb={4}>
            <Thead>
              <Tr>
                <Th>Pattern</Th><Th>Rename</Th><Th></Th>
              </Tr>
            </Thead>
            <Tbody>
              {place.matches.map((m, i) => {
                const pattern = `${m.exporter}/${m.group}/${m.cls}${m.name ? "/" + m.name : ""}`;
                return (
                  <Tr key={i}>
                    <Td><Tag>{pattern}</Tag></Td>
                    <Td>{m.rename ?? ""}</Td>
                    <Td>
                      {canEdit && (
                        <IconButton
                          aria-label="Delete match" size="xs" variant="ghost"
                          icon={<MdDelete />}
                          onClick={() => deleteMatchM.mutate(pattern)}
                        />
                      )}
                    </Td>
                  </Tr>
                );
              })}
            </Tbody>
          </Table>
        )}

        <Heading size="sm" mb={2}>Resources</Heading>
        {placeResources.length === 0 ? (
          <Text color="text.secondary" fontSize="sm">
            No resources match. Add a resource match above (or check that the
            exporter is online).
          </Text>
        ) : (
          <Table size="sm">
            <Thead>
              <Tr>
                <Th>Class</Th><Th>Name</Th><Th>Exporter</Th><Th>Avail</Th><Th></Th>
              </Tr>
            </Thead>
            <Tbody>
              {placeResources.map((r) => (
                <Tr key={`${r.exporter}/${r.group}/${r.cls}/${r.name}`}>
                  <Td>{r.cls}</Td>
                  <Td>{r.name}</Td>
                  <Td>{r.exporter}</Td>
                  <Td><StatusPill status={r.avail ? "free" : "degraded"}>{r.avail ? "yes" : "no"}</StatusPill></Td>
                  <Td>
                    {r.cls === "NetworkSerialPort" && isOwner && (
                      <Button
                        as={RLink}
                        size="xs"
                        to={`/places/${encodeURIComponent(name)}/console/${encodeURIComponent(r.name)}`}
                      >
                        Open Console
                      </Button>
                    )}
                    {isPowerResource(r.cls) && (
                      <PowerControls place={name} resource={r.name} enabled={isOwner} />
                    )}
                    {isSDMuxResource(r.cls) && (
                      <SDMuxControls place={name} resource={r.name} enabled={isOwner} />
                    )}
                  </Td>
                </Tr>
              ))}
            </Tbody>
          </Table>
        )}

        {/* Add match modal */}
        <Modal isOpen={matchModal.isOpen} onClose={matchModal.onClose}>
          <ModalOverlay />
          <ModalContent>
            <ModalHeader>Add resource match</ModalHeader>
            <ModalCloseButton />
            <ModalBody>
              <FormControl mb={3}>
                <FormLabel htmlFor="exporter">Exporter</FormLabel>
                <Select
                  id="exporter" value={exporter}
                  onChange={(e) => { setExporter(e.target.value); setGroup(""); setCls("*"); }}
                  placeholder="Select an exporter"
                >
                  {exporters.map((e) => <option key={e} value={e}>{e}</option>)}
                </Select>
              </FormControl>
              <FormControl mb={3}>
                <FormLabel htmlFor="group">Group</FormLabel>
                <Select
                  id="group" value={group}
                  onChange={(e) => { setGroup(e.target.value); setCls("*"); }}
                  placeholder="Select a group" isDisabled={!exporter}
                >
                  {groups.map((g) => <option key={g} value={g}>{g}</option>)}
                </Select>
              </FormControl>
              <FormControl>
                <FormLabel htmlFor="cls">Resource class</FormLabel>
                <Select
                  id="cls" value={cls}
                  onChange={(e) => setCls(e.target.value)}
                  isDisabled={!group}
                >
                  <option value="*">* (all classes)</option>
                  {classes.map((c) => <option key={c} value={c}>{c}</option>)}
                </Select>
              </FormControl>
              <Text fontSize="xs" color="text.secondary" mt={3}>
                Pattern preview:{" "}
                <code>{exporter && group ? `${exporter}/${group}/${cls || "*"}` : "—"}</code>
              </Text>
            </ModalBody>
            <ModalFooter>
              <Button mr={2} onClick={matchModal.onClose}>Cancel</Button>
              <Button onClick={submitMatch} isLoading={addMatchM.isPending}>
                Add match
              </Button>
            </ModalFooter>
          </ModalContent>
        </Modal>

        <DownloadEnvModal
          isOpen={downloadModal.isOpen}
          onClose={downloadModal.onClose}
          placeName={name}
          resourceClasses={resourceClasses}
        />

        {/* Recover confirm modal */}
        <Modal isOpen={recoverModal.isOpen} onClose={recoverModal.onClose}>
          <ModalOverlay />
          <ModalContent>
            <ModalHeader>Recover board?</ModalHeader>
            <ModalCloseButton />
            <ModalBody>
              <Text>
                This reflashes the full SD card (erasing it) and runs for several minutes. The place
                stays held for the duration. The request is synchronous — if a proxy or the browser
                times out first, recovery keeps running on the server.
              </Text>
              <FormControl mt={4}>
                <FormLabel htmlFor="recovery-source">Image source</FormLabel>
                <Select
                  id="recovery-source"
                  value={recoverySource}
                  onChange={(e) => setRecoverySource(e.target.value as "release" | "image")}
                >
                  <option value="release">Kuiper release</option>
                  <option value="image">Custom .img file</option>
                </Select>
              </FormControl>
              {recoverySource === "release" ? (
                <FormControl mt={3}>
                  <FormLabel htmlFor="recovery-release">Kuiper release</FormLabel>
                  <Select
                    id="recovery-release"
                    value={recoveryRelease}
                    onChange={(e) => setRecoveryRelease(e.target.value)}
                  >
                    <option value="2023_R2_P1">2023_R2_P1</option>
                    <option value="2019_R1">2019_R1</option>
                    <option value="2018_R2">2018_R2</option>
                  </Select>
                </FormControl>
              ) : (
                <FormControl mt={3} isRequired>
                  <FormLabel htmlFor="recovery-image">Custom SD image</FormLabel>
                  <Input
                    id="recovery-image"
                    type="file"
                    accept=".img"
                    onChange={(e) => setRecoveryImage(e.target.files?.[0])}
                  />
                  <Text mt={1} fontSize="xs" color="text.secondary">
                    Upload a raw .img file. It is removed from the server after this recovery completes.
                  </Text>
                </FormControl>
              )}
            </ModalBody>
            <ModalFooter>
              <Button mr={2} onClick={recoverModal.onClose}>Cancel</Button>
              <Button
                colorScheme="red"
                isLoading={recoverM.isPending}
                isDisabled={recoverySource === "image" && !recoveryImage}
                onClick={() => recoverM.mutate(
                  recoverySource === "release"
                    ? { release: recoveryRelease }
                    : { image: recoveryImage },
                )}
              >
                Recover board
              </Button>
            </ModalFooter>
          </ModalContent>
        </Modal>

        {/* Edit tags modal */}
        <Modal isOpen={tagsModal.isOpen} onClose={tagsModal.onClose}>
          <ModalOverlay />
          <ModalContent>
            <ModalHeader>Edit tags</ModalHeader>
            <ModalCloseButton />
            <ModalBody>
              <Stack spacing={2}>
                {tagRows.map((row, i) => {
                  const isRequired = (REQUIRED_TAG_KEYS as readonly string[]).includes(row.key);
                  return (
                    <HStack key={i}>
                      <Input
                        placeholder="key"
                        value={row.key}
                        isReadOnly={isRequired}
                        aria-label={`Tag ${i} key`}
                        onChange={(e) =>
                          setTagRows((cur) => cur.map((r, j) => (j === i ? { ...r, key: e.target.value } : r)))
                        }
                      />
                      <Input
                        placeholder="value"
                        value={row.value}
                        aria-label={`Tag ${i} value`}
                        onChange={(e) =>
                          setTagRows((cur) => cur.map((r, j) => (j === i ? { ...r, value: e.target.value } : r)))
                        }
                      />
                      {!isRequired && (
                        <IconButton
                          aria-label="Remove tag"
                          icon={<MdDelete />}
                          size="sm"
                          variant="ghost"
                          onClick={() => setTagRows((cur) => cur.filter((_, j) => j !== i))}
                        />
                      )}
                    </HStack>
                  );
                })}
              </Stack>
              <Button
                mt={3}
                size="sm"
                leftIcon={<MdAdd />}
                onClick={() => setTagRows((cur) => [...cur, { key: "", value: "" }])}
              >
                Add tag
              </Button>
            </ModalBody>
            <ModalFooter>
              <Button mr={2} onClick={tagsModal.onClose}>Cancel</Button>
              <Button
                isLoading={setTagsM.isPending}
                onClick={() => {
                  const tagsObj = Object.fromEntries(
                    tagRows.filter((r) => r.key.trim()).map((r) => [r.key.trim(), r.value])
                  );
                  setTagsM.mutate(tagsObj);
                }}
              >
                Save
              </Button>
            </ModalFooter>
          </ModalContent>
        </Modal>
      </Box>

      {/* ===== new right-hand Related sidebar ===== */}
      <RelatedPanel>
        <RelatedPanel.Section title="Exporters contributing">
          {(placeToExporters.get(name) ?? []).length === 0 ? (
            <Text color="text.secondary">None online</Text>
          ) : (
            <Stack spacing={1}>
              {(placeToExporters.get(name) ?? []).map((e) => (
                <HStack key={e.name}>
                  <Box w="8px" h="8px" borderRadius="full" bg={e.online ? "status.free" : "status.offline"} />
                  <RLink to={`/exporters/${encodeURIComponent(e.name)}`}>
                    <Text color="link">{e.name}</Text>
                  </RLink>
                  {!e.online && <Text fontSize="xs" color="text.secondary">offline</Text>}
                </HStack>
              ))}
            </Stack>
          )}
        </RelatedPanel.Section>

        <RelatedPanel.Section title="Live resources">
          {placeResources.length === 0 ? (
            <Text color="text.secondary">None</Text>
          ) : (
            <Text>
              {summarizeByClass(placeResources.map((r) => r.cls))}
            </Text>
          )}
        </RelatedPanel.Section>

        {(placeToMissingMatches.get(name) ?? []).length > 0 && (
          <RelatedPanel.Section title="Missing matches" tone="warning">
            <Stack spacing={1}>
              {(placeToMissingMatches.get(name) ?? []).map((m, i) => (
                <Text key={i} fontFamily="mono" fontSize="xs">
                  {m.exporter}/{m.group}/{m.cls}
                  {m.name ? `/${m.name}` : ""}
                </Text>
              ))}
              <Text color="orange.500" fontSize="xs">
                ⚠ no matching resource online right now
              </Text>
            </Stack>
          </RelatedPanel.Section>
        )}

        <RelatedPanel.Section title="Acquired by">
          {owner ? (
            <Stack spacing={1}>
              <Text>{owner}</Text>
              <Text color="text.secondary" fontSize="xs">
                This place is reserved — only this user can use its resources until released.
              </Text>
            </Stack>
          ) : holder ? (
            <Stack spacing={1}>
              <Text>{holder}</Text>
              <Text color="text.secondary" fontSize="xs">
                Held from outside the dashboard (a CI runner or command-line client).
              </Text>
            </Stack>
          ) : (
            <Text color="text.secondary">Not reserved — press Acquire to reserve.</Text>
          )}
        </RelatedPanel.Section>

        {place?.reservation && (
          <RelatedPanel.Section title="Reservation">
            {myReservation ? (
              <Stack spacing={1}>
                <HStack>
                  <Code fontSize="xs">{myReservation.token.slice(0, 8)}</Code>
                  <Badge colorScheme={myReservation.state === "waiting" ? "yellow" : myReservation.state === "allocated" ? "adi" : myReservation.state === "acquired" ? "green" : "gray"}>
                    {myReservation.state}
                  </Badge>
                </HStack>
                <Text color="text.secondary" fontSize="xs">
                  Owner: {myReservation.owner} · Age: {formatAge(myReservation.created)}
                </Text>
                <Link as={RLink} to="/reservations" color="link" fontSize="xs">Open in Reservations →</Link>
              </Stack>
            ) : (
              <Stack spacing={1}>
                <Code fontSize="xs">{place.reservation.slice(0, 8)}</Code>
                <Text color="text.secondary" fontSize="xs">Reservation details not available (may have expired).</Text>
              </Stack>
            )}
          </RelatedPanel.Section>
        )}

        <NetBoxSection place={name} />

        <RelatedPanel.Footer to={`/topology?focus=place:${encodeURIComponent(name)}`}>
          Show in Topology →
        </RelatedPanel.Footer>
      </RelatedPanel>
    </Flex>
  );
}
