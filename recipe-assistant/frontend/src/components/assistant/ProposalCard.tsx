import type { ReactNode } from "react";
import { Box, Button, LinearProgress, Paper, Typography } from "@mui/material";
import CalendarMonthIcon from "@mui/icons-material/CalendarMonth";
import CheckIcon from "@mui/icons-material/Check";
import CloseIcon from "@mui/icons-material/Close";
import InventoryIcon from "@mui/icons-material/Inventory2";
import RepeatIcon from "@mui/icons-material/Repeat";
import ShoppingCartIcon from "@mui/icons-material/ShoppingCart";
import type { Decision } from "../../hooks/useAssistantThread";
import type { CartProposal, PlanProposal, ProposalCard as Card, RuleProposal, StockProposal } from "../../types";
import { formatNearDay, formatPrice } from "../../utils/format";
import { SLOT_LABELS } from "../planner/plannerUtils";

/** One line of a card, and what came of it. */
interface Line {
  /** As in the card's result. */
  key: string;
  name: ReactNode;
  value?: string;
  details: string[];
  /** What to look at before tapping. */
  warnings: string[];
}

interface Content {
  icon: ReactNode;
  title: string;
  /** Below the title. */
  about?: string;
  lines: Line[];
  /** Below the lines. */
  notes: string[];
}

const packs = (count: number) => (count === 1 ? "1 Packung" : `${count} Packungen`);
const present = (texts: (string | null | false | undefined)[]) => texts.filter((text): text is string => !!text);

const ofCart = ({ title, lines, total_cents, rejected }: CartProposal): Content => {
  const known = lines.every(({ in_cart_before }) => in_cart_before !== null);
  return {
    icon: <ShoppingCartIcon />,
    title: title || "Warenkorb",
    about: present([
      lines.length === 1 ? "1 Produkt" : `${lines.length} Produkte`,
      total_cents > 0 && `etwa ${formatPrice(total_cents)}`,
    ]).join(" · "),
    lines: lines.map((line) => ({
      key: line.picnic_id,
      name: `${line.count}× ${line.name}`,
      value: formatPrice(line.price_cents === null ? null : line.price_cents * line.count),
      details: present([line.unit_quantity, line.reason]),
      warnings: present([
        !line.available && "Kann Picnic gerade nicht liefern",
        !!line.in_cart_before && `Schon ${line.in_cart_before} im Korb, ${line.count} kommen dazu`,
      ]),
    })),
    notes: [
      ...rejected.map(({ why }) => `Nicht dabei: ${why}`),
      ...(known ? [] : ["Was davon schon im Korb liegt, war nicht zu sehen."]),
    ],
  };
};

const ofPlan = ({ summary, entries }: PlanProposal): Content => ({
  icon: <CalendarMonthIcon />,
  title: "Wochenplan",
  about: summary,
  lines: entries.map((entry, place) => ({
    key: String(place),
    name: entry.title,
    value: `${formatNearDay(entry.day)}, ${SLOT_LABELS[entry.slot]}`,
    details: present([
      entry.person_names.join(", "),
      entry.servings !== null && (entry.servings === 1 ? "1 Portion" : `${entry.servings} Portionen`),
      entry.note,
    ]),
    warnings: [],
  })),
  notes: [],
});

const ofStock = ({ summary, changes }: StockProposal): Content => ({
  icon: <InventoryIcon />,
  title: "Bestand",
  about: summary,
  lines: changes.map((change) => ({
    key: change.barcode,
    name: change.name,
    value: `${change.quantity_before} → ${change.new_quantity}`,
    details: present([change.reason]),
    warnings: present([change.restock_note]),
  })),
  notes: [],
});

const ofRule = (rule: RuleProposal): Content => ({
  icon: <RepeatIcon />,
  title: "Nachkauf-Regel",
  lines: [
    {
      key: rule.barcode,
      name: rule.name,
      details: present([
        `Unter ${packs(rule.min_quantity)} wird auf ${rule.target_quantity} aufgefüllt`,
        rule.before && `bisher: unter ${rule.before.min_quantity} auf ${rule.before.target_quantity}`,
        rule.reason,
        rule.counts_note,
      ]),
      warnings: present([rule.restock_note]),
    },
  ],
  notes: [],
});

const contentOf = (card: Card): Content => {
  switch (card.kind) {
    case "cart":
      return ofCart(card.payload);
    case "plan":
      return ofPlan(card.payload);
    case "stock":
      return ofStock(card.payload);
    case "rule":
      return ofRule(card.payload);
  }
};

const LineView = ({ line, result }: { line: Line; result?: { ok: boolean; message: string } }) => (
  <Box sx={{ py: 1, borderTop: 1, borderColor: "divider" }}>
    <Box sx={{ display: "flex", gap: 1.5 }}>
      <Typography sx={{ flex: 1, minWidth: 0, fontWeight: 600, lineHeight: 1.35, overflowWrap: "anywhere" }}>
        {line.name}
      </Typography>
      {line.value && <Typography sx={{ flexShrink: 0, lineHeight: 1.35 }}>{line.value}</Typography>}
    </Box>
    {line.details.length > 0 && (
      <Typography variant="body2" color="text.secondary" sx={{ overflowWrap: "anywhere" }}>
        {line.details.join(" · ")}
      </Typography>
    )}
    {/* What came of it takes the place of what was to be expected. */}
    {!result &&
      line.warnings.map((warning) => (
        <Typography key={warning} variant="body2" color="warning.main">
          {warning}
        </Typography>
      ))}
    {result?.message && (
      <Typography
        variant="body2"
        color={result.ok ? "success.light" : "error.light"}
        sx={{ display: "flex", gap: 0.5, "& .MuiSvgIcon-root": { fontSize: 16, mt: "2px" } }}
      >
        {result.ok ? <CheckIcon /> : <CloseIcon />}
        {result.message}
      </Typography>
    )}
  </Box>
);

/** How the card stands, and what is still to be done. */
const Outcome = ({ card }: { card: Card }) => {
  const { status, result } = card;
  if (status === "running") {
    const { done, total } = result?.progress ?? { done: 0, total: 0 };
    return (
      <Box role="status">
        <Typography sx={{ mb: 1 }}>{total > 0 ? `${done} von ${total} …` : "Einen Moment …"}</Typography>
        <LinearProgress
          aria-label="Warenkorb wird gefüllt"
          variant={total > 0 ? "determinate" : "indeterminate"}
          value={total > 0 ? (100 * done) / total : undefined}
        />
      </Box>
    );
  }
  const text = {
    expired: "Abgelaufen — frag einfach noch einmal.",
    superseded: "Ersetzt durch einen neueren Vorschlag.",
    dismissed: "Verworfen.",
    pending: "",
    done: result?.summary ?? "Erledigt.",
    partial: result?.summary ?? "Nur zum Teil erledigt.",
    failed: result?.summary ?? "Das hat nicht geklappt.",
  }[status];
  const color = { done: "success.light", partial: "warning.main", failed: "error.light" }[status as string];
  return (
    <Box>
      <Typography color={color ?? "text.secondary"}>{text}</Typography>
      {card.kind === "cart" && (status === "done" || status === "partial") && (
        <Typography sx={{ mt: 0.5, fontWeight: 600 }}>Jetzt in der Picnic-App prüfen und bestellen.</Typography>
      )}
    </Box>
  );
};

type Props = {
  card: Card;
  decision?: Decision;
  /** An answer is being written: the card may still move, or be replaced. */
  locked: boolean;
  onApply: (card: Card) => void;
  onDismiss: (card: Card) => void;
};

/** Something the assistant suggests. Only a tap on its button makes it happen. */
const ProposalCard = ({ card, decision, locked, onApply, onDismiss }: Props) => {
  const { icon, title, about, lines, notes } = contentOf(card);
  const waiting = card.status === "pending";
  const over = card.status === "expired" || card.status === "superseded" || card.status === "dismissed";
  const disabled = locked || decision?.busy === true;
  // A rule is one line, and its message is the summary.
  const results = card.kind === "rule" ? card.result?.lines.map((line) => ({ ...line, message: "" })) : card.result?.lines;
  const problem = decision?.problem ?? card.result?.summary; // the latter: the cart was taken
  return (
    <Paper
      component="section"
      aria-label={`Vorschlag: ${title}`}
      variant="outlined"
      sx={{ mt: 1.5, p: 2, borderRadius: 2, maxWidth: 560, ...(waiting && { borderColor: "secondary.main" }) }}
    >
      <Box sx={{ display: "flex", gap: 1.5, mb: 1.5, ...(over && { opacity: 0.6 }) }}>
        <Box sx={{ color: waiting ? "secondary.main" : "text.secondary", lineHeight: 0, pt: "2px" }}>{icon}</Box>
        <Box sx={{ minWidth: 0 }}>
          <Typography component="h3" sx={{ fontWeight: 700, overflowWrap: "anywhere" }}>
            {title}
          </Typography>
          {about && (
            <Typography variant="body2" color="text.secondary" sx={{ overflowWrap: "anywhere" }}>
              {about}
            </Typography>
          )}
        </Box>
      </Box>
      <Box sx={over ? { opacity: 0.6 } : undefined}>
        {lines.map((line) => (
          <LineView key={line.key} line={line} result={results?.find(({ key }) => key === line.key)} />
        ))}
        {notes.map((note) => (
          <Typography key={note} variant="body2" color="text.secondary" sx={{ pb: 0.5, overflowWrap: "anywhere" }}>
            {note}
          </Typography>
        ))}
      </Box>
      <Box sx={{ pt: 1.5, borderTop: 1, borderColor: "divider" }}>
        {waiting ? (
          <>
            {problem && (
              <Typography role="alert" color="warning.main" sx={{ mb: 1 }}>
                {problem}
              </Typography>
            )}
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
              <Button variant="contained" disabled={disabled} onClick={() => onApply(card)} sx={{ minHeight: 44, minWidth: 168 }}>
                {decision?.busy ? "Einen Moment …" : card.button}
              </Button>
              <Button color="inherit" disabled={disabled} onClick={() => onDismiss(card)} sx={{ minHeight: 44 }}>
                Verwerfen
              </Button>
            </Box>
            {card.kind === "cart" && (
              <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
                Bestellen tust du danach in der Picnic-App.
              </Typography>
            )}
          </>
        ) : (
          <Outcome card={card} />
        )}
      </Box>
    </Paper>
  );
};

export default ProposalCard;
