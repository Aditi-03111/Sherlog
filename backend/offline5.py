"""Restrict Python networking and process launch for local Phase 5 jobs."""
import os
import sys


def guard(event, args):
    if sys.argv[1] == "test":
        if event in {"socket.bind", "socket.connect"} and args[1][0] in {"::1", "127.0.0.1"}:
            return
        if event == "subprocess.Popen" and args[0] in (None, "git") and isinstance(args[1], str) and args[1].startswith(
                ("git rev-parse ", "git diff --numstat ", "git log -n")):
            return
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.bind",
                 "subprocess.Popen", "os.system", "os.spawn", "os.exec", "os.startfile"}:
        raise PermissionError("Offline evaluation denied " + event)


sys.addaudithook(guard)
os.environ.update(LOKY_MAX_CPU_COUNT="1", OPENBLAS_NUM_THREADS="1",
                  OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
                  PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", MPLBACKEND="Agg")
if sys.argv[1] == "test":
    import pytest
    sys.exit(pytest.main(["-q", "-p", "pytest_asyncio.plugin", "--tb=short", *sys.argv[2:]]))
elif sys.argv[1] in {"eval5", "report5", "robust5"}:
    import runpy
    runpy.run_module("incident_agent.eval." + sys.argv[1], run_name="__main__")
else:
    raise ValueError("Unknown job")
