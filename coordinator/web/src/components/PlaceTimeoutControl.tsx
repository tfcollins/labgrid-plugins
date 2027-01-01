import { useEffect, useState } from "react";
import {
  Button, FormControl, FormHelperText, FormLabel, HStack, Input, Modal, ModalBody,
  ModalCloseButton, ModalContent, ModalFooter, ModalHeader, ModalOverlay, Select, Text,
  useDisclosure, useToast,
} from "@chakra-ui/react";
import { MdTimer } from "react-icons/md";
import { useAuth } from "../auth/AuthContext";
import {
  usePlaceTimeouts, useSetDefaultPlaceTimeout, useSetPlaceTimeout,
} from "../hooks/usePlaceTimeouts";
import { describeLimit, effectiveLimit } from "../lib/holdTime";

const HOUR = 3600;
const PRESETS = [1, 4, 8, 24, 72, 168].map((h) => h * HOUR);
// Same bounds the API enforces.
const MIN_HOURS = 0.5;
const MAX_HOURS = 720;

type Choice = "default" | "none" | "custom" | `${number}`;

function choiceFor(seconds: number | null): Choice {
  if (seconds === null) return "default";
  if (seconds === 0) return "none";
  return PRESETS.includes(seconds) ? `${seconds}` : "custom";
}

/**
 * Shows how long a place may stay acquired and lets an admin change it.
 * With `placeName` it edits that place's override; without, the default for all places.
 */
export default function PlaceTimeoutControl({ placeName }: { placeName?: string }) {
  const { user } = useAuth();
  const toast = useToast();
  const modal = useDisclosure();
  const { data: timeouts } = usePlaceTimeouts();
  const setDefaultM = useSetDefaultPlaceTimeout();
  const setPlaceM = useSetPlaceTimeout(placeName ?? "");

  const isAdmin = user?.role === "admin";
  const perPlace = placeName !== undefined;
  const current = perPlace ? effectiveLimit(placeName, timeouts) : null;
  // What the editor starts from: null = this place follows the default.
  const stored: number | null = !timeouts
    ? null
    : perPlace
      ? (timeouts.overrides[placeName] ?? null)
      : timeouts.default_seconds;

  const [choice, setChoice] = useState<Choice>("default");
  const [customHours, setCustomHours] = useState("");

  useEffect(() => {
    if (!modal.isOpen) return;
    const c = choiceFor(stored);
    setChoice(c);
    setCustomHours(c === "custom" && stored ? String(stored / HOUR) : "");
    // Re-seed only when the editor opens, not while the admin is typing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [modal.isOpen]);

  if (!timeouts) return null;

  const hours = Number(customHours);
  const customValid = customHours !== "" && hours >= MIN_HOURS && hours <= MAX_HOURS;
  const canSave = choice !== "custom" || customValid;
  const pending = setDefaultM.isPending || setPlaceM.isPending;

  const save = () => {
    const seconds: number | null =
      choice === "default" ? null
      : choice === "none" ? 0
      : choice === "custom" ? Math.round(hours * HOUR)
      : Number(choice);
    const done = {
      onSuccess: () => {
        toast({ status: "success", title: "Hold limit updated", duration: 2000 });
        modal.onClose();
      },
      onError: (e: unknown) =>
        toast({
          status: "error",
          title: "Update failed",
          description: e instanceof Error ? e.message : String(e),
        }),
    };
    if (perPlace) setPlaceM.mutate(seconds, done);
    else setDefaultM.mutate(seconds ?? 0, done);
  };

  const summary = perPlace
    ? `${describeLimit(current!.seconds)} (${current!.source === "place" ? "this place" : "default"})`
    : describeLimit(timeouts.default_seconds);
  const label = perPlace ? "Max hold" : "Default hold limit";

  return (
    <>
      {perPlace ? (
        <HStack spacing={2}>
          <Text fontSize="sm" color="text.secondary">
            {label}: <Text as="span" color="text.primary" fontWeight="600">{summary}</Text>
          </Text>
          {isAdmin && (
            <Button size="xs" variant="outline" leftIcon={<MdTimer />} onClick={modal.onOpen}>
              Change
            </Button>
          )}
        </HStack>
      ) : isAdmin ? (
        <Button size="sm" variant="outline" leftIcon={<MdTimer />} onClick={modal.onOpen}>
          {label}: {summary}
        </Button>
      ) : (
        <Text fontSize="sm" color="text.secondary">{label}: {summary}</Text>
      )}

      <Modal isOpen={modal.isOpen} onClose={modal.onClose}>
        <ModalOverlay />
        <ModalContent>
          <ModalHeader>{perPlace ? `Hold limit for ${placeName}` : "Default hold limit"}</ModalHeader>
          <ModalCloseButton />
          <ModalBody>
            <FormControl>
              <FormLabel htmlFor="hold-limit-choice">Release the place after</FormLabel>
              <Select
                id="hold-limit-choice"
                value={choice}
                onChange={(e) => setChoice(e.target.value as Choice)}
              >
                {perPlace && (
                  <option value="default">
                    Default ({describeLimit(timeouts.default_seconds)})
                  </option>
                )}
                {PRESETS.map((s) => (
                  <option key={s} value={`${s}`}>{describeLimit(s)}</option>
                ))}
                <option value="none">No limit</option>
                <option value="custom">Custom…</option>
              </Select>
              <FormHelperText>
                A place held longer than this is released automatically, whoever holds it:
                dashboard users, CI runners and command-line clients alike.
              </FormHelperText>
            </FormControl>
            {choice === "custom" && (
              <FormControl mt={4} isInvalid={customHours !== "" && !customValid}>
                <FormLabel htmlFor="hold-limit-hours">Hours</FormLabel>
                <Input
                  id="hold-limit-hours"
                  type="number"
                  min={MIN_HOURS}
                  max={MAX_HOURS}
                  step={0.5}
                  value={customHours}
                  onChange={(e) => setCustomHours(e.target.value)}
                />
                <FormHelperText>Between {MIN_HOURS} and {MAX_HOURS} hours (30 days).</FormHelperText>
              </FormControl>
            )}
          </ModalBody>
          <ModalFooter>
            <Button mr={2} variant="ghost" onClick={modal.onClose}>Cancel</Button>
            <Button onClick={save} isDisabled={!canSave} isLoading={pending}>Save</Button>
          </ModalFooter>
        </ModalContent>
      </Modal>
    </>
  );
}
