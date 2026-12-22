import { useEffect, useState } from "react";
import {
  Accordion,
  AccordionDetails,
  AccordionSummary,
  Box,
  Button,
  IconButton,
  List,
  ListItem,
  ListItemText,
  TextField,
  Typography,
} from "@mui/material";
import DeleteIcon from "@mui/icons-material/Delete";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import SaveIcon from "@mui/icons-material/Save";
import FeedButtons, { FeedingNote } from "../components/cats/FeedButtons";
import { useConfirm } from "../components/common/ConfirmProvider";
import EmptyState from "../components/common/EmptyState";
import ErrorState from "../components/common/ErrorState";
import LoadingState from "../components/common/LoadingState";
import SectionCard from "../components/common/SectionCard";
import { useUnsavedChanges } from "../components/layout/LeaveGuard";
import PageBody from "../components/layout/PageBody";
import { useNotification } from "../components/NotificationProvider";
import { useRegisterRefresh } from "../components/RefreshProvider";
import { createCatFood, deleteCatFeeding, deleteCatFood, getCatFeedings, updateCatFood } from "../api/client";
import { loadCats, useCats } from "../hooks/useCats";
import { useNow } from "../hooks/whileVisible";
import type { CatFeeding, CatFood } from "../types";
import {
  errorText,
  formatDayMonth,
  formatPortion,
  formatTime,
  formatWeekday,
  parseDecimal,
  relativeTime,
} from "../utils/format";

/** Large enough for a thumb. */
const TAP_SIZE = { width: 44, height: 44 } as const;

/** One food kind: name, unit and the amounts offered as buttons. */
const FoodRow = ({
  food,
  onChanged,
}: {
  food: CatFood | null; // null = the row for a new one
  onChanged: () => Promise<unknown>;
}) => {
  const { notify } = useNotification();
  const confirm = useConfirm();
  const savedAmounts = food ? food.amounts.map((a) => String(a).replace(".", ",")).join(" ") : "";
  const [name, setName] = useState(food?.name ?? "");
  const [unit, setUnit] = useState(food?.unit ?? "");
  const [amounts, setAmounts] = useState(savedAmounts);
  useUnsavedChanges(
    name !== (food?.name ?? "") || unit !== (food?.unit ?? "") || amounts !== savedAmounts,
    "Die Futtersorte ist noch nicht gespeichert."
  );

  const typed = amounts.split(/[\s;]+/).filter(Boolean).map(parseDecimal);
  const parsed = typed.filter((a): a is number => a !== null && a > 0);
  const valid =
    name.trim() !== "" && parsed.length === typed.length && parsed.length >= 1 && parsed.length <= 5;

  const run = async (action: () => Promise<unknown>, done?: string) => {
    try {
      await action();
      if (done) notify(done, "success");
      await onChanged();
    } catch (e) {
      notify(errorText(e), "error");
    }
  };

  const save = () => {
    const data = { name: name.trim(), unit: unit.trim(), amounts: parsed };
    if (food) return run(() => updateCatFood(food.id, data), "Gespeichert");
    return run(async () => {
      await createCatFood(data);
      setName("");
      setUnit("");
      setAmounts("");
    });
  };

  const remove = async () => {
    if (!food) return;
    const sure = await confirm({
      title: `„${food.name}“ löschen?`,
      text: "Bisherige Einträge bleiben erhalten.",
      confirmLabel: "Löschen",
      danger: true,
    });
    if (sure) await run(() => deleteCatFood(food.id));
  };

  return (
    <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center", mb: 1.5 }}>
      <TextField size="small" label="Name" value={name} sx={{ width: 150 }}
        onChange={(e) => setName(e.target.value)} />
      <TextField size="small" label="Einheit" value={unit} sx={{ width: 110 }}
        placeholder="g, Beutel …" onChange={(e) => setUnit(e.target.value)} />
      <TextField size="small" label="Mengen (1–5, mit Leerzeichen)" value={amounts}
        sx={{ width: 240 }} placeholder="0,5 1 2"
        error={amounts.trim() !== "" && !valid}
        onChange={(e) => setAmounts(e.target.value)} />
      {food ? (
        <>
          <IconButton color="primary" onClick={save} disabled={!valid} title="Speichern" sx={TAP_SIZE}>
            <SaveIcon />
          </IconButton>
          <IconButton color="error" onClick={remove} title="Löschen" sx={TAP_SIZE}>
            <DeleteIcon />
          </IconButton>
        </>
      ) : (
        <Button variant="outlined" onClick={save} disabled={!valid} sx={{ minHeight: 44 }}>
          Hinzufügen
        </Button>
      )}
    </Box>
  );
};

const CatsPage = () => {
  const { notify } = useNotification();
  const confirm = useConfirm();
  const cats = useCats(useNow());
  const { status, error: statusError, refresh, locked } = cats;
  /** null before the first answer. */
  const [feedings, setFeedings] = useState<CatFeeding[] | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  const [foodId, setFoodId] = useState<number | null>(null);
  const [custom, setCustom] = useState(""); // an amount that is not on a button
  const [fedAt, setFedAt] = useState(""); // datetime-local, empty = now

  // The log follows the status: that is read anew after each change here, and
  // every minute because of the terminal.
  useEffect(() => {
    if (!status) return;
    let newest = true;
    getCatFeedings().then(
      (rows) => {
        if (!newest) return;
        setFeedings(rows);
        setListError(null);
      },
      (e) => newest && setListError(errorText(e, "Fehler beim Laden"))
    );
    return () => {
      newest = false;
    };
  }, [status]);
  useRegisterRefresh(refresh);

  /** The newest read failed; what is shown then is the state before. */
  const error = statusError ?? listError;
  if (!status || !feedings) {
    return error ? (
      <PageBody>
        <ErrorState message={error} onRetry={refresh} />
      </PageBody>
    ) : (
      <LoadingState />
    );
  }

  const food = status.foods.find((f) => f.id === foodId) ?? status.foods[0] ?? null;
  const customAmount = parseDecimal(custom);
  const customValid = customAmount !== null && customAmount > 0;

  const feed = async (amount: number) => {
    if (!food) return;
    const entered = await cats.feed({
      food,
      amount,
      ...(fedAt && { fedAt: new Date(fedAt).toISOString() }),
    });
    if (!entered) return;
    setCustom("");
    setFedAt("");
  };
  const feedCustom = () => {
    if (customAmount !== null && customAmount > 0) void feed(customAmount);
  };

  const removeFeeding = async (f: CatFeeding) => {
    const sure = await confirm({
      title: "Eintrag löschen?",
      text: `${formatTime(f.fed_at)} Uhr, ${formatPortion(f.amount, f.unit, f.food)}`,
      confirmLabel: "Löschen",
      danger: true,
    });
    if (!sure) return;
    try {
      await deleteCatFeeding(f.id);
      await loadCats();
    } catch (e) {
      notify(errorText(e), "error");
    }
  };

  const days: { label: string; rows: CatFeeding[] }[] = [];
  for (const f of feedings) {
    const label = `${formatWeekday(f.fed_at)}, ${formatDayMonth(f.fed_at)}`;
    let day = days[days.length - 1];
    if (!day || day.label !== label) {
      day = { label, rows: [] };
      days.push(day);
    }
    day.rows.push(f);
  }
  const daySum = (rows: CatFeeding[]) => {
    const sums = new Map<string, { amount: number; unit: string; food: string }>();
    for (const f of [...rows].reverse()) {
      const key = `${f.food}|${f.unit}`;
      const sum = sums.get(key) ?? { amount: 0, unit: f.unit, food: f.food };
      sum.amount += f.amount;
      sums.set(key, sum);
    }
    return [...sums.values()].map((s) => formatPortion(s.amount, s.unit, s.food)).join(" · ");
  };

  return (
    <PageBody>
      {error && (
        <Box sx={{ mb: 2 }}>
          <ErrorState message={error} onRetry={refresh} />
        </Box>
      )}

      <Box sx={{ mb: 3 }}>
        <SectionCard>
          {status.last ? (
            <Typography variant="h6">
              Zuletzt {relativeTime(status.last.fed_at)} ·{" "}
              {formatPortion(status.last.amount, status.last.unit, status.last.food)}
            </Typography>
          ) : (
            <Typography variant="h6" color="text.secondary">Noch nichts eingetragen</Typography>
          )}
          <Typography color="text.secondary">
            {cats.today}
          </Typography>
        </SectionCard>
      </Box>

      {food ? (
        <Box sx={{ mb: 3 }}>
          <SectionCard title="Fütterung eintragen">
            <FeedButtons foods={status.foods} food={food} onFood={setFoodId} onFeed={feed} locked={locked}>
              <TextField
                size="small"
                label={food.unit ? `andere Menge (${food.unit})` : "andere Menge"}
                value={custom}
                sx={{ flex: "1 1 190px", maxWidth: 240 }}
                onChange={(e) => setCustom(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && feedCustom()}
              />
              <Button
                variant="outlined"
                disabled={!customValid || locked}
                onClick={feedCustom}
                sx={{ minHeight: 44 }}
              >
                Eintragen
              </Button>
            </FeedButtons>
            <TextField
              size="small"
              type="datetime-local"
              label="Zeitpunkt (leer = jetzt)"
              value={fedAt}
              onChange={(e) => setFedAt(e.target.value)}
              slotProps={{ inputLabel: { shrink: true } }}
              sx={{ mt: 2 }}
            />
            <Box sx={{ mb: -1.5 }}>
              <FeedingNote cats={cats} />
            </Box>
          </SectionCard>
        </Box>
      ) : (
        <EmptyState
          title="Noch keine Futtersorte angelegt"
          text="Lege sie unten an, dann erscheint sie hier und am Terminal."
        />
      )}

      <Typography variant="h6">Verlauf</Typography>
      {days.length === 0 && <EmptyState title="Noch keine Einträge" />}
      {days.map((day) => (
        <Box key={day.label} sx={{ mb: 1 }}>
          <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 1 }}>
            {day.label} · {daySum(day.rows)}
          </Typography>
          <List dense disablePadding>
            {day.rows.map((f) => (
              <ListItem
                key={f.id}
                disableGutters
                secondaryAction={
                  <IconButton edge="end" onClick={() => removeFeeding(f)} aria-label="Eintrag löschen" sx={TAP_SIZE}>
                    <DeleteIcon fontSize="small" />
                  </IconButton>
                }
              >
                <ListItemText
                  primary={`${formatTime(f.fed_at)} · ${formatPortion(f.amount, f.unit, f.food)}`}
                />
              </ListItem>
            ))}
          </List>
        </Box>
      ))}

      <Accordion sx={{ mt: 2 }} defaultExpanded={status.foods.length === 0}>
        <AccordionSummary expandIcon={<ExpandMoreIcon />}>
          <Typography>Futtersorten und Mengen</Typography>
        </AccordionSummary>
        <AccordionDetails>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
            Die Mengen erscheinen als Knöpfe, hier und am Terminal. Das Terminal zeigt die
            ersten vier Sorten; kurze Namen passen dort besser.
          </Typography>
          {status.foods.map((f) => (
            <FoodRow key={`${f.id}-${f.name}-${f.unit}-${f.amounts.join()}`} food={f}
              onChanged={loadCats} />
          ))}
          <FoodRow food={null} onChanged={loadCats} />
        </AccordionDetails>
      </Accordion>
    </PageBody>
  );
};

export default CatsPage;
