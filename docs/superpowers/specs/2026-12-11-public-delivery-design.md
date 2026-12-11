# Public storefront delivery

Vladimir needs to see when a gift will arrive at the current storefront destination while comparing products. Preserve Ozon’s wording, including relative days and calendar dates. Missing or conflicting declarations yield null.

## Search

The saved November search page has dates in a button inside the tile, including «Завтра», «Послезавтра» and «19 ноября». Identify the control by structure and its semantic text class. Carry the visible date from the tile through PublicProduct into Tile.delivery. Keep each badge with its product and ignore dates in titles and surrounding widgets.

## Product page

ProductCard gains nullable delivery and address strings. DeliveryEstimate retains its existing schema and warehouse meaning for source. Parse a single SKU-validated document for either tool. Only return an address or pickup point the storefront associates with delivery.

The November product inspection lists two webAddToCart widgets and no webDelivery. Three archived signed-in storefront review pages show the product purchase control with a second line inside its button. The lines read «Доставим послезавтра», «Доставим с 24 ноября» and «Завтра». The addressBookBarWeb widget displays «Пункт Ozon •» beside a shortened destination. Preserve the displayed truncation and keep existing unambiguous webDelivery declarations compatible.

Two anonymous product requests in December reached a challenge before the product rendered. The captures establish that the reader omitted relevant controls. They do not establish when the current product page renders them. Keep the existing readiness budget.

## Verification

Sanitized fixtures keep the relevant DOM structure without credentials or personal details. Exercise search, both product tools, the fixed browser snapshot and its visibility boundary. Verify a single product navigation, hidden and missing declarations, differing dates, and isolation from other products. Run the repository CI checks before publishing.
