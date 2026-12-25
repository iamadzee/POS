import calendar
import glob
import json
import os
import re
import shutil
import subprocess
import sys


KNOWN_2D_SCANNER_VENDORS = (
    "honeywell",
    "zebra",
    "symbol",
    "datalogic",
    "newland",
    "opticon",
    "cognex",
    "motorola",
    "cipherlab",
    "unitech",
    "socket",
    "eyoyo",
    "netum",
    "tera",
    "sunmi",
    "barcode",
    "scanner",
    "2d",
)

SUPPORTED_SYMBOLOGIES = [
    "GS1 DataMatrix (2D Pharma)",
    "QR Code (2D)",
    "PDF417 (2D)",
    "Aztec (2D)",
    "EAN-13 / GTIN-14 (1D)",
    "UPC-A / EAN-8 (1D)",
    "Code 128 / GS1-128 (1D)",
]


def normalize_gtin(raw):
    """Strip whitespace and dashes from a GTIN string."""
    if not raw:
        return ""
    return re.sub(r"[\s\-]+", "", str(raw).strip())


def gtin_variants(gtin):
    """Return equivalent GTIN representations (e.g. EAN-13 <-> GTIN-14 leading zero)."""
    cleaned = normalize_gtin(gtin)
    if not cleaned:
        return []
    variants = {cleaned}
    if cleaned.isdigit():
        if len(cleaned) == 13:
            variants.add("0" + cleaned)
        elif len(cleaned) == 14 and cleaned.startswith("0"):
            variants.add(cleaned[1:])
        elif len(cleaned) == 12:
            variants.add("0" + cleaned)
            variants.add("00" + cleaned)
        elif len(cleaned) == 14 and cleaned.startswith("00"):
            variants.add(cleaned[2:])
            variants.add(cleaned[1:])
    return list(variants)


def validate_gtin_check_digit(gtin):
    """Validate GS1 modulo-10 check digit for 8/12/13/14-digit GTINs."""
    cleaned = normalize_gtin(gtin)
    if not cleaned.isdigit() or len(cleaned) not in (8, 12, 13, 14):
        return False
    digits = [int(ch) for ch in cleaned]
    check = digits[-1]
    body = digits[:-1]
    total = 0
    for idx, val in enumerate(reversed(body)):
        total += val * (3 if idx % 2 == 0 else 1)
    expected = (10 - (total % 10)) % 10
    return check == expected


def _parse_gs1_yymmdd(raw_date):
    """Convert GS1 YYMMDD (where DD='00' means last day of month) to YYYY-MM-DD."""
    if not raw_date or len(raw_date) != 6 or not raw_date.isdigit():
        return ""
    yy = int(raw_date[0:2])
    mm = int(raw_date[2:4])
    dd = int(raw_date[4:6])
    if mm < 1 or mm > 12:
        return ""
    year = 2000 + yy
    last_day = calendar.monthrange(year, mm)[1]
    if dd == 0:
        dd = last_day
    if dd < 1 or dd > last_day:
        return ""
    return f"{year:04d}-{mm:02d}-{dd:02d}"


def _parse_gs1_parenthesized(code):
    """Parse parenthesized GS1 strings like (01)08901234567890(17)271231(10)BCH42."""
    matches = re.findall(r"\((\d{2,4})\)([^\(]*)", code)
    if not matches:
        return None
    result = {}
    for ai, val in matches:
        val = val.strip().replace("\x1d", "")
        if ai == "01" and val:
            result["gtin"] = val
        elif ai == "10" and val:
            result["batch_number"] = val
        elif ai == "17" and val:
            parsed_date = _parse_gs1_yymmdd(val[:6])
            if parsed_date:
                result["expiry_date"] = parsed_date
        elif ai == "21" and val:
            result["serial_number"] = val
    return result if result else None


def _parse_gs1_raw(code):
    """Parse raw FNC1 / ASCII GS (\x1d) delimited GS1 DataMatrix or GS1-128 strings."""
    # Replace common visible FNC1 substitutes scanners sometimes emit
    cleaned = code.replace("<GS>", "\x1d").replace("{GS}", "\x1d")
    # Strip ISO/IEC 15424 symbology identifiers (e.g. ]d2 for GS1 DataMatrix, ]C1 for GS1-128, ]Q3 for GS1 QR)
    cleaned = re.sub(r"^\][A-Za-z][0-9]", "", cleaned)

    if not cleaned.startswith("01") or len(cleaned) < 16:
        return None

    gtin_candidate = cleaned[2:16]
    if not gtin_candidate.isdigit():
        return None

    result = {"gtin": gtin_candidate}
    idx = 16
    n = len(cleaned)

    while idx < n:
        # Skip separator characters
        while idx < n and cleaned[idx] in ("\x1d", "\r", "\n"):
            idx += 1
        if idx + 2 > n:
            break
        ai = cleaned[idx: idx + 2]
        if ai == "17" and idx + 8 <= n:
            parsed_date = _parse_gs1_yymmdd(cleaned[idx + 2: idx + 8])
            if parsed_date:
                result["expiry_date"] = parsed_date
            idx += 8
        elif ai == "11" and idx + 8 <= n:
            # Production date (fixed 6 digits) - skip
            idx += 8
        elif ai == "10":
            idx += 2
            sep = cleaned.find("\x1d", idx)
            if sep == -1:
                result["batch_number"] = cleaned[idx:].strip()
                break
            result["batch_number"] = cleaned[idx:sep].strip()
            idx = sep + 1
        elif ai == "21":
            idx += 2
            sep = cleaned.find("\x1d", idx)
            if sep == -1:
                result["serial_number"] = cleaned[idx:].strip()
                break
            result["serial_number"] = cleaned[idx:sep].strip()
            idx = sep + 1
        else:
            break

    return result


def parse_scan_code(raw_code):
    """Parse any 1D barcode, QR code, or 2D GS1 DataMatrix payload.

    Returns a dictionary:
        {
            "raw": str,
            "format": "gs1_2d" | "qr_json" | "qr_kv" | "invoice_code" | "barcode_1d" | "text",
            "gtin": str,
            "batch_number": str,
            "expiry_date": str,      # YYYY-MM-DD
            "serial_number": str,
            "invoice_key": str,
            "query": str,
        }
    """
    raw = (raw_code or "").strip()
    out = {
        "raw": raw,
        "format": "text",
        "gtin": "",
        "batch_number": "",
        "expiry_date": "",
        "serial_number": "",
        "invoice_key": "",
        "query": raw,
    }
    if not raw:
        return out

    # 1. Invoice / Receipt / Return code (e.g., INV-..., TXN-..., RET-...)
    upper = raw.upper()
    if upper.startswith(("INV-", "TXN-", "RET-")):
        out["format"] = "invoice_code"
        out["invoice_key"] = raw
        return out

    # 2. JSON QR code
    if raw.startswith("{") and raw.endswith("}"):
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                out["format"] = "qr_json"
                out["gtin"] = normalize_gtin(data.get("gtin") or data.get("ean") or data.get("barcode") or "")
                out["batch_number"] = str(data.get("batch") or data.get("batch_number") or data.get("lot") or "").strip()
                out["expiry_date"] = str(data.get("expiry") or data.get("expiry_date") or data.get("exp") or "").strip()
                out["serial_number"] = str(data.get("serial") or data.get("sn") or "").strip()
                out["invoice_key"] = str(data.get("invoice") or data.get("invoice_number") or data.get("receipt") or "").strip()
                if data.get("name"):
                    out["query"] = str(data.get("name")).strip()
                return out
        except (ValueError, TypeError):
            pass

    # 3. Parenthesized GS1 2D DataMatrix / GS1-128
    if "(01)" in raw or "(10)" in raw or "(17)" in raw:
        gs1 = _parse_gs1_parenthesized(raw)
        if gs1:
            out["format"] = "gs1_2d"
            out.update(gs1)
            return out

    # 4. Key-value QR code (e.g. GTIN:8901234567890|BATCH:B101|EXP:2027-06-30)
    if ":" in raw and ("|" in raw or ";" in raw or "GTIN:" in upper or "BATCH:" in upper or "INV:" in upper):
        parts = re.split(r"[|;\n]+", raw)
        matched_kv = False
        for part in parts:
            if ":" not in part:
                continue
            k, v = part.split(":", 1)
            k = k.strip().upper()
            v = v.strip()
            if not v:
                continue
            if k in ("GTIN", "EAN", "UPC", "BARCODE"):
                out["gtin"] = normalize_gtin(v)
                matched_kv = True
            elif k in ("BATCH", "BATCH_NO", "BATCH_NUMBER", "LOT"):
                out["batch_number"] = v
                matched_kv = True
            elif k in ("EXP", "EXPIRY", "EXPIRY_DATE"):
                out["expiry_date"] = v
                matched_kv = True
            elif k in ("SN", "SERIAL"):
                out["serial_number"] = v
                matched_kv = True
            elif k in ("INV", "INVOICE", "RECEIPT"):
                out["invoice_key"] = v
                matched_kv = True
        if matched_kv:
            out["format"] = "qr_kv"
            return out

    # 5. Raw GS1 DataMatrix (with optional ]d2 / ]C1 prefix & \x1d FNC1 separator)
    gs1_raw = _parse_gs1_raw(raw)
    if gs1_raw:
        out["format"] = "gs1_2d"
        out.update(gs1_raw)
        return out

    # 6. Standard 1D GTIN / EAN / UPC barcode (8, 12, 13, 14 digits)
    digits_only = normalize_gtin(raw)
    if digits_only.isdigit() and len(digits_only) in (8, 12, 13, 14):
        out["format"] = "barcode_1d"
        out["gtin"] = digits_only
        return out

    # 7. Fallback text / custom batch number
    out["format"] = "text"
    out["batch_number"] = raw
    return out


def detect_2d_scanner_hardware():
    """Detect connected USB HID / Serial 1D & 2D barcode scanner hardware."""
    devices = []

    if sys.platform == "win32":
        try:
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-PnpDevice -Status OK | Where-Object { $_.FriendlyName -match 'Barcode|Scanner|Honeywell|Zebra|Symbol|Datalogic|2D' } | Select-Object -ExpandProperty FriendlyName",
                ],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    if line.strip():
                        devices.append({"name": line.strip(), "interface": "USB/HID"})
        except Exception:
            pass
    else:
        # Check USB Serial / Virtual COM 2D scanners (/dev/ttyACM*, /dev/ttyUSB*)
        for dev in sorted(glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*")):
            devices.append({"name": f"2D Serial Scanner ({os.path.basename(dev)})", "interface": "USB-Serial", "path": dev})

        # Check lsusb for known 2D scanner hardware vendors
        lsusb = shutil.which("lsusb")
        if lsusb:
            try:
                res = subprocess.run([lsusb], capture_output=True, text=True, timeout=2)
                if res.returncode == 0:
                    for line in res.stdout.splitlines():
                        lower = line.lower()
                        if any(vendor in lower for vendor in KNOWN_2D_SCANNER_VENDORS):
                            label = line.split("ID ", 1)[-1].strip() if "ID " in line else line.strip()
                            devices.append({"name": label, "interface": "USB-HID/2D"})
            except Exception:
                pass

    return {
        "hardware_detected": len(devices) > 0,
        "devices": devices,
        "hid_wedge_ready": True,
        "web_serial_capable": True,
        "supported_symbologies": SUPPORTED_SYMBOLOGIES,
    }
