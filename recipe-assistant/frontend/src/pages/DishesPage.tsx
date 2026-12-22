import { useCallback, useEffect, useMemo, useState } from "react";
import { Box } from "@mui/material";
import { createPlanEntry, getDishes, getPersons } from "../api/client";
import ErrorState from "../components/common/ErrorState";
import LoadingState from "../components/common/LoadingState";
import PageBody from "../components/layout/PageBody";
import { useNotification } from "../components/NotificationProvider";
import CellDialog, { type Cell } from "../components/planner/CellDialog";
import DishDialog, { type DishDialogTarget } from "../components/planner/DishDialog";
import DishLibrary from "../components/planner/DishLibrary";
import { cellName, personColors, today } from "../components/planner/plannerUtils";
import { useRegisterRefresh } from "../components/RefreshProvider";
import type { Dish, Person } from "../types";
import { errorText } from "../utils/format";

/** The household's saved dishes. */
const DishesPage = () => {
  const { notify } = useNotification();
  const [dishes, setDishes] = useState<Dish[] | null>(null); // null = not loaded yet
  const [persons, setPersons] = useState<Person[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [target, setTarget] = useState<DishDialogTarget | null>(null);
  /** The dish to plan; it stays while the dialog fades out. */
  const [toPlan, setToPlan] = useState<Dish | null>(null);
  const [planning, setPlanning] = useState(false);
  const colors = useMemo(() => personColors(persons), [persons]);

  const load = useCallback(async () => {
    getPersons().then(setPersons).catch(() => {}); // without them a dish is planned for everybody
    try {
      setDishes(await getDishes());
      setError(null);
    } catch (e) {
      setError(errorText(e, "Die Gerichte ließen sich nicht laden."));
    }
  }, []);
  useEffect(() => {
    load();
  }, [load]);
  useRegisterRefresh(load);

  const plan = async (cell: Cell, personIds: number[]): Promise<boolean> => {
    if (!toPlan) return false;
    try {
      await createPlanEntry({
        ...cell,
        dish_id: toPlan.id,
        person_ids: personIds.length > 0 ? personIds : undefined,
      });
      notify(`Eingeplant: ${cellName(cell.day, cell.slot)}`, "success");
      return true;
    } catch (e) {
      notify(errorText(e, "Das ließ sich nicht einplanen."), "error");
      return false;
    }
  };

  return (
    <PageBody>
      {error && (
        <Box sx={{ mb: 2 }}>
          <ErrorState message={error} onRetry={load} />
        </Box>
      )}
      {!dishes && !error && <LoadingState />}
      {dishes && (
        <DishLibrary
          dishes={dishes}
          onOpen={(dish) => setTarget({ mode: "open", dishId: dish.id })}
          onNew={() => setTarget({ mode: "new" })}
          onPlan={(dish) => {
            setToPlan(dish);
            setPlanning(true);
          }}
        />
      )}
      <CellDialog
        open={planning}
        title={toPlan?.name ?? ""}
        subtitle="In den Wochenplan"
        initial={{ day: today(), slot: "abend" }}
        confirmLabel="Einplanen"
        persons={persons}
        colors={colors}
        onClose={() => setPlanning(false)}
        onPick={plan}
      />
      <DishDialog target={target} onClose={() => setTarget(null)} onSaved={load} onDeleted={load} />
    </PageBody>
  );
};

export default DishesPage;
