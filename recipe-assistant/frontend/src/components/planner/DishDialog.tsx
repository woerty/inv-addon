import { useEffect, useState } from "react";
import {
  Box,
  Button,
  Checkbox,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { createDish, deleteDish, getDish, updateDish } from "../../api/client";
import { useGroomerReady } from "../../hooks/useGroomer";
import type { Dish, DishIngredientInput, DishInput, LinkState } from "../../types";
import { useNotification } from "../NotificationProvider";
import LinkDialog from "./LinkDialog";
import { errorText, fmtPacks } from "./plannerUtils";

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

  const remove = async () => {
    if (!dish) return;
    if (!window.confirm(`„${dish.name}“ löschen? Einträge im Plan bleiben, verlieren aber das Rezept.`)) {
      return;
    }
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
    <Dialog open={target !== null} onClose={onClose} fullWidth maxWidth="md">
      <DialogTitle sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        <Box sx={{ flex: 1 }}>
          {editing ? (dish ? "Gericht bearbeiten" : "Neues Gericht") : (dish?.name ?? "Gericht")}
        </Box>
        {dish?.draft && <Chip size="small" color="secondary" label="Vorschlag der KI" />}
      </DialogTitle>

      <DialogContent dividers>
        {loading && (
          <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
            <CircularProgress />
          </Box>
        )}

        {!loading && !editing && dish && (
          <>
            <Typography color="text.secondary" gutterBottom>
              {[dish.description, `${dish.servings} Portionen`].filter(Boolean).join(" · ")}
            </Typography>
            <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 2, mb: 0.5 }}>
              Zutaten
            </Typography>
            {dish.ingredients.length === 0 && (
              <Typography variant="body2" color="text.secondary">
                Keine eingetragen.
              </Typography>
            )}
            {dish.ingredients.map((item) => (
              <Box key={item.id} sx={{ display: "flex", gap: 1, alignItems: "baseline", py: 0.25 }}>
                <Typography variant="body2" sx={{ width: 90, flexShrink: 0 }} color="text.secondary">
                  {item.amount}
                </Typography>
                {/* Product and hint go under the name when the line is too short (phone). */}
                <Box sx={{ flex: 1, minWidth: 0, display: "flex", flexWrap: "wrap", alignItems: "baseline", columnGap: 1 }}>
                  <Typography variant="body2" sx={{ flex: "1 1 auto" }}>
                    {item.name}
                  </Typography>
                  <Box sx={{ display: "flex", alignItems: "center", gap: 0.75, minWidth: 0 }}>
                    <Typography variant="caption" color={item.staple || item.picnic_id ? "text.secondary" : "warning.main"}>
                      {item.staple
                        ? "Grundzutat"
                        : item.picnic_id
                          ? `${fmtPacks(item.packs)} × ${item.picnic_name ?? item.picnic_id}`
                          : "kein Picnic-Produkt"}
                    </Typography>
                    {!item.staple && <LinkStateChip state={item.link_state} ready={groomerReady} />}
                  </Box>
                </Box>
              </Box>
            ))}
            {dish.instructions && (
              <>
                <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 2 }}>
                  Zubereitung
                </Typography>
                <Box sx={{ "& p, & li": { fontSize: "0.95rem" } }}>
                  <ReactMarkdown remarkPlugins={[remarkGfm]}>{dish.instructions}</ReactMarkdown>
                </Box>
              </>
            )}
          </>
        )}

        {!loading && editing && (
          <>
            <Box sx={{ display: "flex", gap: 1.5, flexWrap: "wrap", mt: 0.5 }}>
              <TextField
                label="Name"
                value={form.name}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                sx={{ flex: "1 1 260px" }}
                autoFocus={!dish}
              />
              <TextField
                label="Portionen"
                type="number"
                value={Number.isFinite(form.servings) ? form.servings : ""}
                onChange={(e) => setForm((f) => ({ ...f, servings: parseInt(e.target.value, 10) }))}
                sx={{ width: 110 }}
                slotProps={{ htmlInput: { min: 1, max: 50 } }}
              />
            </Box>
            <TextField
              label="Kurzbeschreibung"
              value={form.description}
              onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))}
              fullWidth
              sx={{ mt: 1.5 }}
            />

            <Typography variant="subtitle2" color="text.secondary" sx={{ mt: 2.5, mb: 1 }}>
              Zutaten für {Number.isFinite(form.servings) ? form.servings : "?"} Portionen
            </Typography>
            {form.ingredients.map((item, index) => (
              <Box
                key={index}
                sx={{ display: "flex", gap: 1, alignItems: "center", flexWrap: "wrap", mb: 1.5 }}
              >
                <TextField
                  size="small"
                  label="Zutat"
                  value={item.name}
                  onChange={(e) => setIngredient(index, renamed(item, e.target.value))}
                  sx={{ flex: "2 1 150px" }}
                />
                <TextField
                  size="small"
                  label="Menge"
                  value={item.amount}
                  onChange={(e) => setIngredient(index, withAmount(item, e.target.value))}
                  sx={{ flex: "1 1 90px" }}
                />
                <Tooltip title="Grundzutat: ist ohnehin im Haus und wird nicht eingekauft">
                  <Box sx={{ display: "flex", alignItems: "center" }}>
                    <Checkbox
                      size="small"
                      checked={item.staple}
                      onChange={(e) =>
                        // "none" came with being a staple: an ingredient to buy is looked at anew.
                        setIngredient(
                          index,
                          !e.target.checked && item.link_state === "none"
                            ? { staple: false, link_state: undefined }
                            : { staple: e.target.checked }
                        )
                      }
                    />
                    <Typography variant="caption" color="text.secondary">
                      Grundzutat
                    </Typography>
                  </Box>
                </Tooltip>
                <Box sx={{ flex: "2 1 190px", minWidth: 0, display: "flex", alignItems: "center", gap: 0.75 }}>
                  {item.staple ? null : item.picnic_id ? (
                    <Chip
                      size="small"
                      label={`${fmtPacks(item.packs)} × ${item.picnic_name ?? item.picnic_id}`}
                      onClick={() => setLinking(index)}
                      // Removed on purpose: "no product", neither copied back nor linked by the groomer.
                      onDelete={() =>
                        setIngredient(index, { picnic_id: null, picnic_name: null, packs: 1, link_state: "none" })
                      }
                      sx={{ maxWidth: "100%", minWidth: 0 }}
                    />
                  ) : (
                    <Button
                      size="small"
                      color="warning"
                      disabled={!item.name.trim()}
                      onClick={() => setLinking(index)}
                    >
                      Picnic-Produkt wählen
                    </Button>
                  )}
                  {!item.staple && <LinkStateChip state={item.link_state} ready={groomerReady} />}
                </Box>
                <IconButton
                  size="small"
                  aria-label="Zutat entfernen"
                  onClick={() =>
                    setForm((f) => ({ ...f, ingredients: f.ingredients.filter((_, i) => i !== index) }))
                  }
                >
                  <DeleteIcon fontSize="small" />
                </IconButton>
              </Box>
            ))}
            <Button
              size="small"
              startIcon={<AddIcon />}
              onClick={() => setForm((f) => ({ ...f, ingredients: [...f.ingredients, blankIngredient()] }))}
            >
              Zutat
            </Button>

            <TextField
              label="Zubereitung (Markdown)"
              value={form.instructions}
              onChange={(e) => setForm((f) => ({ ...f, instructions: e.target.value }))}
              fullWidth
              multiline
              minRows={4}
              sx={{ mt: 2.5 }}
            />
          </>
        )}
      </DialogContent>

      <DialogActions>
        {dish && (
          <Button color="error" onClick={remove} sx={{ mr: "auto" }}>
            Löschen
          </Button>
        )}
        {editing ? (
          <>
            <Button
              onClick={() => {
                if (dish) {
                  setForm(toInput(dish));
                  setEditing(false);
                } else {
                  onClose();
                }
              }}
            >
              Abbrechen
            </Button>
            <Button variant="contained" onClick={save} disabled={!valid || saving}>
              Speichern
            </Button>
          </>
        ) : (
          <>
            <Button startIcon={<EditIcon />} onClick={() => setEditing(true)} disabled={!dish}>
              Bearbeiten
            </Button>
            <Button variant="contained" onClick={onClose}>
              Schließen
            </Button>
          </>
        )}
      </DialogActions>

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
    </Dialog>
  );
};

export default DishDialog;
