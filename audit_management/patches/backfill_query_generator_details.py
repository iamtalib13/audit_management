import frappe
from audit_management.audit_management.doctype.my_audits.my_audits import (
    get_employee_generator_details,
)

# This patch script is used to backfill the query generator details in the "My Audits" records. 
def execute():
    audits = frappe.get_all("My Audits",
        fields=[
            "name", "owner",
            "query_generated_by_empid",
            "query_generated_by_branch_name",
            "query_generated_by_zone",
            "query_generated_by_region",
        ],
    )
    cache = {}
    for row in audits:
        key = (row.query_generated_by_empid or "", row.owner or "")
        if key not in cache:
            cache[key] = get_employee_generator_details(
                employee_id=row.query_generated_by_empid,
                user_id=row.owner,
            )
        emp = cache[key]
        if not emp:
            continue
        # Update the My Audits record with the employee details if they are missing
        updates = {}
        if not row.query_generated_by_empid and emp.get("name"):
            updates["query_generated_by_empid"] = emp["name"]
        if not row.query_generated_by_branch_name and emp.get("branch_name"):
            updates["query_generated_by_branch_name"] = emp["branch_name"]
        if not row.query_generated_by_zone and emp.get("zone"):
            updates["query_generated_by_zone"] = emp["zone"]
        if not row.query_generated_by_region and emp.get("region"):
            updates["query_generated_by_region"] = emp["region"]

        if updates:
            frappe.db.set_value("My Audits", row.name, updates, update_modified=False)
