"""Inspect PDFs: metadata, PDF/X conformance, output intents and embedded images.

Usage:
    uv run pdf-inspect grz_in/KEX-05-12-2026            # a directory (recursive)
    uv run pdf-inspect a.pdf b.pdf --images             # per-image listing
    uv run pdf-inspect DIR --json > report.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import quote

import pikepdf
from pikepdf import Name, Pdf


# ---------------------------------------------------------------- data model
@dataclass
class ImageInfo:
    page: int
    name: str
    width: int
    height: int
    colorspace: str
    bpc: int | None
    filters: list[str]
    bytes: int
    mask: bool = False
    smask: bool = False
    icc: str | None = None
    ppi: tuple[float, float] | None = None  # effective resolution on page (min over uses)
    uses: int = 0
    in_form: bool = False


@dataclass
class PdfReport:
    path: str
    size: int
    header_version: str = ""
    catalog_version: str | None = None
    pages: int = 0
    encrypted: bool = False
    linearized: bool = False
    info: dict[str, str] = field(default_factory=dict)
    xmp: dict[str, str] = field(default_factory=dict)
    pdfx: str | None = None  # e.g. "PDF/X-4"
    pdfx_sources: dict[str, str] = field(default_factory=dict)
    pdfa: str | None = None
    output_intents: list[dict[str, str]] = field(default_factory=list)
    page_boxes: dict[str, list[float]] = field(default_factory=dict)  # of page 1, in mm
    has_trimbox: bool = False
    has_bleedbox: bool = False
    fonts_total: int = 0
    fonts_unembedded: list[str] = field(default_factory=list)
    images: list[ImageInfo] = field(default_factory=list)
    error: str | None = None


# ------------------------------------------------------------------- helpers
def s(obj) -> str:
    try:
        return str(obj)
    except Exception:
        return repr(obj)


def cs_name(cs, depth: int = 0) -> tuple[str, str | None]:
    """Return (human colorspace, icc description) for a colorspace object."""
    if cs is None:
        return "?", None
    if isinstance(cs, pikepdf.Name):
        return s(cs).lstrip("/"), None
    if isinstance(cs, pikepdf.Array) and len(cs):
        kind = s(cs[0]).lstrip("/")
        if kind == "ICCBased":
            stream = cs[1]
            n = int(stream.get("/N", 0))
            base = {1: "Gray", 3: "RGB", 4: "CMYK"}.get(n, f"{n}ch")
            desc = icc_desc(stream)
            return f"ICC-{base}", desc
        if kind in ("Indexed", "I") and depth < 3:
            base, icc = cs_name(cs[1], depth + 1)
            return f"Indexed({base})", icc
        if kind == "Separation":
            return f"Separation({s(cs[1]).lstrip('/')})", None
        if kind == "DeviceN":
            return f"DeviceN({len(cs[1])})", None
        if kind in ("CalRGB", "CalGray", "Lab"):
            return kind, None
        return kind, None
    return "?", None


def icc_desc(stream) -> str | None:
    try:
        data = stream.read_bytes()
        # ICC tag table: find 'desc' tag
        count = int.from_bytes(data[128:132], "big")
        for i in range(count):
            off = 132 + 12 * i
            sig = data[off : off + 4]
            if sig == b"desc":
                o = int.from_bytes(data[off + 4 : off + 8], "big")
                typ = data[o : o + 4]
                if typ == b"desc":
                    ln = int.from_bytes(data[o + 8 : o + 12], "big")
                    return data[o + 12 : o + 12 + ln].rstrip(b"\0").decode("latin-1")
                if typ == b"mluc":
                    rec_len = int.from_bytes(data[o + 20 : o + 24], "big")
                    rec_off = int.from_bytes(data[o + 24 : o + 28], "big")
                    return data[o + rec_off : o + rec_off + rec_len].decode("utf-16-be").rstrip("\0")
    except Exception:
        pass
    return None


def filters_of(obj) -> list[str]:
    f = obj.get("/Filter")
    if f is None:
        return []
    if isinstance(f, pikepdf.Array):
        return [s(x).lstrip("/") for x in f]
    return [s(f).lstrip("/")]


def pdf_date(v: str) -> str:
    m = re.match(r"D:(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?", v)
    if not m:
        return v
    y, mo, d, h, mi, se = (g or "00" for g in m.groups())
    return f"{y}-{mo}-{d} {h}:{mi}:{se}"


# ----------------------------------------------------------------- metadata
def read_xmp(pdf: Pdf) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        meta = pdf.open_metadata()
        for k, v in meta.items():
            out[k] = v if isinstance(v, str) else json.dumps(list(v) if not isinstance(v, dict) else v, default=str)
    except Exception as e:  # malformed XMP
        out["_error"] = f"{type(e).__name__}: {e}"
    return out


def detect_standards(r: PdfReport, pdf: Pdf) -> None:
    # XMP: pdfxid:GTS_PDFXVersion (e.g. "PDF/X-4"), pdfx:GTS_PDFXVersion (older, "PDF/X-3:2003")
    for k, v in r.xmp.items():
        kl = k.lower()
        if "gts_pdfx" in kl or "pdfxid" in kl:
            r.pdfx_sources[f"xmp:{k}"] = v
        if kl.endswith("pdfaid:part"):
            r.pdfa = f"PDF/A-{v}"
    # Info dict: /GTS_PDFXVersion (X-1a/X-3 style)
    for k in ("/GTS_PDFXVersion", "/GTS_PDFXConformance"):
        if k in pdf.docinfo:
            r.pdfx_sources[f"info:{k.lstrip('/')}"] = s(pdf.docinfo[k])
    # OutputIntent subtype GTS_PDFX
    for oi in pdf.Root.get("/OutputIntents", []):
        d = {k.lstrip("/"): s(v) for k, v in oi.items() if k not in ("/DestOutputProfile",)}
        if "/DestOutputProfile" in oi:
            d["Profile"] = icc_desc(oi.DestOutputProfile) or "(embedded, unnamed)"
            d["ProfileN"] = s(oi.DestOutputProfile.get("/N"))
        r.output_intents.append(d)
    # Pick the best statement
    cands = list(r.pdfx_sources.values())
    for c in cands:
        m = re.search(r"PDF/X-\d\w*(?::\d{4})?", c)
        if m:
            r.pdfx = m.group(0)
            break
    if not r.pdfx and any(o.get("S") == "/GTS_PDFX" for o in r.output_intents):
        r.pdfx = "PDF/X (OutputIntent only, version unknown)"


def inspect_fonts(pdf: Pdf, r: PdfReport) -> None:
    seen: set[tuple[int, int]] = set()
    unembedded: set[str] = set()

    def visit_res(res, depth=0):
        if res is None or depth > 6:
            return
        for _, f in res.get("/Font", {}).items():
            og = f.objgen
            if og != (0, 0):
                if og in seen:
                    continue
                seen.add(og)
            desc = f.get("/FontDescriptor")
            if f.get("/Subtype") == "/Type0":
                try:
                    desc = f.DescendantFonts[0].get("/FontDescriptor")
                except Exception:
                    pass
            if f.get("/Subtype") == "/Type3":
                continue
            if desc is None or not any(k in desc for k in ("/FontFile", "/FontFile2", "/FontFile3")):
                unembedded.add(s(f.get("/BaseFont", "?")).lstrip("/"))
        for _, x in res.get("/XObject", {}).items():
            if x.get("/Subtype") == "/Form":
                visit_res(x.get("/Resources"), depth + 1)

    for page in pdf.pages:
        visit_res(page.obj.get("/Resources"))
    r.fonts_total = len(seen)
    r.fonts_unembedded = sorted(unembedded)


# ------------------------------------------------------------------- images
def mat_mul(a, b):
    """Row-vector convention as in PDF: result = a x b."""
    return (
        a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
        a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
        a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5],
    )


IDENT = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def collect_images(pdf: Pdf, r: PdfReport) -> None:
    infos: dict[tuple, ImageInfo] = {}  # (page, objgen) -> info

    def describe(img, page_no, name, in_form) -> ImageInfo:
        cs, icc = cs_name(img.get("/ColorSpace"))
        is_mask = bool(img.get("/ImageMask", False))
        if is_mask:
            cs = "ImageMask(1bit)"
        if "/DCTDecode" in filters_of(img) and cs == "?":
            cs = "DCT(unspecified)"
        if "/JPXDecode" in filters_of(img) and cs == "?":
            cs = "JPX(embedded)"
        return ImageInfo(
            page=page_no, name=name, width=int(img.Width), height=int(img.Height),
            colorspace=cs, bpc=int(img["/BitsPerComponent"]) if "/BitsPerComponent" in img else (1 if is_mask else None),
            filters=filters_of(img), bytes=int(img.get("/Length", 0)),
            mask=is_mask, smask="/SMask" in img, icc=icc, in_form=in_form,
        )

    def walk(content_owner, res, ctm, page_no, in_form, depth=0):
        if res is None or depth > 8:
            return
        xobjs = res.get("/XObject", {})
        try:
            ops = pikepdf.parse_content_stream(content_owner)
        except Exception:
            ops = []
        stack = []
        m = ctm
        for operands, op in ops:
            o = s(op)
            if o == "q":
                stack.append(m)
            elif o == "Q":
                if stack:
                    m = stack.pop()
            elif o == "cm":
                m = mat_mul(tuple(float(x) for x in operands), m)
            elif o == "Do":
                name = s(operands[0])
                xo = xobjs.get(name)
                if xo is None:
                    continue
                st = xo.get("/Subtype")
                if st == "/Image":
                    key = (page_no, xo.objgen, name if xo.objgen == (0, 0) else "")
                    info = infos.get(key)
                    if info is None:
                        info = infos[key] = describe(xo, page_no, name.lstrip("/"), in_form)
                    info.uses += 1
                    w_pt = math.hypot(m[0], m[1])
                    h_pt = math.hypot(m[2], m[3])
                    if w_pt > 0 and h_pt > 0:
                        ppi = (info.width / w_pt * 72, info.height / h_pt * 72)
                        info.ppi = ppi if info.ppi is None else (min(info.ppi[0], ppi[0]), min(info.ppi[1], ppi[1]))
                elif st == "/Form":
                    fm = tuple(float(x) for x in xo.get("/Matrix", IDENT))
                    walk(xo, xo.get("/Resources", res), mat_mul(fm, m), page_no, True, depth + 1)
            elif o == "BI":  # inline image: rare, record minimally
                pass

    for i, page in enumerate(pdf.pages, 1):
        walk(page.obj if False else pikepdf.Page(page).obj, page.obj.get("/Resources"), IDENT, i, False)
    r.images = sorted(infos.values(), key=lambda x: (x.page, x.name))


# --------------------------------------------------------------------- main
def inspect_pdf(path: Path) -> PdfReport:
    r = PdfReport(path=str(path), size=path.stat().st_size)
    try:
        with Pdf.open(path) as pdf:
            r.header_version = pdf.pdf_version
            r.catalog_version = s(pdf.Root["/Version"]).lstrip("/") if "/Version" in pdf.Root else None
            r.pages = len(pdf.pages)
            r.encrypted = pdf.is_encrypted
            r.linearized = pdf.is_linearized
            r.info = {k.lstrip("/"): (pdf_date(s(v)) if k.endswith("Date") else s(v)) for k, v in pdf.docinfo.items()}
            r.xmp = read_xmp(pdf)
            detect_standards(r, pdf)
            p0 = pdf.pages[0]
            for box in ("MediaBox", "CropBox", "BleedBox", "TrimBox", "ArtBox"):
                if f"/{box}" in p0.obj:
                    r.page_boxes[box] = [round(float(x) * 25.4 / 72, 2) for x in p0.obj[f"/{box}"]]
            r.has_trimbox = all("/TrimBox" in p.obj for p in pdf.pages)
            r.has_bleedbox = all("/BleedBox" in p.obj for p in pdf.pages)
            inspect_fonts(pdf, r)
            collect_images(pdf, r)
    except Exception as e:
        r.error = f"{type(e).__name__}: {e}"
    return r


def human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024
    return str(n)


def print_report(r: PdfReport, show_images: bool) -> None:
    print("=" * 100)
    print(f"{Path(r.path).name}  ({human(r.size)})")
    if r.error:
        print(f"  ERROR: {r.error}")
        return
    print(f"  PDF header version : {r.header_version}" + (f"   /Version in catalog: {r.catalog_version}" if r.catalog_version else ""))
    print(f"  PDF/X              : {r.pdfx or '— none declared —'}")
    for k, v in r.pdfx_sources.items():
        print(f"      {k} = {v}")
    if r.pdfa:
        print(f"  PDF/A              : {r.pdfa}")
    print(f"  Pages              : {r.pages}   encrypted={r.encrypted} linearized={r.linearized}")
    for k in ("Title", "Author", "Creator", "Producer", "CreationDate", "ModDate", "Trapped"):
        if k in r.info:
            print(f"  {k:<19}: {r.info[k]}")
    extra = [k for k in r.info if k not in ("Title", "Author", "Creator", "Producer", "CreationDate", "ModDate", "Trapped", "GTS_PDFXVersion", "GTS_PDFXConformance")]
    for k in extra:
        print(f"  {k:<19}: {r.info[k]}")
    for oi in r.output_intents:
        print(f"  OutputIntent       : {oi.get('S')}  {oi.get('OutputConditionIdentifier', '')}  profile={oi.get('Profile', '-')} ({oi.get('ProfileN', '?')}ch)  {oi.get('Info', '')}")
    if not r.output_intents:
        print("  OutputIntent       : none")
    print("  Page 1 boxes (mm)  : " + "  ".join(f"{k}={v}" for k, v in r.page_boxes.items()))
    print(f"  Trim/Bleed on all pages: {r.has_trimbox}/{r.has_bleedbox}")
    print(f"  Fonts              : {r.fonts_total}" + (f"  NOT embedded: {', '.join(r.fonts_unembedded)}" if r.fonts_unembedded else "  (all embedded)"))
    if r.xmp:
        print("  XMP:")
        for k, v in r.xmp.items():
            print(f"      {k} = {v[:120]}")
    # image summary
    imgs = r.images
    uniq = {(i.width, i.height, i.bytes, i.colorspace, i.page) for i in imgs}
    cs_count: dict[str, int] = {}
    for i in imgs:
        cs_count[i.colorspace] = cs_count.get(i.colorspace, 0) + 1
    ppis = [min(i.ppi) for i in imgs if i.ppi and not i.mask]
    print(f"  Images             : {len(imgs)} placements-objects, {human(sum(i.bytes for i in imgs))} total stream data")
    if cs_count:
        print("      colorspaces    : " + ", ".join(f"{k}×{v}" for k, v in sorted(cs_count.items(), key=lambda x: -x[1])))
    if ppis:
        print(f"      eff. PPI       : min {min(ppis):.0f}  median {sorted(ppis)[len(ppis)//2]:.0f}  max {max(ppis):.0f}   (<150: {sum(p < 150 for p in ppis)})")
    if show_images and imgs:
        print(f"      {'pg':>3} {'name':<10} {'px':>11} {'colorspace':<22} {'bpc':>3} {'filter':<14} {'size':>9} {'ppi':>9} {'uses':>4}  flags / ICC")
        for i in imgs:
            ppi = f"{i.ppi[0]:.0f}x{i.ppi[1]:.0f}" if i.ppi else "-"
            flags = ",".join(f for f, on in (("smask", i.smask), ("mask", i.mask), ("form", i.in_form)) if on)
            print(f"      {i.page:>3} {i.name:<10} {f'{i.width}x{i.height}':>11} {i.colorspace:<22} {i.bpc or '-':>3} {'+'.join(i.filters) or '-':<14} {human(i.bytes):>9} {ppi:>9} {i.uses:>4}  {flags} {i.icc or ''}")


def markdown_table(reports: list[PdfReport]) -> str:
    """Markdown report: which PDF version and which PDF/X (or PDF/A) standard each file declares."""
    from collections import Counter

    def std(r: PdfReport) -> str:
        return r.pdfx or (r.pdfa if r.pdfa else "none declared")

    ok = [r for r in reports if not r.error]
    lines = ["# PDF version and standard report", ""]
    lines += ["## Summary", "", f"{len(reports)} file(s) inspected.", ""]
    lines += ["| PDF version | Files |", "|---|---|"]
    for v, n in sorted(Counter(r.header_version for r in ok).items()):
        lines.append(f"| {v} | {n} |")
    lines += ["", "| Declared standard | Files |", "|---|---|"]
    for v, n in sorted(Counter(std(r) for r in ok).items()):
        lines.append(f"| {v} | {n} |")
    lines += ["", "## Per file", "",
              "| File | PDF version | Standard (PDF/X-3, PDF/X-4, ...) | Declared in | Output intent | Producer |",
              "|---|---|---|---|---|---|"]
    for r in reports:
        if r.error:
            lines.append(f"| {Path(r.path).name} | - | ERROR: {r.error} | - | - | - |")
            continue
        src = ", ".join(r.pdfx_sources) or "-"
        oi = (r.output_intents[0].get("OutputConditionIdentifier") or r.output_intents[0].get("Profile", "yes")) if r.output_intents else "none"
        lines.append(f"| {Path(r.path).name} | {r.header_version} | {std(r)} | {src} | {oi} | {r.info.get('Producer', '-')} |")
    lines += ["", "Standard is read from XMP (`pdfxid:GTS_PDFXVersion`), the Info dictionary (`GTS_PDFXVersion`) and the output intent. The PDF version is the file header."]
    return "\n".join(lines)


def rel_path(p: Path) -> str:
    """Path relative to the working directory (project root); never leaks absolute paths."""
    try:
        rel = Path(p).resolve().relative_to(Path.cwd().resolve())
        return rel.as_posix() or "."
    except ValueError:
        return Path(p).name


def folder_markdown(folder: Path, reports: list[PdfReport], low_ppi: float = 150, out_dir: Path | None = None) -> str:
    """One Markdown document for one folder: version/standard overview plus per-file metrics."""
    from collections import Counter

    def std(r: PdfReport) -> str:
        return r.pdfx or r.pdfa or "none declared"

    def ppis(r: PdfReport) -> list[float]:
        return [min(i.ppi) for i in r.images if i.ppi and not i.mask]

    base = (out_dir or Path.cwd()).resolve()

    def link(r: PdfReport) -> str:
        """Markdown link to the PDF, relative to the report file's directory."""
        target = quote(os.path.relpath(Path(r.path).resolve(), base).replace(os.sep, "/"))
        return f"[{Path(r.path).name}]({target})"

    ok = [r for r in reports if not r.error]
    L = [f"# {folder.name}", "", f"Folder: `{rel_path(folder)}`  ", f"{len(reports)} PDF file(s), {sum(r.pages for r in ok)} page(s), {human(sum(r.size for r in reports))}.", ""]
    L += ["## Version and standard", "", "| PDF version | Files |", "|---|---|"]
    L += [f"| {v} | {n} |" for v, n in sorted(Counter(r.header_version for r in ok).items())]
    L += ["", "| Declared standard | Files |", "|---|---|"]
    L += [f"| {v} | {n} |" for v, n in sorted(Counter(std(r) for r in ok).items())]

    L += ["", "## Metrics per file", "",
          "| File | Size | Pages | PDF version | Standard | Output intent | Page size (mm) | Trim/Bleed box | Fonts (not embedded) | Images | Colorspaces | PPI min / median | Images < "
          f"{low_ppi:.0f} PPI |",
          "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in reports:
        name = link(r)
        if r.error:
            L.append(f"| {name} | {human(r.size)} | - | - | ERROR: {r.error} | - | - | - | - | - | - | - | - |")
            continue
        oi = (r.output_intents[0].get("OutputConditionIdentifier") or r.output_intents[0].get("Profile", "yes")) if r.output_intents else "none"
        mb = r.page_boxes.get("MediaBox")
        size = f"{mb[2]-mb[0]:.0f}×{mb[3]-mb[1]:.0f}" if mb else "-"
        boxes = f"{'yes' if r.has_trimbox else 'no'}/{'yes' if r.has_bleedbox else 'no'}"
        cs = Counter(i.colorspace for i in r.images)
        cs_txt = ", ".join(f"{k}×{v}" for k, v in cs.most_common()) or "-"
        pp = sorted(ppis(r))
        pp_txt = f"{pp[0]:.0f} / {pp[len(pp)//2]:.0f}" if pp else "-"
        L.append(f"| {name} | {human(r.size)} | {r.pages} | {r.header_version} | {std(r)} | {oi} | {size} | {boxes} "
                 f"| {r.fonts_total} ({len(r.fonts_unembedded)}) | {len(r.images)} | {cs_txt} | {pp_txt} | {sum(p < low_ppi for p in pp)} |")

    low = [(r, i) for r in ok for i in r.images if i.ppi and not i.mask and min(i.ppi) < low_ppi]
    L += ["", f"## Images below {low_ppi:.0f} PPI", ""]
    if low:
        L += ["| File | Page | Image | Pixels | Colorspace | Effective PPI |", "|---|---|---|---|---|---|"]
        for r, i in sorted(low, key=lambda x: min(x[1].ppi))[:50]:
            L.append(f"| {link(r)} | {i.page} | {i.name} | {i.width}×{i.height} | {i.colorspace} | {i.ppi[0]:.0f}×{i.ppi[1]:.0f} |")
        if len(low) > 50:
            L.append(f"\n_{len(low) - 50} more not shown (lowest 50 listed)._")
    else:
        L.append("None.")
    L += ["", "## All images per file", ""]
    for r in ok:
        L += [f"### {link(r)}", ""]
        if not r.images:
            L += ["No raster images.", ""]
            continue
        L += ["| # | Page | Resource | Pixels | Colorspace | Bits | Filter | Stream size | Effective PPI | Uses | Flags | ICC profile |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for n, i in enumerate(r.images, 1):
            ppi = f"{i.ppi[0]:.0f}×{i.ppi[1]:.0f}" if i.ppi else "-"
            flags = ", ".join(f for f, on in (("soft mask", i.smask), ("image mask", i.mask), ("in form", i.in_form)) if on) or "-"
            L.append(f"| {n} | {i.page} | {i.name} | {i.width}×{i.height} | {i.colorspace} | {i.bpc or '-'} | {'+'.join(i.filters) or '-'} "
                     f"| {human(i.bytes)} | {ppi} | {i.uses} | {flags} | {i.icc or '-'} |")
        L.append("")
    L += ["", "_Standard is read from XMP (`pdfxid:GTS_PDFXVersion`), the Info dictionary (`GTS_PDFXVersion`) and the output intent. PPI is the effective resolution on the page (pixels / placed size), smallest use per image._"]
    return "\n".join(L) + "\n"


def write_folder_reports(reports: list[PdfReport], out_dir: Path, low_ppi: float) -> list[Path]:
    by_folder: dict[Path, list[PdfReport]] = {}
    for r in reports:
        by_folder.setdefault(Path(r.path).resolve().parent, []).append(r)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for folder, rs in sorted(by_folder.items()):
        target = out_dir / f"{folder.name}.md"
        target.write_text(folder_markdown(folder, rs, low_ppi, out_dir), encoding="utf-8")
        written.append(target)
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Inspect PDF metadata, PDF/X conformance and embedded images.")
    ap.add_argument("paths", nargs="+", type=Path, help="PDF files or directories (searched recursively)")
    ap.add_argument("-i", "--images", action="store_true", help="list every image")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--markdown", action="store_true", help="version/standard summary as Markdown on stdout")
    ap.add_argument("--report-dir", type=Path, help="write one Markdown report per folder (<folder>.md) into this directory")
    ap.add_argument("--low-ppi", type=float, default=150, help="PPI threshold for the low-resolution list (default 150)")
    args = ap.parse_args(argv)

    files: list[Path] = []
    for p in args.paths:
        files += sorted(p.rglob("*.pdf")) if p.is_dir() else [p]
    if not files:
        print("no PDF files found", file=sys.stderr)
        return 1
    reports = [inspect_pdf(f) for f in files]
    if args.json:
        json.dump([{**asdict(r), "path": rel_path(Path(r.path))} for r in reports], sys.stdout, indent=2, ensure_ascii=False)
        print()
        return 0
    if args.report_dir:
        for w in write_folder_reports(reports, args.report_dir, args.low_ppi):
            print(f"wrote {w}")
        return 0
    if args.markdown:
        print(markdown_table(reports))
        return 0
    for r in reports:
        print_report(r, args.images)
    print("=" * 100)
    print(f"{'file':<34} {'ver':>4} {'PDF/X':<12} {'pages':>5} {'imgs':>5} {'min ppi':>7}  output intent")
    for r in reports:
        ppis = [min(i.ppi) for i in r.images if i.ppi and not i.mask]
        oi = (r.output_intents[0].get("OutputConditionIdentifier") or r.output_intents[0].get("Profile", "")) if r.output_intents else "-"
        print(f"{Path(r.path).name:<34} {r.header_version:>4} {(r.pdfx or '-'):<12} {r.pages:>5} {len(r.images):>5} {(f'{min(ppis):.0f}' if ppis else '-'):>7}  {oi}" + (f"  ERROR {r.error}" if r.error else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
