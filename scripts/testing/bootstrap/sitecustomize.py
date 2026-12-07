"""Runs at start-up in every Python child of a guarded process (this directory is on the child's PYTHONPATH): first the simulated outside world, when the
parent has one, then the offline guard on top of it.

Fail-closed: if either cannot be installed the child exits at once instead of running unprotected.
"""

import os

if "1" in (os.environ.get("OFFLINE_SIMULATION"), os.environ.get("OFFLINE_GUARD")):
    try:
        import importlib.util

        _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for _flag, _file in (("OFFLINE_SIMULATION", "outside_simulation.py"), ("OFFLINE_GUARD", "offline_guard.py")):
            if os.environ.get(_flag) == "1":
                _spec = importlib.util.spec_from_file_location("_bootstrap_" + _file[:-3], os.path.join(_root, _file))
                _module = importlib.util.module_from_spec(_spec)
                _spec.loader.exec_module(_module)
                _module.install()
    except BaseException as exc:  # noqa: BLE001 -- whatever went wrong, an unprotected child must not run
        os.write(2, f"offline guard could not be installed, exiting: {type(exc).__name__}: {exc}\n".encode())
        os._exit(97)
