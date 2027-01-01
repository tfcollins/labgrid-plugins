import { Text, type TextProps } from "@chakra-ui/react";
import type { Place } from "../api/client";
import { describeHold, holdStatus, type PlaceTimeouts } from "../lib/holdTime";

const SOON_SECONDS = 15 * 60;

/** "held 3h 12m · auto-release in 4h 48m" for a held place; nothing for a free one. */
export default function HoldStatusText({
  place,
  timeouts,
  now,
  ...textProps
}: {
  place: Pick<Place, "name" | "acquired" | "acquired_at">;
  timeouts: PlaceTimeouts | undefined;
  now: number;
} & TextProps) {
  const status = holdStatus(place, timeouts, now);
  if (!status) return null;
  const soon = status.remainingSeconds !== null && status.remainingSeconds <= SOON_SECONDS;
  return (
    <Text
      fontSize="xs"
      color={soon ? "status.acquired" : "text.secondary"}
      fontWeight={soon ? "600" : "400"}
      {...textProps}
    >
      {describeHold(status)}
    </Text>
  );
}
