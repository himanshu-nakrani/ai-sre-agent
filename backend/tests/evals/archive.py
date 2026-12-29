"""A tiny stand-in for RE2-OB.zip with the quirks of the real one, so export tests need no download."""

from __future__ import annotations

import zipfile
from collections.abc import Iterable
from pathlib import Path

from sre_agent.evals.split import CaseRef, all_cases

INJECT = 1_706_000_000
FRONT = "RE2-OB"

METRICS = """time,frontend_cpu,frontend_mem,frontend_workload,frontend_error,frontend_latency-50,frontend_latency-90,checkoutservice_cpu,checkoutservice_workload,redis_cpu,frontend-external_workload,istio-init_mem
{a},10.5,1000000,20,5,0.01,0.05,2.0,0,1.0,9,1
{b}.0,11.5,1000000,20,,0.01,0.06,3.0,4,1.0,9,1
,,,,,,,,,,,
"""

TRACES = """time,traceID,spanID,serviceName,methodName,operationName,startTimeMillis,startTime,duration,statusCode,parentSpanID
0,t1,root,frontendservice,frontend,frontend,{ms},{us},9000,,
0,t1,call,frontendservice,ListProducts,hipstershop.ProductCatalogService/ListProducts,{ms},{us},5000,0.0,root
0,t1,serve,productcatalogservice,ListProducts,/hipstershop.ProductCatalogService/ListProducts,{ms},{us},1000,0.0,call
0,t2,lone,checkoutservice,Convert,hipstershop.CurrencyService/Convert,{ms},{us},2000,14.0,
0,t3,inner,recommendationservice,work,compute,{ms},{us},100,0.0,missing
"""

LOGS = """time,timestamp,container_name,message,level,req_path,error,cluster_id
0,{ns},frontend,request error,WARNING,/cart,rpc error: code = Unavailable,1
0,{ns},redis,Background saving started,,,,1
0,{ns},istio-proxy,sidecar noise,info,,,1
"""


def build(path: Path, refs: Iterable[CaseRef] | None = None, *, log_extra: str = "") -> Path:
    """Write the archive. Every case directory exists; only ``refs`` (default: all) carry telemetry."""
    chosen = set(all_cases() if refs is None else refs)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{FRONT}/.DS_Store", b"junk")
        z.writestr(f"{FRONT}/checkoutservice_cpu/multi-source-data.zip", b"junk")
        z.writestr(f"{FRONT}/checkoutservice_cpu/multi-source-data/simple_metrics.csv", "junk")
        for ref in all_cases():
            root = ref.archive_dir
            z.writestr(f"{root}/inject_time.txt", f"{INJECT}\n")
            if ref not in chosen:
                continue
            z.writestr(f"{root}/simple_metrics.csv", METRICS.format(a=INJECT - 1, b=INJECT))
            z.writestr(f"{root}/traces.csv", TRACES.format(ms=INJECT * 1000, us=INJECT * 1_000_000))
            z.writestr(f"{root}/logs.csv", LOGS.format(ns=INJECT * 1_000_000_000) + log_extra)
    return path
