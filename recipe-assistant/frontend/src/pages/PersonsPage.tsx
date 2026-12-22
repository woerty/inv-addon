import { useCallback, useEffect, useState } from "react";
import {
  Button,
  IconButton,
  TextField,
  Typography,
  List,
  ListItem,
  ListItemText,
  Box,
} from "@mui/material";
import DeleteIcon from "@mui/icons-material/Delete";
import EditIcon from "@mui/icons-material/Edit";
import SaveIcon from "@mui/icons-material/Save";
import CancelIcon from "@mui/icons-material/Cancel";
import { useConfirm } from "../components/common/ConfirmProvider";
import EmptyState from "../components/common/EmptyState";
import ErrorState from "../components/common/ErrorState";
import LoadingState from "../components/common/LoadingState";
import SectionCard from "../components/common/SectionCard";
import { useUnsavedChanges } from "../components/layout/LeaveGuard";
import PageBody from "../components/layout/PageBody";
import { useNotification } from "../components/NotificationProvider";
import { useRegisterRefresh } from "../components/RefreshProvider";
import { getPersons, createPerson, updatePerson, deletePerson } from "../api/client";
import type { Person } from "../types";
import { errorText } from "../utils/format";

const PersonsPage = () => {
  const { notify } = useNotification();
  const confirm = useConfirm();
  const [persons, setPersons] = useState<Person[] | null>(null); // null = not loaded yet
  const [error, setError] = useState<string | null>(null);
  const [newName, setNewName] = useState("");
  const [newPrefs, setNewPrefs] = useState("");
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editName, setEditName] = useState("");
  const [editPrefs, setEditPrefs] = useState("");

  const load = useCallback(async () => {
    setError(null);
    try {
      setPersons(await getPersons());
    } catch (e) {
      setError(errorText(e, "Fehler beim Laden"));
    }
  }, []);

  useEffect(() => { load(); }, [load]);
  useRegisterRefresh(load);

  const edited = persons?.find((person) => person.id === editingId);
  const editChanged = !!edited && (editName !== edited.name || editPrefs !== edited.preferences);
  useUnsavedChanges(
    newName.trim() !== "" || newPrefs.trim() !== "" || editChanged,
    "Die Person ist noch nicht gespeichert."
  );

  const handleCreate = async () => {
    if (!newName.trim()) return;
    try {
      await createPerson(newName.trim(), newPrefs.trim());
      setNewName("");
      setNewPrefs("");
      notify("Person angelegt", "success");
      await load();
    } catch (e) {
      notify(errorText(e), "error");
    }
  };

  const handleDelete = async (person: Person) => {
    const sure = await confirm({
      title: `„${person.name}“ löschen?`,
      text: "Die Vorlieben gehen verloren, und im Wochenplan fehlt die Person dann auch.",
      confirmLabel: "Löschen",
      danger: true,
    });
    if (!sure) return;
    try {
      await deletePerson(person.id);
      notify("Person gelöscht", "success");
      await load();
    } catch (e) {
      notify(errorText(e), "error");
    }
  };

  const startEdit = async (person: Person) => {
    if (editChanged) {
      const sure = await confirm({
        title: "Änderungen verwerfen?",
        text: `Die Änderung an „${edited.name}“ ist noch nicht gespeichert.`,
        confirmLabel: "Verwerfen",
        danger: true,
      });
      if (!sure) return;
    }
    setEditingId(person.id);
    setEditName(person.name);
    setEditPrefs(person.preferences);
  };

  const handleSave = async () => {
    if (editingId === null) return;
    try {
      await updatePerson(editingId, { name: editName.trim(), preferences: editPrefs.trim() });
      setEditingId(null);
      notify("Gespeichert", "success");
      await load();
    } catch (e) {
      notify(errorText(e), "error");
    }
  };

  return (
    <PageBody>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
        Lege Personen an und trage ihre Essensvorlieben oder -einschränkungen ein.
        Bei den Rezeptvorschlägen kannst du auswählen, wer mitisst.
      </Typography>

      {/* Add new person */}
      <Box sx={{ mb: 3 }}>
        <SectionCard title="Neue Person">
          <TextField
            label="Name"
            fullWidth
            margin="normal"
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
          />
          <TextField
            label="Vorlieben / Einschränkungen (Freitext)"
            fullWidth
            multiline
            rows={3}
            margin="normal"
            placeholder="z.B. Vegetarisch, mag keinen Koriander, liebt Pasta, laktoseintolerant..."
            value={newPrefs}
            onChange={(e) => setNewPrefs(e.target.value)}
          />
          <Button
            variant="contained"
            onClick={handleCreate}
            disabled={!newName.trim()}
            sx={{ mt: 1 }}
          >
            Person anlegen
          </Button>
        </SectionCard>
      </Box>

      {/* List of persons */}
      <List>
        {persons?.map((person) => (
          <ListItem
            key={person.id}
            sx={{
              border: 1,
              borderColor: "divider",
              borderRadius: 1,
              mb: 1,
              flexDirection: "column",
              alignItems: "stretch",
            }}
          >
            {editingId === person.id ? (
              <Box sx={{ width: "100%" }}>
                <TextField
                  label="Name"
                  fullWidth
                  margin="dense"
                  value={editName}
                  onChange={(e) => setEditName(e.target.value)}
                />
                <TextField
                  label="Vorlieben / Einschränkungen"
                  fullWidth
                  multiline
                  rows={3}
                  margin="dense"
                  value={editPrefs}
                  onChange={(e) => setEditPrefs(e.target.value)}
                />
                <Box sx={{ display: "flex", gap: 1, mt: 1 }}>
                  <IconButton color="primary" onClick={handleSave} aria-label="Speichern"><SaveIcon /></IconButton>
                  <IconButton onClick={() => setEditingId(null)} aria-label="Abbrechen"><CancelIcon /></IconButton>
                </Box>
              </Box>
            ) : (
              <Box sx={{ display: "flex", alignItems: "flex-start", width: "100%" }}>
                <ListItemText
                  primary={person.name}
                  secondary={person.preferences || "Keine Vorlieben eingetragen"}
                  slotProps={{ secondary: { sx: { whiteSpace: "pre-wrap" } } }}
                />
                <IconButton onClick={() => startEdit(person)} aria-label="Bearbeiten"><EditIcon /></IconButton>
                <IconButton color="error" onClick={() => handleDelete(person)} aria-label="Löschen"><DeleteIcon /></IconButton>
              </Box>
            )}
          </ListItem>
        ))}
      </List>
      {persons?.length === 0 && <EmptyState title="Noch keine Personen angelegt" />}
      {error ? <ErrorState message={error} onRetry={load} /> : persons === null && <LoadingState />}
    </PageBody>
  );
};

export default PersonsPage;
