# Bundled fonts

SoVoice bundles Adobe font releases under the SIL Open Font License 1.1.

- UI: [Source Sans 3](https://github.com/adobe-fonts/source-sans) and [Source Han Sans CN](https://github.com/adobe-fonts/source-han-sans).
- Reading: [Source Serif 4](https://github.com/adobe-fonts/source-serif) and [Source Han Serif CN](https://github.com/adobe-fonts/source-han-serif).

Apple uses the unmodified OTF files in this directory. Web uses WOFF2 files in `src/sovoice/web/static/fonts`, built by `scripts/build-web-fonts.py`: Latin faces are unmodified, and each Chinese face is split by character into slices that browsers fetch as needed. The slices keep every glyph but, as Modified Versions under the OFL, their internal names use SoVoice Han Sans / Serif instead of the Reserved Font Name. The adjacent license files cover each family. Latin faces are selected first, with Chinese faces as the fallback. Font assets are served locally with the application.
