import { createKeptState } from "../../../hooks/keptState";
import ProductGrid from "../ProductGrid";
import ProductSearch from "./ProductSearch";

/** The search is still there after a look into the cart. */
const lastQuery = createKeptState("");

/** Search Picnic's range. */
export default function StoreTab() {
  return (
    <ProductSearch initialQuery={lastQuery.get()} onQuery={(query) => lastQuery.set(() => query)}>
      {(results) => <ProductGrid products={results} />}
    </ProductSearch>
  );
}
