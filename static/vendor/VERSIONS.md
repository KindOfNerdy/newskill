# Vendor Asset Versions

## MDI (Material Design Icons)
- **Version:** 7.4.47
- **Files:** `mdi/css/materialdesignicons.min.css`, `mdi/fonts/materialdesignicons-webfont.woff2`
- **Releases:** https://github.com/Templarian/MaterialDesign/releases
- **Update:** bump version in the download command below and re-run

```bash
MDI_VERSION="7.4.47"
curl -sf -o static/vendor/mdi/css/materialdesignicons.min.css \
  "https://cdn.jsdelivr.net/npm/@mdi/font@${MDI_VERSION}/css/materialdesignicons.min.css"
curl -sf -o static/vendor/mdi/fonts/materialdesignicons-webfont.woff2 \
  "https://cdn.jsdelivr.net/npm/@mdi/font@${MDI_VERSION}/fonts/materialdesignicons-webfont.woff2"
python3 -c "
import re
with open('static/vendor/mdi/css/materialdesignicons.min.css') as f: css = f.read()
css = re.sub(r'(@font-face\{font-family:\"Material Design Icons\";\)src:[^;]+;src:[^}]+\}', r'\1src:url(\"../fonts/materialdesignicons-webfont.woff2?v=${MDI_VERSION}\") format(\"woff2\")}', css)
with open('static/vendor/mdi/css/materialdesignicons.min.css', 'w') as f: f.write(css)
"
```

## Outfit + JetBrains Mono (Google Fonts)
- **Pinned:** 2026-04-21
- **Files:** `fonts/*.woff2`, `fonts/webfonts.css`
- **No version scheme** — fonts are stable; update only if new weights/subsets are needed
- **Re-download:** run `scripts/download_fonts.py`

## Swagger UI (swagger-ui-dist)
- **Version:** 5.33.1
- **Files:** `swagger-ui/swagger-ui-bundle.js`, `swagger-ui/swagger-ui.css` (Source-Map-Kommentar entfernt)
- **Releases:** https://github.com/swagger-api/swagger-ui/releases
- **Update:** bump version below and re-run

```bash
SWAGGER_VERSION="5.33.1"
for f in swagger-ui-bundle.js swagger-ui.css; do
  curl -sf "https://cdn.jsdelivr.net/npm/swagger-ui-dist@${SWAGGER_VERSION}/$f" \
    | sed '/sourceMappingURL/d' > "static/vendor/swagger-ui/$f"
done
```
