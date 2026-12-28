from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

JOURNAL_ENTRY_FIELDS = {
	"Journal Entry": [
		{
			"fieldname": "custom_branch_settlement",
			"label": "Branch Settlement",
			"fieldtype": "Link",
			"options": "Branch Settlement",
			"insert_after": "inter_company_journal_entry_reference",
			"read_only": 1,
			"no_copy": 1,
			"search_index": 1,
		}
	]
}


def create_journal_entry_fields():
	create_custom_fields(JOURNAL_ENTRY_FIELDS, update=True)
