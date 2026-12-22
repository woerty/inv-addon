import { Box, Button, Typography } from "@mui/material";

const QUESTIONS = [
  "Was kommt heute, was muss in den Kühlschrank?",
  "Mach die Picnic-Bestellung fertig.",
  "Was sollte bald weg?",
  "Reicht das Katzenfutter bis Sonntag?",
];

/** An empty conversation: what the assistant is for, and questions to begin with. */
const StarterQuestions = ({ onAsk }: { onAsk: (question: string) => void }) => (
  <Box sx={{ maxWidth: 560 }}>
    <Typography color="text.secondary" sx={{ mb: 2 }}>
      Frag mich zu Vorrat, Plan, Picnic und Katzen. Ich ändere nichts ohne dein Tippen und bestelle nie.
    </Typography>
    <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
      {QUESTIONS.map((question) => (
        <Button
          key={question}
          variant="outlined"
          onClick={() => onAsk(question)}
          sx={{
            justifyContent: "flex-start",
            textAlign: "left",
            minHeight: 48,
            px: 2,
            color: "text.primary",
            borderColor: "divider",
            fontWeight: 500,
          }}
        >
          {question}
        </Button>
      ))}
    </Box>
  </Box>
);

export default StarterQuestions;
