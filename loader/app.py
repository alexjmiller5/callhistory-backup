"""Modal shim: the backup calls `load` after each upload; nothing is scheduled.

The logic lives in src/core/, which never imports Modal.
"""

import modal

APP_NAME = "callhistory-backup"  # also the Modal secret name

app = modal.App(APP_NAME)

image = (
    modal.Image.debian_slim(python_version="3.13")
    .apt_install("git")  # ccl-segb is installed from its repository
    .uv_sync(extra_options="--no-dev")
    .add_local_dir("src/core", remote_path="/root/core", ignore=["**/__pycache__"])
)


# One container at a time: two loads at once would each write from old rows.
@app.function(
    image=image,
    secrets=[modal.Secret.from_name(APP_NAME)],
    timeout=900,
    max_containers=1,
)
@modal.asgi_app()
def load():
    from core.web import web

    return web()
