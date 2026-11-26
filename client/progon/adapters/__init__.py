"""Adapter registry. A new stack or mutation tool is one module registered here."""

from ..errors import ProgonError


def _registry():
    from . import dotnet, go, gomutants, js, mutmut, python, shell, stryker_js, stryker_net
    adapters = (go.GoAdapter, dotnet.DotnetAdapter, python.PythonAdapter, js.JsAdapter,
                gomutants.GomutantsAdapter, stryker_js.StrykerJsAdapter, stryker_net.StrykerNetAdapter,
                mutmut.MutmutAdapter, shell.ShellAdapter)
    return {cls.name: cls for cls in adapters}


def get_adapter(name, where="profile"):
    registry = _registry()
    if name not in registry:
        raise ProgonError("profile", "%s: unknown adapter %r (available: %s)" % (where, name, ", ".join(sorted(registry))))
    return registry[name]()


def adapter_names():
    return sorted(_registry())
