import { useEffect, useState } from "react";
import {
  Box,
  Button,
  Checkbox,
  Chip,
  FormControlLabel,
  IconButton,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import LinkOffIcon from "@mui/icons-material/LinkOff";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { createDish, deleteDish, getDish, updateDish } from "../../api/client";
import { useGroomerReady } from "../../hooks/useGroomer";
import type { Dish, DishIngredientInput, DishInput, LinkState } from "../../types";
import { errorText, formatFraction } from "../../utils/format";
import { useConfirm } from "../common/ConfirmProvider";
import LoadingState from "../common/LoadingState";
import { useUnsavedChanges } from "../layout/LeaveGuard";
import { useNotification } from "../NotificationProvider";
import LinkDialog from "./LinkDialog";
import PlannerDialog from "./PlannerDialog";

const EMPTY: DishInput = { name: "", description: "", instructions: "", servings: 2, ingredients: [] };

const blankIngredient = (): DishIngredientInput => ({
  name: "",
  amount: "",
  staple: false,
  picnic_id: null,
  picnic_name: null,
  packs: 1,
});

const toInput = (dish: Dish): DishInput => ({
  name: dish.name,
  description: dish.description,
  instructions: dish.instructions,
  servings: dish.servings,
  ingredients: dish.ingredients.map(({ id: _id, ...rest }) => rest),
});

/** What a new name changes: a product the groomer found was for the old name;
 *  one a person set stays. */
const renamed = (item: DishIngredientInput, name: string): Partial<DishIngredientInput> =>
  item.link_state === "auto" || item.link_state === "unsure" || item.link_state === "new"
    ? { name, picnic_id: null, picnic_name: null, packs: 1, link_state: undefined }
    : { name, link_state: undefined };

/** What a new amount changes: the groomer estimates the packs of its own links
 *  again ("new" with a product); packs a person set stay. */
const withAmount = (item: DishIngredientInput, amount: string): Partial<DishIngredientInput> =>
  item.link_state === "auto" || item.link_state === "unsure" ? { amount, link_state: "new" } : { amount };

/** Who linked the product, for the groomer's states; a person's link and "no
 *  product" need no hint. `ready`: the groomer will link what is still "new". */
const LinkStateChip = ({ state, ready }: { state?: LinkState; ready: boolean }) => {
  const chip =
    state === "auto"
      ? { label: "automatisch", color: "default" as const }
      : state === "unsure"
        ? { label: "bitte prüfen", color: "warning" as const }
        : state === "new" && ready
          ? { label: "wird zugeordnet", color: "default" as const }
          : null;
  if (!chip) return null;
  return (
    <Chip
      size="small"
      variant="outlined"
      color={chip.color}
      label={chip.label}
      sx={{ height: 20, fontSize: "0.7rem", flexShrink: 0 }}
    />
  );
};

const portionsText = (n: number) => `${Number.isFinite(n) ? n : "?"} ${n === 1 ? "Portion" : "Portionen"}`;

/** How often the pack goes in, and which one. */
const productText = (item: DishIngredientInput) =>
  `${formatFraction(item.packs)} × ${item.picnic_name ?? item.picnic_id}`;

/** The dish to read: what goes in, how it is cooked. */
const DishText = ({ dish, groomerReady }: { dish: Dish; groomerReady: boolean }) => (
  <>
    {dish.description && (
      <Typography color="text.secondary" sx={{ overflowWrap: "anywhere", mb: 2 }}>
        {dish.description}
      </Typography>
    )}
    <Typography variant="subtitle2" color="text.secondary" sx={{ mb: 0.5 }}>
      Zutaten für {portionsText(dish.servings)}
    </Typography>
    {dish.ingredients.length === 0 && (
      <Typography variant="body2" color="text.secondary">
        Keine eingetragen.
      </Typography>
    )}
    {dish.ingredients.map((item, index) => (
      <Box
        key={item.id}
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "84px minmax(0, 1fr)", sm: "110px minmax(0, 1fr) minmax(0, 1fr)" },
          columnGap: 1.5,
          alignItems: "baseline",
          py: 0.75,
          ...(index > 0 && { borderTop: 1, borderColor: "divider" }),
        }}
      >
        <Typography variant="body2" color="text.secondary" sx={{ overflowWrap: "anywhere" }}>
          {item.amount}
        </Typography>
        <Typography variant="body2" sx={{ fontWeight: 600, overflowWrap: "anywhere", hyphens: "auto" }}>
          {item.name}
        </Typography>
        {/* Under the name on a phone. */}
        <Box sx={{ gridColumn: { xs: 2, sm: "auto" }, display: "flex", flexWrap: "wrap", alignItems: "center", columnGap: 1 }}>
          <Typography
            variant="caption"
            color={item.staple || item.picnic_id ? "text.secondary" : "warning.main"}
            sx={{ minWidth: 0, overflowWrap: "anywhere" }}
          >
            {item.staple ? "Grundzutat" : item.picnic_id ? productText(item) : "kein Picnic-Produkt"}
          </Typography>
          {!item.staple && <LinkStateChip state={item.link_state} ready={groomerReady} />}
        </Box>
      </Box>
    ))}
    {dish.instructions && (
      <>
        <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 2.5 }}>
          Zubereitung
        </Typography>
        <Box sx={{ overflowWrap: "anywhere", "& p, & li": { fontSize: "0.95rem" }, "& ol, & ul": { pl: 3 } }}>
          <ReactMarkdown remarkPlugins={[remarkGfm]}>{dish.instructions}</ReactMarkdown>
        </Box>
      </>
    )}
  </>
);

/** One ingredient of the form: two lines on a phone, one on anything wider. */
const IngredientFields = ({
  item,
  groomerReady,
  onChange,
  onLink,
  onRemove,
}: {
  item: DishIngredientInput;
  groomerReady: boolean;
  onChange: (patch: Partial<DishIngredientInput>) => void;
  /** Choose its Picnic product. */
  onLink: () => void;
  onRemove: () => void;
}) => (
  <Box
    sx={{
      display: "grid",
      gridTemplateColumns: {
        xs: "124px minmax(0, 1fr) 100px 44px",
        md: "minmax(0, 5fr) 110px 128px minmax(0, 6fr) 44px",
      },
      gridTemplateAreas: {
        xs: '"name name amount remove" "staple product product product"',
        md: '"name amount staple product remove"',
      },
      columnGap: 1,
      rowGap: 0.5,
      alignItems: "center",
      pb: { xs: 1, md: 0.5 },
      mb: { xs: 2, md: 1 },
      borderBottom: 1,
      borderColor: "divider",
      borderBottomWidth: { md: 0 },
    }}
  >
    <TextField
      size="small"
      label="Zutat"
      value={item.name}
      onChange={(e) => onChange(renamed(item, e.target.value))}
      sx={{ gridArea: "name" }}
      slotProps={{ input: { sx: { minHeight: 44 } } }}
    />
    <TextField
      size="small"
      label="Menge"
      value={item.amount}
      onChange={(e) => onChange(withAmount(item, e.target.value))}
      sx={{ gridArea: "amount" }}
      slotProps={{ input: { sx: { minHeight: 44 } } }}
    />
    <Tooltip title="Ist ohnehin im Haus und wird nicht eingekauft">
      <FormControlLabel
        control={<Checkbox size="small" checked={item.staple} />}
        label="Grundzutat"
        onChange={(_, checked) =>
          // "none" came with being a staple: an ingredient to buy is looked at anew.
          onChange(
            !checked && item.link_state === "none" ? { staple: false, link_state: undefined } : { staple: checked }
          )
        }
        sx={{ gridArea: "staple", minHeight: 44, mr: 0, "& .MuiFormControlLabel-label": { fontSize: "0.8125rem" } }}
      />
    </Tooltip>
    <Box sx={{ gridArea: "product", minWidth: 0, minHeight: 44, display: "flex", alignItems: "center" }}>
      {!item.staple && (
        <>
          <Button
            color={item.picnic_id ? "inherit" : "warning"}
            disabled={!item.picnic_id && !item.name.trim()}
            onClick={onLink}
            sx={{
              flex: 1,
              minWidth: 0,
              minHeight: 44,
              px: 1,
              py: 0.25,
              display: "flex",
              flexDirection: "column",
              alignItems: "flex-start",
              justifyContent: "center",
              textAlign: "left",
              fontSize: "0.8125rem",
              lineHeight: 1.3,
              overflowWrap: "anywhere",
            }}
          >
            {item.picnic_id ? productText(item) : "Produkt wählen"}
            <LinkStateChip state={item.link_state} ready={groomerReady} />
          </Button>
          {item.picnic_id && (
            <Tooltip title="Ohne Picnic-Produkt">
              <IconButton
                aria-label={`Picnic-Produkt von ${item.name} entfernen`}
                // Removed on purpose: "no product", neither copied back nor linked by the groomer.
                onClick={() => onChange({ picnic_id: null, picnic_name: null, packs: 1, link_state: "none" })}
                sx={{ width: 44, height: 44, flexShrink: 0 }}
              >
                <LinkOffIcon fontSize="small" />
              </IconButton>
            </Tooltip>
          )}
        </>
      )}
    </Box>
    <IconButton
      aria-label={`Zutat ${item.name} entfernen`}
      onClick={onRemove}
      sx={{ gridArea: "remove", width: 44, height: 44 }}
    >
      <DeleteIcon fontSize="small" />
    </IconButton>
  </Box>
);

export type DishDialogTarget =
  | { mode: "new"; initial?: Partial<DishInput> }
  | { mode: "open"; dishId: number };

/** A dish: read it (ingredients, how to cook it) or edit it. Ingredients get
 *  their Picnic product here, which is what lets the plan work out the shopping. */
const DishDialog = ({
  target,
  onClose,
  onSaved,
  onDeleted,
}: {
  /** null closes the dialog. */
  target: DishDialogTarget | null;
  onClose: () => void;
  onSaved: (dish: Dish) => void;
  onDeleted: (dishId: number) => void;
}) => {
  const { notify } = useNotification();
  const confirm = useConfirm();
  const groomerReady = useGroomerReady(target !== null);
  const [dish, setDish] = useState<Dish | null>(null);
  const [form, setForm] = useState<DishInput>(EMPTY);
  const [editing, setEditing] = useState(false);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [linking, setLinking] = useState<number | null>(null); // index of the ingredient

  useEffect(() => {
    if (target === null) return;
    setDish(null);
    if (target.mode === "new") {
      setForm({ ...EMPTY, ...target.initial });
      setEditing(true);
      return;
    }
    setEditing(false);
    setLoading(true);
    let stale = false;
    getDish(target.dishId)
      .then((loaded) => {
        if (stale) return;
        setDish(loaded);
        setForm(toInput(loaded));
      })
      .catch((e) => {
        if (stale) return;
        notify(errorText(e), "error");
        onClose();
      })
      .finally(() => {
        if (!stale) setLoading(false);
      });
    return () => {
      stale = true;
    };
    // Only a new target reloads; onClose and notify changing identity must not.
  }, [target]);

  const setIngredient = (index: number, patch: Partial<DishIngredientInput>) =>
    setForm((f) => ({
      ...f,
      ingredients: f.ingredients.map((item, i) => (i === index ? { ...item, ...patch } : item)),
    }));

  const valid =
    form.name.trim() !== "" &&
    Number.isInteger(form.servings) &&
    form.servings >= 1 &&
    form.servings <= 50;

  const save = async () => {
    setSaving(true);
    try {
      const data: DishInput = {
        ...form,
        name: form.name.trim(),
        // Rows left empty are not ingredients.
        ingredients: form.ingredients.filter((i) => i.name.trim() !== ""),
      };
      const saved = dish ? await updateDish(dish.id, data) : await createDish(data);
      setDish(saved);
      setForm(toInput(saved));
      setEditing(false);
      onSaved(saved);
      notify("Gericht gespeichert", "success");
    } catch (e) {
      notify(errorText(e), "error");
    } finally {
      setSaving(false);
    }
  };

  /** What the form starts from: the saved dish, or what a new one was called. */
  const initial: DishInput = dish ? toInput(dish) : { ...EMPTY, ...(target?.mode === "new" ? target.initial : {}) };
  const changed = target !== null && editing && JSON.stringify(form) !== JSON.stringify(initial);
  const unsaved = "Was du eingegeben hast, ist noch nicht gespeichert.";
  useUnsavedChanges(changed, unsaved);
  /** Leaves the form, once the person agreed to lose what was typed. */
  const leaveForm = async (leave: () => void) => {
    if (changed) {
      const sure = await confirm({
        title: "Änderungen verwerfen?",
        text: unsaved,
        confirmLabel: "Verwerfen",
        danger: true,
      });
      if (!sure) return;
    }
    leave();
  };
  const stopEditing = () => {
    setForm(initial);
    setEditing(false);
  };

  const remove = async () => {
    if (!dish) return;
    const sure = await confirm({
      title: `„${dish.name}“ löschen?`,
      text: "Einträge im Plan bleiben, verlieren aber das Rezept.",
      confirmLabel: "Löschen",
      danger: true,
    });
    if (!sure) return;
    try {
      await deleteDish(dish.id);
      onDeleted(dish.id);
      onClose();
    } catch (e) {
      notify(errorText(e), "error");
    }
  };

  const linked = linking !== null ? form.ingredients[linking] : undefined;

  return (
    <>
      <PlannerDialog
        open={target !== null}
        title={editing ? (dish ? "Gericht bearbeiten" : "Neues Gericht") : (dish?.name ?? "Gericht")}
        badge={dish?.draft && <Chip size="small" color="secondary" label="Vorschlag der KI" />}
        maxWidth="md"
        // A tap beside the dialog, where the navigation is, must not drop a half written dish.
        keepOpen={editing}
        onClose={() => leaveForm(onClose)}
        actions={
          <>
            {dish && (
              <Button color="error" onClick={remove} sx={{ mr: "auto" }}>
                Löschen
              </Button>
            )}
            {editing ? (
              <>
                <Button onClick={() => leaveForm(dish ? stopEditing : onClose)}>Abbrechen</Button>
                <Button variant="contained" onClick={save} disabled={!valid || saving}>
                  Speichern
                </Button>
              </>
            ) : (
              <Button variant="outlined" startIcon={<EditIcon />} onClick={() => setEditing(true)} disabled={!dish}>
                Bearbeiten
              </Button>
            )}
          </>
        }
      >
        {loading && <LoadingState />}
        {!loading && !editing && dish && <DishText dish={dish} groomerReady={groomerReady} />}
        {!loading && editing && (
          <>
            <Box sx={{ display: "flex", gap: 1.5, mt: 1 }}>
              <TextField
                label="Name"
                value={form.name}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                sx={{ flex: 1, minWidth: 0 }}
                autoFocus={!dish}
              />
              <TextField
                label="Portionen"
                type="number"
                value={Number.isFinite(form.servings) ? form.servings : ""}
                onChange={(e) => setForm((f) => ({ ...f, servings: parseInt(e.target.value, 10) }))}
                sx={{ width: 96, flexShrink: 0 }}
                slotProps={{ htmlInput: { min: 1, max: 50, inputMode: "numeric" } }}
              />
            </Box>
            <TextField
              label="Kurzbeschreibung"
              value={form.description}
              onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
              fullWidth
              multiline
              sx={{ mt: 2 }}
            />

            <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 2.5, mb: 1.5 }}>
              Zutaten für {portionsText(form.servings)}
            </Typography>
            {form.ingredients.map((item, index) => (
              <IngredientFields
                key={index}
                item={item}
                groomerReady={groomerReady}
                onChange={(patch) => setIngredient(index, patch)}
                onLink={() => setLinking(index)}
                onRemove={() =>
                  setForm((f) => ({ ...f, ingredients: f.ingredients.filter((_, i) => i !== index) }))
                }
              />
            ))}
            <Button
              variant="outlined"
              startIcon={<AddIcon />}
              onClick={() => setForm((f) => ({ ...f, ingredients: [...f.ingredients, blankIngredient()] }))}
              sx={{ minHeight: 44 }}
            >
              Zutat hinzufügen
            </Button>

            <TextField
              label="Zubereitung"
              helperText="Absätze durch eine Leerzeile, Schritte mit 1. 2. 3."
              value={form.instructions}
              onChange={(e) => setForm((f) => ({ ...f, instructions: e.target.value }))}
              fullWidth
              multiline
              minRows={4}
              sx={{ mt: 2.5 }}
            />
          </>
        )}
      </PlannerDialog>

      <LinkDialog
        ingredient={linked ? linked.name : null}
        amount={linked?.amount}
        packs={linked?.packs}
        onClose={() => setLinking(null)}
        onPick={(choice) => {
          if (linked && linking !== null) {
            const changed = choice.picnic_id !== linked.picnic_id || choice.packs !== linked.packs;
            // A person's change: the server decides the state again.
            setIngredient(linking, changed ? { ...choice, link_state: undefined } : choice);
          }
          setLinking(null);
        }}
      />
    </>
  );
};

export default DishDialog;
