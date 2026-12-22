import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CardActionArea,
  CircularProgress,
  FormControlLabel,
  Paper,
  Skeleton,
  Switch,
  Typography,
} from "@mui/material";
import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import ChevronRightIcon from "@mui/icons-material/ChevronRight";
import ReactMarkdown from "react-markdown";
import { Link } from "react-router-dom";
import remarkGfm from "remark-gfm";
import { createDish, generateRecipeImage, getPersons, getRecipeSuggestions } from "../api/client";
import ErrorState from "../components/common/ErrorState";
import SectionCard from "../components/common/SectionCard";
import PageBody from "../components/layout/PageBody";
import PersonChips from "../components/planner/PersonChips";
import { personColors } from "../components/planner/plannerUtils";
import { createKeptState } from "../hooks/keptState";
import type { Person, Recipe } from "../types";
import { errorText } from "../utils/format";

interface Picture {
  loading?: boolean;
  url?: string;
  error?: string;
}

interface Ideas {
  recipes: Recipe[];
  loading: boolean;
  error: string;
  /** By the recipe's place in the list. */
  pictures: Record<number, Picture>;
  saved: Record<number, boolean>;
}

/** The ideas took a while to come: still there after a look at another page,
 *  also when they arrive in the meantime. */
const keptIdeas = createKeptState<Ideas>({ recipes: [], loading: false, error: "", pictures: {}, saved: {} });

const fetchIdeas = async (personIds: number[]) => {
  if (keptIdeas.get().loading) return;
  keptIdeas.set((ideas) => ({ ...ideas, loading: true, error: "" }));
  try {
    const { recipes } = await getRecipeSuggestions(personIds.length > 0 ? personIds : undefined);
    keptIdeas.set(() => ({
      recipes,
      loading: false,
      error: recipes.length > 0 ? "" : "Es kamen keine Vorschläge zurück.",
      pictures: {},
      saved: {},
    }));
  } catch (e) {
    keptIdeas.set((ideas) => ({
      ...ideas,
      loading: false,
      error: errorText(e, "Die Vorschläge ließen sich nicht abrufen."),
    }));
  }
};

const fetchPicture = async (recipes: Recipe[], index: number) => {
  const name = recipes[index]?.name;
  if (!name) return;
  // Other ideas may have taken their place while the picture was painted.
  const show = (picture: Picture) =>
    keptIdeas.set((ideas) =>
      ideas.recipes === recipes ? { ...ideas, pictures: { ...ideas.pictures, [index]: picture } } : ideas
    );
  show({ loading: true });
  try {
    const { image_url: url } = await generateRecipeImage(name);
    show(url ? { url } : { error: "Es kam kein Bild zurück." });
  } catch (e) {
    show({ error: errorText(e, "Das Bild ließ sich nicht erzeugen.") });
  }
};

/** "250 g Spaghetti" -> amount "250 g", name "Spaghetti"; no leading
 *  number -> all of it is the name. */
const splitIngredient = (line: string) => {
  const match = line.trim().match(
    /^((?:ca\.?\s*)?[\d.,/½¼¾]+(?:\s*-\s*[\d.,/]+)?\s*(?:kg|g|ml|cl|l|EL|TL|Stück|Stk\.?|Prisen?|Dosen?|Bund|Zehen?|Packung(?:en)?|Pck\.?|Becher|Scheiben?|Tassen?)?)\s+(.+)$/i
  );
  return match ? { amount: (match[1] ?? "").trim(), name: (match[2] ?? "").trim() } : { amount: "", name: line.trim() };
};

const saveAsDish = (recipe: Recipe) =>
  createDish({
    name: recipe.name,
    description: recipe.short_description,
    instructions: recipe.instructions,
    // The suggestions don't say for how many; two is the household.
    servings: 2,
    ingredients: recipe.ingredients
      .filter((line) => line.trim())
      .map((line) => ({ ...splitIngredient(line), staple: false, picnic_id: null, picnic_name: null, packs: 1 })),
  });

const ingredientCount = (n: number) => `${n} ${n === 1 ? "Zutat" : "Zutaten"}`;

const IdeaCard = ({ recipe, disabled, onOpen }: { recipe: Recipe; disabled: boolean; onOpen: () => void }) => (
  <Paper variant="outlined" sx={{ borderRadius: 2, overflow: "hidden", minWidth: 0 }}>
    <CardActionArea onClick={onOpen} disabled={disabled} sx={{ display: "flex", alignItems: "center", gap: 1, p: 2, height: "100%" }}>
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography component="h3" sx={{ fontWeight: 600, lineHeight: 1.35, overflowWrap: "anywhere", hyphens: "auto" }}>
          {recipe.name}
        </Typography>
        <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5, overflowWrap: "anywhere" }}>
          {recipe.short_description}
        </Typography>
        <Typography variant="caption" color="text.secondary">
          {ingredientCount(recipe.ingredients.length)}
        </Typography>
      </Box>
      <ChevronRightIcon sx={{ color: "text.secondary" }} />
    </CardActionArea>
  </Paper>
);

/** One idea, read in full. */
const Idea = ({
  recipe,
  picture,
  saved,
  onSaved,
  onBack,
}: {
  recipe: Recipe;
  picture?: Picture;
  saved: boolean;
  onSaved: () => void;
  onBack: () => void;
}) => {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  const save = async () => {
    setSaving(true);
    setError("");
    try {
      await saveAsDish(recipe);
      onSaved();
    } catch (e) {
      setError(errorText(e, "Das Gericht ließ sich nicht speichern."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Box sx={{ maxWidth: 760, mx: "auto", overflowWrap: "anywhere" }}>
      <Button startIcon={<ArrowBackIcon />} onClick={onBack} sx={{ minHeight: 44, ml: -1, mb: 1 }}>
        Alle Vorschläge
      </Button>
      <Typography variant="h5" component="h2" sx={{ hyphens: "auto" }}>
        {recipe.name}
      </Typography>
      <Typography color="text.secondary" sx={{ mt: 0.5, mb: 2 }}>
        {recipe.short_description}
      </Typography>

      {/* The frame is there before the picture, so that the text stays put. */}
      {(picture?.loading || picture?.url) && (
        <Box sx={{ aspectRatio: "3 / 2", borderRadius: 2, overflow: "hidden", mb: 2, bgcolor: "background.tile" }}>
          {picture.url ? (
            <Box
              component="img"
              src={picture.url}
              alt={recipe.name}
              sx={{ display: "block", width: "100%", height: "100%", objectFit: "cover" }}
            />
          ) : (
            <Skeleton variant="rectangular" height="100%" aria-label="Das Bild wird erzeugt" />
          )}
        </Box>
      )}
      {picture?.error && (
        <Box sx={{ mb: 2 }}>
          <ErrorState message={picture.error} />
        </Box>
      )}

      <SectionCard title="Zutaten">
        <Box component="ul" sx={{ m: 0, pl: 2.5, "& li": { py: 0.25 } }}>
          {recipe.ingredients.map((line, i) => (
            <li key={i}>{line}</li>
          ))}
        </Box>
      </SectionCard>
      <Box sx={{ mt: 2 }}>
        <SectionCard title="Zubereitung">
          <Box sx={{ "& > :first-of-type": { mt: 0 }, "& > :last-child": { mb: 0 }, "& ol, & ul": { pl: 3 } }}>
            <ReactMarkdown remarkPlugins={[remarkGfm]}>{recipe.instructions}</ReactMarkdown>
          </Box>
        </SectionCard>
      </Box>

      <Box sx={{ mt: 2, display: "flex", flexDirection: "column", gap: 2 }}>
        {error && <ErrorState message={error} />}
        {saved ? (
          <Alert
            severity="success"
            sx={{ alignItems: "center", "& .MuiAlert-action": { alignItems: "center", pt: 0 } }}
            action={
              <Button color="inherit" component={Link} to="/essen/gerichte" sx={{ minHeight: 44 }}>
                Zu den Gerichten
              </Button>
            }
          >
            Gespeichert
          </Alert>
        ) : (
          <Button
            variant="contained"
            onClick={save}
            disabled={saving}
            sx={{ minHeight: 48, alignSelf: { xs: "stretch", sm: "flex-start" } }}
          >
            Als Gericht speichern
          </Button>
        )}
      </Box>
    </Box>
  );
};

/** What could be cooked with what is there. */
const RecipesPage = () => {
  const { recipes, loading, error, pictures, saved } = keptIdeas.use();
  const [open, setOpen] = useState<number | null>(null);
  const [withPictures, setWithPictures] = useState(false);
  const [persons, setPersons] = useState<Person[]>([]);
  const [personIds, setPersonIds] = useState<number[]>([]);
  const chosen = open !== null ? recipes[open] : undefined;

  useEffect(() => {
    getPersons().then(setPersons).catch(() => {}); // the ideas come without them, too
  }, []);

  // An idea starts at its top; going back leads to where the list was.
  const listScroll = useRef(0);
  const shown = chosen !== undefined;
  const wasShown = useRef(shown);
  useLayoutEffect(() => {
    if (wasShown.current === shown) return;
    wasShown.current = shown;
    window.scrollTo(0, shown ? 0 : listScroll.current);
  }, [shown]);

  const openIdea = (index: number) => {
    listScroll.current = window.scrollY;
    setOpen(index);
    const picture = pictures[index];
    if (withPictures && !picture?.url && !picture?.loading) void fetchPicture(recipes, index);
  };

  if (chosen && open !== null) {
    return (
      <PageBody>
        <Idea
          recipe={chosen}
          picture={pictures[open]}
          saved={saved[open] ?? false}
          onSaved={() =>
            keptIdeas.set((ideas) =>
              ideas.recipes === recipes ? { ...ideas, saved: { ...ideas.saved, [open]: true } } : ideas
            )
          }
          onBack={() => setOpen(null)}
        />
      </PageBody>
    );
  }

  return (
    <PageBody>
      <SectionCard title={persons.length > 0 ? "Wer isst mit?" : undefined}>
        {persons.length > 0 && (
          <>
            <PersonChips
              persons={persons}
              colors={personColors(persons)}
              selected={personIds}
              onChange={setPersonIds}
            />
            <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
              {personIds.length > 0 ? "Ihre Vorlieben werden berücksichtigt." : "Ohne Auswahl zählt nur der Vorrat."}
            </Typography>
          </>
        )}
        <Box
          sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", columnGap: 2, rowGap: 1, mt: persons.length ? 1 : 0 }}
        >
          <FormControlLabel
            control={<Switch checked={withPictures} onChange={(_, on) => setWithPictures(on)} />}
            label="Beim Öffnen ein Bild erzeugen (DALL-E)"
            sx={{ flex: { xs: "1 1 100%", sm: "0 1 auto" }, minHeight: 44, mr: 0 }}
          />
          <Button
            variant="contained"
            onClick={() => fetchIdeas(personIds)}
            disabled={loading}
            startIcon={loading ? <CircularProgress size={18} color="inherit" /> : undefined}
            sx={{ minHeight: 48, flex: { xs: "1 1 100%", sm: "0 0 auto" } }}
          >
            {loading ? "Claude überlegt …" : recipes.length > 0 ? "Neue Vorschläge" : "Rezeptvorschläge abrufen"}
          </Button>
        </Box>
      </SectionCard>

      {error && (
        <Box sx={{ mt: 2 }}>
          <ErrorState message={error} />
        </Box>
      )}

      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fill, minmax(min(100%, 340px), 1fr))",
          gap: 1.5,
          mt: 2,
          opacity: loading ? 0.5 : 1,
        }}
      >
        {recipes.map((recipe, i) => (
          <IdeaCard key={i} recipe={recipe} disabled={loading} onOpen={() => openIdea(i)} />
        ))}
      </Box>
    </PageBody>
  );
};

export default RecipesPage;
