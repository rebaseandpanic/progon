"""Adapter registry. A new stack or mutation tool is one module registered here."""

from ..errors import ProgonError


def _registry():
    from . import (cosmic_ray, dotnet, go, gomutants, js, jvm, mutmut, php, python, robot, rust, shell, stryker_js,
                   stryker_net)
    adapters = (go.GoAdapter, dotnet.DotnetAdapter, python.PythonAdapter, robot.RobotAdapter, js.JsAdapter,
                jvm.JvmAdapter, gomutants.GomutantsAdapter, stryker_js.StrykerJsAdapter, stryker_net.StrykerNetAdapter,
                mutmut.MutmutAdapter, cosmic_ray.CosmicRayAdapter, shell.ShellAdapter, rust.RustAdapter,
                php.PhpAdapter)
    return {cls.name: cls for cls in adapters}


def get_adapter(name, where="profile"):
    registry = _registry()
    if name not in registry:
        raise ProgonError("profile", "%s: unknown adapter %r (available: %s)" % (where, name, ", ".join(sorted(registry))))
    return registry[name]()


def adapter_names():
    return sorted(_registry())
