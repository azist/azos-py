"""
Toy: queues a task with a few slices in SGA memory and watches a `TaskDaemon` of the same process execute them.

Needs a LOCAL PostgreSQL database created from `src/azos/sky/memory.pg.sql`, given by the env var (see tests/sky/readme.md):

    export AZ_SGA_PG_TEST_DSN='postgresql://<user>:<password>@127.0.0.1:5432/sga_memory'
    uv run toys/taskdemo.py

It takes under a minute: SGA memory starts and completes tasks once per its cycle (several seconds). Press Ctrl+C to stop early.
The task is left in the database; if you stop it early, the next run within an hour executes the leftover slices as well.
"""

import asyncio
from datetime import timedelta
import os
import sys
from typing import override
from uuid import uuid4

import azos.apm.log
from azos.ambient import Ambient
from azos.chassis import AppChassis
from azos.db.pgconnector import PgConnector
from azos.descriptor import Descriptor
from azos.gdid8 import GDIDGenerator
import azos.sky.constraints as sz
from azos.sky.pgsgamemory import SGA_MEMORY_POOL_NAME, PgSGAMemory
from azos.sky.sgamemory import SGAMemory, TaskCreateArgs
from azos.sky.tasks import SliceContext, TaskDaemon

ENV_DSN = "AZ_SGA_PG_TEST_DSN"


class ChristmasEmailerTask(TaskDaemon):
    """Pretends to email greetings: one slice = one list of addresses"""
    COMPONENT_NAME = "christmas-emailer"

    @property
    @override
    def interval_s(self) -> float:
        return 1.0  # look for work often, just for the demo

    @override
    async def execute_slice(self, ctx: SliceContext) -> dict | None:
        if ctx.slice.args.get("flaky") and ctx.slice.run_count == 1:
            raise ConnectionError("mail server hung up")  # the slice will be retried

        addresses = ctx.slice.args["addresses"]
        for address in addresses:
            if ctx.stop_event.is_set(): raise RuntimeError("stopping")  # raise, do not return: the slice is not done
            await asyncio.sleep(0.3)  # "sending"
            ctx.log.info(f"{ctx.task.args['greeting']} -> {address}")
        return {"sent": len(addresses)}


def make_task(app: AppChassis) -> TaskCreateArgs:
    now = Ambient.utc_now()
    return TaskCreateArgs(
        ctag=uuid4(),  # idempotency key: generate once, reuse it if you have to retry `task_create`
        title="Christmas greetings",
        app=app.app, component=ChristmasEmailerTask.COMPONENT_NAME,  # who executes it
        nice=0, start_utc=now, end_utc=now + timedelta(hours=1),
        mode=sz.TASK_MODE_AUTOFAIL, retry_limit=2, slice_timeout_sec=60,
        g_antecedent=None, antecedent_success=True, principal_id=None, status_msg=None,
        target_id="", args={"greeting": "Merry Christmas"}, create_component="taskdemo",
        slices=[
            TaskCreateArgs.SliceCreateArgs(title="family", args={"addresses": ["mom@example.com", "dad@example.com"]}),
            TaskCreateArgs.SliceCreateArgs(title="friends", args={"addresses": ["bob@example.com"], "flaky": True}),
            TaskCreateArgs.SliceCreateArgs(title="work", args={"addresses": ["boss@example.com", "team@example.com"]}),
        ])


async def main(app: AppChassis, memory: SGAMemory) -> None:
    async with app:  # starts all components in order of creation, stops them in reverse
        handle = await memory.task_create(make_task(app))
        assert handle is not None

        while True:
            task = await memory.task_info(handle)
            assert task is not None
            if task.status >= sz.TASK_STATUS_SUCCEEDED: break  # terminal
            await asyncio.sleep(1)

        print(f"\nTask {task.gdid} finished: status={task.status} `{task.status_msg}`")
        for info in await memory.task_slice_list(handle) or []:
            details = await memory.task_slice_info(info.to_handle(), details=True)
            print(f"  slice {info.seq} `{info.title}`: status={info.status} runs={info.run_count} result={details.result}")


if __name__ == "__main__":
    if not os.environ.get(ENV_DSN):
        sys.exit(f"Set the env var {ENV_DSN} first, see the top of this file")

    app = AppChassis("taskdemo", __file__)
    try:
        # The order matters: every component is created after those which it depends on
        app.deps.register(PgConnector, PgConnector(app, None, Descriptor(
            {"pools": [{"name": SGA_MEMORY_POOL_NAME, "dsn": f"$({ENV_DSN})"}]}, app)))
        app.deps.register(GDIDGenerator, GDIDGenerator(app))
        memory = PgSGAMemory(app, None, Descriptor({"jitter_s": 5, "slice_backoff_base_sec": 1}, app))  # short cycle for the demo
        app.deps.register(SGAMemory, memory)
        ChristmasEmailerTask(app, None, Descriptor({"parallelism": 2}, app))

        asyncio.run(main(app, memory))
    except KeyboardInterrupt:
        print("Stopped")
    finally:
        app.dispose()
