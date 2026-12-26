import difflib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import uuid
import zipfile
from django.conf import settings
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from pathlib import PurePosixPath
from urllib.parse import urlencode
from django.shortcuts import render, redirect, get_object_or_404
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.db import connections, transaction
from django.utils import timezone
from .models import User, Item, Batch, Invoice, Sale, SaleReturn
from .printer import (
    detect_connected_printer,
    format_receipt_text,
    send_receipt_to_printer,
)
from .scanner import (
    detect_2d_scanner_hardware,
    gtin_variants,
    normalize_gtin,
    parse_scan_code,
)


MONTH_NAMES = [
    "", "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def _month_label(year, month):
    return f"{MONTH_NAMES[month]} {year}"


def _parse_year_month(value):
    """Parse 'YYYY-MM' into (int(year), int(month)) or return None."""
    if not value:
        return None
    parts = value.strip().split("-")
    if len(parts) != 2:
        return None
    try:
        year, month = int(parts[0]), int(parts[1])
        if 1 <= month <= 12:
            return (year, month)
    except ValueError:
        return None
    return None


def _parse_year(value):
    if not value:
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


def _replace_sqlite_database(source_path, database_path):
    """Replace a SQLite database from a file on a possibly different filesystem."""
    database_path = os.path.abspath(database_path)
    database_dir = os.path.dirname(database_path)
    os.makedirs(database_dir, exist_ok=True)

    connection = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
    try:
        quick_check = connection.execute("PRAGMA quick_check").fetchone()
        if not quick_check or quick_check[0] != "ok":
            raise ValueError("The uploaded database failed SQLite integrity validation.")
    finally:
        connection.close()

    fd, replacement_path = tempfile.mkstemp(
        prefix=f".{os.path.basename(database_path)}.restore-",
        suffix=".tmp",
        dir=database_dir,
    )
    os.close(fd)

    rollback_path = None
    try:
        shutil.copyfile(source_path, replacement_path)
        if os.path.exists(database_path):
            fd, rollback_path = tempfile.mkstemp(
                prefix=f".{os.path.basename(database_path)}.rollback-",
                suffix=".tmp",
                dir=database_dir,
            )
            os.close(fd)
            shutil.copyfile(database_path, rollback_path)

        connections.close_all()
        os.replace(replacement_path, database_path)
        replacement_path = None
    except Exception:
        if rollback_path and os.path.exists(rollback_path) and os.path.exists(database_path):
            os.replace(rollback_path, database_path)
            rollback_path = None
        raise
    finally:
        if replacement_path and os.path.exists(replacement_path):
            os.unlink(replacement_path)
        if rollback_path and os.path.exists(rollback_path):
            os.unlink(rollback_path)


def _safe_next_url(request, candidate):
    """Return an internal redirect target, or None if it is unsafe."""
    if not candidate:
        return None
    if url_has_allowed_host_and_scheme(
        url=candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return None


def admin_required(view_func):
    """Decorator ensuring that only Admin users can access the view."""
    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            messages.info(request, "Please log in to continue.")
            login_url = reverse('login')
            return redirect(f"{login_url}?{urlencode({'next': request.get_full_path()})}")
        if not request.user.is_admin_user:
            messages.error(request, "Access restricted: Administrator privileges required.")
            return redirect('home')
        return view_func(request, *args, **kwargs)
    return _wrapped_view


def login_view(request):
    next_url = _safe_next_url(
        request,
        request.POST.get('next') or request.GET.get('next'),
    )
    if request.user.is_authenticated:
        return redirect(next_url or 'home')

    # Seed demo users if they don't exist
    if not User.objects.filter(username='admin').exists():
        User.objects.create_user(username='admin', password='admin123', is_admin=True, is_staff=True, is_superuser=True)
    if not User.objects.filter(username='clerk').exists():
        User.objects.create_user(username='clerk', password='clerk123', is_admin=False, is_staff=False, is_superuser=False)

    if request.method == 'POST':
        demo_role = request.POST.get('demo_role')
        if demo_role == 'admin':
            user = authenticate(request, username='admin', password='admin123')
            if user:
                login(request, user)
                messages.success(request, f"Logged in as Administrator ({user.username}).")
                return redirect(next_url or 'home')
        elif demo_role == 'clerk':
            user = authenticate(request, username='clerk', password='clerk123')
            if user:
                login(request, user)
                messages.success(request, f"Logged in as Clerk / Salesman ({user.username}).")
                return redirect(next_url or 'home')

        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()
        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            role_label = "Administrator" if user.is_admin_user else "Clerk / Salesman"
            messages.success(request, f"Welcome back, {user.username}! Logged in as {role_label}.")
            return redirect(next_url or 'home')
        else:
            messages.error(request, "Invalid username or password.")

    return render(request, 'store/login.html', {'next': next_url})


def logout_view(request):
    logout(request)
    messages.info(request, "You have been logged out.")
    return redirect('login')


@login_required
def home(request):
    if request.method == 'POST':
        cart_json = request.POST.get('cart_items', '').strip()
        requested_entries = []

        if cart_json:
            try:
                parsed = json.loads(cart_json)
                if not isinstance(parsed, list) or len(parsed) == 0:
                    messages.error(request, "Your checkout cart is empty. Please add at least one item.")
                    return redirect('home')
                for entry in parsed:
                    if not isinstance(entry, dict):
                        messages.error(request, "Invalid cart data submitted.")
                        return redirect('home')
                    requested_entries.append({
                        'item_id': entry.get('item_id'),
                        'quantity': entry.get('quantity'),
                        'batch_id': entry.get('batch_id') or None,
                        'discount_percent': entry.get('discount_percent', 0),
                    })
            except (ValueError, TypeError):
                messages.error(request, "Could not read checkout cart data. Please try again.")
                return redirect('home')
        else:
            # Backward-compatible single-item submission
            item_id = request.POST.get('item_id')
            quantity_to_sell = request.POST.get('quantity')
            if not item_id or not quantity_to_sell:
                messages.error(request, "Please select an item and enter a quantity to sell.")
                return redirect('home')
            requested_entries.append({
                'item_id': item_id,
                'quantity': quantity_to_sell,
                'batch_id': request.POST.get('batch_id') or None,
                'discount_percent': request.POST.get('discount_percent', 0),
            })

        # Parse overall bill discount
        bill_discount_type = request.POST.get('bill_discount_type', 'none').strip().lower()
        if bill_discount_type not in ('none', 'percent', 'fixed'):
            bill_discount_type = 'none'
        raw_bill_disc = request.POST.get('bill_discount_value', '0').strip() or '0'
        try:
            bill_discount_value = Decimal(raw_bill_disc)
            if bill_discount_value < 0:
                messages.error(request, "Discount cannot be negative.")
                return redirect('home')
            if bill_discount_type == 'percent' and bill_discount_value > Decimal('100'):
                messages.error(request, "Percentage discount cannot exceed 100%.")
                return redirect('home')
        except (InvalidOperation, ValueError):
            messages.error(request, "Please enter a valid discount value.")
            return redirect('home')

        # Validate & consolidate quantities per (item_id, batch_id) while preserving order
        consolidated = {}
        entry_order = []
        item_ids_needed = set()
        for entry in requested_entries:
            raw_item_id = entry.get('item_id')
            raw_qty = entry.get('quantity')
            raw_batch_id = entry.get('batch_id')
            raw_disc_pct = entry.get('discount_percent', 0)

            if not raw_item_id or raw_qty is None or str(raw_qty).strip() == "":
                messages.error(request, "Please select an item and enter a valid quantity.")
                return redirect('home')
            try:
                parsed_item_id = int(raw_item_id)
                qty = int(raw_qty)
                if qty <= 0:
                    messages.error(request, "Quantity to sell must be greater than zero.")
                    return redirect('home')
            except (ValueError, TypeError):
                messages.error(request, "Please enter a valid quantity.")
                return redirect('home')

            parsed_batch_id = None
            if raw_batch_id is not None and str(raw_batch_id).strip() != "":
                try:
                    parsed_batch_id = int(raw_batch_id)
                except (ValueError, TypeError):
                    parsed_batch_id = None

            try:
                disc_pct = Decimal(str(raw_disc_pct if raw_disc_pct not in (None, "") else 0))
                if disc_pct < 0 or disc_pct > Decimal('100'):
                    messages.error(request, "Item discount percentage must be between 0 and 100.")
                    return redirect('home')
            except (InvalidOperation, ValueError):
                messages.error(request, "Invalid item discount value.")
                return redirect('home')

            key = (parsed_item_id, parsed_batch_id)
            item_ids_needed.add(parsed_item_id)
            if key not in consolidated:
                consolidated[key] = {'quantity': 0, 'discount_percent': disc_pct}
                entry_order.append(key)
            consolidated[key]['quantity'] += qty
            consolidated[key]['discount_percent'] = disc_pct

        today = date.today()

        with transaction.atomic():
            # Fetch and validate all items before mutating any stock
            items_by_id = {
                item.id: item
                for item in Item.objects.filter(id__in=item_ids_needed, is_archived=False)
            }

            missing_ids = [iid for iid in item_ids_needed if iid not in items_by_id]
            if missing_ids:
                messages.error(request, "One or more selected medicines are no longer available in active inventory.")
                return redirect('home')

            # Aggregate total requested quantity per item for stock validation
            total_qty_per_item = defaultdict(int)
            for (iid, _), info in consolidated.items():
                total_qty_per_item[iid] += info['quantity']

            validation_errors = []
            valid_batches_by_item = {}
            expired_qty_by_item = {}

            for iid, total_needed in total_qty_per_item.items():
                item = items_by_id[iid]
                valid_batches = list(
                    item.batches.filter(
                        is_archived=False,
                        quantity__gt=0,
                        expiry_date__gte=today,
                    ).order_by('expiry_date')
                )
                unexpired_quantity = sum(batch.quantity for batch in valid_batches)

                expired_batches = item.batches.filter(
                    is_archived=False,
                    quantity__gt=0,
                    expiry_date__lt=today,
                )
                expired_quantity = sum(batch.quantity for batch in expired_batches)

                if total_needed > unexpired_quantity:
                    if expired_quantity > 0:
                        validation_errors.append(
                            f"Blocked sale: '{item.name}' has {expired_quantity} expired unit(s) skipped. "
                            f"Only {unexpired_quantity} unexpired unit(s) available in stock (requested {total_needed})."
                        )
                    else:
                        validation_errors.append(
                            f"Insufficient stock for '{item.name}'. Available: {unexpired_quantity}, Requested: {total_needed}."
                        )
                else:
                    valid_batches_by_item[iid] = valid_batches
                    expired_qty_by_item[iid] = expired_quantity

            if validation_errors:
                for err in validation_errors:
                    messages.error(request, err)
                return redirect('home')

            # Pre-compute line subtotals & item-level discounts, then bill-level discount
            plan_lines = []
            gross_subtotal = Decimal("0.00")
            after_item_disc_total = Decimal("0.00")

            for (iid, preferred_batch_id) in entry_order:
                item = items_by_id[iid]
                qty_needed = consolidated[(iid, preferred_batch_id)]['quantity']
                disc_pct = consolidated[(iid, preferred_batch_id)]['discount_percent']

                line_subtotal = (item.selling_price * qty_needed).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                item_disc_amt = (line_subtotal * disc_pct / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if item_disc_amt > line_subtotal:
                    item_disc_amt = line_subtotal
                line_after_item_disc = line_subtotal - item_disc_amt

                gross_subtotal += line_subtotal
                after_item_disc_total += line_after_item_disc
                plan_lines.append({
                    'item': item,
                    'qty': qty_needed,
                    'preferred_batch_id': preferred_batch_id,
                    'disc_pct': disc_pct,
                    'subtotal': line_subtotal,
                    'item_disc_amt': item_disc_amt,
                    'after_item_disc': line_after_item_disc,
                    'expired_qty': expired_qty_by_item[iid],
                })

            # Apply overall bill discount (proportional across lines so totals stay exact)
            if bill_discount_type == 'percent' and bill_discount_value > 0:
                bill_disc_total = (after_item_disc_total * bill_discount_value / Decimal("100")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
            elif bill_discount_type == 'fixed' and bill_discount_value > 0:
                bill_disc_total = min(bill_discount_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), after_item_disc_total)
            else:
                bill_disc_total = Decimal("0.00")

            remaining_bill_disc = bill_disc_total
            for idx, line in enumerate(plan_lines):
                if bill_disc_total > 0 and after_item_disc_total > 0:
                    if idx == len(plan_lines) - 1:
                        share = remaining_bill_disc
                    else:
                        share = (bill_disc_total * line['after_item_disc'] / after_item_disc_total).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )
                        share = min(share, remaining_bill_disc)
                        remaining_bill_disc -= share
                else:
                    share = Decimal("0.00")

                line['total_disc_amt'] = line['item_disc_amt'] + share
                line['final_total'] = max(Decimal("0.00"), line['subtotal'] - line['total_disc_amt'])
                line['final_profit'] = line['final_total'] - (line['item'].cost_price * line['qty'])

            # Execute deductions (scanned batch first if valid, then FEFO) & create Invoice + Sale rows
            now_local = timezone.localtime()
            short_code = uuid.uuid4().hex[:4].upper()
            stamp = now_local.strftime('%Y%m%d%H%M%S')
            receipt_id = f"TXN-{stamp}-{short_code}"
            invoice_number = f"INV-{stamp}-{short_code}"

            customer_name = request.POST.get('customer_name', '').strip() or "Walk-in Customer"
            customer_phone = request.POST.get('customer_phone', '').strip()
            auto_print_pref = request.POST.get('auto_print_receipt', '1') != '0'

            grand_total = sum((l['final_total'] for l in plan_lines), Decimal("0.00"))
            grand_profit = sum((l['final_profit'] for l in plan_lines), Decimal("0.00"))
            total_discount = sum((l['total_disc_amt'] for l in plan_lines), Decimal("0.00"))
            total_units = sum(l['qty'] for l in plan_lines)
            expired_notes = []

            invoice = Invoice.objects.create(
                invoice_number=invoice_number,
                receipt_id=receipt_id,
                customer_name=customer_name,
                customer_phone=customer_phone,
                subtotal_amount=gross_subtotal,
                discount_type=bill_discount_type if bill_disc_total > 0 else ("item" if total_discount > 0 else "none"),
                discount_value=bill_discount_value if bill_disc_total > 0 else Decimal("0.00"),
                discount_amount=total_discount,
                total_amount=grand_total,
                total_profit=grand_profit,
                total_units=total_units,
                sold_by=request.user,
            )

            receipt_rows = []
            for line in plan_lines:
                item = line['item']
                qty_needed = line['qty']
                preferred_batch_id = line['preferred_batch_id']
                batches_pool = valid_batches_by_item[item.id]

                # Prioritize scanned batch if unexpired and available, then FEFO
                if preferred_batch_id:
                    ordered_batches = sorted(
                        batches_pool,
                        key=lambda b: (0 if b.id == preferred_batch_id else 1, b.expiry_date),
                    )
                else:
                    ordered_batches = batches_pool

                remaining = qty_needed
                used_batches = []
                for batch in ordered_batches:
                    if batch.quantity <= 0:
                        continue
                    if batch.quantity <= remaining:
                        remaining -= batch.quantity
                        batch.quantity = 0
                        batch.save()
                        used_batches.append(batch)
                    else:
                        batch.quantity -= remaining
                        batch.save()
                        used_batches.append(batch)
                        remaining = 0
                        break

                primary_batch = used_batches[0] if used_batches else None
                batch_labels = ", ".join(b.display_batch_number for b in used_batches)

                Sale.objects.create(
                    invoice=invoice,
                    receipt_id=receipt_id,
                    item=item,
                    item_name=item.name,
                    gtin=item.gtin,
                    batch=primary_batch,
                    batch_number=batch_labels[:64],
                    quantity=qty_needed,
                    cost_price=item.cost_price,
                    selling_price=item.selling_price,
                    subtotal=line['subtotal'],
                    discount_percent=line['disc_pct'],
                    discount_amount=line['total_disc_amt'],
                    total_price=line['final_total'],
                    profit=line['final_profit'],
                    sold_by=request.user,
                )
                receipt_rows.append({
                    'name': item.name,
                    'batch_number': batch_labels,
                    'quantity': qty_needed,
                    'unit_price': item.selling_price,
                    'discount_amount': line['total_disc_amt'],
                    'total_price': line['final_total'],
                })
                if line['expired_qty'] > 0 and item.name not in [n.split(":")[0] for n in expired_notes]:
                    expired_notes.append(f"{item.name}: {line['expired_qty']} expired")

        # Check if a local printer is connected; if so, generate and send the receipt automatically
        printer_status = detect_connected_printer()
        receipt_note = ""
        if printer_status.get("connected") and auto_print_pref:
            receipt_text = format_receipt_text(
                invoice_number=invoice.invoice_number,
                receipt_id=invoice.receipt_id,
                timestamp_str=now_local.strftime("%b %d, %Y %I:%M %p"),
                items=receipt_rows,
                total_amount=grand_total,
                total_units=total_units,
                customer_name=customer_name,
                customer_phone=customer_phone,
                cashier_name=request.user.username,
                subtotal_amount=gross_subtotal,
                discount_amount=total_discount,
            )
            print_result = send_receipt_to_printer(receipt_text, printer_info=printer_status)
            invoice.receipt_generated = True
            invoice.printer_name = printer_status.get("printer_name", "")
            invoice.save(update_fields=["receipt_generated", "printer_name"])
            if print_result.get("printed"):
                receipt_note = f" Receipt generated and sent to printer '{invoice.printer_name}'."
            else:
                receipt_note = f" Receipt generated for printer '{invoice.printer_name}' (ready to print)."

        disc_note = f" (Discount: -{total_discount:.2f})" if total_discount > 0 else ""
        if len(plan_lines) == 1:
            sold_line = plan_lines[0]
            msg = (
                f"Successfully sold {sold_line['qty']} unit(s) of '{sold_line['item'].name}' "
                f"for {grand_total:.2f}{disc_note}! Invoice {invoice.invoice_number} created."
            )
            if sold_line['expired_qty'] > 0:
                msg += f" Note: {sold_line['expired_qty']} expired unit(s) remain on shelf and should be disposed."
        else:
            msg = (
                f"Checkout complete ({receipt_id}): Sold {len(plan_lines)} items "
                f"({total_units} total units) for {grand_total:.2f}{disc_note}! Invoice {invoice.invoice_number} created."
            )
            if expired_notes:
                msg += f" Expired stock on shelf: {', '.join(expired_notes)}."

        msg += receipt_note
        messages.success(request, msg)
        return redirect('invoice_detail', key=invoice.invoice_number)

    items = Item.objects.filter(is_archived=False).prefetch_related('batches')
    printer_status = detect_connected_printer()
    scanner_status = detect_2d_scanner_hardware()
    return render(request, 'store/home.html', {
        'items': items,
        'printer_status': printer_status,
        'scanner_status': scanner_status,
    })


@admin_required
def new(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        gtin = normalize_gtin(request.POST.get('gtin', ''))
        description = request.POST.get('description', '').strip()
        cost_price = request.POST.get('cost_price') or 0
        selling_price = request.POST.get('sale_price') or request.POST.get('selling_price') or 0
        quantity = request.POST.get('quantity')
        expiry_date = request.POST.get('expiry_date')
        batch_number = (
            request.POST.get('batch_number')
            or request.POST.get('batch-number')
            or ''
        ).strip()

        if not name:
            messages.error(request, "Item name is required.")
            return redirect('new')

        item = Item.objects.create(
            name=name,
            gtin=gtin,
            description=description,
            cost_price=cost_price,
            selling_price=selling_price,
        )

        qty = 0
        if quantity:
            try:
                qty = int(quantity)
            except ValueError:
                qty = 0

        if expiry_date and qty > 0:
            Batch.objects.create(
                item=item,
                batch_number=batch_number,
                quantity=qty,
                initial_quantity=qty,
                expiry_date=expiry_date
            )

        messages.success(request, f"Item '{item.name}' created successfully!")
        return redirect('inventory')

    return render(request, 'store/new.html', {
        'scanner_status': detect_2d_scanner_hardware(),
    })


@admin_required
def add(request):
    if request.method == 'POST':
        item_id = request.POST.get('item_id')
        quantity = request.POST.get('quantity')
        expiry_date = request.POST.get('expiry_date')
        batch_number = (
            request.POST.get('batch_number')
            or request.POST.get('batch-number')
            or ''
        ).strip()

        if not item_id or not quantity or not expiry_date:
            messages.error(request, "Please fill in all required fields.")
            return redirect('add')

        try:
            qty = int(quantity)
            if qty <= 0:
                messages.error(request, "Batch quantity must be greater than zero.")
                return redirect('add')
        except ValueError:
            messages.error(request, "Please enter a valid batch quantity.")
            return redirect('add')

        item = get_object_or_404(Item, id=item_id, is_archived=False)
        batch = Batch.objects.create(
            item=item,
            batch_number=batch_number,
            quantity=qty,
            initial_quantity=qty,
            expiry_date=expiry_date
        )

        messages.success(request, f"Batch '{batch.display_batch_number}' ({qty} units) added for '{item.name}'!")
        return redirect('inventory')

    items = Item.objects.filter(is_archived=False)
    return render(request, 'store/add.html', {
        'items': items,
        'scanner_status': detect_2d_scanner_hardware(),
    })


@admin_required
def edit_batch_number(request, batch_id):
    if request.method == 'POST':
        batch = get_object_or_404(Batch, id=batch_id, is_archived=False)
        new_bn = (
            request.POST.get('batch_number')
            or request.POST.get('batch-number')
            or ''
        ).strip()
        if new_bn:
            batch.batch_number = new_bn
            batch.save(update_fields=['batch_number'])
            messages.success(request, f"Updated batch #{batch.id} number to '{new_bn}'.")
        else:
            messages.error(request, "Batch number cannot be empty.")
    return redirect('inventory')


@login_required
def history(request):
    all_sales = list(
        Sale.objects.select_related('invoice', 'sold_by', 'item')
        .prefetch_related('returns')
        .all()
        .order_by('-timestamp')
    )
    all_returns = list(
        SaleReturn.objects.select_related('invoice', 'sale', 'processed_by')
        .all()
        .order_by('-timestamp')
    )
    today = timezone.localdate()

    # Period summary buckets
    today_sales = []
    this_month_sales = []
    this_year_sales = []

    monthly_map = defaultdict(lambda: {
        'sales_count': 0,
        'receipts': set(),
        'units_sold': 0,
        'cost_total': Decimal("0.00"),
        'cash_total': Decimal("0.00"),
        'profit_total': Decimal("0.00"),
        'discount_total': Decimal("0.00"),
        'refund_total': Decimal("0.00"),
        'profit_reversed': Decimal("0.00"),
        'returned_units': 0,
    })
    annual_map = defaultdict(lambda: {
        'sales_count': 0,
        'receipts': set(),
        'units_sold': 0,
        'cost_total': Decimal("0.00"),
        'cash_total': Decimal("0.00"),
        'profit_total': Decimal("0.00"),
        'discount_total': Decimal("0.00"),
        'refund_total': Decimal("0.00"),
        'profit_reversed': Decimal("0.00"),
        'returned_units': 0,
        'months': set(),
    })

    for sale in all_sales:
        local_dt = timezone.localtime(sale.timestamp)
        sale_date = local_dt.date()
        ym_key = (sale_date.year, sale_date.month)
        receipt_token = sale.receipt_id or f"SALE-{sale.id}"
        line_cost = sale.cost_price * sale.quantity

        if sale_date == today:
            today_sales.append(sale)
        if sale_date.year == today.year and sale_date.month == today.month:
            this_month_sales.append(sale)
        if sale_date.year == today.year:
            this_year_sales.append(sale)

        m_bucket = monthly_map[ym_key]
        m_bucket['sales_count'] += 1
        m_bucket['receipts'].add(receipt_token)
        m_bucket['units_sold'] += sale.quantity
        m_bucket['cost_total'] += line_cost
        m_bucket['cash_total'] += sale.total_price
        m_bucket['profit_total'] += sale.profit
        m_bucket['discount_total'] += sale.discount_amount

        y_bucket = annual_map[sale_date.year]
        y_bucket['sales_count'] += 1
        y_bucket['receipts'].add(receipt_token)
        y_bucket['units_sold'] += sale.quantity
        y_bucket['cost_total'] += line_cost
        y_bucket['cash_total'] += sale.total_price
        y_bucket['profit_total'] += sale.profit
        y_bucket['discount_total'] += sale.discount_amount
        y_bucket['months'].add(sale_date.month)

    today_returns = []
    this_month_returns = []
    this_year_returns = []
    for ret in all_returns:
        local_dt = timezone.localtime(ret.timestamp)
        ret_date = local_dt.date()
        ym_key = (ret_date.year, ret_date.month)

        if ret_date == today:
            today_returns.append(ret)
        if ret_date.year == today.year and ret_date.month == today.month:
            this_month_returns.append(ret)
        if ret_date.year == today.year:
            this_year_returns.append(ret)

        monthly_map[ym_key]['refund_total'] += ret.refund_amount
        monthly_map[ym_key]['profit_reversed'] += ret.profit_reversed
        monthly_map[ym_key]['returned_units'] += ret.quantity_returned

        annual_map[ret_date.year]['refund_total'] += ret.refund_amount
        annual_map[ret_date.year]['profit_reversed'] += ret.profit_reversed
        annual_map[ret_date.year]['returned_units'] += ret.quantity_returned
        annual_map[ret_date.year]['months'].add(ret_date.month)

    monthly_records = []
    for (yr, mo) in sorted(monthly_map.keys(), reverse=True):
        b = monthly_map[(yr, mo)]
        net_cash = b['cash_total'] - b['refund_total']
        net_profit = b['profit_total'] - b['profit_reversed']
        margin = (net_profit / net_cash * Decimal("100")) if net_cash > 0 else Decimal("0.00")
        monthly_records.append({
            'key': f"{yr:04d}-{mo:02d}",
            'year': yr,
            'month': mo,
            'label': _month_label(yr, mo),
            'sales_count': b['sales_count'],
            'receipts_count': len(b['receipts']),
            'units_sold': b['units_sold'],
            'returned_units': b['returned_units'],
            'cost_total': f"{b['cost_total']:.2f}",
            'discount_total': f"{b['discount_total']:.2f}",
            'refund_total': f"{b['refund_total']:.2f}",
            'cash_total': f"{net_cash:.2f}",
            'profit_total': f"{net_profit:.2f}",
            'margin_pct': f"{margin:.1f}",
        })

    annual_records = []
    for yr in sorted(annual_map.keys(), reverse=True):
        b = annual_map[yr]
        net_cash = b['cash_total'] - b['refund_total']
        net_profit = b['profit_total'] - b['profit_reversed']
        margin = (net_profit / net_cash * Decimal("100")) if net_cash > 0 else Decimal("0.00")
        annual_records.append({
            'year': yr,
            'label': str(yr),
            'active_months': len(b['months']),
            'sales_count': b['sales_count'],
            'receipts_count': len(b['receipts']),
            'units_sold': b['units_sold'],
            'returned_units': b['returned_units'],
            'cost_total': f"{b['cost_total']:.2f}",
            'discount_total': f"{b['discount_total']:.2f}",
            'refund_total': f"{b['refund_total']:.2f}",
            'cash_total': f"{net_cash:.2f}",
            'profit_total': f"{net_profit:.2f}",
            'margin_pct': f"{margin:.1f}",
        })

    # Apply optional query filters to transactions list
    period_filter = request.GET.get('period', 'all').strip().lower()
    selected_month = request.GET.get('month', '').strip()
    selected_year = request.GET.get('year', '').strip()
    active_tab = request.GET.get('tab', 'transactions').strip().lower()
    if active_tab not in ('transactions', 'monthly', 'annual'):
        active_tab = 'transactions'

    parsed_ym = _parse_year_month(selected_month)
    parsed_yr = _parse_year(selected_year)

    if parsed_ym:
        yr, mo = parsed_ym
        filtered_sales = [
            s for s in all_sales
            if timezone.localtime(s.timestamp).year == yr and timezone.localtime(s.timestamp).month == mo
        ]
        active_filter_label = _month_label(yr, mo)
        period_filter = 'custom_month'
    elif parsed_yr:
        filtered_sales = [
            s for s in all_sales
            if timezone.localtime(s.timestamp).year == parsed_yr
        ]
        active_filter_label = f"Year {parsed_yr}"
        period_filter = 'custom_year'
    elif period_filter == 'today':
        filtered_sales = today_sales
        active_filter_label = "Today"
    elif period_filter == 'month':
        filtered_sales = this_month_sales
        active_filter_label = _month_label(today.year, today.month)
    elif period_filter == 'year':
        filtered_sales = this_year_sales
        active_filter_label = f"Year {today.year}"
    else:
        filtered_sales = all_sales
        active_filter_label = "All Time"
        period_filter = 'all'

    today_refunds = sum((r.refund_amount for r in today_returns), Decimal("0.00"))
    today_profit_rev = sum((r.profit_reversed for r in today_returns), Decimal("0.00"))
    today_cash_total = sum((s.total_price for s in today_sales), Decimal("0.00")) - today_refunds
    today_profit = sum((s.profit for s in today_sales), Decimal("0.00")) - today_profit_rev
    today_sales_count = len(today_sales)
    today_items_sold = sum(s.quantity for s in today_sales)

    month_refunds = sum((r.refund_amount for r in this_month_returns), Decimal("0.00"))
    month_profit_rev = sum((r.profit_reversed for r in this_month_returns), Decimal("0.00"))
    month_cash_total = sum((s.total_price for s in this_month_sales), Decimal("0.00")) - month_refunds
    month_profit = sum((s.profit for s in this_month_sales), Decimal("0.00")) - month_profit_rev
    month_sales_count = len(this_month_sales)
    month_items_sold = sum(s.quantity for s in this_month_sales)

    year_refunds = sum((r.refund_amount for r in this_year_returns), Decimal("0.00"))
    year_profit_rev = sum((r.profit_reversed for r in this_year_returns), Decimal("0.00"))
    year_cash_total = sum((s.total_price for s in this_year_sales), Decimal("0.00")) - year_refunds
    year_profit = sum((s.profit for s in this_year_sales), Decimal("0.00")) - year_profit_rev
    year_sales_count = len(this_year_sales)
    year_items_sold = sum(s.quantity for s in this_year_sales)

    all_time_refunds = sum((r.refund_amount for r in all_returns), Decimal("0.00"))
    all_time_cash = sum((s.total_price for s in all_sales), Decimal("0.00")) - all_time_refunds
    all_time_profit = sum((s.profit for s in all_sales), Decimal("0.00")) - sum((r.profit_reversed for r in all_returns), Decimal("0.00"))

    filtered_cash_total = sum((s.total_price for s in filtered_sales), Decimal("0.00"))
    filtered_profit_total = sum((s.profit for s in filtered_sales), Decimal("0.00"))
    filtered_units_total = sum(s.quantity for s in filtered_sales)

    context = {
        'sales': filtered_sales,
        'today_cash_total': f"{today_cash_total:.2f}",
        'today_profit': f"{today_profit:.2f}",
        'today_refunds': f"{today_refunds:.2f}",
        'today_sales_count': today_sales_count,
        'today_items_sold': today_items_sold,
        'month_cash_total': f"{month_cash_total:.2f}",
        'month_profit': f"{month_profit:.2f}",
        'month_refunds': f"{month_refunds:.2f}",
        'month_sales_count': month_sales_count,
        'month_items_sold': month_items_sold,
        'current_month_label': _month_label(today.year, today.month),
        'year_cash_total': f"{year_cash_total:.2f}",
        'year_profit': f"{year_profit:.2f}",
        'year_refunds': f"{year_refunds:.2f}",
        'year_sales_count': year_sales_count,
        'year_items_sold': year_items_sold,
        'current_year': today.year,
        'all_time_cash': f"{all_time_cash:.2f}",
        'all_time_profit': f"{all_time_profit:.2f}",
        'monthly_records': monthly_records,
        'annual_records': annual_records,
        'period_filter': period_filter,
        'selected_month': selected_month,
        'selected_year': selected_year,
        'active_filter_label': active_filter_label,
        'filtered_cash_total': f"{filtered_cash_total:.2f}",
        'filtered_profit_total': f"{filtered_profit_total:.2f}",
        'filtered_units_total': filtered_units_total,
        'active_tab': active_tab,
    }
    return render(request, 'store/history.html', context)


@login_required
def inventory(request):
    today = timezone.localdate()

    # All active, unarchived batches and items
    all_active_batches = list(
        Batch.objects.filter(is_archived=False, item__is_archived=False)
        .select_related('item')
        .all()
    )

    # Build monthly and annual inventory records (stocked + expiry schedule)
    monthly_inv_map = defaultdict(lambda: {
        'batches_added': 0,
        'units_stocked': 0,
        'current_units': 0,
        'stocked_cost_value': Decimal("0.00"),
        'cost_value': Decimal("0.00"),
        'selling_value': Decimal("0.00"),
        'expected_profit': Decimal("0.00"),
        'expiring_batches': 0,
        'expiring_units': 0,
    })
    annual_inv_map = defaultdict(lambda: {
        'batches_added': 0,
        'units_stocked': 0,
        'current_units': 0,
        'stocked_cost_value': Decimal("0.00"),
        'cost_value': Decimal("0.00"),
        'selling_value': Decimal("0.00"),
        'expected_profit': Decimal("0.00"),
        'expiring_batches': 0,
        'expiring_units': 0,
    })

    for b in all_active_batches:
        added_dt = timezone.localtime(b.created_at) if b.created_at else timezone.localtime()
        added_ym = (added_dt.year, added_dt.month)
        exp_ym = (b.expiry_date.year, b.expiry_date.month)

        stocked_qty = b.stocked_quantity
        stocked_cost = b.cost_price * stocked_qty
        rem_cost = b.cost_price * b.quantity
        rem_selling = b.selling_price * b.quantity
        rem_profit = b.profit * b.quantity

        # Stocked bucket (Monthly & Annual)
        m_add = monthly_inv_map[added_ym]
        m_add['batches_added'] += 1
        m_add['units_stocked'] += stocked_qty
        m_add['current_units'] += b.quantity
        m_add['stocked_cost_value'] += stocked_cost
        if not b.is_expired:
            m_add['cost_value'] += rem_cost
            m_add['selling_value'] += rem_selling
            m_add['expected_profit'] += rem_profit

        y_add = annual_inv_map[added_dt.year]
        y_add['batches_added'] += 1
        y_add['units_stocked'] += stocked_qty
        y_add['current_units'] += b.quantity
        y_add['stocked_cost_value'] += stocked_cost
        if not b.is_expired:
            y_add['cost_value'] += rem_cost
            y_add['selling_value'] += rem_selling
            y_add['expected_profit'] += rem_profit

        # Expiry schedule bucket (Monthly & Annual)
        m_exp = monthly_inv_map[exp_ym]
        m_exp['expiring_batches'] += 1
        m_exp['expiring_units'] += b.quantity

        y_exp = annual_inv_map[b.expiry_date.year]
        y_exp['expiring_batches'] += 1
        y_exp['expiring_units'] += b.quantity

    monthly_inventory_records = []
    for (yr, mo) in sorted(monthly_inv_map.keys(), reverse=True):
        rec = monthly_inv_map[(yr, mo)]
        monthly_inventory_records.append({
            'key': f"{yr:04d}-{mo:02d}",
            'year': yr,
            'month': mo,
            'label': _month_label(yr, mo),
            'batches_added': rec['batches_added'],
            'units_stocked': rec['units_stocked'],
            'current_units': rec['current_units'],
            'stocked_cost_value': f"{rec['stocked_cost_value']:.2f}",
            'cost_value': f"{rec['cost_value']:.2f}",
            'selling_value': f"{rec['selling_value']:.2f}",
            'expected_profit': f"{rec['expected_profit']:.2f}",
            'expiring_batches': rec['expiring_batches'],
            'expiring_units': rec['expiring_units'],
        })

    annual_inventory_records = []
    for yr in sorted(annual_inv_map.keys(), reverse=True):
        rec = annual_inv_map[yr]
        annual_inventory_records.append({
            'year': yr,
            'label': str(yr),
            'batches_added': rec['batches_added'],
            'units_stocked': rec['units_stocked'],
            'current_units': rec['current_units'],
            'stocked_cost_value': f"{rec['stocked_cost_value']:.2f}",
            'cost_value': f"{rec['cost_value']:.2f}",
            'selling_value': f"{rec['selling_value']:.2f}",
            'expected_profit': f"{rec['expected_profit']:.2f}",
            'expiring_batches': rec['expiring_batches'],
            'expiring_units': rec['expiring_units'],
        })

    # Optional filter for active inventory table
    selected_month = request.GET.get('month', '').strip()
    selected_year = request.GET.get('year', '').strip()
    active_tab = request.GET.get('tab', 'stock').strip().lower()
    if active_tab not in ('stock', 'monthly', 'annual'):
        active_tab = 'stock'

    parsed_ym = _parse_year_month(selected_month)
    parsed_yr = _parse_year(selected_year)

    if parsed_ym:
        yr, mo = parsed_ym
        batches = [
            b for b in all_active_batches
            if (
                (b.created_at and timezone.localtime(b.created_at).year == yr and timezone.localtime(b.created_at).month == mo)
                or (b.expiry_date.year == yr and b.expiry_date.month == mo)
            )
        ]
        active_filter_label = _month_label(yr, mo)
        unbatched_items = Item.objects.none()
    elif parsed_yr:
        batches = [
            b for b in all_active_batches
            if (
                (b.created_at and timezone.localtime(b.created_at).year == parsed_yr)
                or (b.expiry_date.year == parsed_yr)
            )
        ]
        active_filter_label = f"Year {parsed_yr}"
        unbatched_items = Item.objects.none()
    else:
        batches = all_active_batches
        active_filter_label = "All Active Stock"
        items_with_batches = {b.item_id for b in batches}
        unbatched_items = Item.objects.filter(is_archived=False).exclude(id__in=items_with_batches)

    class UnbatchedDisplay:
        def __init__(self, item):
            self.id = None
            self.item = item
            self.name = item.name
            self.gtin = item.gtin
            self.batch_number = ""
            self.display_batch_number = "No batch"
            self.amount = 0
            self.quantity = 0
            self.cost_price = item.cost_price
            self.selling_price = item.selling_price
            self.profit = item.profit
            self.expiry_date = "No batches"
            self.is_expired = False
            self.total_cost = Decimal("0.00")
            self.total_selling = Decimal("0.00")
            self.total_profit = Decimal("0.00")

    display_batches = batches + [UnbatchedDisplay(item) for item in unbatched_items]

    # Only count sellable (unexpired) stock towards expected revenue and profit
    sellable_batches = [b for b in batches if not b.is_expired]
    total_cost_price = sum((b.cost_price * b.quantity for b in sellable_batches), Decimal("0.00"))
    total_selling_price = sum((b.selling_price * b.quantity for b in sellable_batches), Decimal("0.00"))
    total_profit = sum((b.profit * b.quantity for b in sellable_batches), Decimal("0.00"))
    total_sellable_units = sum(b.quantity for b in sellable_batches)

    expired_batches = [b for b in batches if b.is_expired]
    expired_cost_loss = sum((b.cost_price * b.quantity for b in expired_batches), Decimal("0.00"))
    expired_units_count = sum(b.quantity for b in expired_batches)

    cur_m = monthly_inv_map.get((today.year, today.month), {})
    cur_y = annual_inv_map.get(today.year, {})

    context = {
        'batches': display_batches,
        'total_cost_price': f"{total_cost_price:.2f}",
        'total_selling_price': f"{total_selling_price:.2f}",
        'total_profit': f"{total_profit:.2f}",
        'total_sellable_units': total_sellable_units,
        'expired_cost_loss': f"{expired_cost_loss:.2f}",
        'expired_units_count': expired_units_count,
        'current_month_label': _month_label(today.year, today.month),
        'current_year': today.year,
        'month_stocked_units': cur_m.get('units_stocked', 0),
        'month_stocked_batches': cur_m.get('batches_added', 0),
        'month_expiring_units': cur_m.get('expiring_units', 0),
        'year_stocked_units': cur_y.get('units_stocked', 0),
        'year_stocked_batches': cur_y.get('batches_added', 0),
        'year_expiring_units': cur_y.get('expiring_units', 0),
        'monthly_inventory_records': monthly_inventory_records,
        'annual_inventory_records': annual_inventory_records,
        'selected_month': selected_month,
        'selected_year': selected_year,
        'active_filter_label': active_filter_label,
        'active_tab': active_tab,
    }
    return render(request, 'store/inventory.html', context)


# ==========================================
# ARCHIVES & DELETION VIEWS (ADMIN ONLY)
# ==========================================

@admin_required
def archive_item(request, item_id):
    item = get_object_or_404(Item, id=item_id)
    item.archive()
    messages.success(request, f"'{item.name}' and all its batches have been moved to the Archives.")
    return redirect('inventory')


@admin_required
def archive_batch(request, batch_id):
    batch = get_object_or_404(Batch, id=batch_id)
    item_name = batch.item.name
    batch.archive()
    messages.success(request, f"Batch #{batch.id} of '{item_name}' (Qty: {batch.quantity}) moved to Archives.")
    return redirect('inventory')


@admin_required
def archives(request):
    today = timezone.localdate()

    all_archived_items = list(Item.objects.filter(is_archived=True).order_by('-archived_at'))
    all_archived_batches = list(
        Batch.objects.filter(is_archived=True).select_related('item').order_by('-archived_at')
    )

    monthly_arch_map = defaultdict(lambda: {
        'items_count': 0,
        'batches_count': 0,
        'units_archived': 0,
        'cost_value': Decimal("0.00"),
        'selling_value': Decimal("0.00"),
    })
    annual_arch_map = defaultdict(lambda: {
        'items_count': 0,
        'batches_count': 0,
        'units_archived': 0,
        'cost_value': Decimal("0.00"),
        'selling_value': Decimal("0.00"),
    })

    def _effective_archive_dt(obj):
        ts = obj.archived_at or obj.created_at or timezone.now()
        return timezone.localtime(ts)

    for item in all_archived_items:
        dt = _effective_archive_dt(item)
        ym = (dt.year, dt.month)
        monthly_arch_map[ym]['items_count'] += 1
        annual_arch_map[dt.year]['items_count'] += 1

    for batch in all_archived_batches:
        dt = _effective_archive_dt(batch)
        ym = (dt.year, dt.month)
        b_cost = batch.cost_price * batch.quantity
        b_sell = batch.selling_price * batch.quantity

        m_b = monthly_arch_map[ym]
        m_b['batches_count'] += 1
        m_b['units_archived'] += batch.quantity
        m_b['cost_value'] += b_cost
        m_b['selling_value'] += b_sell

        y_b = annual_arch_map[dt.year]
        y_b['batches_count'] += 1
        y_b['units_archived'] += batch.quantity
        y_b['cost_value'] += b_cost
        y_b['selling_value'] += b_sell

    monthly_archive_records = []
    for (yr, mo) in sorted(monthly_arch_map.keys(), reverse=True):
        rec = monthly_arch_map[(yr, mo)]
        monthly_archive_records.append({
            'key': f"{yr:04d}-{mo:02d}",
            'year': yr,
            'month': mo,
            'label': _month_label(yr, mo),
            'items_count': rec['items_count'],
            'batches_count': rec['batches_count'],
            'units_archived': rec['units_archived'],
            'cost_value': f"{rec['cost_value']:.2f}",
            'selling_value': f"{rec['selling_value']:.2f}",
        })

    annual_archive_records = []
    for yr in sorted(annual_arch_map.keys(), reverse=True):
        rec = annual_arch_map[yr]
        annual_archive_records.append({
            'year': yr,
            'label': str(yr),
            'items_count': rec['items_count'],
            'batches_count': rec['batches_count'],
            'units_archived': rec['units_archived'],
            'cost_value': f"{rec['cost_value']:.2f}",
            'selling_value': f"{rec['selling_value']:.2f}",
        })

    # Optional query filters for vault lists
    selected_month = request.GET.get('month', '').strip()
    selected_year = request.GET.get('year', '').strip()
    active_tab = request.GET.get('tab', 'vault').strip().lower()
    if active_tab not in ('vault', 'monthly', 'annual'):
        active_tab = 'vault'

    parsed_ym = _parse_year_month(selected_month)
    parsed_yr = _parse_year(selected_year)

    if parsed_ym:
        yr, mo = parsed_ym
        archived_items = [
            i for i in all_archived_items
            if _effective_archive_dt(i).year == yr and _effective_archive_dt(i).month == mo
        ]
        archived_batches = [
            b for b in all_archived_batches
            if _effective_archive_dt(b).year == yr and _effective_archive_dt(b).month == mo
        ]
        active_filter_label = _month_label(yr, mo)
    elif parsed_yr:
        archived_items = [i for i in all_archived_items if _effective_archive_dt(i).year == parsed_yr]
        archived_batches = [b for b in all_archived_batches if _effective_archive_dt(b).year == parsed_yr]
        active_filter_label = f"Year {parsed_yr}"
    else:
        archived_items = all_archived_items
        archived_batches = all_archived_batches
        active_filter_label = "All Time"

    cur_m = monthly_arch_map.get((today.year, today.month), {})
    cur_y = annual_arch_map.get(today.year, {})
    all_units_archived = sum(b.quantity for b in all_archived_batches)
    all_cost_archived = sum((b.cost_price * b.quantity for b in all_archived_batches), Decimal("0.00"))

    context = {
        'archived_items': archived_items,
        'archived_batches': archived_batches,
        'archived_items_count': len(archived_items),
        'archived_batches_count': len(archived_batches),
        'current_month_label': _month_label(today.year, today.month),
        'current_year': today.year,
        'month_archived_items': cur_m.get('items_count', 0),
        'month_archived_batches': cur_m.get('batches_count', 0),
        'month_archived_units': cur_m.get('units_archived', 0),
        'month_archived_cost': f"{cur_m.get('cost_value', Decimal('0.00')):.2f}",
        'year_archived_items': cur_y.get('items_count', 0),
        'year_archived_batches': cur_y.get('batches_count', 0),
        'year_archived_units': cur_y.get('units_archived', 0),
        'year_archived_cost': f"{cur_y.get('cost_value', Decimal('0.00')):.2f}",
        'all_archived_items_total': len(all_archived_items),
        'all_archived_batches_total': len(all_archived_batches),
        'all_units_archived': all_units_archived,
        'all_cost_archived': f"{all_cost_archived:.2f}",
        'monthly_archive_records': monthly_archive_records,
        'annual_archive_records': annual_archive_records,
        'selected_month': selected_month,
        'selected_year': selected_year,
        'active_filter_label': active_filter_label,
        'active_tab': active_tab,
    }
    return render(request, 'store/archives.html', context)


@admin_required
def restore_item(request, item_id):
    item = get_object_or_404(Item, id=item_id, is_archived=True)
    item.restore()
    messages.success(request, f"'{item.name}' and its batches have been restored to active inventory!")
    return redirect('archives')


@admin_required
def restore_batch(request, batch_id):
    batch = get_object_or_404(Batch, id=batch_id, is_archived=True)
    batch.restore()
    messages.success(request, f"Batch #{batch.id} of '{batch.item.name}' restored to active inventory!")
    return redirect('archives')


@admin_required
def delete_item_permanent(request, item_id):
    item = get_object_or_404(Item, id=item_id, is_archived=True)
    name = item.name
    item.delete()
    messages.success(request, f"'{name}' has been permanently deleted.")
    return redirect('archives')


@admin_required
def delete_batch_permanent(request, batch_id):
    batch = get_object_or_404(Batch, id=batch_id, is_archived=True)
    item_name = batch.item.name
    batch_id_num = batch.id
    batch.delete()
    messages.success(request, f"Batch #{batch_id_num} of '{item_name}' permanently deleted.")
    return redirect('archives')


# ==========================================
# INVOICE & THERMAL RECEIPT VIEWS
# ==========================================

def _resolve_invoice_data(key):
    """Resolve an Invoice or legacy Sale group by invoice_number, receipt_id, or 'SALE-<id>'."""
    invoice = (
        Invoice.objects.select_related('sold_by')
        .prefetch_related('returns')
        .filter(invoice_number=key)
        .first()
    )
    if not invoice:
        invoice = (
            Invoice.objects.select_related('sold_by')
            .prefetch_related('returns')
            .filter(receipt_id=key)
            .first()
        )

    if invoice:
        sales = list(invoice.sales.select_related('item', 'batch', 'sold_by').prefetch_related('returns').order_by('id'))
        if not sales and invoice.receipt_id:
            sales = list(Sale.objects.filter(receipt_id=invoice.receipt_id).select_related('item', 'batch', 'sold_by').prefetch_related('returns').order_by('id'))
        invoice_number = invoice.invoice_number
        receipt_id = invoice.receipt_id or invoice.invoice_number
        customer_name = invoice.customer_name or "Walk-in Customer"
        customer_phone = invoice.customer_phone or ""
        created_at = invoice.created_at
        sold_by = invoice.sold_by
        subtotal_amount = invoice.subtotal_amount if invoice.subtotal_amount > 0 else invoice.total_amount
        discount_type = invoice.discount_type
        discount_value = invoice.discount_value
        discount_amount = invoice.discount_amount
        total_amount = invoice.total_amount
        total_profit = invoice.total_profit
        total_units = invoice.total_units
        receipt_generated = invoice.receipt_generated
        printer_name = invoice.printer_name
        returns_list = list(invoice.returns.select_related('processed_by').order_by('-timestamp'))
    else:
        sales = list(Sale.objects.filter(receipt_id=key).select_related('item', 'batch', 'sold_by').prefetch_related('returns').order_by('id'))
        if not sales:
            numeric_key = key[5:] if key.startswith("SALE-") else key
            if numeric_key.isdigit():
                sales = list(Sale.objects.filter(id=int(numeric_key)).select_related('item', 'batch', 'sold_by').prefetch_related('returns'))
        if not sales:
            raise Http404("Invoice or receipt not found.")

        first = sales[0]
        invoice_number = first.receipt_id or f"INV-SALE-{first.id}"
        receipt_id = first.receipt_id or f"SALE-{first.id}"
        customer_name = "Walk-in Customer"
        customer_phone = ""
        created_at = first.timestamp
        sold_by = first.sold_by
        total_amount = sum((s.total_price for s in sales), Decimal("0.00"))
        discount_amount = sum((s.discount_amount for s in sales), Decimal("0.00"))
        subtotal_amount = total_amount + discount_amount
        discount_type = "item" if discount_amount > 0 else "none"
        discount_value = Decimal("0.00")
        total_profit = sum((s.profit for s in sales), Decimal("0.00"))
        total_units = sum(s.quantity for s in sales)
        receipt_generated = False
        printer_name = ""
        sale_ids = [s.id for s in sales]
        returns_list = list(SaleReturn.objects.filter(sale_id__in=sale_ids).select_related('processed_by').order_by('-timestamp'))

    returned_amount = sum((r.refund_amount for r in returns_list), Decimal("0.00"))
    returned_units = sum(r.quantity_returned for r in returns_list)
    net_amount = max(Decimal("0.00"), total_amount - returned_amount)
    if returned_units <= 0:
        return_status = ""
    elif returned_units >= total_units and total_units > 0:
        return_status = "Fully Returned"
    else:
        return_status = "Partially Returned"

    has_returnable_items = any(s.returnable_quantity > 0 for s in sales)

    receipt_rows = [
        {
            'name': s.item_name,
            'batch_number': s.batch_number,
            'quantity': s.quantity,
            'unit_price': s.selling_price,
            'discount_amount': s.discount_amount,
            'total_price': s.total_price,
        }
        for s in sales
    ]
    local_ts = timezone.localtime(created_at)
    receipt_text = format_receipt_text(
        invoice_number=invoice_number,
        receipt_id=receipt_id,
        timestamp_str=local_ts.strftime("%b %d, %Y %I:%M %p"),
        items=receipt_rows,
        total_amount=total_amount,
        total_units=total_units,
        customer_name=customer_name,
        customer_phone=customer_phone,
        cashier_name=sold_by.username if sold_by else "",
        subtotal_amount=subtotal_amount,
        discount_amount=discount_amount,
    )

    return {
        'invoice': invoice,
        'lookup_key': invoice.invoice_number if invoice else key,
        'invoice_number': invoice_number,
        'receipt_id': receipt_id,
        'customer_name': customer_name,
        'customer_phone': customer_phone,
        'created_at': created_at,
        'sold_by': sold_by,
        'sales': sales,
        'subtotal_amount': f"{subtotal_amount:.2f}",
        'discount_type': discount_type,
        'discount_value': f"{discount_value:.2f}",
        'discount_amount': f"{discount_amount:.2f}",
        'has_discount': discount_amount > 0,
        'total_amount': f"{total_amount:.2f}",
        'total_profit': f"{total_profit:.2f}",
        'total_units': total_units,
        'returns': returns_list,
        'returned_amount': f"{returned_amount:.2f}",
        'returned_units': returned_units,
        'net_amount': f"{net_amount:.2f}",
        'return_status': return_status,
        'has_returnable_items': has_returnable_items,
        'receipt_generated': receipt_generated,
        'printer_name': printer_name,
        'receipt_text': receipt_text,
    }


@login_required
def invoice_detail(request, key):
    data = _resolve_invoice_data(key)
    data['printer_status'] = detect_connected_printer()
    return render(request, 'store/invoice.html', data)


@login_required
def receipt_detail(request, key):
    data = _resolve_invoice_data(key)
    if request.GET.get('format') == 'txt':
        response = HttpResponse(data['receipt_text'], content_type='text/plain; charset=utf-8')
        response['Content-Disposition'] = f'inline; filename="{data["receipt_id"]}.txt"'
        return response

    data['printer_status'] = detect_connected_printer()
    data['auto_browser_print'] = request.GET.get('print') == '1'
    return render(request, 'store/receipt.html', data)


@login_required
def print_receipt(request, key):
    data = _resolve_invoice_data(key)
    next_view = request.POST.get('next', 'invoice')

    if request.method == 'POST':
        printer_status = detect_connected_printer()
        if not printer_status.get('connected'):
            messages.error(
                request,
                "No local printer detected. Connect a printer or use the browser Print Receipt button."
            )
        else:
            result = send_receipt_to_printer(data['receipt_text'], printer_info=printer_status)
            invoice = data.get('invoice')
            if invoice:
                invoice.receipt_generated = True
                invoice.printer_name = printer_status.get('printer_name', '')
                invoice.save(update_fields=['receipt_generated', 'printer_name'])

            if result.get('printed'):
                messages.success(
                    request,
                    f"Receipt {data['receipt_id']} sent to printer '{result.get('printer_name')}'!"
                )
            else:
                messages.error(
                    request,
                    f"Could not print directly to '{result.get('printer_name')}': {result.get('reason')}. "
                    "You can still print via your browser."
                )

    if next_view == 'receipt':
        return redirect('receipt_detail', key=data['lookup_key'])
    return redirect('invoice_detail', key=data['lookup_key'])


@login_required
def printer_status_api(request):
    return JsonResponse(detect_connected_printer())


# ==========================================
# 1D / 2D BARCODE, QR & HARDWARE SCANNER APIS
# ==========================================

@login_required
def scanner_status_api(request):
    return JsonResponse(detect_2d_scanner_hardware())


@login_required
def scan_lookup_api(request):
    raw_code = (request.GET.get('code') or request.POST.get('code') or '').strip()
    parsed = parse_scan_code(raw_code)

    response_data = {
        'parsed': parsed,
        'matched_type': 'none',
        'item': None,
        'batch': None,
        'invoice': None,
        'message': '',
    }

    if not raw_code:
        response_data['message'] = 'Empty scan payload.'
        return JsonResponse(response_data)

    # 1. Invoice / Receipt scan lookup
    if parsed.get('invoice_key'):
        inv_key = parsed['invoice_key']
        inv = Invoice.objects.filter(invoice_number__iexact=inv_key).first() or Invoice.objects.filter(receipt_id__iexact=inv_key).first()
        if inv:
            response_data['matched_type'] = 'invoice'
            response_data['invoice'] = {
                'invoice_number': inv.invoice_number,
                'receipt_id': inv.receipt_id,
                'customer_name': inv.customer_name,
                'total_amount': f"{inv.total_amount:.2f}",
                'invoice_url': f"/invoice/{inv.invoice_number}/",
                'return_url': f"/returns/invoice/{inv.invoice_number}/",
            }
            response_data['message'] = f"Matched Invoice {inv.invoice_number}."
            return JsonResponse(response_data)

    today = date.today()
    matched_item = None
    matched_batch = None

    # 2. Match Item by GTIN variants
    if parsed.get('gtin'):
        variants = gtin_variants(parsed['gtin'])
        matched_item = Item.objects.filter(is_archived=False, gtin__in=variants).first()

    # 3. Match Batch by customizable batch_number (preferring unexpired stock)
    if parsed.get('batch_number'):
        bn = parsed['batch_number']
        batch_qs = Batch.objects.filter(is_archived=False, item__is_archived=False, batch_number__iexact=bn).select_related('item')
        if matched_item:
            batch_qs = batch_qs.filter(item=matched_item)
        matched_batch = (
            batch_qs.filter(quantity__gt=0, expiry_date__gte=today).order_by('expiry_date').first()
            or batch_qs.order_by('-quantity', 'expiry_date').first()
        )
        if matched_batch and not matched_item:
            matched_item = matched_batch.item

    # 4. Fallback exact/contains name match
    if not matched_item and parsed.get('query'):
        matched_item = Item.objects.filter(is_archived=False, name__iexact=parsed['query']).first()

    if matched_item:
        response_data['matched_type'] = 'item'
        response_data['item'] = {
            'id': str(matched_item.id),
            'name': matched_item.name,
            'gtin': matched_item.gtin,
            'price': f"{matched_item.selling_price:.2f}",
            'unexpired': matched_item.unexpired_quantity(),
            'expired': matched_item.expired_quantity(),
        }
        if matched_batch:
            response_data['batch'] = {
                'id': matched_batch.id,
                'batch_number': matched_batch.display_batch_number,
                'quantity': matched_batch.quantity,
                'expiry_date': matched_batch.expiry_date.isoformat(),
                'is_expired': matched_batch.is_expired,
            }
            if matched_batch.is_expired:
                response_data['message'] = (
                    f"Scanned batch '{matched_batch.display_batch_number}' of {matched_item.name} is EXPIRED ({matched_batch.expiry_date})!"
                )
            else:
                response_data['message'] = (
                    f"Matched {matched_item.name} — Batch {matched_batch.display_batch_number} ({matched_batch.quantity} available)."
                )
        else:
            response_data['message'] = f"Matched {matched_item.name} ({matched_item.unexpired_quantity()} unexpired in stock)."
    else:
        response_data['message'] = "No matching medicine found in inventory for scanned code."

    return JsonResponse(response_data)


# ==========================================
# RETURN & REFUND FEATURES
# ==========================================

@login_required
def returns_list(request):
    # Quick lookup bar: jump straight to returning an invoice if exact match;
    # otherwise forward to Manual Refund closest-match search.
    lookup_query = request.GET.get('q', '').strip()
    if lookup_query:
        parsed = parse_scan_code(lookup_query)
        candidate = parsed.get('invoice_key') or lookup_query
        inv = (
            Invoice.objects.filter(invoice_number__iexact=candidate).first()
            or Invoice.objects.filter(receipt_id__iexact=candidate).first()
        )
        if inv:
            return redirect('process_return', key=inv.invoice_number)
        sale_match = Sale.objects.filter(receipt_id__iexact=candidate).first()
        if sale_match:
            return redirect('process_return', key=sale_match.receipt_id)
        from urllib.parse import urlencode
        return redirect(f"{reverse_url_manual_refund()}?{urlencode({'items': lookup_query})}")

    all_returns = list(
        SaleReturn.objects.select_related('invoice', 'sale', 'item', 'batch', 'processed_by')
        .all()
        .order_by('-timestamp')
    )
    today = timezone.localdate()

    today_returns = []
    month_returns = []
    year_returns = []
    monthly_map = defaultdict(lambda: {
        'return_count': 0,
        'return_slips': set(),
        'units_returned': 0,
        'restocked_units': 0,
        'refund_total': Decimal("0.00"),
    })
    annual_map = defaultdict(lambda: {
        'return_count': 0,
        'return_slips': set(),
        'units_returned': 0,
        'restocked_units': 0,
        'refund_total': Decimal("0.00"),
    })

    for ret in all_returns:
        local_dt = timezone.localtime(ret.timestamp)
        r_date = local_dt.date()
        ym = (r_date.year, r_date.month)

        if r_date == today:
            today_returns.append(ret)
        if r_date.year == today.year and r_date.month == today.month:
            month_returns.append(ret)
        if r_date.year == today.year:
            year_returns.append(ret)

        m_b = monthly_map[ym]
        m_b['return_count'] += 1
        m_b['return_slips'].add(ret.return_number)
        m_b['units_returned'] += ret.quantity_returned
        if ret.restocked:
            m_b['restocked_units'] += ret.quantity_returned
        m_b['refund_total'] += ret.refund_amount

        y_b = annual_map[r_date.year]
        y_b['return_count'] += 1
        y_b['return_slips'].add(ret.return_number)
        y_b['units_returned'] += ret.quantity_returned
        if ret.restocked:
            y_b['restocked_units'] += ret.quantity_returned
        y_b['refund_total'] += ret.refund_amount

    monthly_return_records = []
    for (yr, mo) in sorted(monthly_map.keys(), reverse=True):
        b = monthly_map[(yr, mo)]
        monthly_return_records.append({
            'key': f"{yr:04d}-{mo:02d}",
            'year': yr,
            'month': mo,
            'label': _month_label(yr, mo),
            'slips_count': len(b['return_slips']),
            'return_count': b['return_count'],
            'units_returned': b['units_returned'],
            'restocked_units': b['restocked_units'],
            'refund_total': f"{b['refund_total']:.2f}",
        })

    annual_return_records = []
    for yr in sorted(annual_map.keys(), reverse=True):
        b = annual_map[yr]
        annual_return_records.append({
            'year': yr,
            'label': str(yr),
            'slips_count': len(b['return_slips']),
            'return_count': b['return_count'],
            'units_returned': b['units_returned'],
            'restocked_units': b['restocked_units'],
            'refund_total': f"{b['refund_total']:.2f}",
        })

    selected_month = request.GET.get('month', '').strip()
    selected_year = request.GET.get('year', '').strip()
    active_tab = request.GET.get('tab', 'log').strip().lower()
    if active_tab not in ('log', 'monthly', 'annual'):
        active_tab = 'log'

    parsed_ym = _parse_year_month(selected_month)
    parsed_yr = _parse_year(selected_year)
    if parsed_ym:
        yr, mo = parsed_ym
        filtered_returns = [
            r for r in all_returns
            if timezone.localtime(r.timestamp).year == yr and timezone.localtime(r.timestamp).month == mo
        ]
        active_filter_label = _month_label(yr, mo)
    elif parsed_yr:
        filtered_returns = [r for r in all_returns if timezone.localtime(r.timestamp).year == parsed_yr]
        active_filter_label = f"Year {parsed_yr}"
    else:
        filtered_returns = all_returns
        active_filter_label = "All Time"

    recent_invoices = Invoice.objects.all().prefetch_related('returns')[:15]

    context = {
        'returns': filtered_returns,
        'recent_invoices': recent_invoices,
        'today_refunds': f"{sum((r.refund_amount for r in today_returns), Decimal('0.00')):.2f}",
        'today_returned_units': sum(r.quantity_returned for r in today_returns),
        'month_refunds': f"{sum((r.refund_amount for r in month_returns), Decimal('0.00')):.2f}",
        'month_returned_units': sum(r.quantity_returned for r in month_returns),
        'year_refunds': f"{sum((r.refund_amount for r in year_returns), Decimal('0.00')):.2f}",
        'year_returned_units': sum(r.quantity_returned for r in year_returns),
        'current_month_label': _month_label(today.year, today.month),
        'current_year': today.year,
        'monthly_return_records': monthly_return_records,
        'annual_return_records': annual_return_records,
        'selected_month': selected_month,
        'selected_year': selected_year,
        'active_filter_label': active_filter_label,
        'active_tab': active_tab,
        'scanner_status': detect_2d_scanner_hardware(),
    }
    return render(request, 'store/returns.html', context)


@login_required
def process_return(request, key):
    data = _resolve_invoice_data(key)
    sales = data['sales']
    invoice = data['invoice']

    if request.method == 'POST':
        reason = request.POST.get('reason', '').strip() or "Customer return"
        restock_requested = request.POST.get('restock', '1') == '1'

        return_plan = []
        errors = []
        for sale in sales:
            raw_qty = request.POST.get(f"return_qty_{sale.id}", "0").strip() or "0"
            try:
                qty = int(raw_qty)
            except ValueError:
                errors.append(f"Invalid return quantity for '{sale.item_name}'.")
                continue

            if qty < 0:
                errors.append(f"Return quantity cannot be negative for '{sale.item_name}'.")
                continue
            if qty == 0:
                continue

            max_returnable = sale.returnable_quantity
            if qty > max_returnable:
                errors.append(
                    f"Cannot return {qty} unit(s) of '{sale.item_name}'; only {max_returnable} unit(s) remaining returnable."
                )
                continue

            return_plan.append((sale, qty))

        if errors:
            for err in errors:
                messages.error(request, err)
            return redirect('process_return', key=data['lookup_key'])

        if not return_plan:
            messages.error(request, "Please enter a return quantity of at least 1 for an item.")
            return redirect('process_return', key=data['lookup_key'])

        now_local = timezone.localtime()
        return_number = f"RET-{now_local.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"
        total_refund = Decimal("0.00")
        total_units_returned = 0
        restock_warnings = []

        with transaction.atomic():
            for sale, qty in return_plan:
                # Exact proportional refund (respects any discount applied during original sale)
                if sale.quantity > 0:
                    refund_amt = (sale.total_price * Decimal(qty) / Decimal(sale.quantity)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    profit_rev = (sale.profit * Decimal(qty) / Decimal(sale.quantity)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    eff_unit = (refund_amt / Decimal(qty)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                else:
                    refund_amt = Decimal("0.00")
                    profit_rev = Decimal("0.00")
                    eff_unit = sale.selling_price

                did_restock = False
                target_batch = None

                if restock_requested and sale.item and not sale.item.is_archived:
                    if sale.batch and not sale.batch.is_archived and not sale.batch.is_expired:
                        target_batch = sale.batch
                    else:
                        target_batch = (
                            sale.item.batches.filter(is_archived=False, expiry_date__gte=date.today())
                            .order_by('-expiry_date')
                            .first()
                        )

                    if target_batch:
                        target_batch.quantity += qty
                        target_batch.save(update_fields=['quantity'])
                        did_restock = True
                    else:
                        restock_warnings.append(f"'{sale.item_name}' was not restocked (no active unexpired batch).")

                SaleReturn.objects.create(
                    return_number=return_number,
                    invoice=invoice,
                    sale=sale,
                    item=sale.item,
                    item_name=sale.item_name,
                    batch=target_batch or sale.batch,
                    batch_number=(target_batch.display_batch_number if target_batch else sale.batch_number),
                    quantity_returned=qty,
                    unit_price=eff_unit,
                    refund_amount=refund_amt,
                    profit_reversed=profit_rev,
                    reason=reason,
                    restocked=did_restock,
                    processed_by=request.user,
                )
                total_refund += refund_amt
                total_units_returned += qty

        msg = f"Return {return_number} processed: {total_units_returned} unit(s) returned — Refund: {total_refund:.2f}."
        if restock_warnings:
            msg += " " + " ".join(restock_warnings)
        messages.success(request, msg)
        return redirect('return_detail', return_number=return_number)

    return render(request, 'store/process_return.html', data)


@login_required
def return_detail(request, return_number):
    return_lines = list(
        SaleReturn.objects.filter(return_number=return_number)
        .select_related('invoice', 'sale', 'item', 'batch', 'processed_by')
        .order_by('id')
    )
    if not return_lines:
        raise Http404("Return slip not found.")

    first = return_lines[0]
    total_refund = sum((r.refund_amount for r in return_lines), Decimal("0.00"))
    total_units = sum(r.quantity_returned for r in return_lines)

    return render(request, 'store/return_slip.html', {
        'return_number': return_number,
        'return_lines': return_lines,
        'invoice': first.invoice,
        'reason': first.reason,
        'processed_by': first.processed_by,
        'timestamp': first.timestamp,
        'total_refund': f"{total_refund:.2f}",
        'total_units': total_units,
    })


def reverse_url_manual_refund():
    from django.urls import reverse
    return reverse('manual_refund')


def _term_similarity(term, target):
    """Score how closely a single search term matches a target string (0.0 to 1.0)."""
    if not term or not target:
        return 0.0
    t = term.lower().strip()
    s = target.lower().strip()
    if not t or not s:
        return 0.0
    if t == s:
        return 1.0
    if s.startswith(t):
        return 0.95
    if t in s:
        return 0.88

    # Check if all words in multi-word term appear inside target
    t_words = [w for w in re.split(r'\s+', t) if w]
    s_words = [w for w in re.split(r'[\s\-_/]+', s) if w]
    if len(t_words) > 1 and all(any(w in sw for sw in s_words) for w in t_words):
        return 0.90

    # Fuzzy match against full target and individual words (handles typos like "paracetmol")
    best_ratio = difflib.SequenceMatcher(None, t, s).ratio()
    for sw in s_words:
        if sw.startswith(t):
            return 0.92
        r = difflib.SequenceMatcher(None, t, sw).ratio()
        if r > best_ratio:
            best_ratio = r

    if best_ratio >= 0.62:
        return round(best_ratio * 0.85, 4)
    return 0.0


def _score_invoice_elements(invoice, sales_list, clauses, single_phrase_mode=False):
    """Score an invoice against a list of purchase elements/terms.

    Returns (score_tuple, matched_count, total_clauses, matched_sale_ids, match_label, match_pct)
    or None if nothing matched.
    """
    if not clauses:
        return None

    # Build searchable metadata for each sale item and invoice header
    inv_meta_fields = [
        invoice.invoice_number or "",
        invoice.receipt_id or "",
        invoice.customer_name or "",
        invoice.customer_phone or "",
    ]

    def evaluate_term_list(term_list):
        matched_count = 0
        total_quality = 0.0
        matched_sale_ids = set()

        for term in term_list:
            best_item_score = 0.0
            best_sale_id = None
            for sale in sales_list:
                s_score = max(
                    _term_similarity(term, sale.item_name),
                    _term_similarity(term, sale.batch_number),
                    _term_similarity(term, sale.gtin),
                )
                if s_score > best_item_score:
                    best_item_score = s_score
                    best_sale_id = sale.id

            best_meta_score = max((_term_similarity(term, field) for field in inv_meta_fields), default=0.0) * 0.92

            if best_item_score >= best_meta_score and best_item_score > 0:
                matched_count += 1
                total_quality += best_item_score
                if best_sale_id is not None:
                    matched_sale_ids.add(best_sale_id)
            elif best_meta_score > 0:
                matched_count += 1
                total_quality += best_meta_score

        return matched_count, total_quality, matched_sale_ids

    matched_count, total_quality, matched_sale_ids = evaluate_term_list(clauses)
    total_clauses = len(clauses)

    # If user typed a space-separated query without commas (e.g. "Paracetamol 500mg" vs "para cetiriz"),
    # also test splitting by spaces and pick the stronger match.
    if single_phrase_mode and len(clauses) == 1:
        space_tokens = [tok for tok in re.split(r'\s+', clauses[0]) if len(tok) >= 2]
        if len(space_tokens) > 1:
            tok_matched, tok_quality, tok_sale_ids = evaluate_term_list(space_tokens)
            # Prefer token mode if it matches across multiple distinct items or beats single phrase
            if len(tok_sale_ids) > len(matched_sale_ids) or (tok_matched > 0 and matched_count == 0):
                matched_count = tok_matched
                total_quality = tok_quality
                matched_sale_ids = tok_sale_ids
                total_clauses = len(space_tokens)

    if matched_count == 0:
        return None

    coverage = matched_count / float(total_clauses)
    item_count = max(1, len(sales_list))
    # Precision rewards invoices whose purchase items closely match ONLY the searched items
    precision = len(matched_sale_ids) / float(item_count) if matched_sale_ids else 0.0
    avg_quality = total_quality / float(total_clauses)
    match_pct = min(100, int(round((coverage * 0.65 + avg_quality * 0.25 + precision * 0.10) * 100)))

    if matched_count == total_clauses and len(matched_sale_ids) == len(sales_list) and len(sales_list) > 0:
        match_label = f"Exact Purchase Match ({matched_count}/{total_clauses})"
    elif matched_count == total_clauses:
        match_label = f"Matched {matched_count}/{total_clauses} ({match_pct}%)"
    else:
        match_label = f"Closest Match: {matched_count}/{total_clauses} ({match_pct}%)"

    ts = invoice.created_at.timestamp() if invoice.created_at else 0.0
    score_tuple = (
        matched_count,
        round(coverage, 4),
        round(total_quality, 4),
        round(precision, 4),
        ts,
    )
    return (score_tuple, matched_count, total_clauses, matched_sale_ids, match_label, match_pct)


@login_required
def manual_refund(request):
    """Browse invoices from latest to oldest, or search by listing items in a purchase to find closest matches."""
    query = request.GET.get('items', '').strip()
    hide_returned = request.GET.get('hide_returned', '') == '1'

    all_invoices = list(
        Invoice.objects.select_related('sold_by')
        .prefetch_related('sales__returns', 'returns')
        .order_by('-created_at')
    )

    # Parse search query into element clauses
    clauses = []
    single_phrase_mode = False
    if query:
        if re.search(r'[,;+&\n]', query):
            clauses = [c.strip() for c in re.split(r'[,;+&\n]+', query) if c.strip()]
        else:
            clauses = [query]
            single_phrase_mode = True

    entries = []
    for inv in all_invoices:
        inv_sales = list(inv.sales.all())
        ret_status = inv.return_status
        has_returnable = any(s.returnable_quantity > 0 for s in inv_sales)

        if hide_returned and not has_returnable:
            continue

        if clauses:
            scored = _score_invoice_elements(inv, inv_sales, clauses, single_phrase_mode=single_phrase_mode)
            if scored is None:
                continue
            score_tuple, matched_count, total_clauses, matched_sale_ids, match_label, match_pct = scored
        else:
            score_tuple = (0, 0, 0, 0, inv.created_at.timestamp() if inv.created_at else 0.0)
            matched_count = 0
            total_clauses = 0
            matched_sale_ids = set()
            match_label = ""
            match_pct = 0

        entries.append({
            'invoice': inv,
            'sales': inv_sales,
            'return_status': ret_status,
            'has_returnable': has_returnable,
            'matched_sale_ids': matched_sale_ids,
            'matched_count': matched_count,
            'total_clauses': total_clauses,
            'match_label': match_label,
            'match_pct': match_pct,
            'score_tuple': score_tuple,
        })

    if clauses:
        entries.sort(key=lambda e: e['score_tuple'], reverse=True)

    # Provide list of all medicine names for quick click-to-add item chips
    catalog_names = list(
        Item.objects.filter(is_archived=False).order_by('name').values_list('name', flat=True)
    )

    return render(request, 'store/manual_refund.html', {
        'entries': entries,
        'query': query,
        'is_searching': bool(clauses),
        'hide_returned': hide_returned,
        'total_invoices_count': len(all_invoices),
        'matched_count': len(entries),
        'catalog_names': catalog_names,
    })



def create_backup(request):
    """Download, restore, or reset the database and media backup."""
    if not request.user.is_superuser:
        messages.error(request, "You do not have permission to create backups.")
        return redirect('home')

    if request.method == 'GET':
        return render(request, 'store/create_backup.html')

    action = request.POST.get('action')

    if action == 'upload':
        uploaded_file = request.FILES.get('backup_file')
        if not uploaded_file:
            messages.error(request, "Please select a backup ZIP file.")
            return redirect('create_backup')
        if not uploaded_file.name.lower().endswith('.zip'):
            messages.error(request, "The backup must be a ZIP file.")
            return redirect('create_backup')

        temp_dir = tempfile.mkdtemp(prefix='times-medical-restore-')
        try:
            uploaded_file.file.seek(0)
            with zipfile.ZipFile(uploaded_file.file) as backup_zip:
                members = backup_zip.namelist()
                database_members = [
                    name for name in members
                    if PurePosixPath(name).name == 'db.sqlite3'
                    and not PurePosixPath(name).is_absolute()
                    and '..' not in PurePosixPath(name).parts
                ]
                if len(database_members) != 1:
                    messages.error(request, "The backup does not contain a valid db.sqlite3 file.")
                    return redirect('create_backup')

                database_member = database_members[0]
                database_temp_path = os.path.join(temp_dir, 'db.sqlite3')
                with backup_zip.open(database_member) as source:
                    with open(database_temp_path, 'wb') as destination:
                        shutil.copyfileobj(source, destination)

                media_files = []
                for member_name in members:
                    member_path = PurePosixPath(member_name)
                    if (
                        member_name.startswith('media/')
                        and not member_name.endswith('/')
                        and not member_path.is_absolute()
                        and '..' not in member_path.parts
                    ):
                        media_files.append((member_name, member_path))

            db_path = os.path.abspath(str(settings.DATABASES['default']['NAME']))
            _replace_sqlite_database(database_temp_path, db_path)

            media_root = getattr(settings, 'MEDIA_ROOT', None)
            if media_root:
                shutil.rmtree(media_root, ignore_errors=True)
                os.makedirs(media_root, exist_ok=True)
                uploaded_file.file.seek(0)
                with zipfile.ZipFile(uploaded_file.file) as backup_zip:
                    for member_name, member_path in media_files:
                        relative_path = member_path.relative_to('media')
                        destination_path = os.path.abspath(os.path.join(media_root, *relative_path.parts))
                        if os.path.commonpath([media_root, destination_path]) != os.path.abspath(media_root):
                            continue
                        os.makedirs(os.path.dirname(destination_path), exist_ok=True)
                        with backup_zip.open(member_name) as source:
                            with open(destination_path, 'wb') as destination:
                                shutil.copyfileobj(source, destination)

            messages.success(request, "Backup restored successfully.")
        except zipfile.BadZipFile:
            messages.error(request, "The selected file is not a valid ZIP backup.")
        except Exception as e:
            messages.error(request, f"Failed to restore backup: {str(e)}")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
        return redirect('create_backup')

    if action == 'reset':
        if request.POST.get('confirm_reset') != 'RESET':
            messages.error(request, "Type RESET in the confirmation field to clear storage.")
            return redirect('create_backup')

        try:
            with transaction.atomic():
                SaleReturn.objects.all().delete()
                Sale.objects.all().delete()
                Invoice.objects.all().delete()
                Batch.objects.all().delete()
                Item.objects.all().delete()

            media_root = getattr(settings, 'MEDIA_ROOT', None)
            if media_root:
                shutil.rmtree(media_root, ignore_errors=True)
                os.makedirs(media_root, exist_ok=True)

            messages.success(request, "Storage reset successfully. Inventory, sales, returns, and media were cleared.")
        except Exception as e:
            messages.error(request, f"Failed to reset storage: {str(e)}")
        return redirect('create_backup')

    if action != 'download':
        messages.error(request, "Invalid backup action.")
        return redirect('create_backup')

    backup_dir = os.path.join(settings.BASE_DIR, 'backups')
    os.makedirs(backup_dir, exist_ok=True)

    timestamp = timezone.now().strftime('%Y%m%d_%H%M%S')
    backup_filename = f"backup_{timestamp}.zip"
    backup_path = os.path.join(backup_dir, backup_filename)

    try:
        with zipfile.ZipFile(backup_path, 'w', zipfile.ZIP_DEFLATED) as backup_zip:
            # Backup the database
            db_path = settings.DATABASES['default']['NAME']
            if os.path.exists(db_path):
                backup_zip.write(db_path, arcname=os.path.basename(db_path))

            # Backup media files
            media_root = getattr(settings, 'MEDIA_ROOT', None)
            if media_root and os.path.exists(media_root):
                for root, dirs, files in os.walk(media_root):
                    for file in files:
                        file_path = os.path.join(root, file)
                        arcname = os.path.relpath(file_path, media_root)
                        backup_zip.write(file_path, arcname=os.path.join('media', arcname))

        messages.success(request, f"Backup created successfully: {backup_filename}")
        return FileResponse(
            open(backup_path, 'rb'),
            as_attachment=True,
            filename=backup_filename,
            content_type='application/zip',
        )
    except Exception as e:
        messages.error(request, f"Failed to create backup: {str(e)}")
        return redirect('create_backup')