# Copyright (c) 2024, Sahayog and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from audit_management.audit_management.utils import is_new_system_enabled, get_user_allowed_divisions


class AuditLevel(Document):
    def before_insert(self):
        if not self.division:
            self.division = get_user_division()

    def validate(self):
        self.validate_duplicate()
        if is_new_system_enabled():
            self.remove_blank_rows()
            self.update_employee_emails()
        else:
            self.sync_new_to_old_stages()

    def validate_duplicate(self):
        """Prevents duplicate record creation for same branch + division combo."""
        if not self.is_new():
            return

        duplicate = frappe.db.exists(
            "Audit Level",
            {
                "sahayog_branch": self.sahayog_branch,
                "division": self.division
            }
        )
        if duplicate:
            frappe.throw(
                frappe._("An Audit Level configuration already exists for Branch: <b>{0}</b> and Division: <b>{1}</b>.").format(
                    self.sahayog_branch, self.division
                )
            )

    def remove_blank_rows(self):
        cleaned_rows = []
        if hasattr(self, "audit_stages"):
            for row in self.audit_stages:
                if row.stage and row.stage_name and row.employee:
                    cleaned_rows.append(row)
            self.audit_stages = cleaned_rows

    def update_employee_emails(self):
        """If email is manually entered in Audit Stages, update it in Employee doctype."""
        if not hasattr(self, "audit_stages"):
            return

        for row in self.audit_stages:
            if row.employee and row.email:
                # Check if employee already has this email
                current_email = frappe.db.get_value(
                    "Employee", row.employee, "company_email")
                if not current_email and row.email:
                    # Update Employee doctype
                    frappe.db.set_value(
                        "Employee", row.employee, "company_email", row.email)
                    frappe.msgprint(
                        frappe._("Updated email for Employee {0}").format(row.employee))

    def sync_new_to_old_stages(self):
        """Syncs child table data to old hardcoded stage fields for backward compatibility."""
        if not hasattr(self, "audit_stages"):
            return

        # Mapping prefix to stage number
        mapping = {
            "1": "stage_1_bm", "2": ["stage_2_dh", "stage_2_com"], "3": ["stage_3_rm", "stage_3_rom"],
            "4": ["stage_4_zm", "stage_4_zom"], "5": "stage_5_gm", "6": "stage_6_hr",
            "7": "stage_7_chro", "8": "stage_8_coo", "9": "stage_9_cfo", "10": "stage_10_ceo"
        }

        for row in self.audit_stages:
            stage_num = str(row.stage)
            prefix_data = mapping.get(stage_num)
            if not prefix_data:
                continue

            prefixes = [prefix_data] if isinstance(
                prefix_data, str) else prefix_data

            # Find which prefix matches this stage name (e.g., DH vs COM)
            for p in prefixes:
                prefix_label = p.split("_")[-1].upper()
                row_label = (row.stage_name or "").strip().upper()
                
                # If name matches exactly or it's a single prefix stage
                if len(prefixes) == 1 or prefix_label == row_label:
                    self.set(f"{p}_emp_id", row.employee)
                    self.set(f"{p}_name", row.employee_name)
                    self.set(f"{p}_user_id", row.user_id)
                    self.set(f"{p}_mail", row.email)

                    # Also update employee email if manually typed in old system
                    if row.employee and row.email:
                        current_email = frappe.db.get_value(
                            "Employee", row.employee, "company_email")
                        if not current_email:
                            frappe.db.set_value(
                                "Employee", row.employee, "company_email", row.email)

    def autoname(self):
        # Fetch SOL ID from linked Sahayog Branch
        if not self.sahayog_branch:
            # Fallback to legacy field if sahayog_branch is not yet selected during migration
            branch_to_use = self.sahayog_branch or self.emp_branch
            if not branch_to_use:
                frappe.throw("Sahayog Branch is mandatory for naming.")
        else:
            branch_to_use = self.sahayog_branch

        sol_id = frappe.db.get_value(
            "Sahayog Branch",
            branch_to_use,
            "sol_id"
        ) or "NA"

        division = (self.division or "").strip()

        # Generate smart division abbreviation
        words = division.split()

        if len(words) == 1:
            # Single word → first 3 chars
            division_abbr = words[0][:3].upper()

        elif words[0].isupper() and len(words[0]) <= 5:
            # Existing acronym like JLL, HR, IT
            division_abbr = words[0].upper()

        else:
            # Multi-word → initials
            division_abbr = "".join(word[0] for word in words).upper()

        self.name = f"{sol_id}-{division_abbr}"            
@frappe.whitelist()
def fetch_employee(employee_id):
    """Fetch employee data safely using Frappe API instead of raw SQL."""
    employee = frappe.db.get_value("Employee", employee_id,
                                   ["employee_name", "user_id", "designation",
                                       "branch", "company_email"],
                                   as_dict=True
                                   )

    # Return as a list to maintain compatibility with the JS callback expectations
    return [employee] if employee else []


@frappe.whitelist()
def get_user_division(user=None):
    """Fetch division of user from Employee"""

    if not user:
        user = frappe.session.user

    # Get Employee linked to user
    employee = frappe.db.get_value(
        "Employee",
        {"user_id": user},
        ["custom_division", "department"],
        as_dict=True
    )

    if not employee:
        return None

    # Prefer custom_division, fallback to department
    return employee.custom_division or employee.department


@frappe.whitelist()
def branch_query(doctype, txt, searchfield, start, page_len, filters):
    """Query to display sol_id and branch in Link field."""
    return frappe.db.sql(f"""
        SELECT 
            name, 
            CONCAT(sol_id, '-', branch) as description
        FROM 
            `tabSahayog Branch`
        WHERE 
            (name LIKE %(txt)s OR sol_id LIKE %(txt)s OR branch LIKE %(txt)s)
        ORDER BY 
            name ASC
        LIMIT 
            %(start)s, %(page_len)s
    """, {
        "txt": f"%{txt}%",
        "start": start,
        "page_len": page_len
    })


# -------------------------
# PERMISSION LOGIC (FINAL)
# -------------------------

def get_permission_query_conditions(user=None):
    if not user:
        user = frappe.session.user

    roles = frappe.get_roles(user)

    # System Admins see everything
    if "Administrator" in roles or "System Manager" in roles or "Audit Manager" in roles:
        return ""

    # Check stage user assignment
    stage_user_condition = f"`tabAudit Level`.`name` IN (SELECT parent FROM `tabAudit Items` WHERE `user_id` = {frappe.db.escape(user)})"

    from audit_management.audit_management.doctype.my_audits.my_audits import (
        PARTIAL_AUDIT_MANAGER_ROLES,
        get_user_allowed_sol_ids,
    )

    if PARTIAL_AUDIT_MANAGER_ROLES.intersection(roles):
        allowed_sol_ids = get_user_allowed_sol_ids(user)
        if not allowed_sol_ids:
            return stage_user_condition
        sol_ids_sql = ", ".join([frappe.db.escape(str(s)) for s in allowed_sol_ids])
        return f"(`tabAudit Level`.`sahayog_branch` IN ({sol_ids_sql}) OR {stage_user_condition})"

    # Division check
    allowed_divisions = get_user_allowed_divisions(user)
    if not allowed_divisions:
        return stage_user_condition

    divisions_sql = ", ".join([frappe.db.escape(d) for d in allowed_divisions])

    return f"(`tabAudit Level`.`division` IN ({divisions_sql}) OR {stage_user_condition})"


def has_permission(doc, ptype, user=None):
    if not user:
        user = frappe.session.user

    roles = frappe.get_roles(user)

    # 1. System Admins see everything
    if "Administrator" in roles or "System Manager" in roles or "Audit Manager" in roles:
        return True

    from audit_management.audit_management.doctype.my_audits.my_audits import (
        PARTIAL_AUDIT_MANAGER_ROLES,
        get_user_allowed_sol_ids,
    )

    is_partial_manager = bool(PARTIAL_AUDIT_MANAGER_ROLES.intersection(roles))

    # 2. CREATE check
    if ptype == "create":
        return "Audit Member" in roles or is_partial_manager

    # 3. Check if user is assigned in audit_stages child table
    if hasattr(doc, "audit_stages"):
        for row in doc.audit_stages:
            if row.get("user_id") == user:
                return True

    # 4. Zone / Region (Report Preference) check for Partial Audit Managers
    if is_partial_manager:
        allowed_sol_ids = get_user_allowed_sol_ids(user)
        if not allowed_sol_ids:
            return False
        doc_branch = doc.get("sahayog_branch") if hasattr(doc, "get") else None
        if not doc_branch and getattr(doc, "is_new", lambda: False)():
            return True
        return str(doc_branch) in [str(s) for s in allowed_sol_ids]

    # 5. Get allowed divisions
    allowed_divisions = get_user_allowed_divisions(user)
    if not allowed_divisions:
        return False

    # 6. Division Check (Mandatory for everyone except Admins)
    doc_division = doc.get("division")
    # If doc is new and doesn't have a division yet, allow initialization if they have the role
    if not doc_division and doc.is_new():
        return "Audit Member" in roles

    return doc_division in allowed_divisions