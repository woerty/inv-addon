import { useState } from "react";
import { Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, TextField } from "@mui/material";
import ChoiceField from "./ChoiceField";

export interface CustomProduct {
  name: string;
  category?: string;
  storage_location?: string;
}

type Props = {
  open: boolean;
  categories: string[];
  places: string[];
  onClose: () => void;
  /** Resolves true when it was created. */
  onCreate: (product: CustomProduct) => Promise<boolean>;
};

/** An article without a barcode of its own: it gets one of ours. */
const CustomProductDialog = ({ open, categories, places, onClose, onCreate }: Props) => {
  const [name, setName] = useState("");
  const [category, setCategory] = useState("");
  const [place, setPlace] = useState("");
  const [saving, setSaving] = useState(false);

  const create = async () => {
    setSaving(true);
    const created = await onCreate({
      name: name.trim(),
      category: category.trim() || undefined,
      storage_location: place.trim() || undefined,
    });
    setSaving(false);
    if (!created) return;
    setName("");
    setCategory("");
    setPlace("");
    onClose();
  };

  return (
    <Dialog open={open} onClose={onClose} fullWidth maxWidth="xs">
      <DialogTitle>Eigenes Produkt anlegen</DialogTitle>
      <DialogContent>
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2, pt: 1 }}>
          <TextField autoFocus label="Name" value={name} onChange={(e) => setName(e.target.value)} />
          <ChoiceField label="Kategorie (optional)" value={category} onChange={setCategory} options={categories} />
          <ChoiceField label="Lagerort (optional)" value={place} onChange={setPlace} options={places} />
        </Box>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose} sx={{ minHeight: 44 }}>
          Abbrechen
        </Button>
        <Button variant="contained" onClick={create} disabled={!name.trim() || saving} sx={{ minHeight: 44 }}>
          Anlegen
        </Button>
      </DialogActions>
    </Dialog>
  );
};

export default CustomProductDialog;
