# Copyright (c) 2024, Sahayog and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import now, time_diff_in_seconds, time_diff_in_hours, getdate, nowdate, format_datetime
from audit_management.audit_management.utils import (
    get_working_days,
    update_audit_aging,
    get_user_allowed_divisions,
    is_all_division_user,
)


class MyAudits(Document):
    def onload(self):
        # 1. AUTO-REPAIR OLD/DRAFT RECORDS ON LOAD:
        # If child table is missing, populate it so UI/Tracker works
        if not self.audit_stages and self.emp_branch:
            self.repair_audit_stages()

    def validate(self):
        update_audit_aging(self)
        if self.status == "Closed":
            self.validate_resolution_fields()
            self.validate_checklist_for_closure()
        
        # Sync auditor_name and branch to all checklist items for reporting
        self.sync_checklist_meta()
        
        # Prevent stage users from removing/deleting attachments
        self.validate_attachment_removal()

        # Enforce mandatory fields only when sending/dispatching (not during initial branch draft save)
        if self.status != "Draft":
            # Prevent anyone except case creator or Admin from editing audit_query_box after submission
            if not self.is_new() and self.has_value_changed("audit_query_box"):
                old_doc = self.get_doc_before_save()
                if old_doc and old_doc.status != "Draft":
                    is_admin = (
                        frappe.session.user == "Administrator"
                        or "System Manager" in frappe.get_roles()
                    )
                    is_creator = self.owner == frappe.session.user
                    if not (is_admin or is_creator):
                        frappe.throw(
                            _("Only the case creator or Administrator can edit Query Description after submission.")
                        )

            for field in ["query_type", "primary_nature", "department_alignment"]:
                if not self.get(field):
                    frappe.throw(_("{0} is mandatory to send query").format(self.meta.get_label(field)))

            # Sync checklist completion status without blocking dispatch
            self.validate_checklist_completion()
        else:
            # Sync completion status while in Draft
            if getattr(self, "checklist_items", None):
                unanswered = [row.idx for row in self.checklist_items if not row.response]
                self.checklist_completed = 1 if not unanswered else 0

    def validate_checklist_completion(self):
        if getattr(self, "checklist_items", None):
            unanswered = [row.idx for row in self.checklist_items if not row.response]
            self.checklist_completed = 0 if unanswered else 1

    def before_insert(self):
        # 1. Force the status to Draft upon creation
        if not self.status:
            self.status = "Draft"
            
        # 2. Get logged-in user and fetch their Employee record
        logged_in_user = frappe.session.user
        employee = get_employee_generator_details(user_id=logged_in_user)

        if not employee:
            frappe.throw(
                _("No Employee record found for logged-in user: <b>{0}</b>. Please check HR master data.").format(logged_in_user))

        # 3. SET GENERATOR DATA (Essential for 'respond' activity mails)
        self.query_generated_by_empid = employee.name
        self.query_generated_by_name = employee.employee_name
        self.query_generated_by_designation = employee.designation
        self.query_generated_by_branch = employee.branch
        self.query_generated_by_branch_name = employee.branch_name
        self.query_generated_by_zone = employee.zone
        self.query_generated_by_region = employee.region
        self.query_generated_by_mail = employee.company_email

        # 4. Set emp_division from Employee unless user has All Division access
        if is_all_division_user(logged_in_user):
            if not self.emp_division:
                if self.emp_branch and frappe.db.exists("Audit Level", self.emp_branch):
                    self.emp_division = frappe.db.get_value("Audit Level", self.emp_branch, "division")
                if not self.emp_division:
                    self.emp_division = employee.custom_division
        else:
            self.emp_division = employee.custom_division

        if not self.emp_division:
            frappe.throw(
                _("Division is not set for Employee: <b>{0}</b>. Please update HR master data.").format(employee.employee_name))

        if not self.emp_branch:
            frappe.throw(_("Branch is mandatory to create an Audit Query."))

        # ==========================================================
        # 5. Fetch the exact Audit Level document directly!
        # ==========================================================
        if not frappe.db.exists("Audit Level", self.emp_branch):
            frappe.throw(
                _("The selected Audit Level <b>{0}</b> does not exist.").format(self.emp_branch))

        audit_level = frappe.get_doc("Audit Level", self.emp_branch)

        # 5.1 Set branch_name for naming (fallback if JS didn't set it)
        if not self.branch_name:
            self.branch_name = audit_level.branch_name

        # 6. Validate division
        if audit_level.division != self.emp_division:
            frappe.throw(_("Audit Level division mismatch: Expected {0}, found {1}.").format(
                self.emp_division, audit_level.division))

        # 7. Populate audit_stages if empty
        if not self.audit_stages:
            self.set("audit_stages", [])
            for row in audit_level.audit_stages:
                designation = ""
                if row.employee:
                    designation = frappe.db.get_value("Employee", row.employee, "designation") or ""
                self.append("audit_stages", {
                    "stage": row.stage,
                    "stage_name": row.stage_name,
                    "employee": row.employee,
                    "user_id": row.user_id,
                    "employee_name": row.employee_name,
                    "designation": designation,
                    "email": row.email,
                    "status": "" # Start as empty, not Pending
                })

        # 8. Populate default Audit Checklist items if empty and query_type is Audit Report Compliance (exclude JLL division)
        if getattr(self, "query_type", None) == "Audit Report Compliance" and getattr(self, "emp_division", None) != "JLL":
            self.populate_default_checklist()

    def sync_checklist_meta(self):
        auditor = self.query_generated_by_name or frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "employee_name") or self.owner
        branch = self.emp_branch or self.branch_name or ""
        if getattr(self, "checklist_items", None):
            for row in self.checklist_items:
                if not row.auditor_name and auditor:
                    row.auditor_name = auditor
                if not row.branch and branch:
                    row.branch = branch

    def populate_default_checklist(self):
        if not getattr(self, "checklist_items", None):
            import os
            import json
            json_path = os.path.join(os.path.dirname(__file__), "checklist_questions.json")
            if os.path.exists(json_path):
                with open(json_path, "r", encoding="utf-8") as f:
                    questions = json.load(f)
                auditor = self.query_generated_by_name or ""
                branch = self.emp_branch or self.branch_name or ""
                for item in questions:
                    self.append("checklist_items", {
                        "auditor_name": auditor,
                        "branch": branch,
                        "section": item.get("section"),
                        "category": item.get("category"),
                        "question": item.get("question"),
                        "response": "",
                        "remarks": ""
                    })

    def before_save(self):
        # 1. POPULATE/REPAIR AUDIT STAGES: If child table is missing or empty, populate it from Audit Level
        if not self.audit_stages and self.emp_branch:
            self.repair_audit_stages()

        # SKIP SYNC IF ROLLBACK IS IN PROGRESS
        if self.query_status and "Rollback" in self.query_status:
            return

        # 2. Sync Child Table to Hardcoded Fields (Keep for background/reporting compatibility)
        # In the new system, Child Table is the primary source of truth.
        self.sync_new_to_old()

        # 3. Sync Hardcoded Fields to Child Table (ONLY FOR LEGACY MIGRATION)
        # If the record is already using the new system (has stages), we stop prioritizing old fields.
        if self.status != "Draft" and any(r.status for r in self.audit_stages):
             # Once a child table row has status, it means migration is done.
             # We only sync old to new if child table row is empty but old field has data.
             self.sync_old_to_new(migration_only=True)
        else:
             self.sync_old_to_new()

        # 4. Disable standard notifications if new system is active
        settings = frappe.get_single("Audit Management Settings")
        if settings.use_new_system:
            self.flags.ignore_notifications = True

    def repair_audit_stages(self):
        """Auto-populates child table for old records using Audit Level master."""
        if not self.emp_branch:
            return

        # Only populate if not already present
        if not self.audit_stages:
            audit_level = frappe.get_doc("Audit Level", self.emp_branch)

            self.set("audit_stages", [])

            for row in audit_level.audit_stages:
                designation = ""
                if row.employee:
                    designation = frappe.db.get_value("Employee", row.employee, "designation") or ""
                
                self.append("audit_stages", {
                    "stage": row.stage,
                    "stage_name": row.stage_name,
                    "employee": row.employee,
                    "user_id": row.user_id,
                    "employee_name": row.employee_name,
                    "designation": designation,
                    "email": row.email,
                    "status": "" 
                })
            
            # Immediately sync from legacy data to child table
            self.sync_old_to_new()

    def sync_old_to_new(self, migration_only=False):
        """Syncs hardcoded fields to the child table."""
        if not self.audit_stages:
            return

        mapping = self.get_prefix_mapping()
        for m in mapping:
            prefix = m["prefix"]
            user_id = self.get(f"{prefix}_user_id")
            if not user_id:
                continue

            # Find matching row in child table
            row = self.find_matching_row(
                user_id, m["stage"], m["label"], prefix)
            if row:
                if migration_only and row.status:
                    # Skip if already migrated and has status in child table
                    continue

                old_status = self.get(f"{prefix}_user_status")
                old_resp = self.get(f"{prefix}_response_box")

                if self.status != "Draft" and old_status and row.status != old_status:
                    # PROTECTION: Never downgrade responded or overdue rows if legacy field is lagging
                    if row.status == "Responded" and old_status in ["Pending", "No Response"]:
                        continue

                    if row.status == "No Response" and old_status == "Pending":
                        continue

                    # Normal sync for valid states
                    row.status = old_status

                # RESEND PROTECTION: If child table has status but legacy is empty, 
                # do not overwrite child (happens during resend before save)
                if not old_status and row.status:
                    pass 

                # Ensure we only sync response if it doesn't already exist in child table
                if (
                    old_resp
                    and str(old_resp).strip()
                    and (
                        not row.response
                        or not str(row.response).strip()
                    )
                ):
                    row.response = old_resp

                old_pend = self.get(f"{prefix}_pending_time")
                if old_pend and row.pending_time != old_pend:
                    row.pending_time = old_pend

    def sync_new_to_old(self):
        """Syncs child table data back to hardcoded fields and updates tracking."""
        if not self.audit_stages:
            return

        mapping = self.get_prefix_mapping()
        max_level = 0

        for row in self.audit_stages:
            prefix = None
            stage_name_clean = (row.stage_name or "").strip().lower()
            
            for m in mapping:
                # Use strict exact matching to prevent overlaps (e.g., HR in CHRO)
                if m["label"].lower() == stage_name_clean:
                    prefix = m["prefix"]
                    break
            
            if prefix:
                self.set(f"{prefix}_name", row.employee_name)
                self.set(f"{prefix}_mail", row.email)
                
                # Update status if different
                if self.get(f"{prefix}_user_status") != row.status:
                    self.set(f"{prefix}_user_status", row.status)
                    
                self.set(f"{prefix}_response_box", row.response)
                self.set(f"{prefix}_attach_box", row.attachment)
                if row.pending_time:
                    self.set(f"{prefix}_pending_time", row.pending_time)

                if row.status in ["Pending", "Responded", "No Response"]:
                    try:
                        lvl = int(row.stage)
                        if lvl > max_level:
                            max_level = lvl
                    except:
                        pass
        
        # Update Operational Tracking Level
        if max_level > 0:
            if max_level <= 1:
                self.current_escalation_level = "Level 1"
            elif max_level <= 3:
                self.current_escalation_level = "Level 2"
            else:
                self.current_escalation_level = "Level 3"

    def find_matching_row(self, user_id, stage_num, stage_label, prefix):
        """Helper to find a row in audit_stages. Prioritizes stage identification over user_id."""
        # 1. First attempt: Match by Stage Number AND Label (Safest)
        for row in self.audit_stages:
            if str(row.stage) == str(stage_num) and (row.stage_name or "").strip().lower() == stage_label.lower():
                return row

        # 2. Second attempt: Match by user_id AND Label (Good for shared users)
        if user_id:
            for row in self.audit_stages:
                if row.user_id == user_id and (row.stage_name or "").strip().lower() == stage_label.lower():
                    return row

        # 3. Third attempt: Match by stage_name only
        for row in self.audit_stages:
            if (row.stage_name or "").strip().lower() == stage_label.lower():
                return row

        # 4. Fallback: User ID match (Least preferred as it causes overlaps for shared users)
        if user_id:
            for row in self.audit_stages:
                if row.user_id == user_id:
                    return row
                    
        return None

    def get_prefix_mapping(self):
        """Standard mapping used for both sync and migration."""
        return [
            {"prefix": "bm", "stage": "1", "label": "BM"},
            {"prefix": "dh", "stage": "2", "label": "DH"},
            {"prefix": "com", "stage": "2", "label": "COM"},
            {"prefix": "rm", "stage": "3", "label": "RM"},
            {"prefix": "rom", "stage": "3", "label": "ROM"},
            {"prefix": "zm", "stage": "4", "label": "ZM"},
            {"prefix": "zom", "stage": "4", "label": "ZOM"},
            {"prefix": "gm", "stage": "5", "label": "GM"},
            {"prefix": "hr", "stage": "6", "label": "HR"},
            {"prefix": "chro", "stage": "7", "label": "CHRO"},
            {"prefix": "coo", "stage": "8", "label": "COO"},
            {"prefix": "cfo", "stage": "9", "label": "CFO"},
            {"prefix": "ceo", "stage": "10", "label": "CEO"}
        ]

    def validate_attachment_removal(self):
        """Prevent stage users (non-audit-team) from removing/deleting attachments."""
        if self.is_new():
            return

        # Skip validation for rollback and audit team operations
        if getattr(self, 'flags', {}).get('skip_attachment_validation'):
            return

        user_roles = frappe.get_roles(frappe.session.user)
        is_audit_team = bool({"Audit Manager", "Audit Member", "Zonal Audit Manager", "Regional Audit Manager"}.intersection(user_roles))
        if is_audit_team:
            return

        # Get previous doc to compare
        old_doc = self.get_doc_before_save()
        if not old_doc:
            return

        # Check child table attachment fields
        old_stages = {row.name: row for row in (old_doc.audit_stages or []) if row.name}
        for row in self.audit_stages:
            if row.name and row.name in old_stages:
                old_row = old_stages[row.name]
                if old_row.attachment and not row.attachment:
                    frappe.throw(
                        _("Stage users cannot remove attachments. Only Audit Members can delete attachments.")
                    )

        # Check legacy *_attach_box fields
        attach_box_fields = [
            "audit_attach_box", "bm_attach_box", "dh_attach_box", "com_attach_box",
            "rm_attach_box", "rom_attach_box", "zm_attach_box", "zom_attach_box",
            "gm_attach_box", "hr_attach_box", "coo_attach_box", "ceo_attach_box"
        ]
        for field in attach_box_fields:
            old_val = old_doc.get(field)
            new_val = self.get(field)
            if old_val and not new_val:
                frappe.throw(
                    _("Stage users cannot remove attachments. Only Audit Members can delete attachments.")
                )

    def validate_resolution_fields(self):
        """Mandatory fields for query resolution."""
        mandatory_fields = [
            "rca_category",
            "closing_remark"
        ]
        for field in mandatory_fields:
            if not self.get(field):
                frappe.throw(_("Field '{0}' is mandatory for query resolution.").format(
                    self.meta.get_label(field)))

    def validate_checklist_for_closure(self):
        """Enforce checklist completion before a case can be closed (only for new cases with Audit Report Compliance and branch not disabled, excluding JLL)."""
        if getattr(self, "emp_division", None) == "JLL":
            return

        is_new_case = self.is_new() or (self.creation and str(self.creation) >= "2026-11-02")
        if is_checklist_disabled_for_branch(self.emp_branch):
            return

        if is_new_case and getattr(self, "query_type", None) == "Audit Report Compliance" and getattr(self, "checklist_items", None):
            unanswered = [row.idx for row in self.checklist_items if not row.response]
            if unanswered:
                self.checklist_completed = 0
                frappe.throw(
                    _("Cannot close audit query until all Audit Checklist questions are answered. ({0} questions pending)").format(len(unanswered))
                )
            else:
                self.checklist_completed = 1


def is_checklist_disabled_for_branch(emp_branch):
    """Check if audit checklist is disabled for the branch via linked Sahayog Branch."""
    if not emp_branch:
        return False
    sahayog_branch = frappe.db.get_value("Audit Level", emp_branch, "sahayog_branch")
    if sahayog_branch and frappe.db.has_column("Sahayog Branch", "disable_audit_checklist"):
        return bool(frappe.db.get_value("Sahayog Branch", sahayog_branch, "disable_audit_checklist"))
    return False


@frappe.whitelist()
def is_checklist_disabled(emp_branch):
    return is_checklist_disabled_for_branch(emp_branch)


def populate_audit_stages(doc):
    """Populates audit_stages from Audit Level."""
    if not doc.emp_branch:
        doc.set("audit_stages", [])
        return

    audit_level = frappe.get_doc("Audit Level", doc.emp_branch)
    doc.set("audit_stages", [])

    for row in audit_level.audit_stages:
        designation = ""
        if row.employee:
            designation = frappe.db.get_value("Employee", row.employee, "designation") or ""
        
        doc.append("audit_stages", {
            "stage": row.stage,
            "stage_name": row.stage_name,
            "employee": row.employee,
            "user_id": row.user_id,
            "employee_name": row.employee_name,
            "designation": designation,
            "email": row.email,
            "status": ""
        })





@frappe.whitelist()
def get_audit_level_stages(emp_branch):
    """Fetch audit stages for a branch from its Audit Level document."""
    if not emp_branch or not frappe.db.exists("Audit Level", emp_branch):
        return []
    audit_level = frappe.get_doc("Audit Level", emp_branch)
    stages = []
    for row in audit_level.audit_stages:
        designation = ""
        if row.employee:
            designation = frappe.db.get_value("Employee", row.employee, "designation") or ""
        stages.append({
            "stage": row.stage,
            "stage_name": row.stage_name,
            "employee": row.employee,
            "user_id": row.user_id,
            "employee_name": row.employee_name,
            "designation": designation,
            "email": row.email,
            "status": ""
        })
    return stages


@frappe.whitelist()
def send_to_all_stages(docname):
    doc = frappe.get_doc("My Audits", docname)
    
    if doc.status != "Draft":
        frappe.throw("Only Draft requests can be sent to all stages.")

    if not doc.get("audit_stages"):
        frappe.throw("No stages found to assign.")

    # Pre-validate: Check all stage users have email before sending
    missing_email_stages = []
    for row in doc.get("audit_stages"):
        if row.stage_name and not row.email:
            missing_email_stages.append(row.stage_name)
    if missing_email_stages:
        frappe.throw(
            _("Cannot send: Email address is missing for stage(s): <b>{0}</b>. "
              "Please update emails in Audit Items table first.").format(", ".join(missing_email_stages))
        )

    for row in doc.get("audit_stages"):
        if row.user_id:
            row.status = "Pending"
            row.pending_time = frappe.utils.now()
            
            # Share document
            frappe.share.add(doc.doctype, doc.name, row.user_id, read=1, write=1, share=1, notify=0)
            
            # Send Notification
            send_stage_notification(doc, row, action="assign")
            
    doc.status = "Pending"
    doc.query_status = "Pending From All Stages"
    doc.save(ignore_permissions=True)
    
    return "Query sent to all stages successfully!"

@frappe.whitelist()
def send_to_next_stage(docname):
    doc = frappe.get_doc("My Audits", docname)
    next_row = None

    # Find first row that is not responded/skipped and not pending
    for row in doc.audit_stages:
        if not row.status:
            next_row = row
            break

    if next_row:
        # Pre-validate: Check stage user has email
        if not next_row.email:
            frappe.throw(
                _("Cannot send: Email address is missing for stage <b>{0}</b>. "
                  "Please update email in Audit Items table first.").format(next_row.stage_name)
            )

        next_row.status = "Pending"
        next_row.pending_time = now()
        doc.query_status = f"Pending From {next_row.stage_name}"
        doc.status = "Pending"

        # Share document with the user (notify=0 to prevent redundant background queue emails)
        frappe.share.add(doc.doctype, doc.name,
                         next_row.user_id, read=1, write=1, notify=0)

        doc.save()

        # Send Custom Email immediately (New System)
        send_stage_notification(doc, next_row, action="assign")
        return _("Query sent to {0}").format(next_row.stage_name)
    else:
        return _("No more stages to send to.")


def send_stage_notification(doc, stage_row, action="assign"):
    """
    Sends dynamic notification using Email Template.
    action: "assign" (when query is sent to a stage) or "respond" (when a stage responds)
    """
    settings = frappe.get_single("Audit Management Settings")
    template_name = settings.use_new_email_template

    if not template_name:
        return

    # 1. Determine GM stage index and target stage index
    gm_idx = None
    if doc.audit_stages:
        for idx, r in enumerate(doc.audit_stages):
            st_name = (r.stage_name or "").strip().upper()
            if st_name == "GM" or st_name.startswith("GM "):
                gm_idx = idx
                break

    target_idx = None
    if stage_row and doc.audit_stages:
        for idx, r in enumerate(doc.audit_stages):
            if r.name == stage_row.name or (r.stage_name and r.stage_name == stage_row.stage_name):
                target_idx = idx
                break

    # If action is 'assign' and target stage is GM or AFTER GM, skip email completely
    if action == "assign" and target_idx is not None and gm_idx is not None and target_idx >= gm_idx:
        return

    # Check if target stage_row itself is GM or CXO level stage by name
    if action == "assign" and stage_row and (stage_row.stage_name or "").strip().upper() in ["GM", "HR", "CHRO", "COO", "CEO"]:
        return

    # Fetch CXO level employee emails to exclude (checks 'cxo_level' & 'custom_cxo_level')
    cxo_emails = set()
    try:
        col_name = "cxo_level" if frappe.db.has_column("Employee", "cxo_level") else ("custom_cxo_level" if frappe.db.has_column("Employee", "custom_cxo_level") else None)
        if col_name:
            emp_list = frappe.get_all("Employee", filters={col_name: 1}, fields=["user_id", "company_email", "prefered_email", "personal_email"])
            for emp in emp_list:
                for f in ["user_id", "company_email", "prefered_email", "personal_email"]:
                    val = (emp.get(f) or "").strip().lower()
                    if val and "@" in val:
                        cxo_emails.add(val)
    except Exception:
        pass

    # If target stage user is a CXO level employee, skip sending email completely
    if action == "assign" and stage_row and stage_row.email:
        target_email = stage_row.email.strip().lower()
        if target_email in cxo_emails:
            return

    # 1. Determine Primary Recipient (To)
    to_email = None
    if action == "assign":
        # To: Always Stage 1 user (first stage) for entire case lifetime
        if doc.audit_stages:
            stage_1 = doc.audit_stages[0]
            if stage_1.email:
                to_email = stage_1.email.strip().lower()
        # Fallback: if Stage 1 has no email, use current stage
        if not to_email and stage_row and stage_row.email:
            to_email = stage_row.email.strip().lower()
    else:
        # respond: send back to query creator
        if doc.query_generated_by_mail:
            to_email = doc.query_generated_by_mail.strip().lower()
        else:
            owner_email = frappe.db.get_value("User", doc.owner, "email")
            if owner_email:
                to_email = owner_email.strip().lower()

    if not to_email or to_email in cxo_emails:
        if not to_email:
            stage_label = stage_row.stage_name if stage_row and hasattr(stage_row, 'stage_name') else "Unknown"
            frappe.throw(
                _("Cannot send email: No email address found for stage <b>{0}</b>. "
                  "Please update the email in Audit Items table before sending.").format(stage_label)
            )
        return  # Recipient is CXO, skip sending email

    recipients = [to_email]

    # 2. Collect CC Emails (excluding GM, stages after GM, and CXO level employees)
    cc_list = []

    if action == "assign":
        # CC: All stage users BEFORE GM stage who have been assigned
        for idx, row in enumerate(doc.audit_stages):
            if gm_idx is not None and idx >= gm_idx:
                break  # Stop adding CC for GM stage and any stage after GM
            if row.email and row.status in ["Pending", "No Response", "Responded"]:
                email = row.email.strip().lower()
                if email and email != to_email and email not in cc_list and email not in cxo_emails:
                    cc_list.append(email)

        # Ensure current stage_row is in CC ONLY if it is before GM and not CXO level
        if stage_row and stage_row.email:
            if target_idx is None or gm_idx is None or target_idx < gm_idx:
                current_email = stage_row.email.strip().lower()
                if current_email != to_email and current_email not in cc_list and current_email not in cxo_emails:
                    cc_list.append(current_email)

        # Add Case Creator (Generator) to CC
        creator_email = (doc.query_generated_by_mail or "").strip().lower()
        if not creator_email and doc.owner:
            owner_email = frappe.db.get_value("User", doc.owner, "email")
            if owner_email:
                creator_email = owner_email.strip().lower()

        if creator_email and creator_email != to_email and creator_email not in cc_list:
            cc_list.append(creator_email)

    # Add Settings CC emails
    # Add Settings CC emails (filtered for CXO)
    static_cc = settings.query_cc_emails if action == "assign" else settings.response_cc_emails
    if static_cc:
        try:
            rendered_cc = frappe.render_template(static_cc, {"doc": doc})
        except Exception:
            rendered_cc = static_cc

        import re
        emails = re.split(r'[,\s\n;]+', rendered_cc)
        for e in emails:
            e = e.strip().lower()
            if e and "@" in e and e != to_email and e not in cc_list and e not in cxo_emails:
                cc_list.append(e)

    # De-duplicate CC list
    cc_list = list(set(cc_list))

    # 3. Render and Send
    try:
        from frappe.email.doctype.email_template.email_template import get_email_template

        email_data = get_email_template(template_name, {
            "doc": doc,
            "stage": stage_row,
            "action": action
        })

        frappe.sendmail(
            recipients=recipients,
            cc=cc_list,
            subject=email_data.get("subject") or f"Audit Update: {doc.name}",
            message=email_data.get("message"),
            reference_doctype=doc.doctype,
            reference_name=doc.name,
            expose_recipients="header",
            now=True
        )
        frappe.db.commit()
        
        frappe.msgprint(_("Email notification sent to {0}").format(", ".join(recipients)))

    except Exception:
        frappe.log_error(frappe.get_traceback(), "Audit Notification Failed")


@frappe.whitelist()
def submit_response(docname, response_text, attachment=None):
    doc = frappe.get_doc("My Audits", docname)
    current_user = frappe.session.user.lower()

    found = False

    for i, row in enumerate(doc.audit_stages):
        row_user = (row.user_id or "").lower()
        row_email = (row.email or "").lower()

        # Match by user_id or email
        if row.status in ["Pending", "No Response"] and (row_user == current_user or row_email == current_user):
            row.status = "Responded"
            row.response = response_text
            row.attachment = attachment
            row.response_time = now()
            doc.query_status = f"Response From {row.stage_name}"
            found = True
            updated_row = row
            break

    if found:
        doc.flags.ignore_notifications = True
        doc.save(ignore_permissions=True)
        
        # Trigger notification AFTER successful save
        send_stage_notification(doc, updated_row, action="respond")
        
        return _("Response submitted successfully.")
    else:
        frappe.throw(
            _("You are not authorized to respond at this stage or the query is not pending for you."))


# @frappe.whitelist()
# def check_pending_tat():
#     """
#     Fully dynamic, metadata-driven TAT check and escalation.
#     Uses 'audit_stages' table as source of truth for flow.
#     """
#     now_time = frappe.utils.now()
#     pending_audits = frappe.get_all(
#         "My Audits", filters={"status": "Pending"}, fields=["name", "query_type"])

#     for audit in pending_audits:
#         doc = frappe.get_doc("My Audits", audit.name)
#         if not doc.query_type or not doc.audit_stages:
#             continue

#         tat_config_doc = frappe.get_cached_doc(
#             "Audit Query Type", doc.query_type)
#         tat_map = {row.stage: row.tat_days for row in tat_config_doc.tat_config}
#         default_tat = tat_config_doc.default_tat_days or 1

#         active_rows = [
#             row for row in doc.audit_stages if row.status == "Pending"]
#         if not active_rows:
#             continue

#         current_stage_level = active_rows[0].stage
#         exceeded = False
#         max_days_found = 0

#         for row in active_rows:
#             if not row.pending_time:
#                 continue

#             days = tat_map.get(row.stage_name, default_tat)
#             max_days_found = max(max_days_found, days)
#             tat_minutes = days * 24 * 60
#             time_diff_minutes = time_diff_in_seconds(
#                 now_time, row.pending_time) / 60

#             if time_diff_minutes >= tat_minutes:
#                 exceeded = True
#                 break

#         if exceeded:
#             doc.tat_day = f"{max_days_found} Day(s) TAT"
#             for row in doc.audit_stages:
#                 if row.stage == current_stage_level and row.status == "Pending":
#                     row.status = "No Response"

#             next_stage_level = str(int(current_stage_level) + 1)
#             next_rows = [
#                 row for row in doc.audit_stages if row.stage == next_stage_level]

#             if next_rows:
#                 stage_names = []
#                 for n_row in next_rows:
#                     n_row.status = "Pending"
#                     n_row.pending_time = now_time
#                     frappe.share.add(doc.doctype, doc.name,
#                                      n_row.user_id, read=1, write=1, notify=0)

#                     # Send Notification
#                     try:
#                         send_stage_notification(doc, n_row)
#                     except Exception:
#                         frappe.log_error(frappe.get_traceback(), _(
#                             "Escalation Email Failed"))

#                     if n_row.stage_name not in stage_names:
#                         stage_names.append(n_row.stage_name)
#                 doc.query_status = f"Pending From {', '.join(stage_names)}"
#             else:
#                 doc.status = "Closed"
#                 doc.query_status = "Completed"

#             doc.save(ignore_permissions=True)


def get_employee_generator_details(employee_id=None, user_id=None):
    """Fetch query generator details from Employee and linked Sahayog Branch."""
    fields = ["name", "employee_name", "designation",
              "branch", "company_email", "custom_division",
              "sol_id", "custom_zone", "custom_region",
    ]
    employee = None
    if employee_id:
        employee = frappe.db.get_value("Employee", employee_id, fields, as_dict=True)
    if not employee and (user_id or employee_id):
        employee = frappe.db.get_value(
            "Employee", {"user_id": user_id or employee_id}, fields, as_dict=True
        )
    if not employee:
        return None

    sb = {}
    if employee.get("sol_id") and frappe.db.exists("Sahayog Branch", employee.sol_id):
        sb = ( frappe.db.get_value("Sahayog Branch", employee.sol_id, ["branch", "zone", "region"], as_dict=True,)
            or {}
        )

    employee["branch_name"] = sb.get("branch") or employee.get("branch") or ""
    employee["zone"] = employee.get("custom_zone") or sb.get("zone") or ""
    employee["region"] = employee.get("custom_region") or sb.get("region") or ""
    return employee


@frappe.whitelist()
def fetch_employee_data(employee_id):
    employee = get_employee_generator_details(employee_id=employee_id)
    if not employee:
        frappe.throw(_("Employee for {0} not found").format(employee_id))
    return employee


def send_escalation_notification(doc, level):
    """Sends email when escalation level changes."""
    subject = f"Audit Escalation [{level}]: {doc.name}"
    message = f"Audit Query {doc.name} has been escalated to {level} due to inactivity ({doc.aging} working days)."

    for row in doc.audit_stages:
        if row.status == "Pending" and row.email:
            frappe.sendmail(
                recipients=[row.email],
                subject=subject,
                message=message,
                reference_doctype=doc.doctype,
                reference_name=doc.name
            )


@frappe.whitelist()
def send_daily_reminders():
    """Sends daily follow-up emails for all pending queries."""
    pending_audits = frappe.get_all(
        "My Audits", filters={"status": "Pending"}, fields=["name"])
    for audit in pending_audits:
        doc = frappe.get_doc("My Audits", audit.name)
        for row in doc.audit_stages:
            if row.status == "Pending" and row.email:
                subject = f"REMINDER: Audit Query Pending - {doc.name}"
                message = f"This is a daily reminder for pending audit query: {doc.name}. Please address it soon."
                frappe.sendmail(
                    recipients=[row.email],
                    subject=subject,
                    message=message,
                    reference_doctype=doc.doctype,
                    reference_name=doc.name
                )


# def get_permission_query_conditions(user=None):
#     if not user:
#         user = frappe.session.user

#     roles = frappe.get_roles(user)
#     if "Administrator" in roles or "System Manager" in roles:
#         return ""

#     allowed_divisions = get_user_allowed_divisions(user)
#     if not allowed_divisions:
#         return "1=0"

#     divisions_sql = ",".join([frappe.db.escape(d) for d in allowed_divisions])

#     # NEW LOGIC: Check if user is part of the core Audit Team
#     is_audit_team = "Audit Manager" in roles or "Audit Member" in roles

#     if is_audit_team:
#         # Audit team sees everything in their allowed divisions, including Drafts
#         return f"`tabMy Audits`.emp_division IN ({divisions_sql})"
#     else:
#         # Stage members (Branch users) ONLY see records if status is NOT Draft
#         return f"(`tabMy Audits`.status != 'Draft' AND `tabMy Audits`.emp_division IN ({divisions_sql}))"


# def has_permission(doc, ptype, user=None):
#     if not user:
#         user = frappe.session.user

#     roles = frappe.get_roles(user)
#     if "Administrator" in roles or "System Manager" in roles:
#         return True

#     is_audit_team = "Audit Manager" in roles or "Audit Member" in roles

#     # 1. First, check if the action is merely initializing the 'create' form
#     if ptype == "create":
#         # If they are an Audit Team member, they are globally allowed to click 'Add My Audits'
#         if is_audit_team:
#             return True
#         # If they are not Audit team, verify they have at least one allowed division
#         allowed_divisions = get_user_allowed_divisions(user)
#         return bool(allowed_divisions)

#     # 2. Block direct URL access to Drafts for non-audit team members (unless they created it)
#     if getattr(doc, "status", None) == "Draft" and not is_audit_team and doc.owner != user:
#         return False

#     # 3. Check division permissions for read/write/submit
#     allowed_divisions = get_user_allowed_divisions(user)
#     if not allowed_divisions:
#         return False

#     # Use doc.get("emp_division") to match the Python document object fieldname
#     doc_division = doc.get("emp_division")

#     # If the document hasn't been saved yet (no division set), and they passed the 'create' check, allow them to continue filling out the form
#     if not doc_division and doc.is_new():
#         return True

#     return doc_division in allowed_divisions


ZONAL_AUDIT_ROLE = "Zonal Audit Manager"
REGIONAL_AUDIT_ROLE = "Regional Audit Manager"
PARTIAL_AUDIT_MANAGER_ROLES = {ZONAL_AUDIT_ROLE, REGIONAL_AUDIT_ROLE}


def get_audit_settings_allowed_sol_ids(user):
    """Fetch allowed Sahayog Branch (SOL ID) names from Audit Management Settings."""
    if not frappe.db.exists("DocType", "Audit Branch Access"):
        return set()

    employee = frappe.db.get_value("Employee", {"user_id": user}, "name")
    if not employee:
        return set()

    rows = frappe.get_all(
        "Audit Branch Access",
        filters={"employee": employee, "parenttype": "Audit Management Settings"},
        fields=["branch", "district", "region", "zone"],
    )
    if not rows:
        return set()

    sol_ids = set()
    for row in rows:
        if row.branch:
            sol_ids.add(str(row.branch))
        elif row.district:
            branches = frappe.get_all("Sahayog Branch", filters={"district": row.district}, pluck="name")
            sol_ids.update(str(b) for b in branches)
        elif row.region:
            branches = frappe.get_all("Sahayog Branch", filters={"region": row.region}, pluck="name")
            sol_ids.update(str(b) for b in branches)
        elif row.zone:
            branches = frappe.get_all("Sahayog Branch", filters={"zone": row.zone}, pluck="name")
            sol_ids.update(str(b) for b in branches)

    return sol_ids


def get_user_allowed_sol_ids(user):
    """Fetches allowed Sahayog Branch (SOL ID) names from 'Report Preference' and 'Audit Management Settings' for a user.

    Resolves explicit SOL IDs, plus Sahayog Branches matching Report Preference
    Zones (for Zonal Audit Manager) and Regions (for Regional Audit Manager).
    """
    settings_sol_ids = get_audit_settings_allowed_sol_ids(user)
    roles = set(frappe.get_roles(user))
    if not (roles & {ZONAL_AUDIT_ROLE, REGIONAL_AUDIT_ROLE}):
        return list(settings_sol_ids)

    pref_name = frappe.db.get_value("Report Preference", {"user": user, "enabled": 1}, "name")

    if not pref_name:
        if frappe.db.exists("Report Preference", user):
            pref_name = user
            if not frappe.db.get_value("Report Preference", pref_name, "enabled"):
                return list(settings_sol_ids)
        else:
            return list(settings_sol_ids)

    try:
        doc = frappe.get_doc("Report Preference", pref_name)
        sol_ids = set(settings_sol_ids)

        for row in (doc.get("sol_id") or []):
            val = row.get("sol_id") or row.get("sahayog_branch") or row.get("sol_items")
            if val:
                sol_ids.add(str(val))

        roles = set(frappe.get_roles(user))
        branch_filters = []

        if ZONAL_AUDIT_ROLE in roles:
            zones = [row.get("zone") for row in (doc.get("zone") or []) if row.get("zone")]
            if zones:
                branch_filters.append({"zone": ["in", zones]})

        if REGIONAL_AUDIT_ROLE in roles:
            regions = [row.get("region") for row in (doc.get("region") or []) if row.get("region")]
            if regions:
                branch_filters.append({"region": ["in", regions]})

        for filters in branch_filters:
            matched_branches = frappe.get_all(
                "Sahayog Branch",
                filters=filters,
                pluck="name",
                ignore_permissions=True,
            )
            for branch_name in matched_branches:
                if branch_name:
                    sol_ids.add(str(branch_name))

        return list(sol_ids)
    except Exception:
        return []


def get_user_allowed_audit_levels(user):
    """Return Audit Level names linked to the user's allowed Sahayog Branches."""
    allowed_sol_ids = get_user_allowed_sol_ids(user)
    if not allowed_sol_ids:
        return []
    return frappe.get_all(
        "Audit Level",
        filters={"sahayog_branch": ["in", [str(s) for s in allowed_sol_ids]]},
        pluck="name",
        ignore_permissions=True,
    )

def has_permission(doc, ptype, user=None):
    if not user:
        user = frappe.session.user

    roles = frappe.get_roles(user)
    is_admin = "Administrator" in roles or "System Manager" in roles
    is_audit_manager = "Audit Manager" in roles

    # 1. Admin can ALWAYS see and edit
    if is_admin:
        return True

    # Audit Manager: restricted if mapped in Audit Branch Access, otherwise full access
    if is_audit_manager:
        settings_sol_ids = get_audit_settings_allowed_sol_ids(user)
        if not settings_sol_ids:
            return True
        if isinstance(doc, str):
            return True
        if doc.owner == user:
            return True
        for row in (doc.get("audit_stages") or []):
            if row.user_id == user or row.email == user:
                return True
        if doc.get("emp_branch"):
            branch_sol_id = frappe.db.get_value("Audit Level", doc.emp_branch, "sahayog_branch")
            return bool(branch_sol_id and str(branch_sol_id) in settings_sol_ids)
        return False

    # Handle DocType level permission check (when doc is a string)
    if isinstance(doc, str):
        # Allow report and read access at doctype level for Audit Members, Partial Managers, and Employees
        if ptype in ["read", "report"]:
            return (
                "Audit Member" in roles
                or "Employee" in roles
                or bool(PARTIAL_AUDIT_MANAGER_ROLES.intersection(roles))
                or bool(get_user_allowed_sol_ids(user))
            )
        return True
    
    # 3. Draft Isolation: Only Creator/Manager
    if getattr(doc, "status", None) == "Draft":
        return doc.owner == user or is_audit_manager
    
    # NEW: Sol ID Check (Report Preference)
    allowed_sol_ids = get_user_allowed_sol_ids(user)
    if allowed_sol_ids and doc.get("emp_branch"):
        # Check if the doc's branch (Audit Level) links to an allowed Sahayog Branch (SOL ID)
        branch_sol_id = frappe.db.get_value("Audit Level", doc.emp_branch, "sahayog_branch")
        if branch_sol_id and str(branch_sol_id) in [str(s) for s in allowed_sol_ids]:
            return True

    # 2. Division Check (Essential for data sovereignty)
    allowed_divisions = get_user_allowed_divisions(user)
    doc_division = doc.get("emp_division")
    
    # If division doesn't match and it's not a bypass case, deny
    if doc_division and doc_division not in allowed_divisions:
        # Bypass for users who are currently pending (even if from another division)
        is_pending = False
        for row in (doc.get("audit_stages") or []):
            if row.status in ("Pending", "No Response") and (row.user_id == user or row.email == user):
                is_pending = True
                break
        if not is_pending:
            return False

   

    # 4. Access for Audit Members (Non-Managers)
   # Audit Member: only if NOT draft OR owner
    if "Audit Member" in roles:
        return doc.owner == user

    # 5. Access for Others (Owner or Current Assignee)
    if doc.owner == user:
        return True

   # ✅ Current Pending/No Response User
    for row in (doc.get("audit_stages") or []):
        if row.status in ("Pending", "No Response") and (row.user_id == user or row.email == user):
            return True

    # ✅ NEW: Allow users who already responded (history access)
    for row in (doc.get("audit_stages") or []):
        if row.status == "Responded" and (row.user_id == user or row.email == user):
            return True


def get_permission_query_conditions(user=None):
    if not user:
        user = frappe.session.user

    roles = frappe.get_roles(user)
    is_admin = "Administrator" in roles or "System Manager" in roles
    is_audit_manager = "Audit Manager" in roles

    # =========================================================
    # ADMIN BYPASS
    # =========================================================
    if is_admin:
        return ""

    if is_audit_manager:
        settings_sol_ids = get_audit_settings_allowed_sol_ids(user)
        if not settings_sol_ids:
            return ""
        sol_ids_sql = ", ".join([frappe.db.escape(str(s)) for s in settings_sol_ids])
        user_esc = frappe.db.escape(user)
        return f"""
            (
                `tabMy Audits`.`owner` = {user_esc}
                OR
                `tabMy Audits`.`emp_branch` IN (
                    SELECT name
                    FROM `tabAudit Level`
                    WHERE sahayog_branch IN ({sol_ids_sql})
                )
                OR
                EXISTS (
                    SELECT 1 FROM `tabAudit Items` ai
                    WHERE ai.parent = `tabMy Audits`.name
                    AND (ai.user_id = {user_esc} OR ai.email = {user_esc})
                )
            )
        """

    # =========================================================
    # DIVISION ACCESS
    # =========================================================
    allowed_divisions = get_user_allowed_divisions(user)

    divisions_sql = ", ".join(
        [frappe.db.escape(d) for d in allowed_divisions]
    ) if allowed_divisions else "'None'"

    # =========================================================
    # =========================================================
    # SOL ID ACCESS
    # =========================================================
    allowed_sol_ids = get_user_allowed_sol_ids(user)

    sol_condition = "1=0"

    if allowed_sol_ids:
        sol_ids_sql = ", ".join(
            [frappe.db.escape(str(s)) for s in allowed_sol_ids]
        )

        sol_condition = f"""
            (
                `tabMy Audits`.`status` != 'Draft'
                AND
                `tabMy Audits`.`emp_branch` IN (
                    SELECT name
                    FROM `tabAudit Level`
                    WHERE sahayog_branch IN ({sol_ids_sql})
                )
            )
        """

    # =========================================================
    # AUDIT MEMBER
    # Only created records (+ allowed branches if configured)
    # =========================================================
    if "Audit Member" in roles and not is_audit_manager:
        if allowed_sol_ids:
            return f"""
                (`tabMy Audits`.`owner` = '{user}' OR {sol_condition})
            """
        return f"""
            `tabMy Audits`.`owner` = '{user}'
        """
    # =========================================================
    # STAGE ACCESS
    # =========================================================
    pending_condition = f"""
        EXISTS (
            SELECT name
            FROM `tabAudit Items`
            WHERE parent = `tabMy Audits`.`name`
            AND status = 'Pending'
            AND (
                user_id = '{user}'
                OR email = '{user}'
            )
        )
    """

    responded_condition = f"""
        EXISTS (
            SELECT name
            FROM `tabAudit Items`
            WHERE parent = `tabMy Audits`.`name`
            AND status = 'Responded'
            AND (
                user_id = '{user}'
                OR email = '{user}'
            )
        )
    """

    no_response_condition = f"""
        EXISTS (
            SELECT name
            FROM `tabAudit Items`
            WHERE parent = `tabMy Audits`.`name`
            AND status = 'No Response'
            AND (
                user_id = '{user}'
                OR email = '{user}'
            )
        )
    """

    # =========================================================
    # FINAL CONDITIONS
    # =========================================================
    return f"""
        (

            -- Draft only owner
            (
                `tabMy Audits`.`status` = 'Draft'
                AND `tabMy Audits`.`owner` = '{user}'
            )

            OR

            -- SOL ID based access
            (
                {sol_condition}
            )

            OR

            -- Pending stage access
            (
                `tabMy Audits`.`status` != 'Draft'
                AND (
                    {pending_condition}
                    OR
                    {responded_condition}
                    OR
                    {no_response_condition}
                )
            )

            OR

            -- Owner access
            (
                `tabMy Audits`.`owner` = '{user}'
            )

        )
    """

import json

@frappe.whitelist()
def get_audit_history_summary(docname):
    doc = frappe.get_doc("My Audits", docname)
    
    def get_full_name(user_id):
        if not user_id: return ""
        if user_id == "System/Audit Team": return "System/Audit Team"
        return frappe.db.get_value("User", user_id, "full_name") or user_id

    history = []
    
    # 1. Capture Creation
    history.append({
        "event": "Query Created",
        "user": doc.query_generated_by_name or get_full_name(doc.owner),
        "date": format_datetime(doc.creation, "dd-MM-yyyy hh:mm a"),
        "status": "Created",
        "timestamp": doc.creation
    })
    
    # 2. Capture Stage Assignments and Responses from child table
    creator_name = doc.query_generated_by_name or get_full_name(doc.owner)
    for row in doc.audit_stages:
        if row.status or row.pending_time:
            history.append({
                "event": f"Assigned to {row.stage_name} ({row.employee_name})",
                "user": creator_name,
                "date": format_datetime(row.pending_time, "dd-MM-yyyy hh:mm a") if row.pending_time else "",
                "status": "Pending",
                "timestamp": row.pending_time if row.pending_time else doc.creation
            })
            if row.status == "Responded":
                history.append({
                    "event": f"Response from {row.stage_name}",
                    "user": row.employee_name,
                    "date": format_datetime(row.response_time, "dd-MM-yyyy hh:mm a") if row.response_time else "",
                    "status": "Responded",
                    "timestamp": row.response_time if row.response_time else doc.creation
                })

    # 3. Capture status transitions (Closed/Reopened) from Version history
    versions = frappe.get_all(
        "Version",
        filters={"ref_doctype": "My Audits", "docname": docname},
        fields=["data", "owner", "creation"],
        order_by="creation asc"
    )

    for version in versions:
        try:
            version_data = json.loads(version.data)
            # Some versions contain a list of changed fields in 'changed' key
            changed_fields = version_data.get("changed", [])
            
            for field in changed_fields:
                # field is usually a list: [fieldname, old_value, new_value]
                if len(field) == 3 and field[0] == "status":
                    old_val = field[1]
                    new_val = field[2]
                    
                    if new_val == "Closed":
                        history.append({
                            "event": "Query Closed",
                            "user": get_full_name(version.owner),
                            "date": format_datetime(version.creation, "dd-MM-yyyy hh:mm a"),
                            "status": "Closed",
                            "timestamp": version.creation
                        })
                    elif old_val == "Closed" and new_val != "Closed":
                        history.append({
                            "event": "Query Reopened",
                            "user": get_full_name(version.owner),
                            "date": format_datetime(version.creation, "dd-MM-yyyy hh:mm a"),
                            "status": "Reopened",
                            "timestamp": version.creation
                        })
        except Exception:
            pass

    # Sort history by timestamp
    history.sort(key=lambda x: x["timestamp"])
        
    return history



@frappe.whitelist()
def rollback_stage(docname, stagename, row_name=None):
    """Resets a stage status to empty and removes document share for that user. Matches by row_name or stagename."""
    doc = frappe.get_doc("My Audits", docname)
    found = False
    
    for row in doc.audit_stages:
        # Match by row_name if provided, otherwise fallback to stage_name
        is_match = (row.name == row_name) if row_name else (row.stage_name == stagename)
        
        if is_match:
            if row.status not in ["Pending", "No Response", "Responded"]:
                frappe.throw(_("Only Pending, No Response, or Responded stages can be rolled back. {0} is currently {1}.").format(row.stage_name, row.status))
            
            # 1. Revoke access only if user is not in any other active stage
            if row.user_id:
                other_stages = [r for r in doc.audit_stages if r.name != row.name and r.user_id == row.user_id and r.status in ["Pending", "No Response"]]
                if not other_stages:
                    frappe.db.delete("DocShare", {
                        "share_doctype": doc.doctype,
                        "share_name": doc.name,
                        "user": row.user_id
                    })
            
            # 2. Clear child table stage data
            row.status = ""
            row.pending_time = None
            row.response = None
            row.attachment = None
            row.response_time = None

            # 3. Clear legacy fields to prevent sync conflicts
            mapping = doc.get_prefix_mapping()
            for m in mapping:
                if m["label"].lower() == (row.stage_name or "").strip().lower():
                    prefix = m["prefix"]
                    doc.set(f"{prefix}_user_status", "")
                    doc.set(f"{prefix}_response_box", None)
                    doc.set(f"{prefix}_pending_time", None)
                    doc.set(f"{prefix}_attach_box", None)
                    break
            
            found = True
            break
            
    if found:
        # Use a status that indicates rollback to skip normal sync in before_save
        doc.query_status = f"Rollback: {stagename}"
        doc.flags.skip_attachment_validation = True
        doc.save(ignore_permissions=True)
        return True
    return False


@frappe.whitelist()
def raise_multi_request(docname, stagenames):
    """Transition from Draft to Pending and assign to multiple selected stages."""
    if isinstance(stagenames, str):
        import json
        stagenames = json.loads(stagenames)
    
    doc = frappe.get_doc("My Audits", docname)

    if doc.status not in ["Draft", "Pending"]:
        frappe.throw("Requests can only be raised for Draft or Pending audits.")

    if not doc.get("audit_stages"):
        frappe.throw(
            "Please add stages in the operational tracking section first.")

    selected_rows = []
    found_stagenames = []

    # Pre-validate: Check all selected stage users have email before sending
    missing_email_stages = []
    for row in doc.get("audit_stages"):
        if row.stage_name in stagenames and not row.email:
            missing_email_stages.append(row.stage_name)
    if missing_email_stages:
        frappe.throw(
            _("Cannot send: Email address is missing for stage(s): <b>{0}</b>. "
              "Please update emails in Audit Items table first.").format(", ".join(missing_email_stages))
        )

    for row in doc.get("audit_stages"):
        if row.stage_name in stagenames:
            row.status = "Pending"
            row.pending_time = frappe.utils.now()
            selected_rows.append(row)
            found_stagenames.append(row.stage_name)
            
            # Give access to the assigned member
            if row.user_id:
                frappe.share.add(doc.doctype, doc.name, row.user_id,
                                 read=1, write=1, share=1, notify=0)
    
    if not selected_rows:
        frappe.throw("No valid stages selected from the selection.")

    doc.status = "Pending"
    
    # Update query_status to reflect current pending stages
    all_pending = [r.stage_name for r in doc.audit_stages if r.status == "Pending"]
    if len(all_pending) == len(doc.audit_stages):
        doc.query_status = "Pending From All Stages"
    else:
        doc.query_status = f"Pending From {', '.join(all_pending)}"
    
    # Update legacy fields IMMEDIATELY before saving to ensure UI consistency
    doc.sync_new_to_old()
    doc.save(ignore_permissions=True)

    # Trigger custom notifications for each newly selected stage
    for row in selected_rows:
        send_stage_notification(doc, row, action="assign")

    return "Requests Raised Successfully!"


@frappe.whitelist()
def raise_request(docname, stagename):
    """Transition from Draft to Pending and assign to the selected starting stage."""
    doc = frappe.get_doc("My Audits", docname)

    if doc.status != "Draft":
        frappe.throw("Only Draft requests can be raised.")

    if not doc.get("audit_stages"):
        frappe.throw(
            "Please add stages in the operational tracking section first.")

    stage_found = False
    assigned_userid = None
    target_email = None

    for row in doc.get("audit_stages"):
        if row.stage_name == stagename:
            if not row.email:
                frappe.throw(
                    _("Cannot send: Email address is missing for stage <b>{0}</b>. "
                      "Please update email in Audit Items table first.").format(stagename)
                )
            row.status = "Pending"
            row.pending_time = frappe.utils.now()
            stage_found = True
            assigned_userid = row.user_id
            target_email = row.email
        else:
            row.status = ""  # Clear others

    if not stage_found:
        frappe.throw(f"Stage {stagename} not found in the workflow.")

    doc.status = "Pending"
    doc.query_status = f"Pending From {stagename}"
    
    # Update legacy fields IMMEDIATELY before saving
    doc.sync_new_to_old()
    doc.save(ignore_permissions=True)

    # Give access and notify the assigned member
    if assigned_userid:
        frappe.share.add(doc.doctype, doc.name, assigned_userid,
                         read=1, write=1, share=1, notify=0)
        
        target_row = next((r for r in doc.audit_stages if r.status == "Pending"), None)
        if target_row:
            send_stage_notification(doc, target_row, action="assign")

    return "Request Raised Successfully!"


@frappe.whitelist()
def check_pending_tat():
    """Scheduled job to check TAT and auto-escalate if exceeded."""
    nowtime = frappe.utils.now_datetime()
    pending_audits = frappe.get_all(
        "My Audits", filters={"status": "Pending"}, fields=["name", "query_type"])

    for audit in pending_audits:
        doc = frappe.get_doc("My Audits", audit.name)
        if not doc.query_type or not doc.get("audit_stages"):
            continue

        # If any stage has responded, stop auto-escalation (Audit Member will manually decide)
        if any(row.status == "Responded" for row in doc.get("audit_stages")):
            continue

        # Get TAT Configurations from Audit Query Type
        tat_config_doc = frappe.get_cached_doc(
            "Audit Query Type", doc.query_type)
        tat_map = {}
        blank_stage_tat = None
        if getattr(tat_config_doc, "tat_config", None):
            for row in tat_config_doc.tat_config:
                if row.stage:
                    tat_map[row.stage] = row.tat_days
                elif doc.query_type == "Audit Report Compliance":
                    blank_stage_tat = row.tat_days
        default_tat = getattr(tat_config_doc, "default_tat_days", 1)

        # Find the current pending stage
        active_rows = [
            row for row in doc.get("audit_stages") if row.status == "Pending"]
        if not active_rows:
            continue

        current_row = active_rows[0]
        if not current_row.pending_time:
            continue

        # Calculate days elapsed (using stage_name with underscore)
        tat_days = tat_map.get(current_row.stage_name, blank_stage_tat if blank_stage_tat is not None and current_row.stage == "1" else default_tat)
        elapsed_days = time_diff_in_hours(
            nowtime, current_row.pending_time) / 24.0

        if elapsed_days > tat_days:
            # TAT Breached -> Auto Escalate
            current_row.status = "No Response"

            # Find next stage in sequence
            next_row = None
            for idx, r in enumerate(doc.get("audit_stages")):
                if r.name == current_row.name and (idx + 1) < len(doc.get("audit_stages")):
                    next_row = doc.get("audit_stages")[idx + 1]
                    break

            if next_row:
                next_row.status = "Pending"
                next_row.pending_time = frappe.utils.now()
                # Fix: use stage_name (with underscore)
                doc.query_status = f"Pending From {next_row.stage_name}"

                # Notify next person via custom email (uses stage email field, not user_id)
                if next_row.user_id:
                    frappe.share.add(doc.doctype, doc.name,
                                     next_row.user_id, read=1, write=1, notify=0)
                send_stage_notification(doc, next_row, action="assign")
            else:
                doc.query_status = "Unresolved - Escalation Exhausted"

            doc.save(ignore_permissions=True)

@frappe.whitelist()
def get_status_tracker_html(docname):
    try:
        audit_doc = frappe.get_doc("My Audits", docname)
        
        creation_date = getdate(audit_doc.creation)
        today = getdate(nowdate())
        dynamic_aging = (today - creation_date).days

        html_output = """
        <style>
            .status-tracker-container { display:flex; align-items:center; flex-wrap:wrap; gap:5px; }
            .tracker-pill { padding:2px 8px; border-radius:10px; display:inline-block; margin-left:5px; cursor:pointer; font-weight:600; border:2px solid; }
            .tracker-red { color:#ef4444 !important; border-color:#ef4444 !important; }
            .tracker-green { color:#22c55e !important; border-color:#22c55e !important; }
            .tracker-purple { color:#4b0a7d !important; border-color:#4b0a7d !important; }
            .tracker-yellow { color:#ffbe0b !important; border-color:#ffbe0b !important; }
            .tracker-grey { color:#6b7280 !important; border-color:#6b7280 !important; }
            .tracker-blue { color:#1E6EB2 !important; border-color:#1E6EB2 !important; }
        </style>
        <div class='status-tracker-container'>
        """
        
        # Base Node
        html_output += f"<span class='tracker-pill tracker-blue' data-toggle='tooltip' title='Stage 0: Audit Query (Aging: {dynamic_aging} days)'>AUDIT TEAM</span>"
        
        for row in audit_doc.audit_stages:
            status = (row.status or "").strip()
            status_class_map = {
                "Pending": "tracker-red",
                "Responded": "tracker-green",
                "No Response": "tracker-purple",
                "Skipped": "tracker-yellow",
            }
            css_class = status_class_map.get(status, "tracker-grey")
            
            # Tooltip details
            title = f"{row.stage_name} : {status or 'Waiting'} (Aging: {dynamic_aging} days)"
            if status == "No Response" and row.pending_time:
                title += f" | Last Attempt: {format_datetime(row.pending_time, 'dd-MM-yyyy')}"
            
            safe_title = html.escape(title)
            
            html_output += f"<span class='tracker-pill {css_class}' data-toggle='tooltip' title='{safe_title}'>{row.stage_name}</span>"
            
        html_output += "</div>"
        return html_output
    except Exception as e:
        frappe.log_error(f"Tracker Error: {str(e)}")
        return f"Error: {str(e)}"


def _filter_docinfo(docinfo, doctype):
    """Filter docinfo for My Audits - hide admin/system manager/system generate items from non-privileged users."""
    if doctype != "My Audits":
        return

    current_user = frappe.session.user
    current_user_roles = frappe.get_roles(current_user)
    is_privileged = (
        "System Manager" in current_user_roles
        or current_user == "Administrator"
    )

    if is_privileged:
        return

    _sys_manager_users_cache = {}

    def should_exclude(owner_name):
        if not owner_name:
            return False
        if owner_name.lower() == "administrator":
            return True
        if owner_name.lower() in ("system generate", "system_generate"):
            return True
        if owner_name not in _sys_manager_users_cache:
            _sys_manager_users_cache[owner_name] = "System Manager" in frappe.get_roles(owner_name)
        return _sys_manager_users_cache[owner_name]

    for key in ["version", "comments", "info_logs", "assignment_logs",
                 "attachment_logs", "workflow_logs", "like_logs",
                 "shared", "milestones", "view_logs"]:
        docinfo[key] = [
            item for item in (docinfo.get(key) or [])
            if not should_exclude(item.get("owner"))
        ]

    for key in ["communications", "automated_messages"]:
        docinfo[key] = [
            item for item in (docinfo.get(key) or [])
            if not should_exclude(item.get("sender"))
        ]

    docinfo["_excluded_users"] = [
        name for name in frappe.get_all("User", pluck="name")
        if should_exclude(name)
    ]


@frappe.whitelist()
def get_filtered_docinfo(doctype, name):
    from frappe.desk.form.load import get_docinfo as _get_docinfo
    _get_docinfo(doctype=doctype, name=name)
    docinfo = frappe.response.get("docinfo")
    if docinfo:
        _filter_docinfo(docinfo, doctype)


@frappe.whitelist()
def load_audit_checklist_template():
    import os
    import json
    json_path = os.path.join(os.path.dirname(__file__), "checklist_questions.json")
    if os.path.exists(json_path):
        with open(json_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


@frappe.whitelist()
def filtered_getdoc(doctype, name):
    from frappe.desk.form.load import getdoc as _getdoc
    _getdoc(doctype, name)
    docinfo = frappe.response.get("docinfo")
    if docinfo:
        _filter_docinfo(docinfo, doctype)


@frappe.whitelist()
def update_case_audit_stages(docname, stages, update_audit_level=1):
    """
    Updates audit_stages of a running case (Draft, Pending, Responded) safely.
    Preserves existing responses, status, attachments, and response times.
    Optionally syncs changes back to the master Audit Level for this branch.
    """
    import json

    user = frappe.session.user
    roles = frappe.get_roles(user)
    if "Audit Manager" not in roles and "Audit Member" not in roles and "System Manager" not in roles:
        frappe.throw(frappe._("Only Audit Team or System Managers are authorized to update audit stages."))

    if isinstance(stages, str):
        stages = json.loads(stages)

    doc = frappe.get_doc("My Audits", docname)

    # Map existing rows by name or stage_id
    existing_map = {r.name: r for r in (doc.audit_stages or [])}

    new_stage_rows = []
    for idx, s in enumerate(stages):
        stage_id = s.get("stage_id")
        stage_name = (s.get("stage_name") or "").strip()
        employee = (s.get("employee") or "").strip()
        employee_name = (s.get("employee_name") or "").strip()
        email = (s.get("email") or "").strip()

        # If employee is given, fetch details if missing
        user_id = s.get("user_id")
        designation = s.get("designation")
        if employee:
            emp_data = frappe.db.get_value(
                "Employee",
                employee,
                ["employee_name", "user_id", "company_email", "prefered_email", "personal_email", "designation"],
                as_dict=True
            )
            if emp_data:
                if not employee_name:
                    employee_name = emp_data.employee_name or ""
                if not user_id:
                    user_id = emp_data.user_id or ""
                if not email:
                    email = emp_data.company_email or emp_data.prefered_email or emp_data.personal_email or ""
                if not designation:
                    designation = emp_data.designation or ""

        # Update company_email in Employee if changed
        if employee and email:
            current_emp_email = frappe.db.get_value("Employee", employee, "company_email")
            if not current_emp_email:
                frappe.db.set_value("Employee", employee, "company_email", email)

        if stage_id and stage_id in existing_map:
            # Preserve existing row's tracking metadata
            row = existing_map[stage_id]
            row.stage = str(idx + 1)
            row.idx = idx + 1
            row.stage_name = stage_name
            row.employee = employee
            row.employee_name = employee_name
            row.user_id = user_id or row.user_id
            row.email = email
            if designation:
                row.designation = designation
            new_stage_rows.append(row)
        else:
            # New row added
            new_row = doc.append("audit_stages", {
                "stage": str(idx + 1),
                "idx": idx + 1,
                "stage_name": stage_name,
                "employee": employee,
                "employee_name": employee_name,
                "user_id": user_id,
                "email": email,
                "designation": designation or "",
                "status": "",
            })
            new_stage_rows.append(new_row)

    doc.audit_stages = new_stage_rows
    # Ignore mandatory check on stages update so running cases don't fail validation
    doc.flags.ignore_mandatory = True
    doc.flags.ignore_validate = True
    doc.save(ignore_permissions=True)

    # Update master Audit Level if requested
    audit_level_updated = False
    if int(update_audit_level or 0) and doc.emp_branch and frappe.db.exists("Audit Level", doc.emp_branch):
        al = frappe.get_doc("Audit Level", doc.emp_branch)
        al.set("audit_stages", [])
        for idx, s in enumerate(stages):
            st_name = (s.get("stage_name") or "").strip()
            emp = (s.get("employee") or "").strip()
            emp_nm = (s.get("employee_name") or "").strip()
            eml = (s.get("email") or "").strip()
            u_id = s.get("user_id")
            desig = s.get("designation")

            if emp and (not u_id or not eml or not emp_nm):
                emp_info = frappe.db.get_value(
                    "Employee",
                    emp,
                    ["employee_name", "user_id", "company_email", "prefered_email", "personal_email", "designation"],
                    as_dict=True
                )
                if emp_info:
                    emp_nm = emp_nm or emp_info.employee_name or ""
                    u_id = u_id or emp_info.user_id or ""
                    eml = eml or emp_info.company_email or emp_info.prefered_email or emp_info.personal_email or ""
                    desig = desig or emp_info.designation or ""

            al.append("audit_stages", {
                "stage": str(idx + 1),
                "idx": idx + 1,
                "stage_name": st_name,
                "employee": emp,
                "employee_name": emp_nm,
                "user_id": u_id,
                "email": eml,
                "designation": desig or "",
            })

        if hasattr(al, "sync_new_to_old_stages"):
            al.sync_new_to_old_stages()
        al.flags.ignore_mandatory = True
        al.save(ignore_permissions=True)
        audit_level_updated = True

    return {
        "status": "success",
        "audit_level_updated": audit_level_updated,
        "message": frappe._("Audit stages updated successfully.")
    }
