from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from database import execute_query, execute_query_one, execute_transaction
from .auth import login_required
from .helpers import get_current_staff_id
from security import scoped_location_id, owner_required, is_store_manager
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation
import uuid

inventory_bp = Blueprint('inventory', __name__)


def _ist_today():
    """Current date on the IST calendar (timestamps are stored in UTC)."""
    return (datetime.utcnow() + timedelta(hours=5, minutes=30)).date()


def _worker_can_edit(entry_location_id, entry_ist_date):
    """Owners/managers may edit any entry. A worker (store manager) may only edit
    their own store's entries dated today (IST); older records lock to the owner."""
    if not is_store_manager():
        return True
    store = scoped_location_id()
    if not store or str(entry_location_id) != str(store):
        return False
    return entry_ist_date == _ist_today()

# ===============================
# MASTER INVENTORY MANAGEMENT
# ===============================

@inventory_bp.route('/')
@login_required
def index():
    """Inventory landing: owners manage groceries, managers record usage."""
    if is_store_manager():
        return redirect(url_for('inventory.daily_usage'))
    return redirect(url_for('inventory.groceries'))

@inventory_bp.route('/master-inventory')
@login_required
@owner_required
def master_inventory():
    """List all master inventory items"""
    try:
        search = request.args.get('search', '')
        category = request.args.get('category', '')

        query = """
            SELECT mi.*, s.name as supplier_name, s.contact_person as supplier_contact,
                   COUNT(li.location_id) as location_count
            FROM master_inventory mi
            LEFT JOIN suppliers s ON mi.supplier_id = s.id
            LEFT JOIN location_inventory li ON mi.id = li.master_inventory_id
            WHERE mi.is_active = TRUE
        """

        params = []
        if search:
            query += " AND (mi.name ILIKE %s OR mi.description ILIKE %s)"
            params.extend([f'%{search}%', f'%{search}%'])

        if category:
            query += " AND mi.category = %s"
            params.append(category)

        query += " GROUP BY mi.id, s.name, s.contact_person ORDER BY mi.name"

        items = execute_query(query, params, fetch=True)

        # Get categories for filter
        categories = execute_query("""
            SELECT DISTINCT category FROM master_inventory
            WHERE is_active = TRUE ORDER BY category
        """, fetch=True)

        return render_template('inventory/master_inventory.html', items=items, categories=categories,
                             search=search, selected_category=category)
    except Exception as e:
        flash(f'Error loading master inventory: {str(e)}', 'error')
        return render_template('inventory/master_inventory.html', items=[], categories=[])

@inventory_bp.route('/master-inventory/add', methods=['GET', 'POST'])
@login_required
@owner_required
def add_master_item():
    """Add new master inventory item"""
    if request.method == 'POST':
        try:
            data = request.form
            supplier_id = data.get('supplier_id') if data.get('supplier_id') else None

            name = data['name'].strip()
            description = data.get('description')
            category = data['category']
            unit = data['unit']
            min_order_quantity = float(data.get('min_order_quantity', 1))
            default_cost = float(data.get('default_cost_per_unit', 0))
            barcode = data.get('barcode')

            existing_item = execute_query_one("""
                SELECT id, is_active FROM master_inventory
                WHERE LOWER(name) = LOWER(%s)
            """, (name,))

            if existing_item:
                if existing_item['is_active']:
                    flash('An active item with this name already exists.', 'error')
                    return redirect(request.url)

                execute_query("""
                    UPDATE master_inventory SET
                        description = %s,
                        category = %s,
                        unit = %s,
                        supplier_id = %s,
                        min_order_quantity = %s,
                        default_cost_per_unit = %s,
                        barcode = %s,
                        is_active = TRUE,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                """, (
                    description, category, unit, supplier_id,
                    min_order_quantity, default_cost, barcode,
                    existing_item['id']
                ))

                flash('Existing item reactivated and updated successfully!', 'success')
                return redirect(url_for('inventory.master_inventory'))

            execute_query("""
                INSERT INTO master_inventory (
                    name, description, category, unit, supplier_id,
                    min_order_quantity, default_cost_per_unit, barcode
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                name, description, category, unit,
                supplier_id, min_order_quantity, default_cost, barcode
            ))

            flash('Master inventory item added successfully!', 'success')
            return redirect(url_for('inventory.master_inventory'))
        except Exception as e:
            flash(f'Error adding item: {str(e)}', 'error')

    # Get suppliers for dropdown
    suppliers = execute_query("SELECT id, name, contact_person FROM suppliers WHERE is_active = TRUE ORDER BY name", fetch=True)
    return render_template('inventory/master_inventory_form.html', item=None, suppliers=suppliers)

@inventory_bp.route('/master-inventory/<uuid:item_id>/edit', methods=['GET', 'POST'])
@login_required
@owner_required
def edit_master_item(item_id):
    """Edit master inventory item"""
    if request.method == 'POST':
        try:
            data = request.form
            supplier_id = data.get('supplier_id') if data.get('supplier_id') else None

            execute_query("""
                UPDATE master_inventory SET
                    name = %s, description = %s, category = %s, unit = %s,
                    supplier_id = %s,
                    min_order_quantity = %s, default_cost_per_unit = %s,
                    barcode = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (
                data['name'], data.get('description'), data['category'], data['unit'],
                supplier_id,
                float(data.get('min_order_quantity', 1)),
                float(data.get('default_cost_per_unit', 0)),
                data.get('barcode'), item_id
            ))

            flash('Master inventory item updated successfully!', 'success')
            return redirect(url_for('inventory.master_inventory'))
        except Exception as e:
            flash(f'Error updating item: {str(e)}', 'error')

    try:
        item = execute_query_one("SELECT * FROM master_inventory WHERE id = %s", (str(item_id),))
        if not item:
            flash('Item not found', 'error')
            return redirect(url_for('inventory.master_inventory'))
    except Exception as e:
        flash(f'Error loading item: {str(e)}', 'error')
        return redirect(url_for('inventory.master_inventory'))

    # Get suppliers for dropdown
    suppliers = execute_query("SELECT id, name, contact_person FROM suppliers WHERE is_active = TRUE ORDER BY name", fetch=True)
    return render_template('inventory/master_inventory_form.html', item=item, suppliers=suppliers)

@inventory_bp.route('/master-inventory/<uuid:item_id>/delete', methods=['POST'])
@login_required
@owner_required
def delete_master_item(item_id):
    """Delete master inventory item"""
    try:
        execute_query("UPDATE master_inventory SET is_active = FALSE WHERE id = %s", (str(item_id),))
        flash('Master inventory item deactivated successfully!', 'success')
    except Exception as e:
        flash(f'Error deactivating item: {str(e)}', 'error')

    return redirect(url_for('inventory.master_inventory'))

# ===============================
# SUPPLIERS MANAGEMENT
# ===============================

@inventory_bp.route('/suppliers')
@login_required
def suppliers():
    """List all suppliers"""
    try:
        search = request.args.get('search', '')
        status = request.args.get('status', 'active')

        query = """
            SELECT s.*,
                   COUNT(mi.id) as items_count,
                   COUNT(CASE WHEN mi.is_active = TRUE THEN 1 END) as active_items_count
            FROM suppliers s
            LEFT JOIN master_inventory mi ON s.id = mi.supplier_id
        """

        conditions = []
        params = []

        if search:
            conditions.append("(s.name ILIKE %s OR s.contact_person ILIKE %s OR s.email ILIKE %s)")
            params.extend([f'%{search}%', f'%{search}%', f'%{search}%'])

        if status == 'active':
            conditions.append("s.is_active = TRUE")
        elif status == 'inactive':
            conditions.append("s.is_active = FALSE")

        if conditions:
            query += " WHERE " + " AND ".join(conditions)

        query += " GROUP BY s.id ORDER BY s.name"

        suppliers_list = execute_query(query, params, fetch=True)

        return render_template('inventory/suppliers.html', suppliers=suppliers_list,
                             search=search, selected_status=status)
    except Exception as e:
        flash(f'Error loading suppliers: {str(e)}', 'error')
        return render_template('inventory/suppliers.html', suppliers=[], search='', selected_status='active')

@inventory_bp.route('/suppliers/add', methods=['GET', 'POST'])
@login_required
def add_supplier():
    """Add new supplier"""
    if request.method == 'POST':
        try:
            data = request.form

            execute_query("""
                INSERT INTO suppliers (
                    name, contact_person, email, phone, address, city, state, zip_code,
                    payment_terms, notes
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                data['name'], data.get('contact_person'), data.get('email'),
                data.get('phone'), data.get('address'), data.get('city'),
                data.get('state'), data.get('zip_code'), data.get('payment_terms'),
                data.get('notes')
            ))

            flash('Supplier added successfully!', 'success')
            return redirect(url_for('inventory.suppliers'))
        except Exception as e:
            flash(f'Error adding supplier: {str(e)}', 'error')

    return render_template('inventory/supplier_form.html', supplier=None)

@inventory_bp.route('/suppliers/<uuid:supplier_id>')
@login_required
def view_supplier(supplier_id):
    """View supplier details"""
    try:
        # Get supplier info
        supplier = execute_query_one("SELECT * FROM suppliers WHERE id = %s", (str(supplier_id),))

        if not supplier:
            flash('Supplier not found', 'error')
            return redirect(url_for('inventory.suppliers'))

        # Get supplier's inventory items
        items = execute_query("""
            SELECT mi.*, COUNT(li.location_id) as location_count
            FROM master_inventory mi
            LEFT JOIN location_inventory li ON mi.id = li.master_inventory_id
            WHERE mi.supplier_id = %s AND mi.is_active = TRUE
            GROUP BY mi.id
            ORDER BY mi.name
        """, (str(supplier_id),), fetch=True)

        return render_template('inventory/supplier_detail.html',
                             supplier=supplier, items=items)
    except Exception as e:
        flash(f'Error loading supplier: {str(e)}', 'error')
        return redirect(url_for('inventory.suppliers'))

@inventory_bp.route('/suppliers/<uuid:supplier_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_supplier(supplier_id):
    """Edit supplier"""
    if request.method == 'POST':
        try:
            data = request.form

            execute_query("""
                UPDATE suppliers SET
                    name = %s, contact_person = %s, email = %s, phone = %s,
                    address = %s, city = %s, state = %s, zip_code = %s,
                    payment_terms = %s, notes = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (
                data['name'], data.get('contact_person'), data.get('email'),
                data.get('phone'), data.get('address'), data.get('city'),
                data.get('state'), data.get('zip_code'), data.get('payment_terms'),
                data.get('notes'), str(supplier_id)
            ))

            flash('Supplier updated successfully!', 'success')
            return redirect(url_for('inventory.view_supplier', supplier_id=supplier_id))
        except Exception as e:
            flash(f'Error updating supplier: {str(e)}', 'error')

    try:
        supplier = execute_query_one("SELECT * FROM suppliers WHERE id = %s", (str(supplier_id),))
        if not supplier:
            flash('Supplier not found', 'error')
            return redirect(url_for('inventory.suppliers'))
    except Exception as e:
        flash(f'Error loading supplier: {str(e)}', 'error')
        return redirect(url_for('inventory.suppliers'))

    return render_template('inventory/supplier_form.html', supplier=supplier)

@inventory_bp.route('/suppliers/<uuid:supplier_id>/toggle-status', methods=['POST'])
@login_required
def toggle_supplier_status(supplier_id):
    """Toggle supplier active/inactive status"""
    try:
        # Get current status
        supplier = execute_query_one("SELECT is_active FROM suppliers WHERE id = %s", (str(supplier_id),))
        if not supplier:
            flash('Supplier not found', 'error')
            return redirect(url_for('inventory.suppliers'))

        new_status = not supplier['is_active']
        status_text = 'activated' if new_status else 'deactivated'

        execute_query("UPDATE suppliers SET is_active = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                     (new_status, str(supplier_id)))

        flash(f'Supplier {status_text} successfully!', 'success')
    except Exception as e:
        flash(f'Error updating supplier status: {str(e)}', 'error')

    return redirect(url_for('inventory.suppliers'))

# ===============================
# PURCHASE LISTS MANAGEMENT
# ===============================

@inventory_bp.route('/purchase-lists')
@login_required
def purchase_lists():
    """List all purchase lists"""
    try:
        search = request.args.get('search', '')
        location_id = request.args.get('location_id', '')
        status = request.args.get('status', '')

        query = """
            SELECT pl.*, l.name as location_name, s.first_name, s.last_name,
                   COUNT(pli.id) as item_count
            FROM purchase_lists pl
            JOIN locations l ON pl.location_id = l.id
            LEFT JOIN staff s ON pl.created_by = s.id
            LEFT JOIN purchase_list_items pli ON pl.id = pli.purchase_list_id
            GROUP BY pl.id, l.name, s.first_name, s.last_name
        """

        conditions = []
        params = []

        if search:
            conditions.append("(pl.name ILIKE %s OR pl.description ILIKE %s)")
            params.extend([f'%{search}%', f'%{search}%'])

        if location_id:
            conditions.append("pl.location_id = %s")
            params.append(location_id)

        if status:
            conditions.append("pl.status = %s")
            params.append(status)

        if conditions:
            query += " HAVING " + " AND ".join(conditions)

        query += " ORDER BY pl.created_at DESC"

        lists = execute_query(query, params, fetch=True)

        # Get locations for filter
        locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []

        return render_template('inventory/purchase_lists.html', lists=lists, locations=locations,
                             search=search, selected_location=location_id, selected_status=status)
    except Exception as e:
        flash(f'Error loading purchase lists: {str(e)}', 'error')
        return render_template('inventory/purchase_lists.html', lists=[], locations=[])

@inventory_bp.route('/purchase-lists/add', methods=['GET', 'POST'])
@login_required
def add_purchase_list():
    """Create new purchase list"""
    if request.method == 'POST':
        try:
            data = request.form
            location_id = data['location_id']
            # A store-scoped manager's purchase lists belong to their own store.
            store = scoped_location_id()
            if store:
                location_id = store
            staff_id = get_current_staff_id()

            if not staff_id:
                flash('Your account is not linked to a staff record. Please contact an administrator.', 'error')
                return redirect(url_for('inventory.purchase_lists'))

            # Create purchase list
            list_id = str(uuid.uuid4())
            execute_query("""
                INSERT INTO purchase_lists (
                    id, location_id, name, description, created_by,
                    status, priority, required_by_date
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                list_id, location_id, data['name'], data.get('description'),
                staff_id, 'draft', data.get('priority', 'normal'),
                data.get('required_by_date') or None
            ))

            flash('Purchase list created successfully!', 'success')
            return redirect(url_for('inventory.edit_purchase_list', list_id=list_id))
        except Exception as e:
            flash(f'Error creating purchase list: {str(e)}', 'error')

    # Get locations
    locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True)
    return render_template('inventory/purchase_list_form.html', list=None, locations=locations)

@inventory_bp.route('/purchase-lists/<uuid:list_id>')
@login_required
def view_purchase_list(list_id):
    """View purchase list details"""
    try:
        # Get purchase list info
        purchase_list = execute_query_one("""
            SELECT pl.*, l.name as location_name, s.first_name, s.last_name
            FROM purchase_lists pl
            JOIN locations l ON pl.location_id = l.id
            LEFT JOIN staff s ON pl.created_by = s.id
            WHERE pl.id = %s
        """, (str(list_id),))

        if not purchase_list:
            flash('Purchase list not found', 'error')
            return redirect(url_for('inventory.purchase_lists'))

        # Get purchase list items
        items = execute_query("""
            SELECT pli.*, mi.name as item_name, mi.unit, mi.default_cost_per_unit
            FROM purchase_list_items pli
            JOIN master_inventory mi ON pli.master_inventory_id = mi.id
            WHERE pli.purchase_list_id = %s
            ORDER BY mi.name
        """, (str(list_id),), fetch=True)

        return render_template('inventory/purchase_list_detail.html',
                             purchase_list=purchase_list, items=items)
    except Exception as e:
        flash(f'Error loading purchase list: {str(e)}', 'error')
        return redirect(url_for('inventory.purchase_lists'))

@inventory_bp.route('/purchase-lists/<uuid:list_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_purchase_list(list_id):
    """Edit purchase list and add/remove items"""
    try:
        # Get purchase list
        purchase_list = execute_query_one("""
            SELECT pl.*, l.name as location_name
            FROM purchase_lists pl
            JOIN locations l ON pl.location_id = l.id
            WHERE pl.id = %s
        """, (str(list_id),))

        if not purchase_list:
            flash('Purchase list not found', 'error')
            return redirect(url_for('inventory.purchase_lists'))

        if request.method == 'POST':
            action = request.form.get('action')

            if action == 'add_item':
                # Add item to purchase list
                master_inventory_id = request.form['master_inventory_id']
                quantity = float(request.form['quantity'])

                # Get cost from master inventory
                item = execute_query_one("""
                    SELECT default_cost_per_unit FROM master_inventory
                    WHERE id = %s
                """, (master_inventory_id,))

                cost_per_unit = item['default_cost_per_unit'] if item else 0
                total_cost = quantity * cost_per_unit

                execute_query("""
                    INSERT INTO purchase_list_items (
                        purchase_list_id, master_inventory_id, quantity_requested,
                        cost_per_unit, total_cost
                    ) VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (purchase_list_id, master_inventory_id)
                    DO UPDATE SET
                        quantity_requested = EXCLUDED.quantity_requested,
                        cost_per_unit = EXCLUDED.cost_per_unit,
                        total_cost = EXCLUDED.total_cost
                """, (str(list_id), master_inventory_id, quantity, cost_per_unit, total_cost))

                # Update total cost
                update_purchase_list_total(list_id)

                flash('Item added to purchase list!', 'success')

            elif action == 'update_status':
                new_status = request.form['status']
                execute_query("""
                    UPDATE purchase_lists SET status = %s,
                    updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                """, (new_status, str(list_id)))

                flash(f'Purchase list status updated to {new_status}!', 'success')

        # Get current items
        items = execute_query("""
            SELECT pli.*, mi.name as item_name, mi.unit, mi.category
            FROM purchase_list_items pli
            JOIN master_inventory mi ON pli.master_inventory_id = mi.id
            WHERE pli.purchase_list_id = %s
            ORDER BY mi.category, mi.name
        """, (str(list_id),), fetch=True)

        # Get available inventory items (not already in this list)
        existing_item_ids = [str(item['master_inventory_id']) for item in items]
        if existing_item_ids:
            placeholder = ','.join(['%s'] * len(existing_item_ids))
            available_items = execute_query(f"""
                SELECT id, name, category, unit, default_cost_per_unit
                FROM master_inventory
                WHERE is_active = TRUE AND id NOT IN ({placeholder})
                ORDER BY category, name
            """, existing_item_ids, fetch=True)
        else:
            available_items = execute_query("""
                SELECT id, name, category, unit, default_cost_per_unit
                FROM master_inventory
                WHERE is_active = TRUE
                ORDER BY category, name
            """, fetch=True)

        return render_template('inventory/purchase_list_edit.html',
                             purchase_list=purchase_list, items=items,
                             available_items=available_items)
    except Exception as e:
        flash(f'Error editing purchase list: {str(e)}', 'error')
        return redirect(url_for('inventory.purchase_lists'))

@inventory_bp.route('/purchase-lists/<uuid:list_id>/items/<uuid:item_id>/remove', methods=['POST'])
@login_required
def remove_purchase_item(list_id, item_id):
    """Remove item from purchase list"""
    try:
        execute_query("""
            DELETE FROM purchase_list_items
            WHERE purchase_list_id = %s AND master_inventory_id = %s
        """, (str(list_id), str(item_id)))

        # Update total cost
        update_purchase_list_total(list_id)

        flash('Item removed from purchase list!', 'success')
    except Exception as e:
        flash(f'Error removing item: {str(e)}', 'error')

    return redirect(url_for('inventory.edit_purchase_list', list_id=list_id))

# ===============================
# STORE PURCHASES (worker-recorded spend log — does not affect stock)
# ===============================

@inventory_bp.route('/purchases', methods=['GET', 'POST'])
@login_required
def purchases():
    """Workers log what they bought (item, quantity, price) with an IST
    timestamp. This is a purchase/spend log only — it does not change
    location_inventory stock levels."""
    locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []
    store = scoped_location_id()
    location_id = store or request.values.get('location_id') or (str(locations[0]['id']) if locations else '')

    if request.method == 'POST':
        location_id = store or request.form.get('location_id') or ''
        item_name = (request.form.get('item_name') or '').strip()
        unit = (request.form.get('unit') or 'pieces').strip()
        staff_id = get_current_staff_id()

        try:
            quantity = Decimal(str(request.form.get('quantity', '0')))
        except InvalidOperation:
            quantity = Decimal('-1')
        try:
            price = Decimal(str(request.form.get('price', '0')))
        except InvalidOperation:
            price = Decimal('-1')

        if not location_id or not item_name:
            flash('Choose a location and enter an item name.', 'error')
        elif quantity <= 0:
            flash('Quantity must be greater than zero.', 'error')
        elif price <= 0:
            flash('Price must be greater than zero.', 'error')
        elif not staff_id:
            flash('Your account is not linked to a staff record. Please contact an administrator.', 'error')
        else:
            execute_query("""
                INSERT INTO store_purchases (location_id, item_name, quantity, unit, price, recorded_by)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (location_id, item_name, quantity, unit, price, staff_id))
            flash(f'Recorded purchase: {quantity} {unit} of {item_name}.', 'success')
        return redirect(url_for('inventory.purchases', location_id=location_id))

    query = """
        SELECT sp.*, l.name as location_name, s.first_name, s.last_name,
               e.first_name AS editor_first_name, e.last_name AS editor_last_name
        FROM store_purchases sp
        JOIN locations l ON sp.location_id = l.id
        LEFT JOIN staff s ON sp.recorded_by = s.id
        LEFT JOIN staff e ON sp.edited_by = e.id
    """
    params = []
    if location_id:
        query += " WHERE sp.location_id = %s"
        params.append(location_id)
    query += " ORDER BY sp.purchased_at DESC LIMIT 200"

    records = execute_query(query, params, fetch=True) or []
    # Mark which rows the current user may edit (owner: any; worker: own store, today).
    for r in records:
        p_date = (r['purchased_at'] + timedelta(hours=5, minutes=30)).date() if r.get('purchased_at') else None
        r['editable'] = _worker_can_edit(r['location_id'], p_date)

    master_inventory_items = execute_query("""
        SELECT id, name, category, unit FROM master_inventory
        WHERE is_active = TRUE ORDER BY category, name
    """, fetch=True) or []

    return render_template('inventory/purchases.html',
                         locations=locations, location_id=location_id, records=records,
                         master_inventory_items=master_inventory_items)


@inventory_bp.route('/purchases/scan', methods=['POST'])
@login_required
@owner_required
def scan_purchase_bill():
    """Send a photo of a handwritten purchase list to Gemini (ocr.py) and
    return a draft list of items for the user to review — nothing is saved
    here. See templates/inventory/purchases.html for the crop/review UI."""
    photo = request.files.get('photo')
    if not photo or not photo.filename:
        return jsonify({'success': False, 'error': 'No photo was received.'}), 400
    try:
        import ocr
        items = ocr.extract_purchase_items(photo.read(), mime_type=photo.mimetype or 'image/jpeg')
        return jsonify({'success': True, 'items': items})
    except Exception as e:
        print(f"OCR scan failed: {e}")
        return jsonify({'success': False, 'error': 'Could not read that photo. Please try again or enter items manually.'}), 500


@inventory_bp.route('/purchases/bulk', methods=['POST'])
@login_required
@owner_required
def confirm_scanned_purchases():
    """Save a reviewed/edited batch of purchase rows (from the scan-bill
    flow). Each row optionally links to an existing inventory catalog item —
    never auto-matched or auto-created from OCR text. A linked row also
    increases that item's real stock, using the same update-then-log pattern
    as adjust_inventory() (routes/inventory.py), wrapped in one transaction
    so the whole batch commits together or not at all."""
    data = request.get_json(silent=True) or {}
    location_id = data.get('location_id') or scoped_location_id()
    rows = data.get('rows') or []

    if not location_id:
        return jsonify({'success': False, 'error': 'A location is required.'}), 400
    if not rows:
        return jsonify({'success': False, 'error': 'No rows to save.'}), 400

    staff_id = get_current_staff_id()
    if not staff_id:
        return jsonify({'success': False, 'error': 'Your account is not linked to a staff record.'}), 400

    ops = []
    for row in rows:
        item_name = (row.get('item_name') or '').strip()
        try:
            quantity = Decimal(str(row.get('quantity', '0')))
            price = Decimal(str(row.get('price', '0')))
        except InvalidOperation:
            return jsonify({'success': False, 'error': f'Invalid quantity/price for "{item_name}".'}), 400
        unit = (row.get('unit') or 'pieces').strip()
        master_inventory_id = row.get('master_inventory_id') or None

        if not item_name or quantity <= 0 or price <= 0:
            return jsonify({'success': False, 'error': f'"{item_name or "(unnamed row)"}" needs a name, quantity, and price greater than zero.'}), 400

        purchase_id = str(uuid.uuid4())
        ops.append((
            """INSERT INTO store_purchases
               (id, location_id, item_name, quantity, unit, price, recorded_by, master_inventory_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (purchase_id, location_id, item_name, quantity, unit, price, staff_id, master_inventory_id)
        ))

        if master_inventory_id:
            inv = execute_query_one("""
                SELECT current_stock FROM location_inventory
                WHERE location_id = %s AND master_inventory_id = %s
            """, (location_id, master_inventory_id))
            if inv is None:
                return jsonify({'success': False, 'error': f'"{item_name}" is linked to an item not stocked at this location yet. Unlink it or add it to this store\'s inventory first.'}), 400
            current_stock = Decimal(str(inv['current_stock']))
            new_stock = current_stock + quantity
            ops.append((
                """UPDATE location_inventory
                   SET current_stock = %s, last_updated = CURRENT_TIMESTAMP
                   WHERE location_id = %s AND master_inventory_id = %s""",
                (new_stock, location_id, master_inventory_id)
            ))
            ops.append((
                """INSERT INTO inventory_transactions
                   (location_id, master_inventory_id, transaction_type, quantity,
                    previous_stock, new_stock, recorded_by, reference_id, reference_type, notes)
                   VALUES (%s, %s, 'restock', %s, %s, %s, %s, %s, 'store_purchase', %s)""",
                (location_id, master_inventory_id, quantity, current_stock, new_stock,
                 staff_id, purchase_id, f'Scanned purchase: {item_name}')
            ))

    try:
        execute_transaction(ops)
    except Exception as e:
        print(f"Error saving scanned purchases: {e}")
        return jsonify({'success': False, 'error': 'Failed to save. Nothing was recorded — please try again.'}), 500

    return jsonify({'success': True, 'saved': len(rows)})


@inventory_bp.route('/purchases/<uuid:purchase_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_purchase(purchase_id):
    """Correct a purchase entry. Owners may edit any; a worker may only edit their
    own store's same-day entries. Edits stamp edited_at/edited_by for the admin."""
    purchase = execute_query_one(
        "SELECT sp.*, l.name AS location_name FROM store_purchases sp "
        "JOIN locations l ON sp.location_id = l.id WHERE sp.id = %s", (str(purchase_id),))
    if not purchase:
        flash('Purchase record not found.', 'error')
        return redirect(url_for('inventory.purchases'))

    p_date = (purchase['purchased_at'] + timedelta(hours=5, minutes=30)).date() if purchase.get('purchased_at') else None
    if not _worker_can_edit(purchase['location_id'], p_date):
        flash('You can only edit your store\'s entries from today. Ask the owner to change older records.', 'error')
        return redirect(url_for('inventory.purchases'))

    if request.method == 'POST':
        item_name = (request.form.get('item_name') or '').strip()
        unit = (request.form.get('unit') or 'pieces').strip()
        staff_id = get_current_staff_id()
        try:
            quantity = Decimal(str(request.form.get('quantity', '0')))
        except InvalidOperation:
            quantity = Decimal('-1')
        try:
            price = Decimal(str(request.form.get('price', '0')))
        except InvalidOperation:
            price = Decimal('-1')

        if not item_name:
            flash('Enter an item name.', 'error')
        elif quantity <= 0:
            flash('Quantity must be greater than zero.', 'error')
        elif price <= 0:
            flash('Price must be greater than zero.', 'error')
        else:
            execute_query(
                "UPDATE store_purchases SET item_name=%s, quantity=%s, unit=%s, price=%s, "
                "edited_at=CURRENT_TIMESTAMP, edited_by=%s WHERE id=%s",
                (item_name, quantity, unit, price, staff_id, str(purchase_id)))
            flash('Purchase updated.', 'success')
            return redirect(url_for('inventory.purchases', location_id=str(purchase['location_id'])))

    return render_template('inventory/edit_purchase.html', purchase=purchase)

@inventory_bp.route('/purchases/<uuid:purchase_id>/delete', methods=['POST'])
@login_required
@owner_required
def delete_purchase(purchase_id):
    """Remove a mistaken purchase entry (owner only)."""
    execute_query("DELETE FROM store_purchases WHERE id = %s", (str(purchase_id),))
    flash('Purchase record removed.', 'success')
    return redirect(url_for('inventory.purchases'))

@inventory_bp.route('/analytics')
@login_required
@owner_required
def analytics():
    """Admin-only sales-revenue analytics. READ-ONLY: it only aggregates the
    existing orders table (no writes, no schema changes). Revenue is defined
    exactly as on the Orders page: SUM(total_amount) for orders that are not
    cancelled, on the IST calendar date."""
    # Default window: 1st of the current month -> today, on the IST calendar.
    ist_today = (datetime.utcnow() + timedelta(hours=5, minutes=30)).date()
    date_from = request.args.get('date_from') or ist_today.replace(day=1).isoformat()
    date_to = request.args.get('date_to') or ist_today.isoformat()
    location_filter = request.args.get('location', '')

    # Shared IST-date + not-cancelled filter for every query below.
    where = ("WHERE o.status != 'cancelled'"
             " AND DATE(o.created_at + INTERVAL '5 hours 30 minutes') >= %s"
             " AND DATE(o.created_at + INTERVAL '5 hours 30 minutes') <= %s")
    params = [date_from, date_to]
    if location_filter:
        where += " AND o.location_id = %s"
        params.append(location_filter)

    stats = {'total_orders': 0, 'total_revenue': 0.0, 'avg_order_value': 0.0,
             'cash_orders': 0, 'cash_revenue': 0.0,
             'phonepe_orders': 0, 'phonepe_revenue': 0.0}
    by_location, by_day, item_agg = [], [], []
    try:
        row = execute_query_one(
            "SELECT COUNT(*) AS orders, COALESCE(SUM(o.total_amount), 0) AS revenue, "
            "COALESCE(SUM(CASE WHEN COALESCE(o.payment_method,'cash')='cash' THEN o.total_amount ELSE 0 END), 0) AS cash_revenue, "
            "COUNT(*) FILTER (WHERE COALESCE(o.payment_method,'cash')='cash') AS cash_orders, "
            "COALESCE(SUM(CASE WHEN o.payment_method='phonepe' THEN o.total_amount ELSE 0 END), 0) AS phonepe_revenue, "
            "COUNT(*) FILTER (WHERE o.payment_method='phonepe') AS phonepe_orders "
            "FROM orders o " + where, tuple(params))
        if row:
            stats['total_orders'] = row['orders']
            stats['total_revenue'] = float(row['revenue'])
            stats['cash_orders'] = row['cash_orders']
            stats['cash_revenue'] = float(row['cash_revenue'])
            stats['phonepe_orders'] = row['phonepe_orders']
            stats['phonepe_revenue'] = float(row['phonepe_revenue'])
            if row['orders']:
                stats['avg_order_value'] = stats['total_revenue'] / row['orders']

        by_location = execute_query(
            "SELECT l.name AS location_name, COUNT(*) AS orders, "
            "COALESCE(SUM(o.total_amount), 0) AS revenue "
            "FROM orders o LEFT JOIN locations l ON o.location_id = l.id " + where +
            " GROUP BY l.name ORDER BY revenue DESC", tuple(params), fetch=True) or []

        # Daily revenue split into morning (before 12:00 IST) / afternoon+evening
        # (12:00 onward) segments that sum back to the existing `revenue` total,
        # so the stacked chart's bars match what the single-bar chart showed.
        by_day = execute_query(
            "SELECT DATE(o.created_at + INTERVAL '5 hours 30 minutes') AS day, "
            "COUNT(*) AS orders, COALESCE(SUM(o.total_amount), 0) AS revenue, "
            "COALESCE(SUM(CASE WHEN EXTRACT(HOUR FROM o.created_at + INTERVAL '5 hours 30 minutes') < 12 "
            "THEN o.total_amount ELSE 0 END), 0) AS morning_revenue, "
            "COALESCE(SUM(CASE WHEN EXTRACT(HOUR FROM o.created_at + INTERVAL '5 hours 30 minutes') >= 12 "
            "THEN o.total_amount ELSE 0 END), 0) AS afternoon_revenue "
            "FROM orders o " + where +
            " GROUP BY day ORDER BY day DESC", tuple(params), fetch=True) or []

        # Full item pool for the period (no LIMIT here) — Panel A ("by revenue")
        # and Panel B ("by quantity") each independently sort/slice their own
        # top-5 from this ONE grouped dataset below; neither is derived from the
        # other's already-limited result. order_items.item_name is a snapshot
        # taken at order time, so this reflects what was actually sold even if
        # the master menu item was later renamed/removed.
        item_agg_rows = execute_query(
            "SELECT oi.item_name AS item_name, COALESCE(SUM(oi.total_price), 0) AS revenue, "
            "COALESCE(SUM(oi.quantity), 0) AS quantity "
            "FROM orders o JOIN order_items oi ON oi.order_id = o.id " + where +
            " GROUP BY oi.item_name", tuple(params), fetch=True) or []
        item_agg = [
            {'item_name': r['item_name'], 'revenue': float(r['revenue']), 'quantity': int(r['quantity'])}
            for r in item_agg_rows
        ]
    except Exception as e:
        flash(f'Error loading analytics: {str(e)}', 'error')

    # Two independent top-5 slices of the SAME full item pool — deliberately not
    # derived from each other, so a low-revenue/high-quantity item (e.g. a cheap
    # water bottle) can appear in Panel B without appearing in Panel A, and vice
    # versa for a high-revenue/low-quantity item (e.g. a combo).
    top_items_revenue = sorted(item_agg, key=lambda r: r['revenue'], reverse=True)[:5]
    top_items_quantity = sorted(item_agg, key=lambda r: r['quantity'], reverse=True)[:5]
    max_item_revenue = max((r['revenue'] for r in top_items_revenue), default=0)
    max_item_quantity = max((r['quantity'] for r in top_items_quantity), default=0)

    # Item -> location breakdown for the drill-down, precomputed server-side up
    # front (not on each click) but bounded to only the items actually shown in
    # Panel A/B — not the whole item catalog, which could be large.
    drill_item_names = sorted({r['item_name'] for r in top_items_revenue} | {r['item_name'] for r in top_items_quantity})
    item_location_map = {}
    if drill_item_names:
        try:
            loc_rows = execute_query(
                "SELECT oi.item_name AS item_name, l.name AS location_name, "
                "COALESCE(SUM(oi.total_price), 0) AS revenue, COALESCE(SUM(oi.quantity), 0) AS quantity "
                "FROM orders o JOIN order_items oi ON oi.order_id = o.id "
                "LEFT JOIN locations l ON o.location_id = l.id " + where +
                " AND oi.item_name = ANY(%s) "
                "GROUP BY oi.item_name, l.name ORDER BY oi.item_name, revenue DESC",
                tuple(params) + (drill_item_names,), fetch=True) or []
            for r in loc_rows:
                item_location_map.setdefault(r['item_name'], []).append({
                    'location_name': r['location_name'] or 'Unknown',
                    'revenue': float(r['revenue']),
                    'quantity': int(r['quantity']),
                })
        except Exception as e:
            flash(f'Error loading item location breakdown: {str(e)}', 'error')

    max_location_revenue = max((float(r['revenue']) for r in by_location), default=0)

    # Hourly breakdown for every day already shown on the Daily Revenue chart
    # (bounded by `by_day`, not the whole possible range) — precomputed here so
    # clicking a bar never triggers a new query. hourly_map: {date_iso: [{hour,
    # revenue, orders, top_item}, ...]} with all 24 hours present (0 revenue
    # where there were no sales) so the line chart draws a continuous curve.
    hourly_map = {}
    day_isos = [str(r['day']) for r in by_day]
    if day_isos:
        try:
            hourly_revenue_rows = execute_query(
                "SELECT DATE(o.created_at + INTERVAL '5 hours 30 minutes') AS day, "
                "EXTRACT(HOUR FROM o.created_at + INTERVAL '5 hours 30 minutes')::int AS hour, "
                "COUNT(*) AS orders, COALESCE(SUM(o.total_amount), 0) AS revenue "
                "FROM orders o " + where +
                " GROUP BY day, hour", tuple(params), fetch=True) or []

            # Top-selling item per (day, hour): rank items within each hour by
            # quantity sold, keep only the #1 (rn = 1). Two-step CTE — first
            # materialize the grouped (day, hour, item, qty) totals, THEN rank
            # over those already-resolved output columns. Applying ROW_NUMBER()
            # directly against a re-derived EXTRACT(...)/DATE(...) expression in
            # the same query as the GROUP BY fails in Postgres unless it's
            # byte-for-byte identical to the grouped expression (it wasn't here —
            # the grouped `hour` had a `::int` cast the PARTITION BY didn't),
            # which is what caused "column o.created_at must appear in GROUP BY".
            hourly_top_item_rows = execute_query(
                "WITH item_hour_totals AS ("
                "  SELECT DATE(o.created_at + INTERVAL '5 hours 30 minutes') AS day, "
                "         EXTRACT(HOUR FROM o.created_at + INTERVAL '5 hours 30 minutes')::int AS hour, "
                "         oi.item_name AS item_name, SUM(oi.quantity) AS qty "
                "  FROM orders o JOIN order_items oi ON oi.order_id = o.id " + where +
                "  GROUP BY day, hour, oi.item_name"
                ") "
                "SELECT day, hour, item_name FROM ("
                "  SELECT day, hour, item_name, "
                "         ROW_NUMBER() OVER (PARTITION BY day, hour ORDER BY qty DESC) AS rn "
                "  FROM item_hour_totals"
                ") ranked WHERE rn = 1", tuple(params), fetch=True) or []
            top_item_by_hour = {(str(r['day']), r['hour']): r['item_name'] for r in hourly_top_item_rows}

            for day_iso in day_isos:
                hourly_map[day_iso] = [
                    {'hour': h, 'revenue': 0.0, 'orders': 0, 'top_item': None} for h in range(24)
                ]
            for r in hourly_revenue_rows:
                day_iso = str(r['day'])
                if day_iso not in hourly_map:
                    continue
                slot = hourly_map[day_iso][r['hour']]
                slot['revenue'] = float(r['revenue'])
                slot['orders'] = r['orders']
                slot['top_item'] = top_item_by_hour.get((day_iso, r['hour']))
        except Exception as e:
            flash(f'Error loading hourly breakdown: {str(e)}', 'error')

    # Payment method x location — per-location boxes shown on donut hover.
    # Bucketed into 'cash' / 'phonepe', each list sorted by revenue descending.
    payment_location_map = {'cash': [], 'phonepe': []}
    try:
        pay_loc_rows = execute_query(
            "SELECT COALESCE(o.payment_method, 'cash') AS payment_method, l.name AS location_name, "
            "COUNT(*) AS orders, COALESCE(SUM(o.total_amount), 0) AS revenue "
            "FROM orders o LEFT JOIN locations l ON o.location_id = l.id " + where +
            " GROUP BY COALESCE(o.payment_method, 'cash'), l.name "
            "ORDER BY revenue DESC", tuple(params), fetch=True) or []
        for r in pay_loc_rows:
            bucket = payment_location_map.setdefault(r['payment_method'], [])
            bucket.append({
                'location_name': r['location_name'] or 'Unknown',
                'orders': r['orders'],
                'revenue': float(r['revenue']),
            })
    except Exception as e:
        flash(f'Error loading payment method breakdown: {str(e)}', 'error')

    # Full item sales breakdown (Feature 4) — EVERY item on the Menu for the
    # current scope, unlimited, each with its per-location split, precomputed
    # server-side once here rather than per interaction. Items with zero sales
    # this period still appear (₹0 revenue / 0 orders / 0%), and items that DID
    # sell but are no longer on the Menu (renamed/removed) are also kept —
    # union, not a replacement — so this view is never lossy for real revenue.
    # % share is relative to the total revenue across all SOLD items, so shares
    # sum to ~100% regardless of how many zero-sale menu items are included.
    item_breakdown = []
    try:
        full_item_loc_rows = execute_query(
            "SELECT oi.item_name AS item_name, l.name AS location_name, "
            "COUNT(DISTINCT o.id) AS orders, COALESCE(SUM(oi.total_price), 0) AS revenue "
            "FROM orders o JOIN order_items oi ON oi.order_id = o.id "
            "LEFT JOIN locations l ON o.location_id = l.id " + where +
            " GROUP BY oi.item_name, l.name ORDER BY oi.item_name", tuple(params), fetch=True) or []

        items_by_name = {}
        for r in full_item_loc_rows:
            entry = items_by_name.setdefault(r['item_name'], {'revenue': 0.0, 'orders': 0, 'locations': []})
            rev = float(r['revenue'])
            entry['revenue'] += rev
            entry['orders'] += r['orders']
            entry['locations'].append({
                'location_name': r['location_name'] or 'Unknown',
                'orders': r['orders'],
                'revenue': rev,
            })

        # The Menu for the current scope: this location's assigned items, or
        # the whole active chain-wide catalog when no location is selected.
        if location_filter:
            menu_rows = execute_query(
                "SELECT DISTINCT mm.name AS item_name FROM location_menu lm "
                "JOIN master_menu mm ON lm.master_menu_id = mm.id "
                "WHERE lm.location_id = %s", (location_filter,), fetch=True) or []
        else:
            menu_rows = execute_query(
                "SELECT name AS item_name FROM master_menu WHERE is_active = TRUE", fetch=True) or []
        menu_item_names = {r['item_name'] for r in menu_rows}

        total_item_revenue = sum(v['revenue'] for v in items_by_name.values())
        for name in (set(items_by_name.keys()) | menu_item_names):
            v = items_by_name.get(name, {'revenue': 0.0, 'orders': 0, 'locations': []})
            locs = sorted(v['locations'], key=lambda x: x['revenue'], reverse=True)
            item_breakdown.append({
                'item_name': name,
                'revenue': v['revenue'],
                'orders': v['orders'],
                'pct': (v['revenue'] / total_item_revenue * 100) if total_item_revenue else 0,
                'locations': locs,
            })
        # Revenue desc, then name — keeps the (many, tied-at-zero) unsold items
        # in a stable, scannable alphabetical order instead of DB-random order.
        item_breakdown.sort(key=lambda x: (-x['revenue'], x['item_name']))
    except Exception as e:
        flash(f'Error loading item sales breakdown: {str(e)}', 'error')

    locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []
    return render_template('inventory/analytics.html',
                         stats=stats, by_location=by_location, by_day=by_day,
                         top_items_revenue=top_items_revenue,
                         top_items_quantity=top_items_quantity,
                         max_item_revenue=max_item_revenue,
                         max_item_quantity=max_item_quantity,
                         item_location_map=item_location_map,
                         max_location_revenue=max_location_revenue,
                         hourly_map=hourly_map,
                         payment_location_map=payment_location_map,
                         item_breakdown=item_breakdown,
                         locations=locations, date_from=date_from, date_to=date_to,
                         location_filter=location_filter)

# ===============================
# LOCATION INVENTORY MANAGEMENT
# ===============================

@inventory_bp.route('/location-inventory')
@login_required
def location_inventory():
    """View inventory across all locations"""
    try:
        location_id = request.args.get('location_id', '')
        category = request.args.get('category', '')
        alert_only = request.args.get('alert_only', '') == '1'

        # A store-scoped manager only sees their own store's inventory.
        store = scoped_location_id()
        if store:
            location_id = store

        query = """
            SELECT li.*, mi.name as item_name, mi.category, mi.unit,
                   l.name as location_name,
                   CASE
                       WHEN li.current_stock <= li.reorder_point THEN 'low_stock'
                       WHEN li.current_stock = 0 THEN 'out_of_stock'
                       ELSE 'normal'
                   END as stock_status
            FROM location_inventory li
            JOIN master_inventory mi ON li.master_inventory_id = mi.id
            JOIN locations l ON li.location_id = l.id
            WHERE mi.is_active = TRUE
        """

        params = []
        if location_id:
            query += " AND li.location_id = %s"
            params.append(location_id)

        if category:
            query += " AND mi.category = %s"
            params.append(category)

        if alert_only:
            query += " AND li.current_stock <= li.reorder_point"

        query += " ORDER BY l.name, mi.category, mi.name"

        inventory = execute_query(query, params, fetch=True)

        # Get locations and categories for filters
        locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True)
        categories = execute_query("""
            SELECT DISTINCT mi.category
            FROM master_inventory mi
            JOIN location_inventory li ON mi.id = li.master_inventory_id
            ORDER BY mi.category
        """, fetch=True)

        return render_template('inventory/location_inventory.html',
                             inventory=inventory, locations=locations, categories=categories,
                             selected_location=location_id, selected_category=category,
                             alert_only=alert_only)
    except Exception as e:
        flash(f'Error loading location inventory: {str(e)}', 'error')
        return render_template('inventory/location_inventory.html', inventory=[], locations=[], categories=[])

@inventory_bp.route('/groceries', methods=['GET', 'POST'])
@login_required
@owner_required
def groceries():
    """Clean admin flow: add a grocery purchase and allocate it to a location.
    Creates the grocery in the catalog if new, then adds the purchased quantity
    to that location's stock. The remaining stock here is the 'leftover' the
    owner sees after store managers record their usage."""
    locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []
    location_id = request.values.get('location_id') or (str(locations[0]['id']) if locations else '')

    if request.method == 'POST':
        location_id = request.form.get('location_id') or ''
        name = (request.form.get('name') or '').strip()
        unit = (request.form.get('unit') or 'unit').strip() or 'unit'
        try:
            qty = Decimal(str(request.form.get('quantity', '0')))
        except InvalidOperation:
            qty = Decimal('-1')

        if not location_id or not name:
            flash('Choose a location and enter a grocery name.', 'error')
        elif qty <= 0:
            flash('Quantity must be greater than zero.', 'error')
        else:
            # Find-or-create the grocery in the master catalog (case-insensitive).
            mi = execute_query_one("SELECT id FROM master_inventory WHERE lower(name) = lower(%s)", (name,))
            if mi:
                mi_id = str(mi['id'])
                execute_query("UPDATE master_inventory SET unit = %s, is_active = TRUE WHERE id = %s", (unit, mi_id))
            else:
                execute_query(
                    "INSERT INTO master_inventory (name, category, unit, is_active) VALUES (%s, 'groceries', %s, TRUE)",
                    (name, unit))
                mi_id = str(execute_query_one("SELECT id FROM master_inventory WHERE lower(name) = lower(%s)", (name,))['id'])

            # Allocate: add the purchased quantity onto the location's stock.
            execute_query("""
                INSERT INTO location_inventory (location_id, master_inventory_id, current_stock,
                                                last_restock_date, last_restock_quantity)
                VALUES (%s, %s, %s, CURRENT_DATE, %s)
                ON CONFLICT (location_id, master_inventory_id)
                DO UPDATE SET current_stock = location_inventory.current_stock + EXCLUDED.current_stock,
                              last_restock_date = CURRENT_DATE,
                              last_restock_quantity = EXCLUDED.current_stock,
                              last_updated = CURRENT_TIMESTAMP
            """, (location_id, mi_id, qty, qty))
            flash(f'Allocated {qty} {unit} of {name}.', 'success')
        return redirect(url_for('inventory.groceries', location_id=location_id))

    allocated = []
    if location_id:
        allocated = execute_query("""
            SELECT mi.name, mi.unit, li.current_stock, li.master_inventory_id,
                   li.last_restock_date, li.last_restock_quantity
            FROM location_inventory li
            JOIN master_inventory mi ON mi.id = li.master_inventory_id
            WHERE li.location_id = %s AND mi.is_active = TRUE
            ORDER BY mi.name
        """, (location_id,), fetch=True) or []
    return render_template('inventory/groceries.html',
                           locations=locations, location_id=location_id, allocated=allocated)

@inventory_bp.route('/groceries/<uuid:location_id>/<uuid:item_id>/remove', methods=['POST'])
@login_required
@owner_required
def remove_grocery(location_id, item_id):
    """Remove a grocery allocation from a location."""
    execute_query("DELETE FROM location_inventory WHERE location_id = %s AND master_inventory_id = %s",
                  (str(location_id), str(item_id)))
    flash('Grocery removed from this location.', 'success')
    return redirect(url_for('inventory.groceries', location_id=str(location_id)))

@inventory_bp.route('/location-inventory/<uuid:location_id>/assign', methods=['GET', 'POST'])
@login_required
@owner_required
def assign_location_inventory(location_id):
    """Assign master inventory items to a specific location."""
    store = scoped_location_id()
    if store and str(location_id) != store:
        flash('You can only manage your own store.', 'error')
        return redirect(url_for('inventory.location_inventory'))
    try:
        location = execute_query_one("SELECT id, name FROM locations WHERE id = %s", (str(location_id),))
        if not location:
            flash('Location not found', 'error')
            return redirect(url_for('inventory.location_inventory'))

        if request.method == 'POST':
            data = request.form
            master_inventory_id = data.get('master_inventory_id')

            if not master_inventory_id:
                flash('Please select an ingredient to assign.', 'error')
                return redirect(request.url)

            try:
                current_stock = Decimal(str(data.get('current_stock', 0)))
                minimum_stock = Decimal(str(data.get('minimum_stock_level', 0)))
                maximum_stock = Decimal(str(data.get('maximum_stock_level', 0)))
                reorder_point = Decimal(str(data.get('reorder_point', 0)))
            except InvalidOperation:
                flash('Invalid numeric value provided.', 'error')
                return redirect(request.url)

            if minimum_stock < 0 or maximum_stock < 0 or reorder_point < 0 or current_stock < 0:
                flash('Stock levels cannot be negative.', 'error')
                return redirect(request.url)

            execute_query("""
                INSERT INTO location_inventory (
                    location_id, master_inventory_id, current_stock,
                    minimum_stock_level, maximum_stock_level, reorder_point
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (location_id, master_inventory_id)
                DO UPDATE SET
                    current_stock = EXCLUDED.current_stock,
                    minimum_stock_level = EXCLUDED.minimum_stock_level,
                    maximum_stock_level = EXCLUDED.maximum_stock_level,
                    reorder_point = EXCLUDED.reorder_point,
                    last_updated = CURRENT_TIMESTAMP
            """, (
                str(location_id), master_inventory_id, current_stock,
                minimum_stock, maximum_stock, reorder_point
            ))

            flash('Ingredient assigned to location inventory.', 'success')
            return redirect(request.url)

        assigned_items = execute_query("""
            SELECT li.*, mi.name, mi.unit, mi.category
            FROM location_inventory li
            JOIN master_inventory mi ON li.master_inventory_id = mi.id
            WHERE li.location_id = %s
            ORDER BY mi.category, mi.name
        """, (str(location_id),), fetch=True) or []

        available_items = execute_query("""
            SELECT mi.id, mi.name, mi.category, mi.unit
            FROM master_inventory mi
            WHERE mi.is_active = TRUE
              AND mi.id NOT IN (
                  SELECT master_inventory_id
                  FROM location_inventory
                  WHERE location_id = %s
              )
            ORDER BY mi.category, mi.name
        """, (str(location_id),), fetch=True) or []

        locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []

        return render_template('inventory/location_inventory_assign.html',
                             location=location,
                             assigned_items=assigned_items,
                             available_items=available_items,
                             locations=locations)
    except Exception as e:
        flash(f'Error assigning inventory items: {str(e)}', 'error')
        return redirect(url_for('inventory.location_inventory'))

@inventory_bp.route('/location-inventory/<uuid:location_id>/<uuid:item_id>/unassign', methods=['POST'])
@login_required
@owner_required
def unassign_location_inventory(location_id, item_id):
    """Remove an ingredient assignment from a location."""
    try:
        execute_query("""
            DELETE FROM location_inventory
            WHERE location_id = %s AND master_inventory_id = %s
        """, (str(location_id), str(item_id)))

        flash('Ingredient unassigned from location inventory.', 'success')
    except Exception as e:
        flash(f'Error removing assignment: {str(e)}', 'error')

    return redirect(url_for('inventory.assign_location_inventory', location_id=location_id))

@inventory_bp.route('/location-inventory/<uuid:location_id>/<uuid:item_id>/adjust', methods=['GET', 'POST'])
@login_required
@owner_required
def adjust_inventory(location_id, item_id):
    """Adjust inventory stock levels"""
    store = scoped_location_id()
    if store and str(location_id) != store:
        flash('You can only manage your own store.', 'error')
        return redirect(url_for('inventory.location_inventory'))
    try:
        # Get current inventory info
        inventory = execute_query_one("""
            SELECT li.*, mi.name as item_name, mi.unit, l.name as location_name
            FROM location_inventory li
            JOIN master_inventory mi ON li.master_inventory_id = mi.id
            JOIN locations l ON li.location_id = l.id
            WHERE li.location_id = %s AND li.master_inventory_id = %s
        """, (str(location_id), str(item_id)))

        if not inventory:
            flash('Inventory item not found', 'error')
            return redirect(url_for('inventory.location_inventory'))

        if request.method == 'POST':
            adjustment_type = request.form['adjustment_type']
            try:
                quantity = Decimal(str(request.form['quantity']))
            except (InvalidOperation, KeyError):
                flash('Invalid quantity value', 'error')
                return redirect(request.url)

            if quantity < 0:
                flash('Quantity must be positive', 'error')
                return redirect(request.url)

            reason = request.form['reason']
            notes = request.form.get('notes', '')

            current_stock = Decimal(str(inventory['current_stock']))
            staff_id = get_current_staff_id()

            if not staff_id:
                flash('Your account is not linked to a staff record. Please contact an administrator.', 'error')
                return redirect(request.url)

            # Calculate new stock
            if adjustment_type == 'add':
                new_stock = current_stock + quantity
            else:  # subtract
                new_stock = current_stock - quantity

            if new_stock < 0:
                flash('Cannot reduce stock below zero', 'error')
                return redirect(request.url)

            # Update inventory
            execute_query("""
                UPDATE location_inventory
                SET current_stock = %s, last_updated = CURRENT_TIMESTAMP
                WHERE location_id = %s AND master_inventory_id = %s
            """, (new_stock, str(location_id), str(item_id)))

            # Record transaction
            quantity_delta = quantity if adjustment_type == 'add' else -quantity
            execute_query("""
                INSERT INTO inventory_transactions (
                    location_id, master_inventory_id, transaction_type,
                    quantity, previous_stock, new_stock, recorded_by, notes
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (
                str(location_id), str(item_id), 'adjustment',
                quantity_delta,
                current_stock, new_stock,
                staff_id, f"{reason}: {notes}"
            ))

            flash('Inventory adjusted successfully!', 'success')
            return redirect(url_for('inventory.location_inventory'))

        return render_template('inventory/adjust_inventory.html', inventory=inventory)
    except Exception as e:
        flash(f'Error adjusting inventory: {str(e)}', 'error')
        return redirect(url_for('inventory.location_inventory'))

# ===============================
# DAILY USAGE TRACKING
# ===============================

@inventory_bp.route('/daily-usage')
@login_required
def daily_usage():
    """View and record daily inventory usage"""
    try:
        selected_date = request.args.get('date', date.today().isoformat())
        location_id = request.args.get('location_id', '')

        # Store managers only ever see their own store's records.
        store = scoped_location_id()
        if store:
            location_id = store

        # Get locations for filter
        locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True)

        # Get daily usage records
        query = """
            SELECT du.*, mi.name as item_name, mi.unit, l.name as location_name,
                   s.first_name, s.last_name,
                   e.first_name AS editor_first_name, e.last_name AS editor_last_name
            FROM daily_inventory_usage du
            JOIN master_inventory mi ON du.master_inventory_id = mi.id
            JOIN locations l ON du.location_id = l.id
            LEFT JOIN staff s ON du.recorded_by = s.id
            LEFT JOIN staff e ON du.edited_by = e.id
            WHERE du.date = %s
        """

        params = [selected_date]
        if location_id:
            query += " AND du.location_id = %s"
            params.append(location_id)

        query += " ORDER BY l.name, mi.name"

        usage_records = execute_query(query, params, fetch=True) or []
        # Mark which rows the current user may edit (owner: any; worker: own store, today).
        for r in usage_records:
            r['editable'] = _worker_can_edit(r['location_id'], r.get('date'))

        return render_template('inventory/daily_usage.html',
                             usage_records=usage_records, locations=locations,
                             selected_date=selected_date, selected_location=location_id)
    except Exception as e:
        flash(f'Error loading daily usage: {str(e)}', 'error')
        return render_template('inventory/daily_usage.html', usage_records=[], locations=[])

@inventory_bp.route('/daily-usage/record', methods=['GET', 'POST'])
@login_required
def record_daily_usage():
    """Record daily inventory usage for a location"""
    try:
        location_id = request.args.get('location_id')
        # Store managers can only record for their own store.
        store = scoped_location_id()
        if store:
            location_id = store
        record_date = request.args.get('date', date.today().isoformat())

        if not location_id:
            flash('Location is required', 'error')
            return redirect(url_for('inventory.daily_usage'))

        # Get location info
        location = execute_query_one("SELECT * FROM locations WHERE id = %s", (location_id,))
        if not location:
            flash('Location not found', 'error')
            return redirect(url_for('inventory.daily_usage'))

        if request.method == 'POST':
            # Process the form submission
            usage_data = {}
            wastage_data = {}
            consumed_data = {}  # store-manager simple mode: item_id -> qty used today
            staff_id = get_current_staff_id()

            if not staff_id:
                flash('Your account is not linked to a staff record. Please contact an administrator.', 'error')
                return redirect(request.url)

            def _f(v):
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None
            for key, value in request.form.items():
                if key.startswith('opening_'):
                    fv = _f(value)
                    if fv is not None:
                        usage_data[key.replace('opening_', '')] = {'opening': fv}
                elif key.startswith('closing_'):
                    item_id = key.replace('closing_', '')
                    fv = _f(value)
                    if item_id in usage_data and fv is not None:
                        usage_data[item_id]['closing'] = fv
                elif key.startswith('wastage_'):
                    fv = _f(value)
                    if fv is not None:
                        wastage_data[key.replace('wastage_', '')] = fv
                elif key.startswith('used_'):
                    fv = _f(value)
                    if fv is not None:
                        item_id = key.replace('used_', '')
                        # Convert grams->kg and ml->L so stock stays in its base unit.
                        unit = (request.form.get('unit_' + item_id) or '').strip().lower()
                        if unit in ('g', 'gram', 'grams', 'ml', 'milliliter', 'millilitre', 'millilitres'):
                            fv = fv / 1000.0
                        consumed_data[item_id] = fv

            # Save usage records
            for item_id, data in usage_data.items():
                opening = data['opening']
                closing = data.get('closing', opening)
                wastage = wastage_data.get(item_id, 0)
                used = opening - closing - wastage

                execute_query("""
                    INSERT INTO daily_inventory_usage (
                        location_id, master_inventory_id, date, opening_stock,
                        closing_stock, used_quantity, wastage_quantity, recorded_by
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (location_id, master_inventory_id, date)
                    DO UPDATE SET
                        opening_stock = EXCLUDED.opening_stock,
                        closing_stock = EXCLUDED.closing_stock,
                        used_quantity = EXCLUDED.used_quantity,
                        wastage_quantity = EXCLUDED.wastage_quantity,
                        recorded_by = EXCLUDED.recorded_by,
                        status = 'recorded'
                """, (
                    location_id, item_id, record_date, opening, closing,
                used, wastage, staff_id
                ))

                # The end-of-day count is the new stock level, so the manager's
                # usage/wastage reduces the stock the owner sees.
                execute_query("""
                    UPDATE location_inventory
                    SET current_stock = %s, last_updated = CURRENT_TIMESTAMP
                    WHERE location_id = %s AND master_inventory_id = %s
                """, (closing, location_id, item_id))

            # Simple consumption mode (store managers): "I used X of this item".
            # We subtract it from the current stock and add to today's usage.
            for item_id, qty in consumed_data.items():
                if not qty or qty <= 0:
                    continue
                cur = execute_query_one(
                    "SELECT current_stock FROM location_inventory WHERE location_id=%s AND master_inventory_id=%s",
                    (location_id, item_id))
                if not cur:
                    continue
                opening = float(cur['current_stock'])
                closing = max(opening - qty, 0)
                execute_query("""
                    INSERT INTO daily_inventory_usage (
                        location_id, master_inventory_id, date, opening_stock,
                        closing_stock, used_quantity, wastage_quantity, recorded_by
                    ) VALUES (%s, %s, %s, %s, %s, %s, 0, %s)
                    ON CONFLICT (location_id, master_inventory_id, date)
                    DO UPDATE SET
                        used_quantity = daily_inventory_usage.used_quantity + EXCLUDED.used_quantity,
                        closing_stock = EXCLUDED.closing_stock,
                        recorded_by = EXCLUDED.recorded_by,
                        status = 'recorded'
                """, (location_id, item_id, record_date, opening, closing, qty, staff_id))
                execute_query("""
                    UPDATE location_inventory
                    SET current_stock = %s, last_updated = CURRENT_TIMESTAMP
                    WHERE location_id = %s AND master_inventory_id = %s
                """, (closing, location_id, item_id))

            flash('Daily usage recorded successfully!', 'success')
            return redirect(url_for('inventory.daily_usage', date=record_date, location_id=location_id))

        # Get inventory items for this location
        inventory_items = execute_query("""
            SELECT li.*, mi.name, mi.unit, mi.category
            FROM location_inventory li
            JOIN master_inventory mi ON li.master_inventory_id = mi.id
            WHERE li.location_id = %s AND mi.is_active = TRUE
            ORDER BY mi.category, mi.name
        """, (location_id,), fetch=True)

        # Check if records already exist for today
        existing_records = execute_query("""
            SELECT master_inventory_id, opening_stock, closing_stock, wastage_quantity
            FROM daily_inventory_usage
            WHERE location_id = %s AND date = %s
        """, (location_id, record_date), fetch=True)

        existing_data = {str(r['master_inventory_id']): r for r in existing_records}

        return render_template('inventory/record_usage.html',
                             location=location, inventory_items=inventory_items,
                             record_date=record_date, existing_data=existing_data)
    except Exception as e:
        flash(f'Error recording daily usage: {str(e)}', 'error')
        return redirect(url_for('inventory.daily_usage'))

@inventory_bp.route('/daily-usage/<uuid:usage_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_daily_usage(usage_id):
    """Correct a single usage record. Owners may edit any; a worker may only
    edit their own store's same-day entries. Unlike the record-usage form
    (which adds to today's total in simple mode), this SETS the values, so a
    typo can actually be fixed. Edits stamp edited_at/edited_by for the admin
    and recompute location_inventory.current_stock from the corrected closing
    stock, same as the original recording does."""
    record = execute_query_one("""
        SELECT du.*, mi.name AS item_name, mi.unit, l.name AS location_name
        FROM daily_inventory_usage du
        JOIN master_inventory mi ON du.master_inventory_id = mi.id
        JOIN locations l ON du.location_id = l.id
        WHERE du.id = %s
    """, (str(usage_id),))
    if not record:
        flash('Usage record not found.', 'error')
        return redirect(url_for('inventory.daily_usage'))

    if not _worker_can_edit(record['location_id'], record['date']):
        flash('You can only edit your store\'s entries from today. Ask the owner to change older records.', 'error')
        return redirect(url_for('inventory.daily_usage'))

    owner_view = not is_store_manager()

    if request.method == 'POST':
        staff_id = get_current_staff_id()
        if not staff_id:
            flash('Your account is not linked to a staff record. Please contact an administrator.', 'error')
            return redirect(request.url)

        def _f(v, default=None):
            try:
                return float(v)
            except (TypeError, ValueError):
                return default

        opening = _f(request.form.get('opening_stock'), float(record['opening_stock'])) if owner_view else float(record['opening_stock'])
        wastage = _f(request.form.get('wastage_quantity'), float(record['wastage_quantity'] or 0)) if owner_view else float(record['wastage_quantity'] or 0)
        used = _f(request.form.get('used_quantity'))

        if used is None or used < 0:
            flash('Enter a valid used quantity.', 'error')
            return render_template('inventory/edit_daily_usage.html', record=record, owner_view=owner_view)

        closing = max(opening - used - wastage, 0)

        execute_query("""
            UPDATE daily_inventory_usage
            SET opening_stock = %s, closing_stock = %s, used_quantity = %s,
                wastage_quantity = %s, edited_at = CURRENT_TIMESTAMP, edited_by = %s
            WHERE id = %s
        """, (opening, closing, used, wastage, staff_id, str(usage_id)))

        # Keep the owner's stock view consistent with the corrected closing stock.
        execute_query("""
            UPDATE location_inventory
            SET current_stock = %s, last_updated = CURRENT_TIMESTAMP
            WHERE location_id = %s AND master_inventory_id = %s
        """, (closing, record['location_id'], record['master_inventory_id']))

        flash('Usage record updated.', 'success')
        return redirect(url_for('inventory.daily_usage', date=record['date'].isoformat(), location_id=str(record['location_id'])))

    return render_template('inventory/edit_daily_usage.html', record=record, owner_view=owner_view)

# ===============================
# LEFTOVER FOOD TRACKING
# ===============================

@inventory_bp.route('/leftover-food')
@login_required
def leftover_food():
    """Track leftover food from menu items"""
    try:
        selected_date = request.args.get('date', date.today().isoformat())
        location_id = request.args.get('location_id', '')

        # Store managers only ever see their own store's records.
        store = scoped_location_id()
        if store:
            location_id = store

        # Get locations for filter
        locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []

        # Get leftover food records
        query = """
            SELECT lft.*, mi.name as menu_item_name, l.name as location_name,
                   s.first_name, s.last_name
            FROM leftover_food_tracking lft
            JOIN master_menu mi ON lft.master_menu_id = mi.id
            JOIN locations l ON lft.location_id = l.id
            LEFT JOIN staff s ON lft.recorded_by = s.id
            WHERE lft.date = %s
        """

        params = [selected_date]
        if location_id:
            query += " AND lft.location_id = %s"
            params.append(location_id)

        query += " ORDER BY l.name, mi.name"

        leftover_records = execute_query(query, params, fetch=True) or []

        return render_template('inventory/leftover_food.html',
                             leftover_records=leftover_records, locations=locations,
                             selected_date=selected_date, selected_location=location_id)
    except Exception as e:
        flash(f'Error loading leftover food tracking: {str(e)}', 'error')
        return render_template('inventory/leftover_food.html', leftover_records=[], locations=[])

@inventory_bp.route('/leftover-food/record', methods=['GET', 'POST'])
@login_required
def record_leftover_food():
    """Record leftover food for menu items"""
    try:
        location_id = request.args.get('location_id')
        # Store managers can only record for their own store.
        store = scoped_location_id()
        if store:
            location_id = store
        record_date = request.args.get('date', date.today().isoformat())

        if not location_id:
            flash('Location is required', 'error')
            return redirect(url_for('inventory.leftover_food'))

        # Get location info
        location = execute_query_one("SELECT * FROM locations WHERE id = %s", (location_id,))
        if not location:
            flash('Location not found', 'error')
            return redirect(url_for('inventory.leftover_food'))

        if request.method == 'POST':
            # Process leftover food data
            leftover_data = {}
            staff_id = get_current_staff_id()

            if not staff_id:
                flash('Your account is not linked to a staff record. Please contact an administrator.', 'error')
                return redirect(request.url)

            def _i(v):
                try:
                    return int(float(v))
                except (TypeError, ValueError):
                    return None
            for key, value in request.form.items():
                if key.startswith('prepared_'):
                    iv = _i(value)
                    if iv is not None:
                        leftover_data[key.replace('prepared_', '')] = {'prepared': iv}
                elif key.startswith('sold_'):
                    menu_item_id = key.replace('sold_', '')
                    iv = _i(value)
                    if menu_item_id in leftover_data and iv is not None:
                        leftover_data[menu_item_id]['sold'] = iv
                elif key.startswith('disposal_'):
                    menu_item_id = key.replace('disposal_', '')
                    if menu_item_id in leftover_data:
                        leftover_data[menu_item_id]['disposal'] = value

            # Save leftover records
            for menu_item_id, data in leftover_data.items():
                prepared = data['prepared']
                sold = data.get('sold', 0)
                leftover = prepared - sold
                disposal = data.get('disposal', 'discarded')

                execute_query("""
                    INSERT INTO leftover_food_tracking (
                        location_id, master_menu_id, date, quantity_prepared,
                        quantity_sold, quantity_leftover, disposal_method, recorded_by
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (location_id, master_menu_id, date)
                    DO UPDATE SET
                        quantity_prepared = EXCLUDED.quantity_prepared,
                        quantity_sold = EXCLUDED.quantity_sold,
                        quantity_leftover = EXCLUDED.quantity_leftover,
                        disposal_method = EXCLUDED.disposal_method,
                        recorded_by = EXCLUDED.recorded_by
                """, (
                    location_id, menu_item_id, record_date, prepared, sold,
                    leftover, disposal, staff_id
                ))

            flash('Leftover food data recorded successfully!', 'success')
            return redirect(url_for('inventory.leftover_food', date=record_date, location_id=location_id))

        # Get menu items available at this location
        menu_items = execute_query("""
            SELECT lm.master_menu_id as id, mm.name, mm.category
            FROM location_menu lm
            JOIN master_menu mm ON lm.master_menu_id = mm.id
            WHERE lm.location_id = %s AND mm.is_active = TRUE
            ORDER BY mm.category, mm.name
        """, (location_id,), fetch=True)

        # Check if records already exist for today
        existing_records = execute_query("""
            SELECT master_menu_id, quantity_prepared, quantity_sold, disposal_method
            FROM leftover_food_tracking
            WHERE location_id = %s AND date = %s
        """, (location_id, record_date), fetch=True)

        existing_data = {str(r['master_menu_id']): r for r in existing_records}

        return render_template('inventory/record_leftover.html',
                             location=location, menu_items=menu_items,
                             record_date=record_date, existing_data=existing_data)
    except Exception as e:
        flash(f'Error recording leftover food: {str(e)}', 'error')
        return redirect(url_for('inventory.leftover_food'))

# ===============================
# HELPER FUNCTIONS
# ===============================

def get_inventory_stats():
    """Get inventory dashboard statistics"""
    stats = {
        'total_master_items': 0,
        'total_locations': 0,
        'total_inventory_value': 0.0,
        'low_stock_items': 0,
        'active_purchase_lists': 0,
        'pending_alerts': 0,
        'today_usage_records': 0,
        'today_leftover_records': 0
    }

    try:
        # Total master inventory items
        result = execute_query_one("SELECT COUNT(*) as count FROM master_inventory WHERE is_active = TRUE")
        stats['total_master_items'] = result['count'] if result else 0

        # Total locations with inventory
        result = execute_query_one("SELECT COUNT(DISTINCT location_id) as count FROM location_inventory")
        stats['total_locations'] = result['count'] if result else 0

        # Total inventory value
        result = execute_query_one("""
            SELECT COALESCE(SUM(li.current_stock * mi.default_cost_per_unit), 0) as total
            FROM location_inventory li
            JOIN master_inventory mi ON li.master_inventory_id = mi.id
        """)
        stats['total_inventory_value'] = float(result['total']) if result else 0.0

        # Low stock items
        result = execute_query_one("""
            SELECT COUNT(*) as count FROM location_inventory li
            WHERE li.current_stock <= li.reorder_point
        """)
        stats['low_stock_items'] = result['count'] if result else 0

        # Active purchase lists
        result = execute_query_one("""
            SELECT COUNT(*) as count FROM purchase_lists
            WHERE status IN ('draft', 'submitted', 'approved')
        """)
        stats['active_purchase_lists'] = result['count'] if result else 0

        # Pending alerts
        result = execute_query_one("""
            SELECT COUNT(*) as count FROM inventory_alerts
            WHERE is_resolved = FALSE
        """)
        stats['pending_alerts'] = result['count'] if result else 0

        # Today's usage records
        result = execute_query_one("""
            SELECT COUNT(*) as count FROM daily_inventory_usage
            WHERE date = CURRENT_DATE
        """)
        stats['today_usage_records'] = result['count'] if result else 0

        # Today's leftover records
        result = execute_query_one("""
            SELECT COUNT(*) as count FROM leftover_food_tracking
            WHERE date = CURRENT_DATE
        """)
        stats['today_leftover_records'] = result['count'] if result else 0

    except Exception as e:
        print(f"Error getting inventory stats: {e}")

    return stats

def update_purchase_list_total(list_id):
    """Update the total estimated cost of a purchase list"""
    try:
        result = execute_query_one("""
            SELECT COALESCE(SUM(total_cost), 0) as total
            FROM purchase_list_items
            WHERE purchase_list_id = %s
        """, (str(list_id),))

        total = result['total'] if result else 0.0

        execute_query("""
            UPDATE purchase_lists
            SET total_estimated_cost = %s, updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
        """, (total, str(list_id)))
    except Exception as e:
        print(f"Error updating purchase list total: {e}")
