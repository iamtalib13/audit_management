import frappe
from frappe.utils import add_days, getdate, nowdate, date_diff

def is_new_system_enabled():
	return frappe.db.get_single_value("Audit Management Settings", "use_new_system")

def get_working_days(start_date, end_date):
    """
    Calculates working days between two dates, excluding weekends.
    Frappe has built-in holiday list support, but for simplicity here we exclude Sat/Sun.
    """
    if not start_date or not end_date:
        return 0
    
    start = getdate(start_date)
    end = getdate(end_date)
    
    count = 0
    curr = start
    while curr <= end:
        if curr.weekday() < 5: # 0-4 is Mon-Fri
            count += 1
        curr = add_days(curr, 1)
    return count

def update_audit_aging(doc):
    """Calculates aging from creation date to now (or closure date)."""
    start_date = getdate(doc.creation)
    end_date = getdate(doc.modified) if doc.status == "Closed" else getdate(nowdate())
    
    doc.aging = get_working_days(start_date, end_date)
    
def get_user_allowed_divisions(user=None):
    """
    Fetch all divisions user can access.

    Includes:
    - User's own division
    - Cross division mappings from settings
    """

    if not user:
        user = frappe.session.user

    settings = frappe.get_single("Audit Management Settings")

    # User-specific override: users listed in 'All Division Access Users' can access all divisions
    all_div_raw = getattr(settings, "all_division_users", "") or ""
    if all_div_raw.strip():
        configured_tokens = {
            t.strip().lower() for t in all_div_raw.replace("\n", ",").split(",") if t.strip()
        }
        emp_id = frappe.db.get_value("Employee", {"user_id": user}, "name")
        user_tokens = {user.lower()}
        if emp_id:
            user_tokens.add(str(emp_id).lower())
        if configured_tokens.intersection(user_tokens):
            all_divs = frappe.get_all("Division", pluck="name", ignore_permissions=True)
            if all_divs:
                return [d for d in all_divs if d]

    # Get employee division
    user_div = frappe.db.get_value(
        "Employee",
        {"user_id": user},
        "custom_division"
    )

    if not user_div:
        return []

    allowed_divisions = {user_div}

    if not getattr(settings, "division_permissions", None):
        return [d for d in allowed_divisions if d]

    # Add mapped divisions
    for row in settings.division_permissions:
        if (
            row.source_division == user_div
            and row.allowed_division
        ):
            allowed_divisions.add(row.allowed_division)

    return [d for d in allowed_divisions if d]