import { Box } from "@mui/material";

const PICTURES = "https://storefront-prod.de.picnicinternational.com/static/images";

type Props = {
  /** Picnic's id of the picture. */
  imageId?: string | null;
  /** A ready address from the backend, in place of the id. */
  url?: string | null;
  /** Edge of a square thumbnail in px, or as wide as its parent: "card" on a
   *  product card, "large" on the product's own page. */
  size?: number | "card" | "large";
  /** Leave it out where the product's name stands next to the picture. */
  alt?: string;
};

/** Which of Picnic's files is sharp enough. */
const fileFor = (size: number | "card" | "large") =>
  size === "large" ? "large" : size === "card" || size > 48 ? "medium" : "small";

/** A Picnic product picture on its light tile; the bare tile without one. */
const PicnicImage = ({ imageId, url, size = 48, alt = "" }: Props) => {
  const src = url ?? (imageId ? `${PICTURES}/${imageId}/${fileFor(size)}.png` : null);
  const frame =
    size === "card"
      ? { width: "100%", height: 140, p: 1 }
      : size === "large"
        ? { width: "100%", height: 232, p: 2, borderRadius: 1 }
        : { width: size, height: size, p: 0.5, borderRadius: 1 };
  return (
    <Box
      sx={{
        ...frame,
        boxSizing: "border-box",
        flexShrink: 0,
        bgcolor: "background.picture",
        // An alt text shows in place of a broken picture: dark on the light tile.
        color: "background.default",
        overflow: "hidden",
      }}
    >
      {src && (
        <Box
          component="img"
          src={src}
          alt={alt}
          loading="lazy"
          decoding="async"
          sx={{ display: "block", width: "100%", height: "100%", objectFit: "contain" }}
        />
      )}
    </Box>
  );
};

export default PicnicImage;
