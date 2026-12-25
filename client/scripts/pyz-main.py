# The __main__.py of progon.pyz (scripts/build-pyz.sh): progon runs from the image of the archive read here, once,
# so replacing progon.pyz (progon update, the auto-update) cannot break this process (progon/pyzimage.py). The
# archive is read first, before anything else is imported: from then on the process is that build.
with open(__loader__.archive, "rb") as file:
    image = file.read()

import io  # noqa: E402 (after the image is read)
import sys  # noqa: E402
import zipfile  # noqa: E402

archive = __loader__.archive
entry_code = sys._getframe().f_code
try:
    with zipfile.ZipFile(io.BytesIO(image)) as package:
        entry = compile(package.read("__main__.py"), entry_code.co_filename, "exec", dont_inherit=True)
        bootstrap = package.read("progon/pyzimage.py")
except (KeyError, SyntaxError, zipfile.BadZipFile):
    entry = None
if entry != entry_code:
    print("progon: the launch archive changed or is incomplete; retry the command", file=sys.stderr)
    sys.exit(2)

boot = {"__name__": "progon.pyzimage"}
exec(compile(bootstrap, archive + "/progon/pyzimage.py", "exec"), boot)
boot["install"](archive, image)
del archive, image, boot, file, entry_code, entry, bootstrap, package

from progon.cli import main  # noqa: E402 (after the image is installed)

# zipapp's own -m entry drops the return value of main(); this one keeps it as the exit code.
sys.exit(main())
