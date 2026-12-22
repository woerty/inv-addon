import {
  Box,
  Button,
  Drawer,
  IconButton,
  List,
  ListItem,
  ListItemButton,
  ListItemText,
  Typography,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import CloseIcon from "@mui/icons-material/Close";
import DeleteOutlineIcon from "@mui/icons-material/DeleteOutline";
import type { ThreadSummary } from "../../types";
import { relativeTime } from "../../utils/format";
import ErrorState from "../common/ErrorState";

type Props = {
  /** Beside the conversation, where there is room for it; else it slides in. */
  beside: boolean;
  open: boolean;
  onClose: () => void;
  /** null: not read yet. */
  threads: ThreadSummary[] | null;
  failed: boolean;
  onRetry: () => void;
  /** The one on screen. */
  current: number | null;
  onPick: (id: number) => void;
  onNew: () => void;
  onDelete: (id: number) => void;
};

const about = ({ updated_at, running, pending_proposals: open }: ThreadSummary) =>
  [
    running ? "antwortet gerade" : relativeTime(updated_at),
    open > 0 && (open === 1 ? "1 Vorschlag offen" : `${open} Vorschläge offen`),
  ]
    .filter(Boolean)
    .join(" · ");

/** The conversations of the household, the newest first. */
const ThreadDrawer = ({
  beside, open, onClose, threads, failed, onRetry, current, onPick, onNew, onDelete,
}: Props) => {
  // One without a title is waiting for its first question.
  const begun = threads?.filter(({ title }) => title);
  const content = (
    <Box component="nav" aria-label="Gespräche" sx={{ p: beside ? 0 : 2 }}>
      <Box sx={{ display: "flex", alignItems: "center", gap: 1, mb: 1 }}>
        <Button fullWidth variant="outlined" startIcon={<AddIcon />} onClick={onNew} sx={{ minHeight: 48 }}>
          Neues Gespräch
        </Button>
        {!beside && (
          <IconButton aria-label="Schließen" onClick={onClose} sx={{ width: 48, height: 48 }}>
            <CloseIcon />
          </IconButton>
        )}
      </Box>
      {failed && begun === undefined && (
        <ErrorState message="Die Gespräche ließen sich nicht laden." onRetry={onRetry} />
      )}
      {begun?.length === 0 && (
        <Typography variant="body2" color="text.secondary" sx={{ px: 1, py: 2 }}>
          Noch keine Gespräche
        </Typography>
      )}
      <List disablePadding>
        {begun?.map((thread) => (
          <ListItem
            key={thread.id}
            disablePadding
            secondaryAction={
              <IconButton
                edge="end"
                aria-label="Gespräch löschen"
                title="Gespräch löschen"
                onClick={() => onDelete(thread.id)}
                sx={{ width: 44, height: 44 }}
              >
                <DeleteOutlineIcon fontSize="small" />
              </IconButton>
            }
          >
            <ListItemButton
              selected={thread.id === current}
              aria-current={thread.id === current ? "true" : undefined}
              onClick={() => onPick(thread.id)}
              sx={{ borderRadius: 1, px: 1.5, minHeight: 60 }}
            >
              <ListItemText
                primary={thread.title}
                secondary={about(thread)}
                slotProps={{
                  primary: { noWrap: true },
                  secondary: { noWrap: true, color: thread.pending_proposals > 0 ? "secondary.main" : "text.secondary" },
                }}
              />
            </ListItemButton>
          </ListItem>
        ))}
      </List>
    </Box>
  );
  if (beside) {
    return (
      <Box sx={{ position: "sticky", top: 24, alignSelf: "start", maxHeight: "calc(100vh - 48px)", overflowY: "auto" }}>
        {content}
      </Box>
    );
  }
  return (
    <Drawer
      open={open}
      onClose={onClose}
      slotProps={{
        paper: {
          sx: {
            width: "min(340px, 88vw)",
            pt: "env(safe-area-inset-top)",
            pb: "env(safe-area-inset-bottom)",
            pl: "env(safe-area-inset-left)",
          },
        },
      }}
    >
      {content}
    </Drawer>
  );
};

export default ThreadDrawer;
