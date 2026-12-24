"""Render worker lifecycle: never spawn a Sheets reader in the Gunicorn master."""
def post_worker_init(worker):
    import os
    import threading
    if os.getenv('RENDER','').lower() == 'true':
        from app import _qualified_release_preflight
        threading.Thread(target=_qualified_release_preflight,daemon=True,
                         name='qualified-accounting-preflight').start()
