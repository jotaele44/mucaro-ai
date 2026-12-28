"""HTTP routes of the Mucaro API, one module per area.

main.create_app registers them in AREAS order, which is the order the routes were declared in, so route
matching is unchanged."""
from __future__ import annotations

AREAS = ('system', 'execution_entry', 'planning', 'library', 'conversations', 'models', 'model_api_admin', 'connectors', 'work_runs', 'memory_tools', 'workspaces', 'projects', 'agent')
