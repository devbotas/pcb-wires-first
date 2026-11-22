---
sessionId: session-261122-213426-1r03
---

# Requirements

### Overview & Goals
A standalone, parameterless Python script `sync_datasheets.py` in the project root. It:
1. collects every unique datasheet URL used by schematic symbols
2. mirrors those datasheets into a `datasheets/` folder, named `manufacturer-partno.pdf` (all lowercase, kebab-case), with manufacturer and part number **taken from the PDF content**
3. prints a short summary of what it did

### Scope
**In scope**
- Parse all `*.kicad_sch` files in the current working directory (non-recursive): `gateway2.kicad_sch`, `Bricklet.kicad_sch`, `Power.kicad_sch`, `WizNet.kicad_sch`.
- Read the `Datasheet` property of **placed symbol instances** only. The `lib_symbols` cache is ignored.
- Sync `datasheets/`:
  - create it if missing
  - download missing datasheets
  - skip ones already present
  - delete ones no longer referenced
- Name each downloaded PDF from its own content.

**Out of scope**
- Subfolders (`Pico minimal/`, `Wiznet EVB/`, `gateway2-backups/`).
- The existing hand-curated `Datasheets/` folder (capital D). It is never touched; the filesystem is case-sensitive (btrfs).
- Changing schematic files.

### Functional Requirements
- Empty values and `~` are skipped. Non-HTTP values (e.g. `file:///C:\...`) are reported as *ignored*.
- Each unique URL is downloaded at most once.
- **Non-PDF content is skipped.** "PDF" means the body starts with `%PDF`. Zip files (e.g. `usb_type-c.zip`) and HTML pages (e.g. the ARM infocenter link) are reported as *skipped (not a PDF)* and not saved.
- **Naming:** `<manufacturer>-<partno>.pdf`, lowercase, kebab-case. Characters other than `a-z0-9` become `-`, and repeated or leading/trailing dashes are collapsed. Examples:
  - `texas-instruments-sn74ahct125.pdf`
  - `richtek-rt6150a-b.pdf`
  - `wiznet-w6300.pdf`
- If two different URLs produce the same name, a numeric suffix is added: `-2`, `-3`.
- **"Already present"** means the URL is recorded in the manifest and its file exists. Nothing is downloaded again.
- **Deletion:** files in `datasheets/` that do not belong to a URL still in the schematics are deleted, and their manifest entries are dropped.
- A failed download or parse does not stop the run and leaves no partial file behind.
- Final summary lists:
  - schematics parsed and unique URLs
  - downloaded (URL → file name)
  - skipped (already present)
  - skipped (not a PDF)
  - deleted
  - failed (with reason)
  - ignored (non-HTTP)
- Exit code is `0` on success and `1` if any download failed.

### Non-Functional Requirements
- Standard library plus poppler's `pdftotext` (already installed at `/usr/bin/pdftotext`). Nothing has to be installed with pip.
- PEP 8, type hints, docstrings.
- Short, linear, procedural functions.

# Technical Design

### Current Implementation
The project has no scripts. Schematics use the KiCad S-expression format:
- `(lib_symbols ...)`: the library cache. **Ignored.**
- Top-level `(symbol (lib_id ...) ... (property "Datasheet" "..."))`: placed instances. **Used.**

The placed symbols with HTTP datasheets today are:
- TI 74AHCT125
- KYOCERA AVX CapArray
- WIZnet W6300
- Richtek RT6150
- Kycon G7LX
- Raspberry Pi RP2350
- USB-C (zip)
- ARM JTAG (HTML)

No symbol has `MPN`, so names must come from the PDFs. A check of existing PDFs showed that metadata is unreliable (Title `Untitled-2`, Author `alice_yu`). First-page text reliably contains both the part number and the manufacturer name.

### Key Decisions
- **Download first, then name.** The file name is only known after parsing the PDF.
- **Manifest for sync state.** `datasheets/.manifest.json` maps `{url: filename}`. It decides skip/download/delete without downloading again, and it survives renames.
- **PDF text via `pdftotext`.** Run as `pdftotext -l 2 file -` through `subprocess`. Metadata comes from `pdfinfo`. Poppler is already installed; `pypdf` is not.
- **Manufacturer detection.** Search for the earliest match of a `KNOWN_MANUFACTURERS` table (canonical name → regex aliases) in this order:
  1. first-page text
  2. PDF Author/Title metadata

  Example entries:
  - `texas-instruments`: `Texas Instruments|ti\.com`
  - `nexperia`
  - `kyocera-avx`: `KYOCERA AVX|AVX`
  - `wiznet`
  - `richtek`
  - `raspberry-pi`
  - `kycon`
  - `arm`
  - `microchip`, `st` (STMicroelectronics), `analog-devices`, `onsemi`, `murata`, `littelfuse`, `c-k`, ...

  If none match, fall back to the second-level domain of the URL (e.g. `kycon`) and add a warning.
- **Part number detection.**
  1. Look in the PDF text for candidates taken from the referencing symbol(s): `Value` and the `lib_id` part name (e.g. `74AHCT125`, `RT6150AGQW`, `W6300-Q`). Use the longest token in the text that contains the candidate or is contained by it (e.g. `SN74AHCT125`, `RT6150A/B`, `W6300`).
  2. Otherwise use PDF metadata `Subject`/`Title` if it looks like a part number (`^[A-Z0-9][A-Z0-9/\-]{2,}$`).
  3. Otherwise use the symbol `Value`.

  The source used is shown in the summary.
- **Atomic writes.** Download to `datasheets/.download.part`, check for `%PDF`, parse, then `Path.replace()` to the final name.

### Data Models / Contracts
```python
SCHEMATIC_GLOB = "*.kicad_sch"
DATASHEET_DIR = Path("datasheets")
MANIFEST_FILE = DATASHEET_DIR / ".manifest.json"
KNOWN_MANUFACTURERS: dict[str, str]  # kebab name -> regex

def tokenize(text: str) -> list[str]
def parse_sexpr(tokens: list[str]) -> list
def collect_datasheets(tree: list) -> dict[str, set[str]]   # url -> part hints (Value, lib_id)
def read_all_schematics(folder: Path) -> tuple[list[Path], dict[str, set[str]]]
def split_by_scheme(refs: dict) -> tuple[dict, set[str]]    # (http refs, ignored)
def load_manifest() -> dict[str, str]
def save_manifest(manifest: dict[str, str]) -> None
def download(url: str, target: Path) -> None               # raises on HTTP error
def is_pdf(path: Path) -> bool
def pdf_text(path: Path) -> str
def pdf_metadata(path: Path) -> dict[str, str]
def detect_manufacturer(text: str, meta: dict, url: str) -> str
def detect_part_number(text: str, meta: dict, hints: set[str]) -> str
def to_kebab(value: str) -> str
def unique_name(base: str, taken: set[str]) -> str
def sync(refs: dict[str, set[str]]) -> dict[str, list[str]]
def print_summary(...) -> None
def main() -> int
```

### Flow
```mermaid
graph LR
    A[kicad_sch files] --> B[collect URLs and hints]
    B --> C[compare with manifest]
    C --> D[download missing]
    D --> E{is PDF}
    E -->|no| F[skip and report]
    E -->|yes| G[pdftotext parse]
    G --> H[manufacturer-partno.pdf]
    C --> I[delete unreferenced]
    H --> J[save manifest and summary]
```

### Risks
- **Heuristic naming can be wrong for unfamiliar vendors.** Mitigations:
  - a domain fallback
  - a summary that prints where each name came from
  - an easy-to-extend `KNOWN_MANUFACTURERS` table
- **Deletion with no manifest yet.** On the first run every file in `datasheets/` is treated as unreferenced. The folder does not exist yet, so this is fine.
- **Vendors returning HTML anti-bot pages.** These fail the `%PDF` check and are reported, not saved. A browser-like User-Agent is sent.
- **`pdftotext` missing on another machine.** The script exits early with a clear error message.

# Testing

### Validation Approach
Run the script from the project root against the real schematics and real vendor URLs. Then check the summary, the file names in `datasheets/` and `.manifest.json`.

### Key Scenarios
- **First run:**
  - `datasheets/` is created.
  - The TI, AVX, WIZnet, Richtek, Kycon and RP2350 PDFs are saved with lowercase kebab names such as `texas-instruments-sn74ahct125.pdf`.
  - The USB-C zip and the ARM HTML page are reported as *not a PDF*.
  - `file:///` values are reported as *ignored*.
  - `Datasheets/` is unchanged.
- **Second run:** everything is reported as *already present*; nothing is downloaded.
- **Stale file:** add a fake manifest entry and file, or a stray `datasheets/foo.pdf`, then rerun. It is deleted and listed.

### Edge Cases
- An unreachable URL is reported as failed, leaves no `.part` file, and gives exit code 1.
- A name collision gets the `-2` suffix.
- `to_kebab` handles `RT6150A/B` → `rt6150a-b` and `KYOCERA AVX` → `kyocera-avx`.
- `python3 -m py_compile` passes, and `pycodestyle` is clean if available.

# Delivery Steps

### ✓ Step 1: Implement schematic parsing and datasheet reference collection
`sync_datasheets.py` produces a map of unique HTTP datasheet URLs to part-number hints, taken from placed symbols in all top-level schematics.

- Create `sync_datasheets.py` with a module docstring, constants and the `main()` entry point.
- Implement `tokenize` and `parse_sexpr`: a minimal S-expression parser with quoted-string and escape handling.
- Implement `collect_datasheets`:
  - walk only the top-level `symbol` nodes and skip `lib_symbols`
  - record `Value` and the `lib_id` part name as hints
- Implement `read_all_schematics` over `Path('.').glob('*.kicad_sch')`.
- Implement `split_by_scheme`: drop `~` and empty values, and separate out non-HTTP values.
- Check against the 4 schematics.

### ✓ Step 2: Implement download, PDF validation and content-based naming
Each downloaded PDF gets a `manufacturer-partno.pdf` name (lowercase, kebab-case) derived from its text; non-PDF downloads are rejected.

- Implement `download` (urllib, browser User-Agent, timeout) into a temporary `.part` file.
- Implement `is_pdf` (`%PDF` magic check), plus `pdf_text` and `pdf_metadata` via `pdftotext`/`pdfinfo` subprocesses, with an early error if poppler is missing.
- Implement `detect_manufacturer`:
  - search the `KNOWN_MANUFACTURERS` regex table in first-page text, then metadata
  - fall back to the URL domain
- Implement `detect_part_number`:
  - match symbol hints in the text, then metadata Subject/Title, then fall back to `Value`
- Implement `to_kebab` and `unique_name` (`-2` suffix on collision).
- Check that the real TI, AVX, WIZnet, Richtek, Kycon and RP2350 datasheets get sensible names.

### ✓ Step 3: Implement manifest-based folder sync
The `datasheets/` folder mirrors the schematic references: missing files are downloaded, existing ones skipped, and unreferenced ones deleted.

- Implement `load_manifest` and `save_manifest` for `datasheets/.manifest.json` (`{url: filename}`).
- Implement `sync`:
  - create the folder
  - skip URLs already in the manifest whose file exists
  - download, name and atomically move new ones
  - skip non-PDFs and catch errors per URL
  - delete files and manifest entries not tied to current URLs, including stale `.part` files
- Never touch `Datasheets/` (capital D).
- Check with a first run, an idempotent second run, and stale-file deletion.

### ✓ Step 4: Add end-of-run summary and finalize code quality
The script prints a concise report and returns a meaningful exit code.

- Implement `print_summary`. It lists:
  - parsed schematics and the URL count
  - downloaded (URL → name, plus the source of the name)
  - already present
  - not a PDF
  - deleted
  - failed
  - ignored
- `main()` returns 1 if any download failed.
- Final pass: type hints, docstrings, PEP 8 (`py_compile`, and `pycodestyle` if available).