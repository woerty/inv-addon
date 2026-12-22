import { useEffect, useState } from "react";
import { getDeliverySlots } from "../api/client";
import { isRefusal } from "../utils/format";
import { createSharedData } from "./sharedData";
import { chooseSlot } from "./usePicnicCart";

const slotData = createSharedData(getDeliverySlots, "Die Lieferzeiten ließen sich nicht laden.");

/** The delivery times and the chosen one, read anew. */
export const readSlots = slotData.readInTurn;

export function useDeliverySlots(enabled: boolean) {
  const { data, error, pending } = slotData.useData();
  /** Tapped, not confirmed yet. */
  const [choice, setChoice] = useState<string | null>(null);

  useEffect(() => {
    if (enabled) void readSlots();
  }, [enabled]);

  /** Afterwards the list says what Picnic has, also when the choice failed:
   *  unless it was clearly refused, it may have got through. */
  const select = async (slotId: string) => {
    const look = () => {
      slotData.expire(); // a reading under way may still name the old one
      void readSlots().then(() => setChoice(null));
    };
    setChoice(slotId);
    try {
      await chooseSlot(slotId);
      look();
    } catch (e) {
      if (isRefusal(e)) setChoice(null);
      else look();
      throw e;
    }
  };

  return {
    slots: data?.slots ?? [],
    selectedSlotId: choice ?? data?.selected_slot_id ?? null,
    loading: data === null && error === null,
    /** Being read: the chosen time may be another one. */
    settling: choice !== null || pending > 0,
    error,
    refetch: readSlots,
    select,
  };
}
