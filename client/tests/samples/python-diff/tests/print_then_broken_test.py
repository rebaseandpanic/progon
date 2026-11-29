"""A test module that prints before an import that fails: the traceback is below that output."""
print("e2e preparing the module")
import e2e_missing_after_print  # noqa: E402,F401
