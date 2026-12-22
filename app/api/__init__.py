"""Reserved HTTP API namespace package.

All production routes live in ``app.main`` and are orchestrated through
``app.services.application_service.CASApplicationService``. The previous
empty placeholder module ``app/api/routes.py`` was removed in Phase 7
because nothing in the repository imported it and no route content existed
there. This package remains as a reserved namespace boundary: a future
phase may introduce a dedicated route module here when route count or
ownership warrants the split, without relocating working routes for
architectural neatness alone.
"""
