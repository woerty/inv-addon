import { useCallback, useEffect, useState } from "react";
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
  Paper,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import DeleteIcon from "@mui/icons-material/Delete";
import ExpandMoreIcon from "@mui/icons-material/ExpandMore";
import SaveIcon from "@mui/icons-material/Save";
import { useNotification } from "../components/NotificationProvider";
import {
  createCatFeeding,
  createCatFood,
  deleteCatFeeding,
  deleteCatFood,
  getCatFeedings,
  getCatsStatus,
  updateCatFood,
} from "../api/client";
import type { CatFeeding, CatFood, CatsStatus } from "../types";

const FRACTIONS: Record<string, string> = { "0.25": "¼", "0.5": "½", "0.75": "¾" };

/** 2 -> "2", 0.5 -> "½", 1.5 -> "1½", 0.3 -> "0,3" (same as the terminal). */
const fmtAmount = (x: number) => {
  const whole = Math.trunc(x);
  const rest = Math.round((x - whole) * 1000) / 1000;
  if (rest === 0) return String(whole);
  const fraction = FRACTIONS[String(rest)];
  if (fraction) return (whole ? String(whole) : "") + fraction;
  return String(Math.round(x * 100) / 100).replace(".", ",");
};

const fmtPortion = (amount: number, unit: string, food: string) =>
  [fmtAmount(amount), unit, food].filter(Boolean).join(" ");

const parseNumber = (text: string) => Number(text.trim().replace(",", "."));

const ago = (seconds: number) => {
  if (seconds < 60) return "gerade eben";
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `vor ${minutes} min`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `vor ${hours} h`;
  return `vor ${Math.floor(hours / 24)} Tagen`;
};

const dayLabel = (iso: string) =>
  new Date(iso).toLocaleDateString("de-DE", { weekday: "long", day: "numeric", month: "long" });

const timeLabel = (iso: string) =>
  new Date(iso).toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" });

/** One food kind: name, unit and the amounts offered as buttons. */
const FoodRow = ({
  food,
  onChanged,
}: {
  food: CatFood | null; // null = the row for a new one
  onChanged: () => Promise<void>;
}) => {
  const { notify } = useNotification();
  const [name, setName] = useState(food?.name ?? "");
  const [unit, setUnit] = useState(food?.unit ?? "");
  const [amounts, setAmounts] = useState(
    food ? food.amounts.map((a) => String(a).replace(".", ",")).join(" ") : "",
  );

  const parsed = amounts.split(/[\s;]+/).filter(Boolean).map(parseNumber);
  const valid =
    name.trim() !== "" &&
    parsed.length >= 1 &&
    parsed.length <= 5 &&
    parsed.every((a) => Number.isFinite(a) && a > 0);

  const run = async (action: () => Promise<unknown>, done?: string) => {
    try {
      await action();
      if (done) notify(done, "success");
      await onChanged();
    } catch (e) {
      notify(e instanceof Error ? e.message : "Fehler", "error");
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

  const remove = () => {
    if (food && window.confirm(`"${food.name}" löschen? Bisherige Einträge bleiben erhalten.`)) {
      run(() => deleteCatFood(food.id));
    }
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
          <IconButton color="primary" onClick={save} disabled={!valid} title="Speichern">
            <SaveIcon />
          </IconButton>
          <IconButton color="error" onClick={remove} title="Löschen">
            <DeleteIcon />
          </IconButton>
        </>
      ) : (
        <Button variant="outlined" onClick={save} disabled={!valid}>Hinzufügen</Button>
      )}
    </Box>
  );
};

const CatsPage = () => {
  const { notify } = useNotification();
  const [status, setStatus] = useState<CatsStatus | null>(null);
  const [feedings, setFeedings] = useState<CatFeeding[]>([]);
  const [foodId, setFoodId] = useState<number | null>(null);
  const [custom, setCustom] = useState(""); // an amount that is not on a button
  const [fedAt, setFedAt] = useState(""); // datetime-local, empty = now

  const load = useCallback(async () => {
    try {
      const [s, f] = await Promise.all([getCatsStatus(), getCatFeedings()]);
      setStatus(s);
      setFeedings(f);
    } catch (e) {
      notify(e instanceof Error ? e.message : "Fehler beim Laden", "error");
    }
  }, [notify]);

  useEffect(() => {
    load();
    // The terminal writes into the same log.
    const timer = window.setInterval(load, 60_000);
    return () => window.clearInterval(timer);
  }, [load]);

  if (!status) return null;

  const food = status.foods.find((f) => f.id === foodId) ?? status.foods[0] ?? null;
  const customAmount = parseNumber(custom);
  const customValid = custom.trim() !== "" && Number.isFinite(customAmount) && customAmount > 0;

  const feed = async (amount: number) => {
    if (!food) return;
    try {
      await createCatFeeding({
        food_id: food.id,
        amount,
        ...(fedAt ? { fed_at: new Date(fedAt).toISOString() } : {}),
      });
      setCustom("");
      setFedAt("");
      notify(`${fmtPortion(amount, food.unit, food.name)} eingetragen`, "success");
      await load();
    } catch (e) {
      notify(e instanceof Error ? e.message : "Fehler", "error");
    }
  };

  const removeFeeding = async (f: CatFeeding) => {
    const what = `${timeLabel(f.fed_at)}, ${fmtPortion(f.amount, f.unit, f.food)}`;
    if (!window.confirm(`Eintrag "${what}" löschen?`)) return;
    try {
      await deleteCatFeeding(f.id);
      await load();
    } catch (e) {
      notify(e instanceof Error ? e.message : "Fehler", "error");
    }
  };

  const days: { label: string; rows: CatFeeding[] }[] = [];
  for (const f of feedings) {
    const label = dayLabel(f.fed_at);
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
    return [...sums.values()].map((s) => fmtPortion(s.amount, s.unit, s.food)).join(" · ");
  };

  return (
    <Paper sx={{ p: 2, m: 2 }}>
      <Typography variant="h4" gutterBottom>Katzen</Typography>

      <Paper variant="outlined" sx={{ p: 2, mb: 3 }}>
        {status.last ? (
          <Typography variant="h6">
            Zuletzt {ago(status.last.seconds_ago)} ·{" "}
            {fmtPortion(status.last.amount, status.last.unit, status.last.food)}
          </Typography>
        ) : (
          <Typography variant="h6" color="text.secondary">Noch nichts eingetragen</Typography>
        )}
        <Typography color="text.secondary">
          {status.today.length
            ? `Heute: ${status.today.map((t) => fmtPortion(t.amount, t.unit, t.food)).join(" · ")}`
            : "Heute noch nichts"}
        </Typography>
      </Paper>

      {food ? (
        <Box sx={{ mb: 3, p: 2, bgcolor: "action.hover", borderRadius: 1 }}>
          <Typography variant="h6" gutterBottom>Fütterung eintragen</Typography>
          <ToggleButtonGroup
            exclusive
            size="small"
            value={food.id}
            onChange={(_, v) => v !== null && setFoodId(v)}
            sx={{ mb: 2 }}
          >
            {status.foods.map((f) => (
              <ToggleButton key={f.id} value={f.id}>{f.name}</ToggleButton>
            ))}
          </ToggleButtonGroup>
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap", alignItems: "center", mb: 2 }}>
            {food.amounts.map((a) => (
              <Button key={a} variant="contained" onClick={() => feed(a)}>
                {[fmtAmount(a), food.unit].filter(Boolean).join(" ")}
              </Button>
            ))}
            <TextField
              size="small"
              label={food.unit ? `andere Menge (${food.unit})` : "andere Menge"}
              value={custom}
              sx={{ width: 180 }}
              onChange={(e) => setCustom(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && customValid && feed(customAmount)}
            />
            <Button variant="outlined" disabled={!customValid} onClick={() => feed(customAmount)}>
              Eintragen
            </Button>
          </Box>
          <TextField
            size="small"
            type="datetime-local"
            label="Zeitpunkt (leer = jetzt)"
            value={fedAt}
            onChange={(e) => setFedAt(e.target.value)}
            slotProps={{ inputLabel: { shrink: true } }}
          />
        </Box>
      ) : (
        <Typography color="text.secondary" sx={{ mb: 2 }}>
          Noch keine Futtersorte angelegt. Lege sie unten an, dann erscheint sie hier und am
          Terminal.
        </Typography>
      )}

      <Typography variant="h6">Verlauf</Typography>
      {days.length === 0 && (
        <Typography color="text.secondary" sx={{ py: 1 }}>Noch keine Einträge.</Typography>
      )}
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
                  <IconButton edge="end" onClick={() => removeFeeding(f)}>
                    <DeleteIcon fontSize="small" />
                  </IconButton>
                }
              >
                <ListItemText
                  primary={`${timeLabel(f.fed_at)} · ${fmtPortion(f.amount, f.unit, f.food)}`}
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
              onChanged={load} />
          ))}
          <FoodRow food={null} onChanged={load} />
        </AccordionDetails>
      </Accordion>
    </Paper>
  );
};

export default CatsPage;
