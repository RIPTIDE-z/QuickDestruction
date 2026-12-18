"""单个作业的独立监督入口"""

import sys

from .runtime import supervise
from .storage import Store

if __name__ == "__main__":
    workspace, job, blender = sys.argv[1:]
    store = Store(workspace)
    with store.ownership(job) as acquired:
        if acquired and store.job(job_ref=job)["state"] in ("accepted", "cancel_requested"):
            supervise(store, job, blender)
