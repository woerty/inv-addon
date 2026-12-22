import { Autocomplete, TextField } from "@mui/material";

type Props = {
  label: string;
  value: string;
  onChange: (value: string) => void;
  options: string[];
  error?: boolean;
  helperText?: string;
};

/** One of what there is already, or something new typed in. */
const ChoiceField = ({ label, value, onChange, options, error, helperText }: Props) => (
  <Autocomplete
    freeSolo
    // The arrow says that there is a choice; `freeSolo` hides it otherwise.
    forcePopupIcon
    options={options}
    value={value}
    inputValue={value}
    onInputChange={(_, next) => onChange(next)}
    clearText="Leeren"
    openText="Auswählen"
    closeText="Schließen"
    slotProps={{ listbox: { sx: { "& .MuiAutocomplete-option": { minHeight: 44 } } } }}
    renderInput={(params) => <TextField {...params} label={label} error={error} helperText={helperText} />}
  />
);

export default ChoiceField;
