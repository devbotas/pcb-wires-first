"""Mirror PDF datasheets referenced by placed KiCad schematic symbols.

Run from the project directory; only the lowercase ``datasheets/`` folder is
managed, and the hand-curated ``Datasheets/`` folder is left untouched.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import warnings
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


SCHEMATIC_GLOB = "*.kicad_sch"
DATASHEET_DIR = Path("datasheets")
MANIFEST_FILE = DATASHEET_DIR / ".manifest.json"
USER_AGENT = "Mozilla/5.0 (compatible; KiCadDatasheetSync/1.0)"
DOWNLOAD_TIMEOUT_SECONDS = 30
PDFTOTEXT = "pdftotext"
PDFINFO = "pdfinfo"

KNOWN_MANUFACTURERS: dict[str, str] = {
    "texas-instruments": r"\bTexas\s+Instruments\b|\bti\.com\b",
    "nexperia": r"\bNexperia\b",
    "kyocera-avx": r"\bKYOCERA\s+AVX\b|\bAVX\b",
    "wiznet": r"\bWIZnet\b",
    "richtek": r"\bRichtek\b",
    "raspberry-pi": r"\bRaspberry\s+Pi\b|\braspberrypi\.com\b",
    "kycon": r"\bKycon\b",
    "arm": r"\bArm(?:\s+Limited)?\b",
    "microchip": r"\bMicrochip(?:\s+Technology)?\b",
    "st": r"\bSTMicroelectronics\b|\bST\b",
    "analog-devices": r"\bAnalog\s+Devices\b",
    "onsemi": r"\bonsemi\b",
    "murata": r"\bMurata\b",
    "littelfuse": r"\bLittelfuse\b",
    "c-k": r"\bC&K\b",
}


def tokenize(text: str) -> list[str]:
    """Split KiCad S-expression text into parentheses, atoms, and strings."""
    tokens: list[str] = []
    index = 0

    while index < len(text):
        character = text[index]
        if character.isspace():
            index += 1
        elif character in "()":
            tokens.append(character)
            index += 1
        elif character == '"':
            index += 1
            value: list[str] = []
            while index < len(text) and text[index] != '"':
                if text[index] == "\\":
                    index += 1
                    if index == len(text):
                        raise ValueError("unterminated escape in string")
                value.append(text[index])
                index += 1
            if index == len(text):
                raise ValueError("unterminated quoted string")
            tokens.append("".join(value))
            index += 1
        else:
            start = index
            while (
                index < len(text)
                and not text[index].isspace()
                and text[index] not in "()"
            ):
                index += 1
            tokens.append(text[start:index])

    return tokens


def parse_sexpr(tokens: list[str]) -> list:
    """Parse one S-expression into nested lists of strings."""
    if not tokens:
        raise ValueError("empty S-expression")

    index = 0

    def parse_list() -> list:
        nonlocal index
        if tokens[index] != "(":
            raise ValueError(f"expected '(', found {tokens[index]!r}")
        index += 1
        result: list = []

        while index < len(tokens) and tokens[index] != ")":
            if tokens[index] == "(":
                result.append(parse_list())
            else:
                result.append(tokens[index])
                index += 1

        if index == len(tokens):
            raise ValueError("unclosed S-expression")
        index += 1
        return result

    tree = parse_list()
    if index != len(tokens):
        raise ValueError("unexpected tokens after S-expression")
    return tree


def _property_value(symbol: list, property_name: str) -> str:
    """Return a direct symbol property's value, or an empty string."""
    for item in symbol:
        if (
            isinstance(item, list)
            and len(item) >= 3
            and item[0] == "property"
            and item[1] == property_name
        ):
            return item[2]
    return ""


def collect_datasheets(tree: list) -> dict[str, set[str]]:
    """Collect datasheet values and part hints from placed symbols only."""
    references: dict[str, set[str]] = {}
    if not tree or tree[0] != "kicad_sch":
        raise ValueError("expected a kicad_sch root expression")

    for node in tree[1:]:
        if not isinstance(node, list) or not node or node[0] != "symbol":
            continue

        url = _property_value(node, "Datasheet")
        if not url:
            continue

        hints: set[str] = set()
        value = _property_value(node, "Value")
        if value and value != "~":
            hints.add(value)

        for item in node:
            if (
                isinstance(item, list)
                and len(item) >= 2
                and item[0] == "lib_id"
            ):
                lib_part = item[1].rsplit(":", 1)[-1]
                if lib_part and lib_part != "~":
                    hints.add(lib_part)
                break

        references.setdefault(url, set()).update(hints)

    return references


def read_all_schematics(
    folder: Path,
) -> tuple[list[Path], dict[str, set[str]]]:
    """Parse top-level schematic files and merge their datasheet references."""
    paths = sorted(folder.glob(SCHEMATIC_GLOB))
    references: dict[str, set[str]] = {}

    for path in paths:
        try:
            tree = parse_sexpr(tokenize(path.read_text(encoding="utf-8")))
            for url, hints in collect_datasheets(tree).items():
                references.setdefault(url, set()).update(hints)
        except (OSError, ValueError) as error:
            raise ValueError(f"cannot parse {path}: {error}") from error

    return paths, references


def split_by_scheme(
    references: dict[str, set[str]],
) -> tuple[dict[str, set[str]], set[str]]:
    """Return valid HTTP(S) references and non-HTTP values separately."""
    http_references: dict[str, set[str]] = {}
    ignored: set[str] = set()

    for value, hints in references.items():
        if not value or value == "~":
            continue
        try:
            parsed = urlsplit(value)
            is_http = (
                parsed.scheme.lower() in {"http", "https"}
                and bool(parsed.netloc)
            )
        except ValueError:
            is_http = False
        if is_http:
            http_references[value] = hints
        else:
            ignored.add(value)

    return http_references, ignored


def ensure_poppler() -> None:
    """Raise a clear error if the required Poppler programs are unavailable."""
    missing = [
        program
        for program in (PDFTOTEXT, PDFINFO)
        if shutil.which(program) is None
    ]
    if missing:
        raise RuntimeError(
            "Poppler is required; missing " + ", ".join(missing)
        )


def download(url: str, target: Path) -> None:
    """Download a URL into target and remove it on transfer failure."""
    request = Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
            with target.open("wb") as output:
                shutil.copyfileobj(response, output)
    except Exception:
        target.unlink(missing_ok=True)
        raise


def is_pdf(path: Path) -> bool:
    """Return whether the file begins with the PDF signature."""
    with path.open("rb") as source:
        return source.read(4).startswith(b"%PDF")


def pdf_text(path: Path) -> str:
    """Extract text from the first two pages of a PDF using pdftotext."""
    ensure_poppler()
    result = subprocess.run(
        [PDFTOTEXT, "-l", "2", str(path), "-"],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def pdf_metadata(path: Path) -> dict[str, str]:
    """Read text metadata fields reported by pdfinfo."""
    ensure_poppler()
    result = subprocess.run(
        [PDFINFO, str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    metadata: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            metadata[key.strip()] = value.strip()
    return metadata


def _find_manufacturer(text: str) -> str | None:
    """Find the manufacturer whose alias occurs earliest in text."""
    earliest: tuple[int, str] | None = None
    for manufacturer, pattern in KNOWN_MANUFACTURERS.items():
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match and (earliest is None or match.start() < earliest[0]):
            earliest = (match.start(), manufacturer)
    return earliest[1] if earliest else None


def _domain_manufacturer(url: str) -> str:
    """Return the second-level domain label from a URL, if available."""
    try:
        hostname = urlsplit(url).hostname or ""
    except ValueError:
        hostname = ""
    labels = hostname.lower().rstrip(".").split(".")
    if len(labels) >= 2:
        return labels[-2]
    return labels[0] if labels and labels[0] else "unknown"


def detect_manufacturer(text: str, meta: dict[str, str], url: str) -> str:
    """Detect the manufacturer from PDF text or metadata, then URL domain."""
    manufacturer = _find_manufacturer(text)
    if manufacturer:
        return manufacturer

    for key in ("Author", "Title"):
        manufacturer = _find_manufacturer(meta.get(key, ""))
        if manufacturer:
            return manufacturer

    fallback = _domain_manufacturer(url)
    warnings.warn(
        f"manufacturer not found in PDF text or metadata for {url}; "
        f"using domain label {fallback!r}",
        stacklevel=2,
    )
    return fallback


def _detect_part_number_with_source(
    text: str,
    meta: dict[str, str],
    hints: set[str],
) -> tuple[str, str]:
    """Return a part number and its PDF or symbol identification source."""
    tokens = [
        token.rstrip(".,;:")
        for token in re.findall(
            r"(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9./+\-]*", text
        )
    ]
    normalized_hints = {
        re.sub(r"[^A-Z0-9]", "", hint.upper())
        for hint in hints
        if hint and hint != "~"
    }
    matches: list[str] = []
    for token in tokens:
        normalized_token = re.sub(r"[^A-Z0-9]", "", token.upper())
        if len(normalized_token) < 3:
            continue
        if any(
            hint and (hint in normalized_token or normalized_token in hint)
            for hint in normalized_hints
        ):
            matches.append(token)
    if matches:
        return max(matches, key=len), "PDF text matched to symbol hint"

    for key in ("Subject", "Title"):
        candidate = meta.get(key, "").strip()
        normalized = candidate.upper()
        if (
            not normalized.startswith("UNTITLED")
            and re.fullmatch(r"[A-Z0-9][A-Z0-9/\-]{2,}", normalized)
        ):
            return candidate, f"PDF metadata {key}"

    if hints:
        value = min(hints, key=lambda hint: (len(hint), hint.lower()))
        return value, "symbol hint fallback"
    return "unknown", "fallback"


def detect_part_number(
    text: str,
    meta: dict[str, str],
    hints: set[str],
) -> str:
    """Detect a part number from PDF text, metadata, or symbol hints."""
    return _detect_part_number_with_source(text, meta, hints)[0]


def to_kebab(value: str) -> str:
    """Convert a value to lowercase ASCII kebab-case."""
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def unique_name(base: str, taken: set[str]) -> str:
    """Return base or the first available numeric-suffixed PDF filename."""
    path = Path(base)
    stem = path.stem
    suffix = path.suffix or ".pdf"
    candidate = f"{stem}{suffix}"
    number = 2
    while candidate in taken:
        candidate = f"{stem}-{number}{suffix}"
        number += 1
    return candidate


def load_manifest() -> dict[str, str]:
    """Load and validate the URL-to-filename sync manifest."""
    if not MANIFEST_FILE.exists():
        return {}
    try:
        data = json.loads(MANIFEST_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read {MANIFEST_FILE}: {error}") from error
    if not isinstance(data, dict):
        raise ValueError(f"{MANIFEST_FILE} must contain a JSON object")

    manifest: dict[str, str] = {}
    for url, filename in data.items():
        if (
            not isinstance(url, str)
            or not url
            or not isinstance(filename, str)
            or not filename
            or Path(filename).name != filename
            or "\\" in filename
            or filename in {".", "..", MANIFEST_FILE.name, ".download.part"}
        ):
            raise ValueError(f"invalid manifest entry: {url!r}: {filename!r}")
        manifest[url] = filename
    return manifest


def save_manifest(manifest: dict[str, str]) -> None:
    """Atomically save the URL-to-filename sync manifest."""
    temporary = MANIFEST_FILE.with_name(f"{MANIFEST_FILE.name}.tmp")
    MANIFEST_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        with temporary.open("w", encoding="utf-8") as output:
            json.dump(manifest, output, indent=2, sort_keys=True)
            output.write("\n")
        temporary.replace(MANIFEST_FILE)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _manufacturer_source(text: str, meta: dict[str, str]) -> str:
    """Describe whether the manufacturer came from PDF text or metadata."""
    if _find_manufacturer(text):
        return "PDF text"
    metadata_matches = (
        _find_manufacturer(meta.get("Author", ""))
        or _find_manufacturer(meta.get("Title", ""))
    )
    if metadata_matches:
        return "PDF metadata"
    return "URL domain fallback"


def sync(references: dict[str, set[str]]) -> dict[str, list[str]]:
    """Mirror current HTTP datasheet references into the datasheets folder."""
    DATASHEET_DIR.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest()
    summary = {
        "downloaded": [],
        "already_present": [],
        "not_pdf": [],
        "deleted": [],
        "failed": [],
        "warnings": [],
    }

    retained_files = {
        filename
        for url, filename in manifest.items()
        if url in references and (DATASHEET_DIR / filename).is_file()
    }
    for path in DATASHEET_DIR.iterdir():
        if path.name == MANIFEST_FILE.name:
            continue
        if path.name.endswith(".part") or path.name not in retained_files:
            if path.is_file() or path.is_symlink():
                path.unlink()
                summary["deleted"].append(path.name)

    taken = {
        path.name
        for path in DATASHEET_DIR.iterdir()
        if path.name != MANIFEST_FILE.name
    }
    new_manifest: dict[str, str] = {}
    temporary = DATASHEET_DIR / ".download.part"

    for url in sorted(references):
        filename = manifest.get(url)
        if (
            filename
            and (DATASHEET_DIR / filename).is_file()
            and filename not in new_manifest.values()
        ):
            new_manifest[url] = filename
            summary["already_present"].append(f"{url} -> {filename}")
            continue

        try:
            download(url, temporary)
            if not is_pdf(temporary):
                summary["not_pdf"].append(url)
                continue

            text = pdf_text(temporary)
            metadata = pdf_metadata(temporary)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                manufacturer = detect_manufacturer(text, metadata, url)
            summary["warnings"].extend(str(item.message) for item in caught)
            part_number, part_source = _detect_part_number_with_source(
                text, metadata, references[url]
            )
            manufacturer_source = _manufacturer_source(text, metadata)
            manufacturer_name = to_kebab(manufacturer) or "unknown"
            part_name = to_kebab(part_number) or "unknown"
            base_name = f"{manufacturer_name}-{part_name}.pdf"
            filename = unique_name(base_name, taken)
            destination = DATASHEET_DIR / filename
            temporary.replace(destination)
            taken.add(filename)
            new_manifest[url] = filename
            summary["downloaded"].append(
                f"{url} -> {filename} "
                f"(manufacturer: {manufacturer_source}; "
                f"part number: {part_source})"
            )
        except Exception as error:
            summary["failed"].append(f"{url}: {error}")
        finally:
            temporary.unlink(missing_ok=True)

    save_manifest(new_manifest)
    return summary


def print_summary(
    schematics: list[Path],
    url_count: int,
    summary: dict[str, list[str]],
    ignored: set[str],
) -> None:
    """Print the files parsed and categorized synchronization results."""
    names = ", ".join(path.name for path in schematics) or "none"
    print(f"Parsed schematics ({len(schematics)}): {names}")
    print(f"Unique HTTP(S) datasheet URLs: {url_count}")

    categories = (
        ("downloaded", "Downloaded"),
        ("already_present", "Skipped (already present)"),
        ("not_pdf", "Skipped (not a PDF)"),
        ("deleted", "Deleted"),
        ("failed", "Failed"),
        ("warnings", "Warnings"),
    )
    for key, title in categories:
        items = summary[key]
        print(f"{title} ({len(items)}):")
        for item in items:
            print(f"  {item}")

    print(f"Ignored (non-HTTP) ({len(ignored)}):")
    for value in sorted(ignored):
        print(f"  {value}")


def main() -> int:
    """Sync datasheet PDFs referenced by top-level schematic symbols."""
    try:
        ensure_poppler()
        schematics, references = read_all_schematics(Path("."))
        http_references, ignored = split_by_scheme(references)
        summary = sync(http_references)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    print_summary(schematics, len(http_references), summary, ignored)
    return 1 if summary["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
