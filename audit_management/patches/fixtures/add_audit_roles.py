import frappe

def execute():
	for role in ["Audit Manager", "Audit Member", "Zonal Audit Manager", "Regional Audit Manager"]:
		if not frappe.db.exists("Role", role):
			frappe.get_doc({
				"doctype": "Role",
				"role_name": role,
				"desk_access": 1
			}).insert(ignore_permissions=True)