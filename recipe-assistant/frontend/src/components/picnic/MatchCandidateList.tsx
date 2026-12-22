import { Box, FormControlLabel, Radio, RadioGroup, Typography } from "@mui/material";
import type { MatchSuggestion } from "../../types";
import { matchReasonLabel } from "../../utils/format";

interface Props {
  suggestions: MatchSuggestion[];
  selectedBarcode: string | null;
  onSelect: (barcode: string) => void;
}

/** The articles of the stock a delivered product may be, the likeliest first. */
export function MatchCandidateList({ suggestions, selectedBarcode, onSelect }: Props) {
  return (
    <RadioGroup value={selectedBarcode ?? ""} onChange={(e) => onSelect(e.target.value)}>
      {suggestions.map((s) => (
        <FormControlLabel
          key={s.inventory_barcode}
          value={s.inventory_barcode}
          control={<Radio size="small" />}
          sx={{ mr: 0, minHeight: 44, "& .MuiFormControlLabel-label": { flex: 1, minWidth: 0 } }}
          label={
            <Box>
              <Typography variant="body2" sx={{ overflowWrap: "anywhere" }}>{s.inventory_name}</Typography>
              <Typography variant="caption" color={s.score >= 75 ? "text.secondary" : "warning.main"} component="div">
                {Math.round(s.score)} % · {matchReasonLabel(s.reason)}
              </Typography>
            </Box>
          }
        />
      ))}
    </RadioGroup>
  );
}
