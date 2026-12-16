// coordinator/web/src/pages/Dashboard.tsx
import { useMemo } from "react";
import { Link as RouterLink } from "react-router-dom";
import {
  Badge, Box, Button, Code, Grid, Heading, HStack, Icon, Link, Stack,
  Table, TableContainer, Tag, TagLabel, Tbody, Td, Th, Thead, Tr, Text, VStack,
} from "@chakra-ui/react";
import { MdArrowForward, MdBookmarkBorder, MdCable, MdHub, MdInfoOutline, MdWarningAmber } from "react-icons/md";
import { useAuth } from "../auth/AuthContext";
import { usePlaces, useReleasePlace } from "../hooks/usePlaces";
import { useExporters } from "../hooks/useResources";
import { useRelationships } from "../hooks/useRelationships";
import { useRecentPlaces } from "../hooks/useRecentPlaces";
import { useWebSocket } from "../api/ws";
import { useReservationsLive, useCancelReservation } from "../hooks/useReservations";
import { formatAge } from "../lib/formatAge";
import UtilizationBar from "../components/ui/UtilizationBar";
import Panel from "../components/ui/Panel";

const MILLIS_PER_HOUR = 1000 * 60 * 60;
const ATTENTION_PREVIEW = 3;

function elapsed(seconds: number): string {
  const h = Math.floor((Date.now() - seconds * 1000) / MILLIS_PER_HOUR);
  if (h < 1) return "<1h";
  if (h < 48) return `${h}h`;
  return `${Math.floor(h / 24)}d`;
}

export default function Dashboard() {
  useWebSocket();
  const { user } = useAuth();
  const placesQuery = usePlaces();
  const exportersQuery = useExporters();
  const places = placesQuery.data ?? [];
  const exporters = exportersQuery.data ?? [];
  const { placeToMissingMatches, placeToExporters } = useRelationships();
  const release = useReleasePlace();
  const { recent } = useRecentPlaces();

  const myPlaces = useMemo(
    () => user ? places.filter((p) => p.acquired && p.acquired_username === user.username) : [],
    [places, user],
  );

  const existingPlaceNames = useMemo(() => new Set(places.map((p) => p.name)), [places]);
  const recentExisting = useMemo(
    () => recent.filter((name) => existingPlaceNames.has(name)),
    [recent, existingPlaceNames],
  );

  const reservationsQuery = useReservationsLive();
  const reservations = reservationsQuery.data ?? [];
  const cancelReservation = useCancelReservation();

  const myReservations = useMemo(() => {
    const u = user?.username;
    if (!u) return [];
    return reservations.filter((r) => r.owner === u || r.owner.endsWith(`/${u}`));
  }, [reservations, user]);

  const waitingCount = reservations.filter((r) => r.state === "waiting").length;

  const exportersOnline = exporters.filter((e) => Object.keys(e.groups).length > 0).length;
  const resources = exporters.flatMap((e) => Object.values(e.groups).flat());
  const availableResources = resources.filter((resource) => resource.avail).length;
  const labLoading = placesQuery.isPending || exportersQuery.isPending;
  const labError = placesQuery.isError || exportersQuery.isError;

  const placesBreakdown = useMemo(() => {
    let free = 0, acquired = 0, unavailable = 0;
    for (const p of places) {
      if (p.acquired || p.reservation) acquired += 1;
      else if (
        !placeToExporters.get(p.name)?.length || placeToMissingMatches.get(p.name)?.length
      ) unavailable += 1;
      else free += 1;
    }
    return { free, acquired, unavailable };
  }, [places, placeToExporters, placeToMissingMatches]);

  const attention = useMemo(() => {
    const items: Array<{ key: string; message: React.ReactNode }> = [];
    // Exporters offline that any place references.
    const offlineRefs = exporters.filter((e) => Object.keys(e.groups).length === 0);
    for (const e of offlineRefs) {
      if (places.some((p) => p.matches.some((m) => m.exporter === e.name || m.exporter === "*"))) {
        items.push({
          key: `offline:${e.name}`,
          message: <Text><Link as={RouterLink} to={`/exporters/${e.name}`} color="link">{e.name}</Link> is offline but referenced by a place.</Text>,
        });
      }
    }
    // Places with broken matches.
    for (const [name, missing] of placeToMissingMatches.entries()) {
      if (missing.length === 0) continue;
      items.push({
        key: `broken:${name}`,
        message: (
          <Text>
            <Link as={RouterLink} to={`/places/${encodeURIComponent(name)}`} color="link">{name}</Link>
            {" "}has {missing.length} {missing.length === 1 ? "match rule" : "match rules"} with no live resource.
          </Text>
        ),
      });
    }
    // Places I've held > 24h.
    const now = Date.now() / 1000;
    for (const p of myPlaces) {
      if (now - p.changed > 24 * 60 * 60) {
        items.push({
          key: `stale:${p.name}`,
          message: <Text>You’ve held <Link as={RouterLink} to={`/places/${encodeURIComponent(p.name)}`} color="link">{p.name}</Link> for {elapsed(p.changed)}. Release it if you’re done.</Text>,
        });
      }
    }
    // My reservations stuck waiting > 10 minutes.
    for (const r of myReservations) {
      if (r.state !== "waiting") continue;
      const age = Math.floor(Date.now() / 1000 - r.created);
      if (age > 600) {
        const filtSummary = Object.entries(r.filters)
          .map(([name, f]) => `${name}: ${Object.entries(f.filter).map(([k, v]) => `${k}=${v}`).join(",")}`)
          .join("; ");
        items.push({
          key: `waitres:${r.token}`,
          message: (
            <Text>
              Reservation waiting longer than 10 min —{" "}
              <Link as={RouterLink} to="/reservations" color="link">{filtSummary}</Link>.
            </Text>
          ),
        });
      }
    }
    return items;
  }, [exporters, places, placeToMissingMatches, myPlaces, myReservations]);

  return (
    <VStack align="stretch" spacing={6}>
      <Stack direction={{ base: "column", sm: "row" }} justify="space-between" align={{ sm: "center" }} spacing={3}>
        <Box>
          <Heading as="h1" size="lg">Dashboard</Heading>
          <Text mt={1} color="text.secondary">See what’s available and manage your lab sessions.</Text>
        </Box>
        <Button as={RouterLink} to="/topology" alignSelf={{ base: "start", sm: "auto" }}
                size="sm" variant="outline" leftIcon={<MdHub />}>
          View topology
        </Button>
      </Stack>

      <Panel as="section" aria-labelledby="place-availability">
        <Grid templateColumns={{ base: "1fr", md: "minmax(0, 1.7fr) minmax(0, 1fr)" }}>
          <Stack p={{ base: 4, md: 6 }} spacing={4}>
            <Heading as="h2" id="place-availability" size="sm">Place availability</Heading>
            {labError || labLoading ? (
              <Text color="text.secondary" role="status">
                {labError ? "Place availability is temporarily unavailable." : "Loading place availability…"}
              </Text>
            ) : (
              <>
                <HStack align="baseline" spacing={2} flexWrap="wrap">
                  <Text fontFamily="heading" fontWeight="800" fontSize="4xl" lineHeight="1"
                        sx={{ fontVariantNumeric: "tabular-nums" }}>
                    {placesBreakdown.free}
                  </Text>
                  <Text color="text.secondary">of {places.length} places free</Text>
                </HStack>
                {places.length > 0 ? (
                  <>
                    <UtilizationBar free={placesBreakdown.free} acquired={placesBreakdown.acquired}
                                    offline={placesBreakdown.unavailable}
                                    acquiredLabel="held" offlineLabel="unavailable" />
                    <HStack spacing={4} flexWrap="wrap" rowGap={2} fontSize="sm" color="text.secondary">
                      {[
                        { label: "free", count: placesBreakdown.free, color: "status.free" },
                        { label: "held", count: placesBreakdown.acquired, color: "status.acquired" },
                        { label: "unavailable", count: placesBreakdown.unavailable, color: "status.offline" },
                      ].map(({ label, count, color }) => (
                        <HStack key={label} spacing={1.5}>
                          <Box aria-hidden="true" boxSize={2} borderRadius="full" bg={color} />
                          <Text>{count} {label}</Text>
                        </HStack>
                      ))}
                    </HStack>
                  </>
                ) : (
                  <Text color="text.secondary" fontSize="sm">No places have been configured yet.</Text>
                )}
              </>
            )}
            <Link as={RouterLink} to="/places" color="link" fontSize="sm" fontWeight="semibold" alignSelf="start">
              Browse places <Icon as={MdArrowForward} aria-hidden="true" verticalAlign="middle" />
            </Link>
          </Stack>

          <Stack bg="surface.subtle" spacing={0} px={{ base: 4, md: 5 }} py={2}
                 borderTopWidth={{ base: "1px", md: 0 }} borderLeftWidth={{ md: "1px" }}
                 borderColor="border.hairline" borderBottomRightRadius="lg"
                 borderTopRightRadius={{ md: "lg" }} borderBottomLeftRadius={{ base: "lg", md: 0 }}>
            {[
              { label: "Exporters", icon: MdHub, to: "/topology", summary: `${exportersOnline} of ${exporters.length} online`, query: exportersQuery },
              { label: "Resources", icon: MdCable, to: "/resources", summary: `${availableResources} of ${resources.length} available`, query: exportersQuery },
              { label: "Reservations", icon: MdBookmarkBorder, to: "/reservations", summary: `${waitingCount} waiting`, query: reservationsQuery },
            ].map(({ label, icon, to, summary, query }) => (
              <HStack key={label} justify="space-between" align="center" flexWrap="wrap" rowGap={1} py={3}
                      _notLast={{ borderBottomWidth: "1px", borderColor: "border.hairline" }}>
                <Link as={RouterLink} to={to} color="link" fontWeight="semibold" fontSize="sm">
                  <Icon as={icon} aria-hidden="true" mr={2} verticalAlign="middle" />{label}
                </Link>
                <Text fontSize="sm" color="text.secondary">
                  {query.isError ? "Unavailable" : query.isPending ? "Loading…" : summary}
                </Text>
              </HStack>
            ))}
          </Stack>
        </Grid>
      </Panel>

      {!labLoading && !labError && attention.length > 0 && (
        <Panel as="section" p={4} borderStartWidth="3px" borderStartColor="status.acquired">
          <Heading as="h2" size="sm" mb={3}>
            <Icon as={MdWarningAmber} color="status.acquired" aria-hidden="true" mr={2} verticalAlign="middle" />
            Attention needed
          </Heading>
          <Stack as="ul" spacing={2} pl={5} fontSize="sm">
            {attention.slice(0, ATTENTION_PREVIEW).map((a) => <li key={a.key}>{a.message}</li>)}
          </Stack>
          {attention.length > ATTENTION_PREVIEW && (
            <Box as="details" mt={3} fontSize="sm">
              <Box as="summary" cursor="pointer" color="link" w="fit-content">
                Show {attention.length - ATTENTION_PREVIEW} more
              </Box>
              <Stack as="ul" spacing={2} pl={5} mt={2}>
                {attention.slice(ATTENTION_PREVIEW).map((a) => <li key={a.key}>{a.message}</li>)}
              </Stack>
            </Box>
          )}
        </Panel>
      )}

      {myPlaces.length > 0 && (
        <Panel p={4}>
          <Heading as="h2" size="sm" mb={3}>My places</Heading>
          <TableContainer><Table size="sm">
            <Thead>
              <Tr><Th>Name</Th><Th>Held for</Th><Th>Hosted by</Th><Th></Th></Tr>
            </Thead>
            <Tbody>
              {myPlaces.map((p) => (
                <Tr key={p.name}>
                  <Td><Link as={RouterLink} to={`/places/${p.name}`} color="link">{p.name}</Link></Td>
                  <Td>{elapsed(p.changed)}</Td>
                  <Td>
                    <HStack spacing={1}>
                      {(placeToExporters.get(p.name) ?? []).map((e) => (
                        <Badge key={e.name} colorScheme={e.online ? "adi" : "gray"} fontSize="0.7em">{e.name}</Badge>
                      ))}
                    </HStack>
                  </Td>
                  <Td>
                    <Button size="xs" colorScheme="orange" variant="outline"
                            onClick={() => release.mutate(p.name)} isLoading={release.isPending}>
                      Release
                    </Button>
                  </Td>
                </Tr>
              ))}
            </Tbody>
          </Table></TableContainer>
        </Panel>
      )}

      {myReservations.length > 0 && (
        <Panel p={4}>
          <Heading as="h2" size="sm" mb={3}>My reservations</Heading>
          <TableContainer><Table size="sm">
            <Thead>
              <Tr>
                <Th>Token</Th>
                <Th>State</Th>
                <Th>Filters</Th>
                <Th>Allocated to</Th>
                <Th>Age</Th>
                <Th></Th>
              </Tr>
            </Thead>
            <Tbody>
              {myReservations.map((r) => (
                <Tr key={r.token}>
                  <Td>
                    <Link as={RouterLink} to="/reservations" color="link">
                      <Code fontSize="xs">{r.token.slice(0, 8)}</Code>
                    </Link>
                  </Td>
                  <Td>
                    <Badge colorScheme={r.state === "waiting" ? "yellow" : r.state === "allocated" ? "adi" : r.state === "acquired" ? "green" : "gray"}>
                      {r.state}
                    </Badge>
                  </Td>
                  <Td>
                    <HStack spacing={1} flexWrap="wrap">
                      {Object.entries(r.filters).map(([name, f]) => (
                        <Tag key={name} size="sm" variant="subtle">
                          <TagLabel>
                            {name}: {Object.entries(f.filter).map(([k, v]) => `${k}=${v}`).join(", ")}
                          </TagLabel>
                        </Tag>
                      ))}
                    </HStack>
                  </Td>
                  <Td>
                    {Object.entries(r.allocations).length === 0 ? (
                      <Text fontSize="xs" color="text.secondary">—</Text>
                    ) : (
                      <HStack spacing={1} flexWrap="wrap">
                        {Object.entries(r.allocations).map(([group, place]) => (
                          <Tag
                            key={group} size="sm" variant="subtle" colorScheme="adi"
                            as={RouterLink} to={`/places/${encodeURIComponent(place)}`}
                            cursor="pointer"
                          >
                            <TagLabel>{place}</TagLabel>
                          </Tag>
                        ))}
                      </HStack>
                    )}
                  </Td>
                  <Td><Text fontSize="xs">{formatAge(r.created)}</Text></Td>
                  <Td>
                    <Button
                      size="xs" colorScheme="red" variant="outline"
                      onClick={() => cancelReservation.mutate(r.token)}
                      isDisabled={r.state === "expired" || r.state === "invalid"}
                    >
                      Cancel
                    </Button>
                  </Td>
                </Tr>
              ))}
            </Tbody>
          </Table></TableContainer>
        </Panel>
      )}

      {recentExisting.length > 0 && (
        <Panel p={4}>
          <Heading as="h2" size="sm" mb={3}>Recently used places</Heading>
          <HStack spacing={2} flexWrap="wrap">
            {recentExisting.map((name) => (
              <Link key={name} as={RouterLink} to={`/places/${encodeURIComponent(name)}`} color="link" fontSize="sm">
                {name}
              </Link>
            ))}
          </HStack>
        </Panel>
      )}

      <Box borderTopWidth="1px" borderColor="border.hairline" pt={3}>
        <Link as={RouterLink} to="/help" color="link" fontSize="sm">
          <Icon as={MdInfoOutline} aria-hidden="true" mr={2} verticalAlign="middle" />
          How places, exporters, and resources fit together
        </Link>
      </Box>
    </VStack>
  );
}
