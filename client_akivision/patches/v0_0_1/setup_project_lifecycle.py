def execute():
	# Run before model sync so existing templates can be distinguished from the
	# newly introduced lifecycle columns before initializing legacy settings.
	from client_akivision.utils.project_progress import ensure_schema
	ensure_schema()
