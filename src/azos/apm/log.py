"""Provides structured logging support
Copyright (C) 2025-2026 Azist, MIT License

"""
import sys
import logging
import json
import uuid
import datetime
import contextvars

from typing import Callable
from azos.chassis import AppChassis
from azos.conio import ANSIColors, mix, highlight_json


LOG_SCHEMA_VERSION = 0
"""Current log schema implementation version"""

CFG_LOG_SECTION = "log"
"""Configuration log section name: [log]"""

CFG_LOG_LEVEL_ATTR_PFX = "log-"
"""Log level attribute prefix, e.g. `log-db=ERROR` - sets error level logging for `db` logger """

LOG_CHANNEL_APP = "app"
"""Default application log channel"""

LOG_CHANNEL_DEFAULT = LOG_CHANNEL_APP
"""Default log channel (app)"""

LOG_CHANNEL_OTEL = "otel"
"""Open telemetry data"""

LOG_CHANNEL_OPLOG = "oplog"
"""Oplog channel is used to trace business operations, such as requests/response bodies"""

LOG_CHANNEL_SEC = "sec"
"""Security events"""

LOG_CHANNEL_ANL = "anl"
"""Analytics, such as dashboard feeds"""

HTTP_HDR_LOG_REL = "sky-log-rel"
"""Name of the header which is used to teleport log correlation tag"""


# supports threading and async such as FastApi etc.
_ts_log_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("log_id", default=None)


def new_log_id() -> str:
  """
  Generates new LOG id which you may want to track for correlation of log messages using `rel` parameter
  of strands or manually adding it to extra collection as `sys_rel`
  """
  result = uuid.uuid4().hex
  _ts_log_id.set(result)
  return result


def safe_json_default_handler(obj):
    """Fallback handler that dumps json payload which can not be serialized"""
    t = type(obj)
    return f"CANT_JSON<{t.__module__}::{t.__qualname__}>"


def safe_json_dumps(what) -> str:
    """Safe JSON object serializer that handles non-serializable object types"""
    return json.dumps(what, separators=(",", ":"), default=safe_json_default_handler)


class AzLogRecord(logging.LogRecord):
    """
    A derivative of LogRecord that adheres to uniform Azos/Sky schema
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        try:
          nid = _ts_log_id.get()
          self.sys_id = nid if nid else new_log_id()
        finally:
          _ts_log_id.set(None)

        chassis = AppChassis.get_current_instance()
        self.sys_app = chassis.app
        self.sys_app_inst = chassis.instance_tag
        self.sys_host = chassis.host


# Custom log factory function
def _az_log_record_factory(*args, **kwargs):
    """
    Factory function that returns an instance of our AzLogRecord.
    Forwarding all arguments to the constructor.
    """
    return AzLogRecord(*args, **kwargs)


class AzLogRecordFormatter(logging.Formatter):
    """
    Provides base implementation for Azos log formatters
    """
    EXCLUDED_DATA_FIELDS = (set(
        dir(logging.LogRecord(name="", level=0, pathname="", lineno=0, msg='', args=(), exc_info=None))
    ))


    _hook_enrichment_func: Callable[[logging.Formatter, logging.LogRecord, dict], None] | None = None
    """
    Internal hook used to set up logging enrichment with attributes such as OpenTelemetry traces
    the function takes: (AzLogRecordFormatter, LogRecord, dict) params
    Business developers: DO NOT use this hook, it is for internal use and should be avoided in business code
    """

    def enrich(self, record: AzLogRecord, log_record: dict) -> None:
        """
        Override to enrich log with extra values like OTP tracing.
        Default implementation calls the hook
        """
        if callable(AzLogRecordFormatter._hook_enrichment_func):
            AzLogRecordFormatter._hook_enrichment_func(self, record, log_record)

    def build_log_dict(self, record: AzLogRecord) -> dict:
        """Builds structured log record"""
        log_record = {
            "id": record.sys_id,
            "rel": None,
            "chn": LOG_CHANNEL_DEFAULT,
            "lvl": record.levelname,
            "utc": int(record.created * 1000),
            "lts": datetime.datetime.fromtimestamp(record.created).isoformat(),
            "hst": record.sys_host,
            "app": record.sys_app,
            "ain": record.sys_app_inst,
            "nm": "/" if record.name=="root" else record.name,
            "frm": f"{"@" if record.funcName == "<module>" else record.funcName}@{record.filename}:{record.lineno}",
            "msg": record.getMessage(),
        }

        # Add conditionals
        if hasattr(record, 'sys_rel'):
            log_record['rel'] = record.sys_rel # pyright: ignore[reportAttributeAccessIssue]

        if hasattr(record, 'sys_channel'):
            log_record['chn'] = record.sys_channel # pyright: ignore[reportAttributeAccessIssue]

        if record.exc_info:
           log_record['error'] = self.formatException(record.exc_info)

        ## Data
        data = { }
        for attr in dir(record):
            if (not attr.startswith('_') and
                not attr.startswith("sys_") and
                not attr in AzLogRecordFormatter.EXCLUDED_DATA_FIELDS):
                val = getattr(record, attr)
                # Skip methods and callable attributes
                if not callable(val):
                    data[attr] = val

        if len(data) > 0:
            log_record["d"] = data

        log_record["v"] = LOG_SCHEMA_VERSION

        self.enrich(record, log_record)

        return log_record

    def format(self, record: logging.LogRecord):
        """Formats record content"""

        if not isinstance(record, AzLogRecord):
            return super().format(record)

        log_record =self.build_log_dict(record)

        return self.do_format(record, log_record)

    def do_format(self, record, log_record):
        """
        Override to do the actual formatting like DEV console or k8s JSON
        """
        return f"UNIMPLEMENTED FORMATTER: {record.msg}"


class AzLogRecordJsonFormatter(AzLogRecordFormatter):
    """Implements formatter for K8s structured log streaming"""
    def do_format(self, record, log_record):
        """Formats as terse json for K8s streaming"""
        return safe_json_dumps(log_record)


GKE_LOG_KEY_MAP = {
    "lvl": "severity",
    "msg": "message"
}

GKE_LOG_MAX_LEN = 200 * 1000
GKE_LOG_SNIPPET_LEN = 2 * 1024
GKE_LOG_MAX_ERROR_LEN = 8 * 1024
GKE_LOG_MAX_DATA_LEN = 8 * 1024

class AzLogRecordGKEFormatter(AzLogRecordFormatter):
    """Implements formatter for GKE-specific structured log streaming"""

    def do_format(self, record, log_record):
        """Formats as terse json for GKE-specific K8s streaming"""
        gke_record = {GKE_LOG_KEY_MAP.get(k, k): v for k, v in log_record.items()}

        ts_ms = gke_record.get("utc", 0)
        sec, ms = divmod(ts_ms, 1000)

        gke_record["timestampSeconds"] = sec
        gke_record["timestampNanos"] = ms * 1_000_000

        # Fluent Bit can not handle polymorphic types in `d` field, so we need to generalize it to string
        if "d" in gke_record:
            data_json = safe_json_dumps(gke_record["d"])
            if len(data_json) > GKE_LOG_MAX_DATA_LEN:
                data_json = safe_json_dumps({"truncated": f"{data_json[:GKE_LOG_MAX_DATA_LEN]}... [TRUNCATED]"})
            gke_record["d"] = data_json

        if "error" in gke_record:
            if (len(gke_record["error"]) > GKE_LOG_MAX_ERROR_LEN):
                # keep the tail: Python tracebacks end with the `ExcType: message` line
                gke_record["error"] = f"[TRUNCATED] ...{gke_record['error'][-GKE_LOG_MAX_ERROR_LEN:]}"

        result_json =  safe_json_dumps(gke_record)

        if len(result_json) > GKE_LOG_MAX_LEN:
            result_json = safe_json_dumps({
                "id": gke_record["id"],
                "rel": gke_record["rel"],
                "chn": gke_record["chn"],
                "severity": gke_record["severity"],
                "timestampSeconds": sec,
                "timestampNanos": ms * 1_000_000,
                "message": f"{gke_record['message'][:100]}... [TRUNCATED]",
                "error": gke_record.get("error"),
                "d": f"{result_json[:GKE_LOG_SNIPPET_LEN]}... [TRUNCATED]"
            })

        return result_json



class AzLogRecordVisualFormatter(AzLogRecordFormatter):
    # Map logging level constants to literal color names
    COLOR_MAP = {
        logging.DEBUG: "BLUE",
        logging.INFO: "GREEN",
        logging.WARNING: "YELLOW",
        logging.ERROR: "RED",
        logging.CRITICAL: "MAGENTA",
    }

    def do_format(self, record: logging.LogRecord, log_record: dict):
        """Formats for a rich visual presentation in dev console"""
        segs = []
        fg1 = mix(self.COLOR_MAP.get(record.levelno, 'WHITE'), bright=True, fg=True)
        bg1 = mix(self.COLOR_MAP.get(record.levelno, 'WHITE'), bright=True, fg=False)
        fg2 = mix(self.COLOR_MAP.get(record.levelno, 'WHITE'), bright=False, fg=True)

        lvl = f"{fg1}╔═╣{bg1} {ANSIColors.FG_BLACK}{log_record['lvl']} {ANSIColors.RESET}{fg1}╠═══ {log_record['id']} ══{ANSIColors.RESET}"
        msg = f"{fg1}╚═> {fg2}{log_record['msg']}{ANSIColors.RESET}"
        otl = log_record.get("oti")
        if otl:
            otl = (
                f" {fg1}■ {ANSIColors.FG_BRIGHT_MAGENTA}{otl}{ANSIColors.FG_GRAY}-"
                f"{ANSIColors.FG_CYAN}{log_record.get('ots','none')}{ANSIColors.RESET}"
            )
        else:
            otl = ""

        segs.append(f"{lvl} {ANSIColors.FG_GRAY}{log_record['lts']} {fg1}■ {ANSIColors.FG_BRIGHT_WHITE}{log_record['chn']}{ANSIColors.RESET} ")
        segs.append(f"«{log_record['nm']}» {ANSIColors.FG_GRAY}{log_record['frm']}{ANSIColors.RESET}")
        segs.append(f"  {ANSIColors.FG_CYAN}{log_record['rel'] if log_record.get('rel') else ''}{ANSIColors.RESET}")
        segs.append(f"{otl}\n")
        segs.append(f"{msg}")

        if "d" in log_record:
            js = safe_json_dumps(log_record["d"])
            js = highlight_json(js)
            segs.append(f"\n {fg1}   └─► {fg2}{js}{ANSIColors.RESET}")

        err = log_record.get("error", None)
        if err:
            err = err.replace("\n", f"\n     {fg2}·{ANSIColors.FG_RED} ")
            segs.append(f"\n   {fg2}└─► {err}{ANSIColors.RESET}")

        return "".join(segs)


class AzLogRecordTerseFormatter(AzLogRecordVisualFormatter):
      def do_format(self, record: logging.LogRecord, log_record: dict):
            """Formats for a terse visual presentation in dev console"""
            segs = []
            fg1 = mix(self.COLOR_MAP.get(record.levelno, 'WHITE'), bright=True, fg=True)
            bg1 = mix(self.COLOR_MAP.get(record.levelno, 'WHITE'), bright=True, fg=False)
            fg2 = mix(self.COLOR_MAP.get(record.levelno, 'WHITE'), bright=False, fg=True)

            lvl = f"{bg1} {ANSIColors.FG_BLACK}{log_record['lvl']} {ANSIColors.RESET} {fg1}{log_record['id'][:8]}{ANSIColors.RESET}"
            msg = f" {ANSIColors.FG_BRIGHT_WHITE}{log_record['msg']}{ANSIColors.RESET}"
            otl = log_record.get("oti")
            if otl:
                otl = (
                    f" {fg2}■ {ANSIColors.FG_BRIGHT_MAGENTA}{otl[:8]}{ANSIColors.FG_GRAY}-"
                    f"{ANSIColors.FG_CYAN}{log_record.get('ots','none')[:8]}{ANSIColors.RESET}"
                )
            else:
                otl = ""

            lts = log_record['lts'].split('T')[1][:12]

            segs.append(f"{lvl}{ANSIColors.FG_GRAY} {lts} {fg2}■ {ANSIColors.FG_BRIGHT_WHITE}{log_record['chn']}{ANSIColors.RESET}")
            segs.append(f"/{log_record['nm']} {ANSIColors.FG_GRAY}{log_record['frm']}{ANSIColors.RESET}")
            segs.append(f"  {ANSIColors.FG_CYAN}{log_record['rel'][:8] if log_record.get('rel') else ''}{ANSIColors.RESET}")
            segs.append(f"{otl} {msg}")

            if "d" in log_record:
                js = safe_json_dumps(log_record["d"])
                js = highlight_json(js)
                segs.append(f"\n {fg2} └─► {js}{ANSIColors.RESET}")

            err = log_record.get("error", None)
            if err:
                err = err.replace("\n", f"\n     {fg2}·{ANSIColors.FG_RED} ")
                segs.append(f"\n   {fg2}└─► {err}{ANSIColors.RESET}")

            return "".join(segs)

class LogStrand(logging.LoggerAdapter):
    """
    Creates a named log conversation topic optionally grouping all log  messages with REL tag and
    putting them on specified channel
    """
    def __init__(self, logger_name: str | None, rel: str | None = None, channel: str | None = None):
        """
        Initializes a named logger with optional REL correlation and channel assignment

        :param self: self ref
        :param logger_name (str | None): case-insensitive logger name (converted to lower case)
        :param rel (str | None) Optional correlation id to be applied to all log messages emitted by this strand
        :param channel (str | None): Optional channel name to categorize log messages
        """
        logger = logging.getLogger(logger_name.lower() if logger_name else None) # case-insensitive
        super().__init__(logger, {})

        #pre-generate ID to be used in correlation
        self.strand_id = new_log_id()
        self.rel = self.strand_id if rel == "self" else rel
        self.channel = channel


    def process(self, msg, kwargs):
        """
        Merges the adapter's 'extra' context with any 'extra' context
        passed explicitly in the log call.
        """
        # 1. Start with the ambient context (self.extra)
        context = self.extra.copy()  if self.extra  else { } # pyright: ignore[reportAttributeAccessIssue]

        # 2. Set log thread context
        if self.rel:
            context["sys_rel"] = self.rel
        if self.channel:
            context["sys_channel"] = self.channel

        # 3. Update with any specific context passed in this log call
        if 'extra' in kwargs:
            context.update(kwargs['extra'])

        # 4. Place back into kwargs
        kwargs['extra'] = context
        return msg, kwargs



###################################
##### BUILD LOGGING PIPELINE ######
###################################
# The code below is a bit strange because
# it is built to work in both regular Python applications where
# a module inclusion is sufficient
# AND
# PySpark UDF. The PySpark "teleports"/serializes/pickles the user lambdas
# hence they lose the context, therefore you need to get your pyspark logger
# via a call to `get_pyspark_logger(name) -> Logger` from withing your UDF func body
#warning: do not use __ mangling for Spark UDF teleportation
def _activate_az_logging() -> None:

    chassis = AppChassis.get_current_instance()
    conf = chassis.config


    # one time use Latch
    if logging.getLogRecordFactory() is not _az_log_record_factory:
        logging.setLogRecordFactory(_az_log_record_factory)


    # Get root logger
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)

    mode = ""
    if conf.has_section(CFG_LOG_SECTION):
        mode = conf.get(CFG_LOG_SECTION, "mode", fallback="")
        levels = [(key[len(CFG_LOG_LEVEL_ATTR_PFX):], conf.get(CFG_LOG_SECTION, key, fallback=None))
                    for key in conf.options(CFG_LOG_SECTION) if key.startswith(CFG_LOG_LEVEL_ATTR_PFX)]
        for one in levels:
            if one[1] is not None:
                logging.getLogger(one[0]).setLevel(one[1])


    # Create the Handler (StreamHandler directs output to sys.stdout/stderr)
    # We explicitly target sys.stdout for all general logs
    handler = logging.StreamHandler(sys.stdout)

    # Formatter and set to handler

    formatter = AzLogRecordVisualFormatter() if mode in ("visual","full") else \
                    AzLogRecordTerseFormatter() if mode in ("terse","short") else \
                    AzLogRecordGKEFormatter() if mode in ("gke","gcp") else \
                    AzLogRecordJsonFormatter()

    handler.setFormatter(formatter)

    # Clear any existing handlers and add the new one
    if root.hasHandlers():
        root.handlers.clear()

    # Activate handler at root
    root.addHandler(handler)

    if conf.has_section(CFG_LOG_SECTION):
        # Turn on memory log buffering
        mem_cap = conf.getint(CFG_LOG_SECTION, "memory_buffer_capacity", fallback=0)
        if mem_cap > 0:
            from azos.apm.logbuffer import MemoryLogBuffer, MemoryLogBufferHandler
            memory_log_buffer = MemoryLogBuffer(mem_cap)
            mem_handler = MemoryLogBufferHandler(memory_log_buffer)
            mem_handler.setFormatter(formatter)
            root.addHandler(mem_handler)
            MemoryLogBuffer.set_global(memory_log_buffer)


#to be used in PySpark jobs
def get_pyspark_logger(name: str | None) -> logging.Logger:
    """Useful in PySpark teleported code aka UDFs. Call this method to get proper logger"""
    _activate_az_logging();
    logger = logging.getLogger(f"PySpark::{name}" if name else "PySpark")
    return logger

# Plumbing for Azos Application chassis load event
def __app_chassis_load():
    _activate_az_logging() # first, so the message below already uses the log settings of this chassis
    app = AppChassis.get_current_instance()
    logging.debug(f"App chassis loaded: {"DEFAULT" if app.is_default else app.app}/{app.instance_tag}")


# Activate globally
# Install global app chassis hook
AppChassis.register_global_dependency_callback(__app_chassis_load)
_activate_az_logging()
# end.
