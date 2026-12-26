import glob
import os
import shutil
import subprocess
import sys
import tempfile
from decimal import Decimal


def detect_connected_printer():
    """Detect if a local OS or USB receipt printer is connected and ready.

    Returns a dictionary:
        {
            "connected": bool,
            "printer_name": str,
            "method": "usb" | "cups" | "windows" | "none",
            "device": str,
            "printers": list[str],
        }
    """
    printers = []

    if sys.platform == "win32":
        try:
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-Printer | Where-Object { $_.PrinterStatus -ne 'Offline' } | Select-Object -ExpandProperty Name",
                ],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if res.returncode == 0:
                printers = [line.strip() for line in res.stdout.splitlines() if line.strip()]
                if printers:
                    return {
                        "connected": True,
                        "printer_name": printers[0],
                        "method": "windows",
                        "device": "",
                        "printers": printers,
                    }
        except Exception:
            pass
        return {
            "connected": False,
            "printer_name": "",
            "method": "none",
            "device": "",
            "printers": [],
        }

    # Check direct Linux USB thermal receipt printer devices (/dev/usb/lp*)
    usb_devices = sorted(glob.glob("/dev/usb/lp*"))
    if usb_devices:
        dev = usb_devices[0]
        return {
            "connected": True,
            "printer_name": f"USB Printer ({os.path.basename(dev)})",
            "method": "usb",
            "device": dev,
            "printers": [os.path.basename(d) for d in usb_devices],
        }

    # Check CUPS printers via lpstat (Linux / macOS)
    lpstat = shutil.which("lpstat")
    if lpstat:
        default_printer = ""
        try:
            d_res = subprocess.run([lpstat, "-d"], capture_output=True, text=True, timeout=2)
            if d_res.returncode == 0 and ":" in d_res.stdout:
                default_printer = d_res.stdout.split(":", 1)[1].strip()
        except Exception:
            pass

        try:
            p_res = subprocess.run([lpstat, "-p"], capture_output=True, text=True, timeout=2)
            if p_res.returncode == 0:
                for line in p_res.stdout.splitlines():
                    stripped = line.strip()
                    if not stripped.startswith("printer "):
                        continue
                    lower = stripped.lower()
                    if "disabled" in lower or "offline" in lower:
                        continue
                    parts = stripped.split()
                    if len(parts) >= 2:
                        printers.append(parts[1])
        except Exception:
            pass

        if printers:
            chosen = default_printer if default_printer in printers else printers[0]
            return {
                "connected": True,
                "printer_name": chosen,
                "method": "cups",
                "device": "",
                "printers": printers,
            }

    return {
        "connected": False,
        "printer_name": "",
        "method": "none",
        "device": "",
        "printers": [],
    }


def format_receipt_text(
    invoice_number,
    receipt_id,
    timestamp_str,
    items,
    total_amount,
    total_units,
    customer_name="Walk-in Customer",
    customer_phone="",
    cashier_name="",
    subtotal_amount=None,
    discount_amount=None,
    width=42,
):
    """Build a crisp plain-text thermal receipt (80mm / 42-column)."""
    sep = "-" * width
    dbl = "=" * width

    def center(text):
        return text[:width].center(width)

    def lr(left, right):
        space = max(1, width - len(left) - len(right))
        return f"{left}{' ' * space}{right}"

    lines = [
        dbl,
        center("TIME MEDICAL"),
        center("Medical Supply & Care"),
        dbl,
        lr("Invoice:", str(invoice_number)),
    ]
    if receipt_id and receipt_id != invoice_number:
        lines.append(lr("Receipt:", str(receipt_id)))
    lines.append(lr("Date:", str(timestamp_str)))
    if cashier_name:
        lines.append(lr("Served By:", str(cashier_name)))
    if customer_name:
        lines.append(lr("Customer:", str(customer_name)[: width - 11]))
    if customer_phone:
        lines.append(lr("Phone:", str(customer_phone)[: width - 8]))

    lines.append(sep)
    lines.append(lr("ITEM  (QTY x PRICE)", "AMOUNT"))
    lines.append(sep)

    for row in items:
        name = str(row["name"])
        qty = int(row["quantity"])
        unit_price = Decimal(str(row["unit_price"]))
        line_total = Decimal(str(row["total_price"]))
        line_disc = Decimal(str(row.get("discount_amount") or 0))

        lines.append(name[:width])
        detail = f"  {qty} x {unit_price:.2f}"
        if line_disc > 0:
            detail += f" (-{line_disc:.2f})"
        amt = f"{line_total:.2f}"
        lines.append(lr(detail, amt))

    lines.append(sep)
    lines.append(lr("Total Items:", str(len(items))))
    lines.append(lr("Total Units:", str(total_units)))
    disc_val = Decimal(str(discount_amount or 0))
    if disc_val > 0 and subtotal_amount is not None:
        lines.append(lr("Subtotal:", f"{Decimal(str(subtotal_amount)):.2f}"))
        lines.append(lr("Discount:", f"-{disc_val:.2f}"))
    lines.append(dbl)
    lines.append(lr("GRAND TOTAL:", f"{Decimal(str(total_amount)):.2f}"))
    lines.append(dbl)
    lines.append("")
    lines.append(center("Thank you for visiting Time Medical!"))
    lines.append(center("Get well soon."))
    lines.append(sep)
    policy = "For the safety of our valued customer, items without seal, i.e nasal spray, mouth wash and throat spray are not returnable or adjustable."
    for start in range(0, len(policy), width):
        lines.append(policy[start:start + width])
    lines.append("")
    return "\n".join(lines) + "\n"


def send_receipt_to_printer(receipt_text, printer_info=None):
    """Send plain-text receipt to a connected local printer if available.

    Never raises on print failure; returns a status dict instead.
    """
    info = printer_info if printer_info is not None else detect_connected_printer()
    if not info.get("connected"):
        return {
            "printed": False,
            "printer_name": "",
            "method": "none",
            "reason": "No local printer connected.",
        }

    method = info.get("method", "none")
    printer_name = info.get("printer_name", "")

    if method == "usb":
        device = info.get("device", "")
        try:
            with open(device, "wb") as handle:
                handle.write(b"\x1b@")
                handle.write(receipt_text.encode("utf-8", errors="replace").rstrip(b"\n"))
                handle.write(b"\x1b\x64\x03\x1dV\x00")
            return {
                "printed": True,
                "printer_name": printer_name,
                "method": "usb",
                "reason": "",
            }
        except Exception as exc:
            return {
                "printed": False,
                "printer_name": printer_name,
                "method": "usb",
                "reason": str(exc),
            }

    if method == "cups":
        lp_bin = shutil.which("lp")
        if not lp_bin:
            return {
                "printed": False,
                "printer_name": printer_name,
                "method": "cups",
                "reason": "'lp' command not found.",
            }
        temp_path = None
        try:
            fd, temp_path = tempfile.mkstemp(prefix="times-medical-receipt-", suffix=".bin")
            with os.fdopen(fd, "wb") as handle:
                handle.write(b"\x1b@")
                handle.write(receipt_text.encode("utf-8", errors="replace").rstrip(b"\n"))
                handle.write(b"\x1b\x64\x03\x1dV\x00")

            cmd = [lp_bin]
            if printer_name:
                cmd.extend(["-d", printer_name])
            cmd.extend(["-o", "raw", temp_path])
            res = subprocess.run(
                cmd,
                capture_output=True,
                timeout=3,
            )
            if res.returncode == 0:
                return {
                    "printed": True,
                    "printer_name": printer_name,
                    "method": "cups",
                    "reason": "",
                }
            return {
                "printed": False,
                "printer_name": printer_name,
                "method": "cups",
                "reason": res.stderr.strip() or "Printer command failed.",
            }
        except Exception as exc:
            return {
                "printed": False,
                "printer_name": printer_name,
                "method": "cups",
                "reason": str(exc),
            }
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

    return {
        "printed": False,
        "printer_name": printer_name,
        "method": method,
        "reason": "Direct OS print not supported on this platform; use browser print.",
    }
