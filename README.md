# pdf-processor

Tooling to understand the structure of the PDF files that make up one issue of the *Kieler Express*:
their metadata, PDF version, PDF/X conformance and the images embedded in them.

The first tool is `pdf-inspect`, a read-only analyzer. It never modifies the PDFs.

## Setup

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```
uv sync
```

The only runtime dependency is [pikepdf](https://pikepdf.readthedocs.io/) (a wrapper around qpdf).

## Project layout

| Path | Content |
|---|---|
| `src/pdf_processor/inspect.py` | the `pdf-inspect` implementation |
| `grz_in/` | input: issues delivered as one PDF per page (one sub-folder per issue) |
| `aura_in/` | input: issues as processed by the Aura job (one sub-folder per issue, plus a job-log `.pdf.xml`) |
| `reports/` | generated Markdown reports, one per issue folder |

An *issue folder* is any folder that directly contains PDFs. Input folders are searched recursively.

## Usage

Run all commands from the project root: paths in the output and in the reports are relative to the working directory.

```
uv run pdf-inspect grz_in                       # text report for every PDF below grz_in
uv run pdf-inspect grz_in -i                    # ... plus a table of every image
uv run pdf-inspect grz_in aura_in --json        # machine-readable output
uv run pdf-inspect grz_in aura_in --report-dir reports   # one Markdown report per folder
uv run pdf-inspect some/file.pdf                # single files work too
```

| Option | Effect |
|---|---|
| `paths` | PDF files or directories (directories are searched recursively) |
| `-i`, `--images` | list every image of every file in the text report |
| `--json` | JSON for further processing |
| `--markdown` | print a short version/standard summary table as Markdown to stdout |
| `--report-dir DIR` | write one report `DIR/<folder name>.md` per folder containing PDFs |
| `--low-ppi N` | threshold for the "low resolution" list (default `150`) |

## What is reported

**Per file**
- PDF header version (and `/Version` in the catalog, if present), page count, encryption, linearization
- Info dictionary and all XMP properties (producer, dates, vendor fields)
- PDF/X declaration, PDF/A declaration, and where it was found
- Output intents, including the name of the embedded ICC profile
- Page size and page boxes (Media/Crop/Bleed/Trim/Art) in mm, and whether Trim/Bleed boxes exist on every page
- Fonts: count and any that are not embedded

**Per image**
- Page and resource name, pixel size, colorspace, bits per component, filter (e.g. `DCTDecode` = JPEG)
- Stream size, ICC profile of the image (if it has one)
- Flags: soft mask, image mask, placed inside a form XObject
- **Effective PPI** on the page: pixels divided by placed size, calculated from the transformation matrix in the content stream, including nested forms. If an image is used several times, the lowest value is shown.

**Markdown report (`--report-dir`)** contains, per folder:
1. Counts of PDF versions and declared standards
2. A metrics table with one row per PDF (linked to the file)
3. The lowest-resolution images (below `--low-ppi`)
4. All images of every file, with their metrics

Links in the reports are relative to the report file, so they keep working when the repository is cloned elsewhere, as long as `reports/` and the input folders stay in the same relative position.

## How the PDF/X standard is detected

The PDF version and the PDF/X version are independent facts. A file is only reported as PDF/X when it says so itself:

1. XMP: `pdfxid:GTS_PDFXVersion` (or the older `pdfx:GTS_PDFXVersion`), e.g. `PDF/X-4`
2. Info dictionary: `/GTS_PDFXVersion`, `/GTS_PDFXConformance` (X-1a / X-3 style)
3. Output intent of type `/GTS_PDFX`. If this is the only evidence, the report says "PDF/X (OutputIntent only, version unknown)".

Background:
- PDF/X-3 (ISO 15930-3/-6) is based on PDF 1.3/1.4 and does not allow transparency.
- PDF/X-4 (ISO 15930-7) is based on PDF 1.6 and allows transparency and layers.
- PDF 1.5 is not a base version of any PDF/X part, so a plain 1.5 file cannot be PDF/X-3 or PDF/X-4 as is.
- Both require an output intent. `DeviceCMYK` content is only well defined with one.

The tool reports what a file *declares*. It does **not** validate conformance. Use a preflight tool (Acrobat Preflight, callas pdfToolbox, PitStop) for that.

## Findings so far

| | `grz_in/KEX-05-12-2026` | `aura_in/kieler-express-2026-11-28-…` |
|---|---|---|
| PDF version | 1.4 (1), 1.5 (10), 1.6 (1) | 1.4 (12) |
| PDF/X declared | none | none (output intent only) |
| Output intent | none | `ISOnewspaper26v4` ICC profile |
| Trim/Bleed boxes | missing | present |
| Image colorspaces | DeviceCMYK / DeviceGray, no ICC | DeviceCMYK / DeviceGray, no ICC |
| Fonts | all embedded | all embedded |

Details are in `reports/`. Regenerate them with the `--report-dir` command above.

## Limitations

- Inline images (`BI … EI` in content streams) are not listed.
- The PPI calculation ignores clipping and rotation beyond what the transformation matrix gives, so it is an estimate of the placed resolution.
- PDF/X detection is based on declarations, not on validation (see above).
- Only the first page's page boxes are printed in the text report. The Trim/Bleed check covers all pages.
