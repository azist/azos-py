"""
Imposes global constraints on SKY distributed system like max field sizes and values

Copyright (C) 2020 - 2026 Azist, MIT License
"""

ENTITY_ID_MAX_LEN: int = 128

APP_NAME_MAX_LEN: int = 32
APP_COMPONENT_MAX_LEN: int = 128

NS_NAME_MAX_LEN: int = 128

HOST_MAX_LEN: int = 128
DESCRIPTION_MAX_LEN: int = 256

MUTEX_KEY_MAX_LEN: int = 256
MUTEX_VALUE_MAX_LEN: int = 8192
MUTEX_MAX_TIMEOUT_SEC: float = 12 * 60 * 60  # 12 hours

SLOT_KEY_MAX_LEN: int = 256
SLOT_VALUE_MAX_ITEMS: int = 1024

TASK_TITLE_MAX_LEN: int = 64
TASK_STATUS_MSG_MAX_LEN: int = 64

TASK_SLICE_TIMEOUT_MAX_SEC: int = 24 * 60 * 60  # 1 day

TASK_SLICE_MAX_RETRIES: int = 8000  # Max task retry_limit; keeps slice run_count (smallint, <= retry_limit + 1) from overflow

TASK_NICE_MIN: int = -32768  # Task niceness range is bound by the smallint DB column
TASK_NICE_MAX: int = 32767

TASK_ARGS_MAX_ENTRY_COUNT: int = 1024  # Max number of top-level entries in a dict-valued field

TASK_MAX_SLICE_COUNT: int = 4_000  # Max number of slices in a task

TASK_MODE_AUTOFAIL = 0   # any slice failure will auto fail task into 500 status code - which is STOPPED/Permanent Failure
TASK_MODE_MANUAL   = 100 # task will not auto-fail on slice failure, it will stay in running state until admin manually stops
                         # it or it succeeds

# Task status codes (tbl_task.status), see memory.tasks.prd.md §2.1
TASK_STATUS_CREATED     = 0    # not started yet
TASK_STATUS_RUNNING     = 100  # slices are being executed
TASK_STATUS_RETRYING    = 120  # running with partial failures/retries
TASK_STATUS_SUCCEEDED   = 200  # terminal: all slices ok
TASK_STATUS_BAD_REQUEST = 400  # terminal: bad task/args or no slices
TASK_STATUS_FAILED      = 500  # terminal: permanent failure
TASK_STATUS_KILLED      = 550  # terminal: stopped by KILL signal
TASK_STATUS_STALE       = 600  # terminal: stale/outdated

# Slice status codes (tbl_taskslice.status), see memory.tasks.prd.md §2.2
SLICE_STATUS_CREATED   = 0    # never executed
SLICE_STATUS_RUNNING   = 100  # acquired by a worker
SLICE_STATUS_RETRYING  = 120  # failed, retries remain
SLICE_STATUS_SUCCEEDED = 200  # terminal
SLICE_STATUS_FAILED    = 500  # terminal: retries exhausted
